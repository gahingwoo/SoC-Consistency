"""Power domain state machine simulation.

Simulates regulator enable/disable sequences and detects power-sequencing
violations (PS-001, PS-002, PS-003).
"""

from __future__ import annotations

from typing import Dict, List, Optional, Set, Tuple

from socc.model.power import PowerTree
from socc.simulation.types import (
    RegulatorState, DeviceState, SimEvent, SimViolation
)


class PowerStateMachine:
    """Behavioural model of a SoC power tree across boot / suspend / resume.

    All times are in milliseconds and contain only delays stated in the device
    tree; steps without a stated delay take no time.
    """

    def __init__(
        self,
        power_tree: PowerTree,
        stability_requirements: Optional[Dict[str, float]] = None,
        enable_delays_us: Optional[Dict[str, int]] = None,
        off_in_suspend: Optional[Set[str]] = None,
        unavailable: Optional[Set[str]] = None,
    ):
        """
        Args:
            power_tree: The SoC power tree (Regulator nodes + edges).
            stability_requirements: mapping of regulator_name →
                required_stable_ms.  Consumers must not probe until their
                supply has been stable for at least this long.
            enable_delays_us: delay after enabling each regulator; default
                ``Regulator.startup_delay_us``.
            off_in_suspend: regulators that suspend entry turns off even if
                they are always-on.  Linux does this only for a
                regulator-state-mem node with regulator-off-in-suspend.
                None (hand-built models): every rail that is not always-on.
            unavailable: disabled regulators, which never turn on.
        """
        self.power_tree = power_tree
        self.stability_requirements: Dict[str, float] = stability_requirements or {}

        self.enable_delays_us = enable_delays_us or {}
        self.off_in_suspend = off_in_suspend
        self.unavailable: Set[str] = set(unavailable or ())

        # Current state of each regulator
        self.states: Dict[str, RegulatorState] = {
            name: RegulatorState.OFF for name in power_tree.nodes
        }
        # Time at which each regulator became fully ON/stable
        self.stable_at: Dict[str, float] = {}

        # Populated by simulate_suspend(): one entry per regulator disabled,
        # in disable order, with a snapshot of device states at that moment.
        # [(regulator_name, time_ms, {device: DeviceState, ...}), ...]
        self.disable_log: List[Tuple[str, float, Dict[str, DeviceState]]] = []
        # Device states at the end of the last simulate_suspend() run.
        self.final_device_states: Dict[str, DeviceState] = {}

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _topo_order(self) -> List[str]:
        """Return regulator names in topological order (root first, leaves last)."""
        visited: Set[str] = set()
        order: List[str] = []

        for start in self.power_tree.nodes:
            chain: List[str] = []  # start and its inputs that are not listed yet
            name: Optional[str] = start
            while name in self.power_tree.nodes and name not in visited:
                visited.add(name)
                chain.append(name)
                name = self.power_tree.nodes[name].parent
            order.extend(reversed(chain))
        return order

    def _rev_topo_order(self) -> List[str]:
        """Return regulator names in reverse topological order (leaves first)."""
        return list(reversed(self._topo_order()))

    def reset_to_boot(self) -> None:
        """Reset all states back to OFF (used before boot simulation)."""
        for name in self.states:
            self.states[name] = RegulatorState.OFF
        self.stable_at.clear()

    def reset_to_on(self) -> None:
        """Set all states to ON at t=0 (used before suspend simulation)."""
        for name in self.states:
            self.states[name] = RegulatorState.ON
            self.stable_at[name] = 0.0

    # ── Boot simulation ───────────────────────────────────────────────────────

    def simulate_boot(
        self,
        device_supplies: Dict[str, List[str]],
    ) -> Tuple[List[SimEvent], List[SimViolation]]:
        """Simulate power-on boot sequence.

        Returns:
            (events, violations) where violations may contain PS-001 and PS-003.

        Violation PS-001:
            A consumer device's supply does not meet the required stability
            window before the device would probe.

        Violation PS-003:
            A child regulator is enabled before its parent is fully stable.
        """
        self.reset_to_boot()
        events: List[SimEvent] = []
        violations: List[SimViolation] = []

        for reg_name in self._topo_order():
            if reg_name in self.unavailable:
                continue
            reg = self.power_tree.nodes[reg_name]
            # Rails without a common parent start together
            current_time = self.stable_at.get(reg.parent, 0.0) if reg.parent else 0.0

            # ── PS-003: check parent is ON before enabling child ──────────────
            # _topo_order() handles parents first, so only a parent that never
            # turns on (disabled in the device tree) triggers this.
            if reg.parent and reg.parent in self.power_tree.nodes:
                parent_state = self.states[reg.parent]
                if parent_state != RegulatorState.ON:
                    violations.append(SimViolation(
                        code="PS-003",
                        severity="error",
                        message=(
                            f"Regulator '{reg_name}' enabled before parent "
                            f"'{reg.parent}' is stable"
                        ),
                        time_ms=current_time,
                        scenario="boot",
                        component=reg_name,
                        detail=(
                            f"Parent '{reg.parent}' is in state "
                            f"'{self.states[reg.parent].value}' "
                            f"at t={current_time:.1f}ms"
                        ),
                        suggestion=(
                            f"Enable '{reg.parent}' in the device tree or correct "
                            f"vin-supply of '{reg_name}'."
                        ),
                    ))

            # ── RAMPING_UP transition ─────────────────────────────────────────
            old_state = self.states[reg_name].value
            self.states[reg_name] = RegulatorState.RAMPING_UP
            events.append(SimEvent(
                time_ms=current_time,
                component=reg_name,
                component_type="regulator",
                old_state=old_state,
                new_state=RegulatorState.RAMPING_UP.value,
            ))

            # regulator-ramp-delay is a slope (uV/us), not a delay
            ramp_ms = self.enable_delays_us.get(reg_name, reg.startup_delay_us) / 1000.0
            current_time += ramp_ms

            # ── ON transition ─────────────────────────────────────────────────
            self.states[reg_name] = RegulatorState.ON
            self.stable_at[reg_name] = current_time
            events.append(SimEvent(
                time_ms=current_time,
                component=reg_name,
                component_type="regulator",
                old_state=RegulatorState.RAMPING_UP.value,
                new_state=RegulatorState.ON.value,
            ))

            # ── PS-001: stability window check ────────────────────────────────
            req_ms = self.stability_requirements.get(reg_name, 0.0)
            if req_ms > 0.0 and ramp_ms < req_ms:
                # Find consumers that might probe too early
                consumers = [
                    dev for dev, supplies in device_supplies.items()
                    if reg_name in supplies
                ]
                if consumers:
                    violations.append(SimViolation(
                        code="PS-001",
                        severity="warning",
                        message=(
                            f"'{reg_name}' may not be stable when "
                            f"{consumers[0]} probes: "
                            f"ramp={ramp_ms:.1f}ms < required {req_ms:.1f}ms"
                        ),
                        time_ms=current_time,
                        scenario="boot",
                        component=reg_name,
                        detail=(
                            f"Declared enable delay = {ramp_ms:.1f}ms; "
                            f"stability requirement = {req_ms:.1f}ms. "
                            f"Consumers: {', '.join(consumers)}"
                        ),
                        suggestion=(
                            f"Add 'regulator-enable-ramp-delay = "
                            f"<{int(req_ms * 1000)}>;' to '{reg_name}' "
                            f"regulator node, or add a startup-delay-ms "
                            f"property to consumer devices."
                        ),
                    ))

        return events, violations

    # ── Suspend simulation ────────────────────────────────────────────────────

    def _child_regulator_map(self) -> Dict[str, Set[str]]:
        """Build a parent → children map from parent pointers and edge lists."""
        child_map: Dict[str, Set[str]] = {n: set() for n in self.power_tree.nodes}
        for name, reg in self.power_tree.nodes.items():
            if reg.parent in child_map:
                child_map[reg.parent].add(name)
        for parent, kids in getattr(self.power_tree, "edges", {}).items():
            if parent in child_map:
                child_map[parent].update(
                    k for k in kids if k in self.power_tree.nodes
                )
        return child_map

    def _effective_always_on(self, child_map: Dict[str, Set[str]]) -> Set[str]:
        """Regulators that must stay ON during suspend.

        A regulator is kept on if it is marked regulator-always-on, or if any
        descendant regulator is (a parent rail cannot be cut while an
        always-on child still needs its input).
        """
        parents: Dict[str, List[str]] = {}
        for parent, children in child_map.items():
            for child in children:
                parents.setdefault(child, []).append(parent)
        kept: Set[str] = set()
        queue = [n for n, reg in self.power_tree.nodes.items() if getattr(reg, "always_on", False)]
        while queue:
            name = queue.pop()
            if name not in kept:
                kept.add(name)
                queue.extend(parents.get(name, ()))
        return kept

    def simulate_suspend(
        self,
        device_supplies: Dict[str, List[str]],
        device_probe_order: List[str],
        device_suspend_ms: float = 0.0,
        wakeup_devices: Optional[Set[str]] = None,
    ) -> Tuple[List[SimEvent], List[SimViolation]]:
        """Simulate system suspend sequence.

        Devices suspend one at a time in reverse probe order.  Device suspend
        and regulator disable are interleaved on a single timeline: a
        regulator is disabled as soon as all of its consumer devices have
        completed their suspend callbacks and all of its child regulators are
        already off (leaf → root ordering).  Regulators marked
        regulator-always-on (or feeding an always-on descendant) stay ON.

        After the device phase, the regulators in ``off_in_suspend`` that are
        still ON are turned off (suspend entry).  At that moment the simulation
        snapshots which consumers have *not* completed suspend — those produce
        PS-002.

        Violation PS-002:
            A regulator is powered off while one or more consumer devices
            have not yet completed their suspend callback.  Devices listed in
            *device_supplies* but absent from *device_probe_order* are
            treated as never suspending (still active); devices in
            *wakeup_devices* stay active by design (wakeup-source) and flag
            PS-002 unless their rail is always-on.

        Side effects:
            ``self.disable_log`` records (regulator, time_ms, device-state
            snapshot) for every disable, so callers can evaluate clock-gating
            impact with the true per-device state at gate time.
            ``self.final_device_states`` holds the end-of-scenario states.

        Args:
            device_supplies: mapping device_name → list of supply names.
            device_probe_order: ordered list of device names (boot probe order).
            device_suspend_ms: simulated time per device suspend() call.
            wakeup_devices: device names that stay active during suspend
                (e.g. nodes with a wakeup-source property).

        Returns:
            (events, violations)
        """
        self.reset_to_on()
        events: List[SimEvent] = []
        violations: List[SimViolation] = []
        current_time: float = 0.0

        wakeup = set(wakeup_devices or ())
        self.disable_log = []

        device_states: Dict[str, DeviceState] = {
            d: DeviceState.ACTIVE for d in device_probe_order
        }

        child_map = self._child_regulator_map()
        keep_on = self._effective_always_on(child_map)

        # Deterministic consumer index: regulator → sorted consumer devices
        consumers_map: Dict[str, List[str]] = {
            reg: sorted(
                dev for dev, supplies in device_supplies.items()
                if reg in supplies
            )
            for reg in self.power_tree.nodes
        }

        leaves_first = self._rev_topo_order()
        fed_devices: Dict[str, List[str]] = {}

        def _fed_devices(reg_name: str) -> List[str]:
            """Consumers of the regulator and of all rails below it."""
            if reg_name not in fed_devices:
                rails = {reg_name: None}
                queue = [reg_name]
                for rail in queue:
                    for child in sorted(child_map.get(rail, ())):
                        if child not in rails:
                            rails[child] = None
                            queue.append(child)
                fed_devices[reg_name] = [dev for rail in rails for dev in consumers_map[rail]]
            return fed_devices[reg_name]

        def _unsuspended_consumers(reg_name: str) -> List[str]:
            # A device with no recorded state (not in the probe order) never
            # ran a suspend callback → still counts as active.
            return [
                dev for dev in _fed_devices(reg_name)
                if device_states.get(dev, DeviceState.ACTIVE)
                != DeviceState.SUSPENDED
            ]

        def _disable(reg_name: str) -> None:
            self.disable_log.append((reg_name, current_time, dict(device_states)))
            old_state = self.states[reg_name].value
            self.states[reg_name] = RegulatorState.SUSPENDED
            events.append(SimEvent(
                time_ms=current_time,
                component=reg_name,
                component_type="regulator",
                old_state=old_state,
                new_state=RegulatorState.SUSPENDED.value,
                triggered_by="suspend",
            ))

        def _sweep_eligible() -> None:
            """Disable every regulator whose consumers are all suspended and
            whose child rails are already off (fixpoint, leaves first)."""
            progressed = True
            while progressed:
                progressed = False
                for reg_name in leaves_first:
                    if self.states[reg_name] != RegulatorState.ON:
                        continue
                    if reg_name in keep_on:
                        continue
                    if any(self.states[c] == RegulatorState.ON
                           for c in child_map.get(reg_name, ())
                           if c not in keep_on):
                        continue  # children first (leaf → root)
                    if _unsuspended_consumers(reg_name):
                        continue  # consumers not yet idle — wait
                    _disable(reg_name)
                    progressed = True

        # ── Step 1: suspend devices in reverse probe order, disabling each
        #            rail as soon as its last consumer has suspended ──────────
        for dev in reversed(device_probe_order):
            if dev in wakeup:
                events.append(SimEvent(
                    time_ms=current_time,
                    component=dev,
                    component_type="device",
                    old_state=DeviceState.ACTIVE.value,
                    new_state=DeviceState.ACTIVE.value,
                    triggered_by="wakeup-source",
                ))
                continue
            device_states[dev] = DeviceState.SUSPENDING
            current_time += device_suspend_ms
            device_states[dev] = DeviceState.SUSPENDED
            events.append(SimEvent(
                time_ms=current_time,
                component=dev,
                component_type="device",
                old_state=DeviceState.ACTIVE.value,
                new_state=DeviceState.SUSPENDED.value,
            ))
            _sweep_eligible()

        # ── Step 2: force-disable remaining rails (suspend entry) ─────────────
        # Anything still ON here either has consumers that never suspended or
        # was blocked behind them.  Cutting such a rail is a PS-002 violation
        # for each still-active consumer, unless the rail is always-on.
        for reg_name in self._rev_topo_order():
            if self.states[reg_name] != RegulatorState.ON:
                continue
            if self.off_in_suspend is None:
                if reg_name in keep_on:
                    continue  # regulator-always-on rails stay up in suspend
            elif reg_name not in self.off_in_suspend:
                continue  # the driver of the active consumer keeps it on

            active_consumers = _unsuspended_consumers(reg_name)
            if active_consumers:
                violations.append(SimViolation(
                    code="PS-002",
                    severity="error",
                    message=(
                        f"'{reg_name}' is turned off in suspend while "
                        f"{len(active_consumers)} consumer(s) are still active"
                    ),
                    time_ms=current_time,
                    scenario="suspend",
                    component=reg_name,
                    detail=f"Active consumers: {', '.join(active_consumers)}",
                    suggestion=(
                        f"If {', '.join(active_consumers)} must wake the system, "
                        f"use regulator-on-in-suspend for '{reg_name}'; otherwise "
                        f"remove wakeup-source."
                    ),
                ))

            _disable(reg_name)

        self.final_device_states = dict(device_states)
        return events, violations

    # ── Resume simulation ─────────────────────────────────────────────────────

    def simulate_resume(
        self,
        device_supplies: Dict[str, List[str]],
    ) -> Tuple[List[SimEvent], List[SimViolation]]:
        """Simulate resume from suspend.

        Calls simulate_boot() from the SUSPENDED state.  PS-003 catches any
        regulators re-enabled in wrong dependency order.
        """
        # Treat resume as re-running boot from suspended state
        # (suspended regulators behave the same as OFF for ordering purposes)
        for name in self.states:
            self.states[name] = RegulatorState.OFF
        self.stable_at.clear()

        events, violations = self.simulate_boot(device_supplies)

        # Re-tag scenario name
        for v in violations:
            v.scenario = "resume"
        for e in events:
            pass  # keep as-is

        return events, violations
