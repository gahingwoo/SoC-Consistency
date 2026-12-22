"""Rockchip clock rules."""

from typing import Dict, List, Tuple

from socc.model import SoC, Violation
from socc.model.soc import _flatten

from .._peripherals import assigned_rate_problems
from ..base import BaseRule, CheckContext, iter_compatibles


# Clocks described entirely by the device tree (rk3588-base.dtsi and rk3576.dtsi
# have fixed clocks; rk3588-tiger.dtsi adds pcie_refclk, a
# "gated-fixed-clock").  Their parent is their `clocks`.
_DERIVED_CLOCKS = {"fixed-factor-clock", "gpio-gate-clock", "gpio-mux-clock",
                   "gated-fixed-clock", "pwm-clock"}


def _derived_clock_cycles(model: SoC) -> List[List[str]]:
    """Find loops among clocks that are derived from each other in the DTS."""
    parents = {}
    for node in model.nodes.values():
        if _DERIVED_CLOCKS.intersection(iter_compatibles(node)):
            parents[node.path] = [
                target.path for _, target, _ in model.phandle_args(
                    node.properties.get("clocks", []), "#clock-cells")
                if target is not None
            ]
    cycles: List[List[str]] = []
    done = set()
    for start in parents:
        if start in done:
            continue
        trail, pending = [start], [iter(parents[start])]
        position = {start: 0}  # path -> index in trail
        while pending:  # a loop, as a chain can be longer than the call stack
            path = next(pending[-1], None)
            if path is None:
                pending.pop()
                done.add(trail[-1])
                del position[trail.pop()]
            elif path in position:
                cycles.append([model.nodes[p].name for p in trail[position[path]:] + [path]])
            elif path in parents and path not in done:
                position[path] = len(trail)
                trail.append(path)
                pending.append(iter(parents[path]))
    return cycles


class CK101ClockTreeCycleDetected(BaseRule):
    """CK-101: Clock Tree Cycle Detected"""

    code = "CK-101"
    name = "Clock Tree Cycle Detected"
    description = "The clock tree must be a tree or DAG with no cycles."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check for cycles in the clock tree."""
        violations: List[Violation] = []

        cycles = model.clock_tree.detect_cycles() + _derived_clock_cycles(model)
        for cycle in cycles:
            violations.append(
                self._create_violation(
                    message=f"Clock cycle detected: {' -> '.join(cycle)}.",
                    impact="Clock tree initialization fails; system cannot boot.",
                    suggestion="Remove the cyclic parent clock reference; use the oscillator (OSC) as the root.",
                    location="/clocks",
                    affected_nodes=cycle[:-1],
                )
            )

        return violations


class CK102ClockProviderNotFound(BaseRule):
    """CK-102: Clock Provider Not Found"""

    code = "CK-102"
    name = "Clock Provider Not Found"
    description = "Clocks referenced by devices must have a registered provider."
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check that every device clock has a registered provider."""
        violations: List[Violation] = []

        for device_name, clock_list in model.device_clocks.items():
            for clock_name in clock_list:
                # Support "provider:spec" format emitted by the numeric-phandle
                # resolver for pre-compiled DTS files (e.g. "protocol@14:0").
                if ":" in clock_name:
                    provider_name = clock_name.split(":", 1)[0]
                    found = provider_name in model.clock_tree.providers
                else:
                    # No specifier — the clock_name IS the provider name
                    # (e.g. a PHY node with #clock-cells = 0).
                    found = (
                        model.clock_tree.find_provider(clock_name) is not None
                        or clock_name in model.clock_tree.providers
                    )
                if not found:
                    violations.append(
                        self._create_violation(
                            message=f"Device {device_name} requires clock {clock_name!r} but no provider is registered.",
                            impact=f"Device {device_name} driver cannot obtain its clock; device init fails.",
                            suggestion="Verify that the CRU is correctly defined and the referenced clock exists.",
                            location=f"/{device_name}",
                            affected_nodes=[device_name, clock_name],
                        )
                    )

        return violations


def _provider_node(model: SoC, name: str):
    node = model.resolve(f"&{name}")
    return node or next((n for n in model.nodes.values() if n.name == name), None)


