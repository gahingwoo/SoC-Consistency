"""Netlist cross-check rules (NET-6xx series).

These rules compare the DTS pinmux configuration against an external EDA
netlist.  They are *only* active when a netlist CSV is provided to the
checker via ``context.metadata["netlist_pins"]``.

The pads of a device tree are those that enabled devices select: "PB8"
(sun50i-a64.dtsi, ``pins``), "gpio12" (sm8250.dtsi) or GPIO0_B5 for
``rockchip,pins = <0 RK_PB5 ...>``.  Net names are free text, so NET-601 only reports
a net named after another bus, or after a supply.  Amlogic and i.MX device trees do
not name the pads; a netlist for them cannot be compared.
"""

import re
from typing import Dict, List, Tuple

from socc.model import SoC, Violation
from socc.netlist.parser import NetlistPin, netlist_to_dict
from socc.netlist.checker import diff_netlist_vs_dts

from ..base import BaseRule, CheckContext


_BUS_RE = re.compile(
    r"(?<![a-z])(i2c|spi|uart|usb|pcie|mipi|csi|dsi|can|pwm|jtag|sdio|sdmmc|emmc|mmc|gmac|eth|hdmi)")
_SAME_BUS = {"sdmmc": "mmc", "emmc": "mmc", "sdio": "mmc", "eth": "gmac", "csi": "mipi", "dsi": "mipi"}
_SUPPLY_RE = re.compile(r"\+?(vdd|vcc|gnd|vss|avdd|dvdd|agnd|dgnd|ground|\d+v\d*)", re.I)


def _buses(text: str) -> set:
    return {_SAME_BUS.get(bus, bus) for bus in _BUS_RE.findall(text.lower())}


def _matched_pads(model: SoC, pins: Dict[str, str]) -> Dict[str, Tuple[str, Dict[str, set]]]:
    """{netlist pin: (pad, {function: users})} for the pads the tree uses."""
    from socc.netlist_crosscheck import _names_pad
    from socc.overlay.merger import used_pads
    pads = used_pads(model)
    return {pin: (pad, pads[pad]) for pin in pins for pad in pads if _names_pad(pin, pad)}


