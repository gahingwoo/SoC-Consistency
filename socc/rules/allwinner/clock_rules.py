"""Allwinner CCU (Clock Control Unit) rules."""

import re
from typing import Iterator, List

from socc.model import IRNode, SoC, Violation

from .._peripherals import assigned_rate_problems, unclocked_controllers
from ..base import BaseRule, CheckContext, iter_compatibles


def _iter_clock_rates(value) -> Iterator[int]:
    """Yield integer clock rates from an ``assigned-clock-rates`` value.

    The parser may store the property as a scalar, a flat list, or a list
    of lists; this unwraps all forms.
    """
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, (list, tuple)):
            stack.extend(v)
        elif isinstance(v, int) and not isinstance(v, bool):
            yield v


# Allwinner SoCs use a Central Clock Unit (CCU / R_CCU) to supply all
# peripheral clocks.  All clock consumers MUST reference the CCU node;
# referencing a non-existent clock provider is a hard error.


class AW101CCUClockProviderMissing(BaseRule):
    """AW-101: CCU clock provider not referenced by peripheral device."""

    code = "AW-101"
    name = "CCU Clock Provider Missing"
    description = (
        "Every Allwinner peripheral must reference the CCU (or R_CCU) as its "
        "clock provider.  A device with no registered clock provider will fail to probe."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for node in unclocked_controllers(model):
            device_name = node.name
            violations.append(
                self._create_violation(
                    message=(
                        f"Device {device_name!r} has no clock assigned. "
                        "On Allwinner SoCs every peripheral requires a CCU clock reference."
                    ),
                    impact=f"Driver for {device_name!r} will fail with -ENOENT on clk_get().",
                    suggestion=(
                        "Add a 'clocks' property referencing the CCU phandle and the "
                        "correct clock ID (see allwinner,*-ccu binding documentation)."
                    ),
                    location=node.path,
                    affected_nodes=[device_name],
                )
            )

        return violations


class AW102InvalidClockFrequency(BaseRule):
    """AW-102: assigned-clock-rates that cannot take effect.

    See assigned_rate_problems() for the part that rests on mainline.  The bounds per
    device type below are unverified: neither the dtsi files nor the CCU drivers state
    them.
    """

    code = "AW-102"
    name = "Invalid Clock Frequency"
    description = (
        "Every rate in assigned-clock-rates needs a clock in assigned-clocks, and two "
        "devices may not assign different rates to one clock.  Rates of I2C, SPI and "
        "MMC controllers are also compared with built-in, unverified limits."
    )
    severity = "warning"

    # Per-type frequency bounds (Hz)
    _BOUNDS = {
        "i2c":  (100_000, 400_000),
        "spi":  (3_000_000, 100_000_000),
        "uart": (1_000_000, 4_000_000),
        "mmc":  (400_000, 52_000_000),
        "emac": (25_000_000, 125_000_000),
    }

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = [
            self._create_violation(
                message=problem.message,
                impact="A clock runs at a rate that its device did not ask for.",
                suggestion="Correct assigned-clocks and assigned-clock-rates of the device.",
                location=problem.node.path,
                affected_nodes=[node.name for node in (problem.node, problem.other) if node],
            )
            for problem in assigned_rate_problems(model)
        ]

        for device_name, node in model.devices.items():
            for freq in _iter_clock_rates(node.properties.get("assigned-clock-rates")):
                if not freq:
                    continue  # leaves the clock as it is
                dev_lower = device_name.lower()
                for prefix, (lo, hi) in self._BOUNDS.items():
                    if prefix in dev_lower:
                        if not (lo <= freq <= hi):
                            violations.append(
                                self._create_violation(
                                    message=(
                                        f"Device {device_name!r} clock frequency "
                                        f"{freq:,} Hz is outside [{lo:,}, {hi:,}] Hz."
                                    ),
                                    impact="Driver may malfunction or CCU will silently clamp the rate.",
                                    suggestion=(
                                        f"Set assigned-clock-rates within [{lo:,}, {hi:,}] Hz "
                                        f"for {prefix.upper()} peripherals on this Allwinner SoC."
                                    ),
                                    location=f"/{device_name}",
                                    affected_nodes=[device_name],
                                )
                            )
                        break

        return violations


def _always_on_devices(model: SoC) -> Iterator[IRNode]:
    """Enabled devices of the always-on domain; none without an R_CCU.

    They share a block of 1 MiB with the R_CCU: sun50i-a64.dtsi, r_ccu@1f01400 and
    rsb@1f03400; sun50i-h616.dtsi, r_ccu at 7010000 and i2c@7081400.  Left out are the
    RTC, which also takes a PLL of the main CCU (sun50i-h616.dtsi, rtc@7000000), and
    the R_CCU itself.
    """
    def block(node: IRNode) -> int:
        match = re.fullmatch(r"[^@]+@([0-9a-f]+)", node.name)
        return int(match.group(1), 16) >> 20 if match else -1

    for controller in model.nodes.values():
        if controller.parent is None or not any(
                re.fullmatch(r"allwinner,.*-r-ccu", c) for c in iter_compatibles(controller)):
            continue
        for node in controller.parent.children:
            if (node is not controller and block(node) == block(controller) >= 0
                    and not node.name.startswith("rtc@") and model.is_enabled(node)):
                yield node


class AW103RCCURequired(BaseRule):
    """AW-103: Device of the always-on domain without a clock of the R_CCU.

    On all mainline boards the first clock of these devices, the bus clock, comes from
    the R_CCU or a fixed oscillator (sun50i-a64.dtsi, pwm@1f03800), never from the
    main CCU; pinctrl, rsb and ir always have one.
    """

    code = "AW-103"
    name = "R_CCU Required for Always-On Domain"
    description = (
        "Allwinner SoCs have an always-on (R_CCU) domain for UART, RSB, and "
        "pinctrl nodes that must remain active in suspend.  These nodes must "
        "reference r_ccu, not the main CCU."
    )
    severity = "warning"

    # Nodes that should reference r_ccu (simplified check on device name prefix)
    _R_CCU_NODES = {"r_uart", "r_i2c", "r_pio", "r_rsb", "r_pwm"}

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for device_name, node in model.devices.items():
            for prefix in self._R_CCU_NODES:
                if (
                    device_name.lower().startswith(prefix)
                    and "clocks" not in node.properties
                ):
                    violations.append(
                        self._create_violation(
                            message=(
                                f"Always-on device {device_name!r} has no R_CCU clock. "
                                "Devices in the R_ domain must reference the R_CCU clock provider."
                            ),
                            impact="Device will lose its clock during suspend; system resume may fail.",
                            suggestion=(
                                f"Reference the r_ccu phandle in the 'clocks' property of "
                                f"{device_name!r}."
                            ),
                            location=f"/{device_name}",
                            affected_nodes=[device_name],
                        )
                    )

        for node in _always_on_devices(model):
            clocks = [provider for _, provider, _ in model.phandle_args(
                node.properties.get("clocks", []), "#clock-cells")]
            if not clocks:
                if not re.match(r"(pinctrl|rsb|ir)@", node.name):
                    continue  # needs none, or is reported by AW-101
                problem = "has no clock of the R_CCU"
            elif clocks[0] is not None and any(
                    re.fullmatch(r"allwinner,.*(?<!-r)-ccu", c) for c in iter_compatibles(clocks[0])):
                problem = f"takes its bus clock from the main CCU ({clocks[0].name})"
            else:
                continue
            violations.append(self._create_violation(
                message=f"Always-on device {node.name!r} {problem}.",
                impact="The registers of the device do not answer while its bus clock is off.",
                suggestion="Reference the R_CCU in the first entry of 'clocks', as the dtsi does.",
                location=node.path,
                affected_nodes=[node.name],
            ))

        return violations
