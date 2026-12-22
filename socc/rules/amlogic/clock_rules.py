"""Amlogic Meson clock controller rules.

Amlogic SoCs use two separate clock controllers:
- Main CLKC  (compatible: amlogic,meson-gxbb-clkc / g12a-clkc / sm1-clkc)
- AO CLKC    (compatible: amlogic,meson-gxbb-aoclkc / g12a-aoclkc)

AO-domain devices must reference the AO clock controller; all others use the
main CLKC.  Mixing the two is a hard error and causes incorrect suspend behavior.
"""

import re
from typing import Iterator, List

from socc.model import SoC, Violation

from .._peripherals import assigned_rate_problems, unclocked_controllers
from ..base import BaseRule, CheckContext, iter_compatibles
from ._ao import ao_devices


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


class ML101CLKCMissing(BaseRule):
    """ML-101: Device clock not assigned."""

    code = "ML-101"
    name = "Clock Not Assigned"
    description = (
        "Every Amlogic peripheral must reference the main CLKC or AO CLKC as "
        "its clock provider.  A missing clock reference causes -ENOENT on probe."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for node in unclocked_controllers(model):
            device_name = node.name
            violations.append(
                self._create_violation(
                    message=(
                        f"Device {device_name!r} has no clock assignment. "
                        "Amlogic peripherals require a CLKC or AO-CLKC clock reference."
                    ),
                    impact=f"Driver {device_name!r} will fail with -ENOENT on clk_get().",
                    suggestion=(
                        "Add a 'clocks' property pointing to the meson CLKC phandle "
                        "and the appropriate clock ID from dt-bindings/clock/meson*.h."
                    ),
                    location=node.path,
                    affected_nodes=[device_name],
                )
            )

        return violations


class ML102InvalidClockFrequency(BaseRule):
    """ML-102: assigned-clock-rates that cannot take effect.

    See assigned_rate_problems() for the part that rests on mainline.  The bounds per
    device type below are unverified: neither the dtsi files nor the clock drivers
    state them.
    """

    code = "ML-102"
    name = "Clock Frequency Out of Range"
    description = (
        "Every rate in assigned-clock-rates needs a clock in assigned-clocks, and two "
        "devices may not assign different rates to one clock.  Rates of I2C, SPI and "
        "MMC controllers are also compared with built-in, unverified limits."
    )
    severity = "warning"

    _BOUNDS = {
        "i2c":  (100_000, 400_000),
        "spi":  (1_000_000, 100_000_000),
        "uart": (1_000_000, 4_000_000),
        "mmc":  (400_000, 52_000_000),
        "eth":  (25_000_000, 125_000_000),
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
                                        f"Device {device_name!r} clock {freq:,} Hz "
                                        f"is outside valid range [{lo:,}, {hi:,}] Hz."
                                    ),
                                    impact="CLKC may silently clamp or reject the requested rate.",
                                    suggestion=(
                                        f"Set assigned-clock-rates to a value within "
                                        f"[{lo:,}, {hi:,}] Hz for {prefix.upper()} on this SoC."
                                    ),
                                    location=f"/{device_name}",
                                    affected_nodes=[device_name],
                                )
                            )
                        break

        return violations


class ML103AOClockCrossing(BaseRule):
    """ML-103: AO-domain device references main CLKC instead of AO CLKC.

    In a device tree only the UARTs of the AO bus are checked: serial@3000 has
    ``clocks = <&xtal>, <&clkc_AO CLKID_AO_UART>, <&xtal>`` (meson-g12-common.dtsi)
    and so has every other one.  i2c@5000 and pwm@2000 next to it run from the main
    CLKC in the same file.
    """

    code = "ML-103"
    name = "AO Domain Clock Crossing"
    description = (
        "Devices in the Amlogic AO (Always-On) domain must reference the "
        "ao_clkc, not the main clkc.  Using the main CLKC for AO devices "
        "causes those devices to lose their clock during suspend."
    )
    severity = "error"

    _AO_DEVICE_PREFIXES = ("ao_", "uart_ao", "i2c_ao", "ir_")

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for device_name, clocks in model.device_clocks.items():
            is_ao = any(device_name.lower().startswith(p) for p in self._AO_DEVICE_PREFIXES)
            if not is_ao:
                continue

            for clock in clocks:
                provider = str(clock).split(":", 1)[0]
                if provider and "ao" not in provider.lower():
                    violations.append(self._crossing(device_name, provider, f"/{device_name}"))

        for node in ao_devices(model):
            if not node.name.startswith("serial@"):
                continue
            for ref, target, _ in model.phandle_args(node.properties.get("clocks", []), "#clock-cells"):
                if target is not None and any(
                        re.fullmatch(r"amlogic,(?!.*aoclkc).*clkc", c) for c in iter_compatibles(target)):
                    violations.append(
                        self._crossing(node.name, model.ref_name(ref, target), node.path))
        return violations

    def _crossing(self, device: str, provider: str, location: str) -> Violation:
        return self._create_violation(
            message=(
                f"AO-domain device {device!r} uses clock provider "
                f"{provider!r} instead of ao_clkc."
            ),
            impact=f"Main CLKC is gated during suspend; {device!r} loses its clock.",
            suggestion=f"Change the 'clocks' phandle for {device!r} to reference the ao_clkc node.",
            location=location,
            affected_nodes=[device],
        )