class NET601PinmuxMismatch(BaseRule):
    """NET-601: DTS pinmux function does not match EDA netlist assignment."""

    code = "NET-601"
    name = "Pinmux Netlist Mismatch"
    description = (
        "Compares DTS pinctrl group assignments against the EDA board netlist. "
        "Reports any pin whose function declared in the DTS differs from the "
        "net name recorded in the schematic CSV export."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        netlist_pins: List[NetlistPin] = context.metadata.get("netlist_pins", [])
        if not netlist_pins:
            return []  # netlist not provided — skip silently

        violations: List[Violation] = []
        if model.nodes:
            return self._check_tree(model, netlist_to_dict(netlist_pins))
        mismatches = diff_netlist_vs_dts(netlist_pins, model)

        for mm in mismatches:
            violations.append(
                self._create_violation(
                    message=(
                        f"Mismatch! {mm.pin} is {mm.netlist_net!r} in the netlist "
                        f"but DTS configures it as {mm.dts_function!r}"
                    ),
                    impact=(
                        "Pin assigned to wrong function: the device on it does not "
                        "work, and two outputs may drive one net."
                    ),
                    suggestion=(
                        f"Either update the DTS pinctrl group to use function "
                        f"{mm.netlist_net!r}, or correct the schematic net name."
                    ),
                    location=f"/pinctrl/{mm.pin}",
                    affected_nodes=[mm.pin],
                    severity=mm.severity,
                )
            )

        return violations

    def _check_tree(self, model: SoC, pins: Dict[str, str]) -> List[Violation]:
        violations: List[Violation] = []
        for pin, (pad, uses) in _matched_pads(model, pins).items():
            net = pins[pin]
            for function, users in uses.items():
                names = _buses(function) | {b for user in users for b in _buses(user.rsplit("/", 1)[-1])}
                if not _SUPPLY_RE.match(net) and not (names and _buses(net) and not names & _buses(net)):
                    continue
                violations.append(self._create_violation(
                    message=(
                        f"Mismatch! {pad} is {net!r} in the netlist but the DTS selects "
                        f"{function!r} for {', '.join(sorted(users))}."
                    ),
                    impact=(
                        "Pin assigned to wrong function: the device on it does not "
                        "work, and two outputs may drive one net."
                    ),
                    suggestion="Correct the pin group of the device, or the net in the schematic.",
                    location=sorted(users)[0],
                    affected_nodes=[pad, *sorted(users)],
                ))
        return violations


class NET602UnclaimedNetlistPin(BaseRule):
    """NET-602: Netlist pin has no corresponding DTS pinctrl assignment."""

    code = "NET-602"
    name = "Unclaimed Netlist Pin"
    description = (
        "Reports pins present in the EDA netlist that have no matching entry "
        "in the DTS pinctrl configuration.  This may indicate a missing pinmux "
        "group or an unintentionally unconfigured pad."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        netlist_pins: List[NetlistPin] = context.metadata.get("netlist_pins", [])
        if not netlist_pins:
            return []

        violations: List[Violation] = []
        netlist_map = netlist_to_dict(netlist_pins)

        if model.nodes:
            return self._check_tree(model, netlist_map)

        # Filter out pure power/ground pads — those rarely appear in pinctrl
        _PWR_PREFIXES = ("VDD", "VCC", "GND", "VSS", "AVDD", "DVDD", "AGND", "DGND")

        for pin, net in netlist_map.items():
            net_upper = net.upper()
            if any(net_upper.startswith(p) for p in _PWR_PREFIXES):
                continue  # skip power/ground balls
            if pin not in model.pinmux_config:
                violations.append(
                    self._create_violation(
                        message=(
                            f"Pin {pin!r} (net {net!r}) appears in the netlist "
                            f"but has no pinctrl entry in the DTS."
                        ),
                        impact="Pad left in reset state — may float or drive unexpected logic.",
                        suggestion=(
                            f"Add a pinctrl group for {pin!r} with the correct "
                            f"function, pull, and drive-strength settings."
                        ),
                        location=f"/pinctrl/{pin}",
                        affected_nodes=[pin],
                    )
                )

        return violations

    def _check_tree(self, model: SoC, pins: Dict[str, str]) -> List[Violation]:
        from socc.overlay.merger import used_pads
        matched = _matched_pads(model, pins)
        if pins and not matched:
            return [self._create_violation(
                message=(
                    f"None of the {len(pins)} pins in the netlist is named like a pad that the "
                    "DTS uses, so the two could not be compared."
                ),
                impact="NET-601 did not check anything.",
                suggestion="Name the pins like the pads of the device tree, e.g. GPIO0_B5, PB8 or gpio12.",
                location="/",
            )]
        # PB8 and PG12 look alike; pins of other parts do not
        shapes = {re.sub(r"\d+", "#", re.sub(r"(?<=^P)[A-Z]|(?<=_)[A-D](?=\d)", "@", pad))
                  for pad in used_pads(model)}
        violations: List[Violation] = []
        for pin, net in pins.items():
            shape = re.sub(r"\d+", "#", re.sub(r"(?<=^P)[A-Z]|(?<=_)[A-D](?=\d)", "@", pin))
            if pin in matched or shape not in shapes or _SUPPLY_RE.match(net) or not _buses(net):
                continue
            violations.append(self._create_violation(
                message=(
                    f"Pin {pin!r} (net {net!r}) appears in the netlist "
                    f"but no enabled device of the DTS selects it."
                ),
                impact="Pad left in reset state — may float or drive unexpected logic.",
                suggestion=f"Enable the device on {pin!r}, or add its pin group to pinctrl-0.",
                location="/",
                affected_nodes=[pin],
            ))
        return violations


def register_netlist_rules(registry, soc_name: str = "common") -> None:
    """Register netlist cross-check rules into *registry*."""
    registry.register(NET601PinmuxMismatch(), soc_name)
    registry.register(NET602UnclaimedNetlistPin(), soc_name)


__all__ = [
    "register_netlist_rules",
    "NET601PinmuxMismatch",
    "NET602UnclaimedNetlistPin",
]