class CK104ClockProviderOrphaned(BaseRule):
    """CK-104: Clock Provider Orphaned"""

    code = "CK-104"
    name = "Clock Provider Orphaned"
    description = "Detect clock providers not used by any device."
    severity = "info"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check for unused orphaned clock providers."""
        violations: List[Violation] = []

        orphaned = model.clock_tree.get_all_orphaned_providers()
        referenced = model.referenced_paths()
        for provider_name in orphaned:
            node = _provider_node(model, provider_name)
            if node is not None and (
                node.path in referenced
                or "phandle" in node.properties
                # Linux looks these up by name: xin24m, xin32k and spll in
                # rk3588-base.dtsi feed the CRU without a phandle.
                or "clock-output-names" in node.properties
                # A device that happens to have a clock output, e.g. the
                # hym8563 RTC of rk3588-rock-5b-5bp-5t.dtsi.
                or "reg" in node.properties
            ):
                continue
            violations.append(
                self._create_violation(
                    message=f"Clock provider {provider_name!r} is not used by any device.",
                    impact="Dead code; unnecessary power consumption and maintenance overhead.",
                    suggestion=f"Remove the unused clock definition or document its purpose.",
                    location=f"/clocks/{provider_name}",
                    affected_nodes=[provider_name],
                )
            )

        return violations


def _stated_rates(model: SoC) -> Dict[str, Tuple[str, int]]:
    """{name of a clock: (location, Hz)} for the rates that the tree states.

    A clock with ``clock-frequency`` goes by its label, its node name or its
    clock-output-names: rk3588-base.dtsi has ``xin24m: clock-2`` with "xin24m".
    """
    rates: Dict[str, Tuple[str, int]] = {}
    for clock in model.clock_tree.clocks.values():
        rates[clock.name] = (f"/clocks/{clock.name}", clock.rate)
    labels: Dict[str, List[str]] = {}
    for label, path in model.labels.items():
        labels.setdefault(path, []).append(label)
    for node in model.nodes.values():
        rate = _flatten(node.properties.get("clock-frequency"))[:1]
        if "#clock-cells" not in node.properties or not rate or type(rate[0]) is not int:
            continue
        outputs = _flatten(node.properties.get("clock-output-names", []))
        for name in [node.name, *labels.get(node.path, ()), *outputs[:1]]:
            rates.setdefault(str(name), (node.path, rate[0]))
    return rates


class CK103FrequencyOutOfRange(BaseRule):
    """CK-103: Clock Frequency Out of Specification"""

    code = "CK-103"
    name = "Frequency Out of Range"
    description = "Clock frequency must be within SoC specification."
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check clock frequencies against the constraint specification.

        Constraint format:
        {
            "clocks": {
                "clk_cpu": {
                    "min_freq": 24e6,
                    "max_freq": 2.4e9
                }
            }
        }
        """
        violations: List[Violation] = []
        
        constraints = context.metadata.get("constraints", {})
        if "clocks" in constraints:
            clocks_spec = constraints["clocks"]
            
            for clock_name, (location, rate) in _stated_rates(model).items():
                if clock_name in clocks_spec:
                    spec = clocks_spec[clock_name]
                    spec_min = spec.get("min_freq", 0)
                    spec_max = spec.get("max_freq", float("inf"))
                    
                    if rate > 0:  # only check clocks with a defined rate
                        if rate < spec_min:
                            violations.append(
                                self._create_violation(
                                    message=f"Clock {clock_name!r} frequency {rate/1e6:g} MHz "
                                        f"is below specification {spec_min/1e6:g} MHz.",
                                    impact="Device may malfunction; bus timeouts and I/O failures likely.",
                                    suggestion="Reduce the divider or increase the source frequency.",
                                    location=location,
                                    affected_nodes=[clock_name],
                                )
                            )
                        
                        if rate > spec_max:
                            violations.append(
                                self._create_violation(
                                    message=f"Clock {clock_name!r} frequency {rate/1e6:g} MHz "
                                        f"exceeds specification {spec_max/1e6:g} MHz.",
                                    impact="The clock runs above the limit given in the constraints.",
                                    suggestion="Increase the divider or switch to a lower-frequency source.",
                                    location=location,
                                    affected_nodes=[clock_name],
                                )
                            )
        
        return violations


