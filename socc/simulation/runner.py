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

from socc import dt
from socc.model.soc import SoC
from socc.simulation._constraints import stability_requirements_from_constraints
from socc.simulation.clock_sim import ClockStateMachine
from socc.simulation.power_sim import PowerStateMachine
from socc.simulation.reset_sim import ResetStateMachine
from socc.simulation.types import ClockState, ScenarioResult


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

        rails = list(model.power_tree.nodes)
        from_tree = bool(model.nodes)
        self.power_sm = PowerStateMachine(
            model.power_tree, stability_requirements=stability,
            enable_delays_us={r: dt.enable_delay_us(model, r) for r in rails},
            off_in_suspend={r for r in rails if dt.off_in_suspend(model, r)}
            if from_tree else None,
            unavailable={r for r in rails if from_tree
                         and dt.is_disabled(dt.regulator_node(model, r))},
        )
        self.clock_sm = ClockStateMachine(
            model.clock_tree, gating_constraints=gating
        )
        # Disabled devices neither probe nor suspend
        self.devices = {
            name: node for name, node in model.devices.items()
            if model.is_enabled(dt.tree_node(model, node))
        }
        # clock_tree.clocks has only clocks that are nodes; the outputs of a
        # clock controller are known by their users ("cru:123").
        for name in self.devices:
            for ref in model.device_clocks.get(name, []):
                self.clock_sm.states.setdefault(ref, ClockState.DISABLED)
        self.reset_sm = ResetStateMachine(
            reset_dependencies=self.constraints.get("reset_dependencies", []),
            required_resets_patterns=self.constraints.get("required_resets_patterns", []),
        )

    # ── Device helpers ────────────────────────────────────────────────────────

    def _device_probe_order(self) -> List[str]:
        """Return a stable deterministic probe order (sorted by DTS path)."""
        return sorted(self.devices, key=lambda n: self.devices[n].path or n)

    def _external_supplies(self, device: str) -> List[str]:
        """Supplies of *device* without its own outputs.

        The PMIC in rk3566-anbernic-rg-arc-d.dts, a wakeup source, has
        vcc9-supply = <&dcdc_boost>, one of its own regulators.
        """
        path = self.devices[device].path + "/"
        rails = self.model.power_tree.nodes
        return [s for s in self.model.device_supplies.get(device, [])
                if s not in rails or not rails[s].path.startswith(path)]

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
            {d: self.model.device_supplies.get(d, []) for d in self.devices}
        )
        result.timeline.extend(power_events)
        result.violations.extend(power_violations)
        last_t = max((e.time_ms for e in power_events), default=0.0)

        # ── Clock enable ──────────────────────────────────────────────────────
        clock_events, _ = self.clock_sm.simulate_enable(current_time=last_t)
        result.timeline.extend(clock_events)
        last_t = clock_events[-1].time_ms if clock_events else last_t

        # ── Reset simulation ──────────────────────────────────────────────────
        # The ready set is derived from the clock/reset providers actually
        # present in the DTS model (the CRU itself is assumed up by the time
        # boot completes).  A provider genuinely absent from the DTS is not in
        # the set and correctly triggers RS-001.
        disabled = {label for label, path in self.model.labels.items()
                    if dt.is_disabled(self.model.nodes[path])}
        provider_ready = sorted({"cru", *self.model.clock_tree.providers} - disabled)
        reset_events, reset_violations = self.reset_sm.simulate_boot_deassert(
            self.devices,
            provider_ready=provider_ready,
            current_time=last_t,
        )
        result.timeline.extend(reset_events)
        result.violations.extend(reset_violations)

        result.violations.extend(
            self.reset_sm.check_reset_providers(self.model, self.devices))

        # RS-002: missing resets properties
        missing_violations = self.reset_sm.check_missing_resets(self.devices)
        result.violations.extend(missing_violations)

        result.timeline.sort(key=lambda e: e.time_ms)
        if result.timeline:
            result.duration_ms = result.timeline[-1].time_ms
        return result

    def _run_suspend(self) -> ScenarioResult:
        result = ScenarioResult(scenario="suspend")
        probe_order = self._device_probe_order()

        # Restrict supply/clock maps to devices actually present in the model:
        # a device_supplies key with no backing device node must not default
        # to "offline / never suspended" and produce phantom violations.
        known = self.devices
        device_supplies = {
            d: self._external_supplies(d) for d in self.model.device_supplies if d in known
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
            {d: self.model.device_supplies.get(d, []) for d in self.devices}
        )
        result.timeline.extend(power_events)
        result.violations.extend(power_violations)
        last_t = max((e.time_ms for e in power_events), default=0.0)

        # Clock re-enable
        clock_events, _ = self.clock_sm.simulate_enable(current_time=last_t)
        result.timeline.extend(clock_events)

        result.timeline.sort(key=lambda e: e.time_ms)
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

        # regulator-state-mem applies to system suspend only
        off_in_suspend = self.power_sm.off_in_suspend
        if off_in_suspend is not None:
            self.power_sm.off_in_suspend = set()
        suspend_result = self._run_suspend()
        self.power_sm.off_in_suspend = off_in_suspend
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
