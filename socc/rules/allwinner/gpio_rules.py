"""Allwinner pio (pin controller) rules."""

import re
from typing import Dict, Iterator, List, Tuple

from socc.model import SoC, IRNode, Violation
from socc.model.soc import _flatten

from .._mainline import mainline_data
from .._vendor_tree import is_vendor_tree
from ..base import BaseRule, CheckContext, iter_compatibles
from ..rockchip._supplies import voltage_limits_uv


def bank_supplies(model: SoC) -> Iterator[Tuple[str, IRNode, int]]:
    """Yield (bank, regulator, regulator-max-microvolt) of every IO bank supply.

    Basis: sun50i-h618-longanpi-3h.dts, ``&pio { vcc-pc-supply = <&reg_dldo1>; }``.
    Shared with scripts/gen_soc_data.py.
    """
    for node in model.nodes.values():
        for prop, value in node.properties.items():
            match = re.fullmatch(r"vcc-(p[a-z])-supply", prop)
            if match is None:
                continue
            for _, regulator, _ in model.phandle_args(value, None):
                if regulator is None:
                    continue
                limit = regulator.properties.get("regulator-max-microvolt")
                if isinstance(limit, list):
                    limit = limit[0] if limit else None
                if type(limit) is int:
                    yield match.group(1).upper(), regulator, limit


# Allwinner SoCs use a unified "pio" pinctrl node that covers all GPIO banks
# except the "R_" always-on domain (handled by "r_pio").
# All GPIO banks are sub-nodes of a single pio@base_address node.
# The bank naming is PX where X is a letter (PA, PB, ..., PL).


class AW201PioNodeMissing(BaseRule):
    """AW-201: pio pinctrl node absent.

    Basis: sun50i-h616.dtsi, ``pio: pinctrl@300b000`` with
    "allwinner,sun50i-h616-pinctrl".  ``r_pio: pinctrl@7022000`` with
    "allwinner,sun50i-h616-r-pinctrl" only has the always-on pads.
    """

    code = "AW-201"
    name = "pio Pinctrl Node Missing"
    description = (
        "Allwinner SoCs require a single 'pio' pinctrl/GPIO controller node "
        "with compatible 'allwinner,sun*-pinctrl'.  Without it, all GPIO and "
        "pinmux requests will fail."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        found = any(
            re.fullmatch(r"allwinner,.*(?<!-r)-pinctrl", compat)
            for node in (model.nodes or model.devices).values() if model.is_enabled(node)
            for compat in iter_compatibles(node)
        )

        if not found and model.devices and not model.is_partial:
            violations.append(
                self._create_violation(
                    message="No 'pio' or GPIO controller node found in the device tree.",
                    impact=(
                        "All GPIO consumers (regulators, card-detect, reset lines) "
                        "will fail to obtain their GPIO descriptors."
                    ),
                    suggestion=(
                        "Include the SoC-level DTSI which defines the pio node, "
                        "e.g. sun50i-h616.dtsi or sun8i-h3.dtsi."
                    ),
                    location="/soc/pio",
                    affected_nodes=["pio"],
                )
            )

        return violations


class AW202BankVoltageMismatch(BaseRule):
    """AW-202: GPIO bank supply above anything mainline uses.

    No bank is tied to 1.8 V: PC and PG run at 1.8 V on sun50i-a64-pinebook.dts
    and at 3.3 V on sun50i-h64-remix-mini-pc.dts.  The limit is the highest
    vcc-p?-supply over the mainline boards of the SoC (`max_io_bank_supply` in the
    data file).  Without such boards (H3) there is nothing to compare with.
    """

    code = "AW-202"
    name = "GPIO Bank Voltage Mismatch"
    description = (
        "The supply of an Allwinner GPIO bank must not exceed the highest IO bank "
        "voltage used by the mainline boards of the same SoC."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        used = mainline_data(context.soc_name).get("max_io_bank_supply")
        if not used:
            return violations

        for bank, regulator, limit in bank_supplies(model):
            if limit <= used["microvolt"]:
                continue
            low, _ = voltage_limits_uv(regulator)
            if is_vendor_tree(model) and low is not None and low <= used["microvolt"]:
                continue  # Allwinner's boards give the range of the PMIC, not of the rail
            violations.append(self._create_violation(
                message=(
                    f"GPIO bank {bank} is supplied by {regulator.name!r} with up to "
                    f"{limit / 1e6:.2f} V; the highest IO bank voltage on {used['boards']} "
                    f"mainline {context.soc_name} board(s) is {used['microvolt'] / 1e6:.2f} V."
                ),
                impact=f"The pads of bank {bank} may be driven above their rating.",
                suggestion=(
                    "Check the schematic, then correct the regulator or the "
                    f"vcc-{bank.lower()}-supply reference."
                ),
                location=regulator.path,
                affected_nodes=[bank, regulator.name],
            ))

        return violations


class AW203TooManyPinsPerDevice(BaseRule):
    """AW-203: Device selects pads that its function does not use.

    On all mainline Allwinner boards the pin groups in ``pinctrl-0`` of a device have
    one function: sun50i-a64-pinebook.dts, mmc0 with ``mmc0_pins`` ("mmc0");
    sun50i-h6-pine-h64.dts, emac with ``ext_rgmii_pins`` ("emac").  Pads of a second
    function are taken away from the device they belong to.
    """

    code = "AW-203"
    name = "Excessive GPIO Pin Assignment"
    description = (
        "A device should not be assigned more GPIO pins than its function requires, "
        "i.e. the pin groups it selects must all have the same function."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        for node in model.nodes.values():
            if "pinctrl-0" not in node.properties or not model.is_enabled(node):
                continue
            pads: Dict[str, List[str]] = {}
            for _, group, _ in model.phandle_args(node.properties["pinctrl-0"], None):
                if group is not None and "function" in group.properties:
                    pads.setdefault(str(group.properties["function"]), []).extend(
                        map(str, _flatten(group.properties.get("pins", []))))
            if len(pads) < 2:
                continue
            listing = "; ".join(f"{function}: {', '.join(pins)}" for function, pins in pads.items())
            violations.append(self._create_violation(
                message=(
                    f"Device {node.name!r} selects pads of {len(pads)} functions ({listing}); "
                    f"no mainline Allwinner board gives a device more than one."
                ),
                impact="Excess pin assignments may block other devices from using shared pins.",
                suggestion=(
                    f"Remove the pin groups from pinctrl-0 of {node.name!r} that belong to "
                    "another device."
                ),
                location=node.path,
                affected_nodes=[node.name],
            ))
        return violations