class CK105DividerInvalid(BaseRule):
    """CK-105: Clock Divider Invalid"""

    code = "CK-105"
    name = "Divider Invalid"
    description = "Clock divider must be a valid value."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check clock divider validity.

        Constraint format:
        {
            "clock_dividers": {
                "cpu": [1, 2, 4, 8, 16],  # allowed divider values
                "gpu": [1, 2, 4]
            }
        }
        """
        violations: List[Violation] = []
        
        # fixed-factor-clock: output = parent * clock-mult / clock-div
        for node in model.nodes.values():
            if "fixed-factor-clock" not in iter_compatibles(node):
                continue
            for prop in ("clock-div", "clock-mult"):
                value = node.properties.get(prop)
                value = value[0] if isinstance(value, list) and value else value
                if type(value) is int and value > 0:
                    continue
                violations.append(self._create_violation(
                    message=f"Clock {node.name!r} has {prop} = {value}; it must be a positive integer.",
                    impact="The output rate is undefined; the clock is not registered.",
                    suggestion=f"Set {prop} to the factor used by the hardware.",
                    location=node.path,
                    affected_nodes=[node.name],
                ))

        constraints = context.metadata.get("constraints", {})
        if "clock_dividers" in constraints:
            divider_spec = constraints["clock_dividers"]
            
            # iterate clocks and check divider
            for clock_name, clock in model.clock_tree.clocks.items():
                if clock_name in divider_spec:
                    valid_dividers = divider_spec[clock_name]
                    
                    # validate if divider info is available
                    if hasattr(clock, "divider") and clock.divider not in valid_dividers:
                        violations.append(
                            self._create_violation(
                                message=f"Clock {clock_name!r} divider {clock.divider} "
                                        f"is not in the allowed set {valid_dividers}.",
                                impact="Wrong output frequency; device operates at incorrect rate.",
                                suggestion=f"Set divider to one of: {valid_dividers}.",
                                location=f"/clocks/{clock_name}",
                                affected_nodes=[clock_name],
                            )
                        )
        
        return violations


class CK106ClockSourceContention(BaseRule):
    """CK-106: Multiple Clock Sources Contention"""

    code = "CK-106"
    name = "Clock Source Contention"
    description = (
        "Devices must not assign different rates to one clock, nor may three or more "
        "share a clock that has a single output and is no fixed oscillator."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check for multiple devices contending on a single clock source."""
        violations: List[Violation] = [
            self._create_violation(
                message=problem.message,
                impact="The device that probes last wins; the other one runs at a wrong rate.",
                suggestion="Give both devices one rate, or a clock of their own.",
                location=problem.node.path,
                affected_nodes=[problem.node.name, problem.other.name],
            )
            for problem in assigned_rate_problems(model) if problem.other is not None
        ]

        # Build a set of node names that are fixed-clock sources.
        # fixed-clocks (xin24m, xin32k, etc.) are reference oscillators and
        # are legitimately shared by all peripherals — not a contention issue.
        fixed_clock_labels: set = set()
        for dev_name, dev_node in model.devices.items():
            compat = dev_node.properties.get("compatible", "")
            if isinstance(compat, (list, tuple)):
                compat = " ".join(str(c) for c in compat)
            if "fixed-clock" in str(compat).lower():
                fixed_clock_labels.add(dev_name)
                fixed_clock_labels.add(f"&{dev_name}")
        # model.devices has no node called *clock*, e.g. xin24m: clock-2
        fixed = {node.path for node in model.nodes.values()
                 if any("fixed-clock" in c for c in iter_compatibles(node))}
        fixed_clock_labels |= {label for label, path in model.labels.items() if path in fixed}
        fixed_clock_labels |= {model.nodes[path].name for path in fixed}

        # count device usage per clock
        clock_usage: dict = {}
        for device_name, clock_list in model.device_clocks.items():
            for clock_name in clock_list:
                if clock_name not in clock_usage:
                    clock_usage[clock_name] = []
                clock_usage[clock_name].append(device_name)

        # find clocks used by 3+ devices — but skip fixed-clock sources
        for clock_name, devices in clock_usage.items():
            # strip leading '&' for label-based lookup
            label = clock_name.lstrip("&")
            if clock_name in fixed_clock_labels or label in fixed_clock_labels:
                continue  # reference oscillator, sharing is expected
            # CRU/SCMI/CCF-managed clocks are stored in "provider:spec" format.
            # Linux CCF correctly handles multiple consumers via reference counting,
            # so sharing these clocks among many devices is expected and not contention.
            if ":" in clock_name:
                continue
            # Pure-integer clock names are either clock-cell indices or
            # pre-resolved phandle numbers.  When shared by 50+ devices the
            # value is almost certainly the phandle of xin24m or a similar
            # system-wide reference clock — not true contention.
            if clock_name.lstrip("-").isdigit() and len(devices) >= 50:
                continue
            if len(devices) >= 3:
                violations.append(
                    self._create_violation(
                        message=f"Clock {clock_name!r} is shared by {len(devices)} devices: {', '.join(devices)}.",
                        impact="Clock contention degrades signal quality and increases jitter.",
                        suggestion="Assign dedicated clocks per device or reorganize the clock hierarchy.",
                        location=f"/clocks/{clock_name}",
                        affected_nodes=[clock_name] + devices,
                    )
                )

        return violations


