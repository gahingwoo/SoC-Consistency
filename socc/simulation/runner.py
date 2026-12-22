"""Scenario runner — orchestrates all three state machines.

Usage::

    from socc.simulation.runner import ScenarioRunner
    from socc.simulation._constraints import load_sim_constraints, stability_requirements_from_constraints

    constraints = load_sim_constraints("socc/data/soc/rockchip/rk3588.yaml")
    runner = ScenarioRunner(soc_model, constraints)

    result = runner.run("boot")          # → ScenarioResult
    all_results = runner.run_all()       # → Dict[str, ScenarioResult]
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from socc.model.soc import SoC
from socc.simulation._constraints import stability_requirements_from_constraints
from socc.simulation.clock_sim import ClockStateMachine
from socc.simulation.power_sim import PowerStateMachine
from socc.simulation.reset_sim import ResetStateMachine
from socc.simulation.types import DeviceState, RegulatorState, ScenarioResult, SimViolation


# Scenarios supported by this runner
SCENARIOS = ["boot", "suspend", "resume", "runtime_pm"]
SCENARIO_DESCRIPTIONS = {
    "boot":       "Simulate full power-on and device probe sequence",
    "suspend":    "Simulate Linux PM suspend (s2idle / deep)",
    "resume":     "Simulate resume from suspend back to full operation",
    "runtime_pm": "Simulate runtime PM autosuspend / wake cycles",
}


class ScenarioRunner:
    """Orchestrates PowerStateMachine, ClockStateMachine, and ResetStateMachine
    through a named scenario and returns a ScenarioResult.
    """

    def __init__(self, model: SoC, constraints: Optional[Dict[str, Any]] = None):
        """
        Args:
            model: Populated SoC model (from dts_mapper or build_sample_model).
            constraints: Parsed simulation_constraints block.  If None, all
                         state machines use zero-delay / permissive defaults.
        """
        self.model = model
        self.constraints: Dict[str, Any] = constraints or {}

        stability = stability_requirements_from_constraints(self.constraints)
        gating    = self.constraints.get("clock_gating", [])

        self.power_sm = PowerStateMachine(
            model.power_tree, stability_requirements=stability
        )
        self.clock_sm = ClockStateMachine(
            model.clock_tree, gating_constraints=gating
        )
        self.reset_sm = ResetStateMachine(
            reset_dependencies=self.constraints.get("reset_dependencies", []),
            required_resets_patterns=self.constraints.get("required_resets_patterns", []),
        )

    # ── Device helpers ────────────────────────────────────────────────────────

    def _device_probe_order(self) -> List[str]:
        """Return a stable deterministic probe order (sorted by DTS path)."""
        return sorted(self.model.devices.keys(),
                      key=lambda n: self.model.devices[n].path or n)

    # ── Scenario dispatch ─────────────────────────────────────────────────────

    def run(self, scenario: str) -> ScenarioResult:
        """Run a single named scenario and return its result.

        Args:
            scenario: One of 'boot', 'suspend', 'resume', 'runtime_pm'.

        Returns:
            ScenarioResult with timeline and violations.

        Raises:
            ValueError: if *scenario* is not recognised.
        """
        if scenario not in SCENARIOS:
            raise ValueError(
                f"Unknown scenario '{scenario}'. "
                f"Valid choices: {', '.join(SCENARIOS)}"
            )

        method = {
            "boot":       self._run_boot,
            "suspend":    self._run_suspend,
            "resume":     self._run_resume,
            "runtime_pm": self._run_runtime_pm,
        }[scenario]

        return method()

    def run_all(self) -> Dict[str, ScenarioResult]:
        """Run all four scenarios and return a mapping of name → result."""
        return {s: self.run(s) for s in SCENARIOS}

    # ── Individual scenarios ──────────────────────────────────────────────────

    def _run_boot(self) -> ScenarioResult:
        result = ScenarioResult(scenario="boot")

        # ── Power simulation ──────────────────────────────────────────────────
        power_events, power_violations = self.power_sm.simulate_boot(
            self.model.device_supplies
        )
        result.timeline.extend(power_events)
        result.violations.extend(power_violations)
        last_t = power_events[-1].time_ms if power_events else 0.0

        # ── Clock enable ──────────────────────────────────────────────────────
        clock_events, _ = self.clock_sm.simulate_enable(current_time=last_t)
        result.timeline.extend(clock_events)
        last_t = clock_events[-1].time_ms if clock_events else last_t

        # ── Reset simulation ──────────────────────────────────────────────────
        # The ready set is derived from the clock/reset providers actually
        # present in the DTS model (the CRU itself is assumed up by the time
        # boot completes).  A provider genuinely absent from the DTS is not in
        # the set and correctly triggers RS-001.
        provider_ready = sorted({"cru", *self.model.clock_tree.providers})
        reset_events, reset_violations = self.reset_sm.simulate_boot_deassert(
            self.model.devices,
            provider_ready=provider_ready,
            current_time=last_t,
        )
        result.timeline.extend(reset_events)
        result.violations.extend(reset_violations)

        # RS-002: missing resets properties
        missing_violations = self.reset_sm.check_missing_resets(self.model.devices)
        result.violations.extend(missing_violations)

        if result.timeline:
            result.duration_ms = result.timeline[-1].time_ms
        return result

    def _run_suspend(self) -> ScenarioResult:
        result = ScenarioResult(scenario="suspend")
        probe_order = self._device_probe_order()

        # Restrict supply/clock maps to devices actually present in the model:
        # a device_supplies key with no backing device node must not default
        # to "offline / never suspended" and produce phantom violations.
        known = self.model.devices
        device_supplies = {
            d: s for d, s in self.model.device_supplies.items() if d in known
        }
        device_clocks = {
            d: c for d, c in self.model.device_clocks.items() if d in known
        }
        # Wakeup sources stay active across suspend by design.
        wakeup_devices = {
            d for d, node in known.items() if node.has_property("wakeup-source")
        }

        # ── Start with clocks enabled (as they would be at runtime) ──────────
        self.clock_sm.reset_to_enabled()

        # ── Power simulation (interleaved device suspend / rail disable) ─────
        power_events, power_violations = self.power_sm.simulate_suspend(
            device_supplies,
            device_probe_order=probe_order,
            wakeup_devices=wakeup_devices,
        )
        result.timeline.extend(power_events)
        result.violations.extend(power_violations)

        # ── Clock gating impact ───────────────────────────────────────────────
        # Evaluate each rail cut at the moment it happened, using the device
        # states snapshotted by the power state machine at that instant, so
        # CG-001 only fires when a consumer was genuinely still active.
        last_t = power_events[-1].time_ms if power_events else 0.0
        for reg_name, gate_time, states_snapshot in self.power_sm.disable_log:
            clk_events, clk_violations = self.clock_sm.simulate_power_off_impact(
                disabled_regulator=reg_name,
                device_supplies=device_supplies,
                device_clocks=device_clocks,
                device_states=states_snapshot,
                current_time=gate_time,
            )
            result.timeline.extend(clk_events)
            result.violations.extend(clk_violations)
            if clk_events:
                last_t = max(last_t, clk_events[-1].time_ms)

        # CG-002: parent clock disabled while children have active consumers
        # (checked against the true end-of-scenario device states).
        cg002 = self.clock_sm.check_parent_clock_violations(
            device_clocks,
            self.power_sm.final_device_states,
            current_time=last_t,
        )
        result.violations.extend(cg002)

        result.timeline.sort(key=lambda e: e.time_ms)
        if result.timeline:
            result.duration_ms = result.timeline[-1].time_ms
        return result

    def _run_resume(self) -> ScenarioResult:
        result = ScenarioResult(scenario="resume")

        # Resume re-runs the boot power sequence from suspended state
        power_events, power_violations = self.power_sm.simulate_resume(
            self.model.device_supplies
        )
        result.timeline.extend(power_events)
        result.violations.extend(power_violations)
        last_t = power_events[-1].time_ms if power_events else 0.0

        # Clock re-enable
        clock_events, _ = self.clock_sm.simulate_enable(current_time=last_t)
        result.timeline.extend(clock_events)

        if result.timeline:
            result.duration_ms = result.timeline[-1].time_ms
        return result

    def _run_runtime_pm(self) -> ScenarioResult:
        """Simulate a single runtime PM autosuspend + wake cycle.

        Runs one suspend followed by one resume and collects violations from
        both.  This catches scenarios where a device's runtime-pm callback
        doesn't properly sequence clocks/power before suspending.
        """
        result = ScenarioResult(scenario="runtime_pm")

        suspend_result = self._run_suspend()
        resume_result  = self._run_resume()

        # The resume simulation restarts its own clock at t=0; shift it past
        # the end of the suspend phase so the merged timeline stays monotonic.
        offset = suspend_result.duration_ms
        for e in resume_result.timeline:
            e.time_ms += offset
        for v in resume_result.violations:
            v.time_ms += offset

        result.timeline  = suspend_result.timeline + resume_result.timeline
        result.violations = suspend_result.violations + resume_result.violations
        for v in result.violations:
            v.scenario = "runtime_pm"

        if result.timeline:
            result.duration_ms = max(e.time_ms for e in result.timeline)
        return result