class CK107AssignedClockRatesMissing(BaseRule):
    """CK-107: Device requires ``assigned-clock-rates`` but none is declared.

    Certain peripherals (USB3 PHY, MIPI DSI/CSI, HDMI TX, PCIe) need a
    specific reference clock rate set at boot via ``assigned-clock-rates``.
    If this property is absent the kernel falls back to a hardware default
    that may differ from the required value, causing the peripheral to
    operate at the wrong speed — or not at all — without any error message.

    The SoC constraint YAML declares which node types require an explicit
    rate via the ``requires_clock_rate`` flag on clock entries.
    """

    code = "CK-107"
    name = "assigned-clock-rates Missing on Rate-Critical Device"
    description = (
        "A device that requires an explicit ``assigned-clock-rates`` property "
        "does not declare one.  The peripheral will use a hardware default rate "
        "that may be wrong, causing silent malfunction."
    )
    severity = "warning"

    # Device compatible substrings that are known to require explicit clock rates.
    # Drawn from upstream kernel binding documentation.
    # NOTE: 'usb3' removed (caught by 'dwc3'/'xhci'; also falsely matches 'fusb302').
    # NOTE: 'dp' removed (matches 'csidphy', 'usbdpphy', 'hdptx-phy'; eDP covered by 'edp').
    _RATE_CRITICAL_TOKENS = frozenset({
        "usb3phy", "dwc3", "xhci",
        "pcie", "pcie-phy",
        "mipi-dsi", "mipi-csi", "dsi", "csi2",
        "hdmi", "edp",
        "ufs",
        "emmc", "sdhci",
    })

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        # Honour an explicit list from constraints first
        req_nodes: set = set(
            context.metadata.get("requires_clock_rate_nodes", [])
        )

        for dev_name, dev_node in model.devices.items():
            if not model.is_enabled(dev_node):
                continue
            compat = dev_node.properties.get("compatible", "")
            if isinstance(compat, (list, tuple)):
                compat_str = " ".join(str(c) for c in compat).lower()
            else:
                compat_str = str(compat).lower()

            is_critical = (
                dev_name in req_nodes
                or any(tok in compat_str for tok in self._RATE_CRITICAL_TOKENS)
            )
            if not is_critical:
                continue

            # Skip infrastructure/glue nodes that don't need assigned-clock-rates:
            # syscon GRF registers, connector stubs, physical-layer PHY drivers.
            if compat_str and (
                "syscon" in compat_str
                or "-connector" in compat_str
                or compat_str.split(",")[-1].strip().endswith("-phy")
                or "pwrseq" in compat_str
                or (model.nodes and "reg" not in dev_node.properties)  # panel, no SoC block
            ):
                continue

            # Must have assigned-clocks + assigned-clock-rates together
            has_assigned_clocks = dev_node.has_property("assigned-clocks")
            has_assigned_rates = dev_node.has_property("assigned-clock-rates")

            # assigned-clock-parents alone selects the source and inherits its rate
            if (has_assigned_clocks and not has_assigned_rates
                    and not dev_node.has_property("assigned-clock-parents")):
                violations.append(self._create_violation(
                    message=(
                        f"Device '{dev_name}' declares 'assigned-clocks' "
                        "but is missing 'assigned-clock-rates'."
                    ),
                    impact=(
                        "The clock mux is set but the rate is not configured. "
                        "The peripheral will run at an unpredictable default "
                        "frequency, causing silent malfunction or link training "
                        "failure."
                    ),
                    suggestion=(
                        f"Add 'assigned-clock-rates' to '{dev_name}'. "
                        "The exact rate is device- and SoC-specific — consult "
                        "the SoC TRM or the upstream kernel DTS for this board "
                        "to find the correct value."
                    ),
                    location=f"/{dev_name}",
                    affected_nodes=[dev_name],
                ))
            elif (not has_assigned_clocks and not has_assigned_rates
                    and not dev_node.has_property("clocks")):
                # Only suspicious if the device has no clock at all: with
                # `clocks`, its driver sets the rate (rk3588-base.dtsi has no
                # assigned-clock-rates on hdmi, dsi, pcie or usb).
                violations.append(self._create_violation(
                    message=(
                        f"Rate-critical device '{dev_name}' has neither "
                        "'assigned-clocks' nor 'assigned-clock-rates'."
                    ),
                    impact=(
                        "Clock rate defaults to hardware POR value which may "
                        "differ from the specification, causing malfunction."
                    ),
                    suggestion=(
                        f"Add 'assigned-clocks' and 'assigned-clock-rates' to "
                        f"'{dev_name}'. The correct clock ID and target rate are "
                        "device- and SoC-specific — manual review required. "
                        "Refer to the SoC TRM and the upstream kernel DTS for "
                        "this board (e.g. arch/arm64/boot/dts/rockchip/)."
                    ),
                    location=f"/{dev_name}",
                    affected_nodes=[dev_name],
                ))
        return violations


def register_rockchip_clock_rules(registry, soc_name: str) -> None:
    """Register Rockchip clock rules."""
    registry.register(CK101ClockTreeCycleDetected(), soc_name)
    registry.register(CK102ClockProviderNotFound(), soc_name)
    registry.register(CK103FrequencyOutOfRange(), soc_name)
    registry.register(CK104ClockProviderOrphaned(), soc_name)
    registry.register(CK105DividerInvalid(), soc_name)
    registry.register(CK106ClockSourceContention(), soc_name)
    registry.register(CK107AssignedClockRatesMissing(), soc_name)
