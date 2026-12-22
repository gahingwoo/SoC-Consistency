"""Amlogic Meson GPIO / pinctrl rules.

Amlogic SoCs use two pinctrl nodes:
- periphs-pinctrl  (EE domain, compatible: amlogic,meson-*-periphs-pinctrl)
- aobus-pinctrl    (AO domain, compatible: amlogic,meson-*-aobus-pinctrl)

AO-domain GPIO (GPIOAO bank) must reference aobus-pinctrl; all other banks
use periphs-pinctrl.
"""

from typing import Iterator, List

from socc.model import SoC, Violation

from .._mainline import mainline_data
from .._peripherals import pad_supplies_above
from ..base import BaseRule, CheckContext, iter_compatibles
from ._ao import ao_devices


def _iter_phandle_names(value) -> Iterator[str]:
    """Yield phandle target names from a (possibly nested) property value.

    ``'&ao_pinctrl'`` → ``'ao_pinctrl'``; nested lists are unwrapped.
    """
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, (list, tuple)):
            stack.extend(v)
        elif isinstance(v, str):
            name = v.lstrip("&").split(":", 1)[0]
            if name:
                yield name


class ML201GPIOControllerMissing(BaseRule):
    """ML-201: GPIO controller node absent.

    Basis: meson-gxbb.dtsi, meson-gxl.dtsi and meson-g12-common.dtsi have one
    "amlogic,meson-*-periphs-pinctrl" and one "amlogic,meson-*-aobus-pinctrl".
    Newer SoCs have a single controller (meson-s4.dtsi), so for those only a
    tree without any Amlogic pin controller is reported.
    """

    code = "ML-201"
    name = "GPIO Controller Missing"
    description = (
        "Amlogic SoCs require both a 'periphs-pinctrl' node (EE domain) and an "
        "'aobus-pinctrl' node (AO domain).  Absence of either means GPIO consumers "
        "in that domain will fail to obtain descriptors."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        if not model.devices or model.is_partial:
            return violations
        compatibles = [
            compat for node in (model.nodes or model.devices).values() if model.is_enabled(node)
            for compat in iter_compatibles(node) if compat.startswith("amlogic,")
        ]
        if context.soc_name.startswith(("meson-gx", "meson-axg", "meson-g12", "meson-sm1")):
            missing = [kind for kind in ("periphs-pinctrl", "aobus-pinctrl")
                       if not any(c.endswith(f"-{kind}") for c in compatibles)]
        else:
            missing = [] if any("pinctrl" in c for c in compatibles) else ["pinctrl"]

        for kind in missing:
            violations.append(
                self._create_violation(
                    message=f"No GPIO/pinctrl controller node (amlogic,*{kind}) found in the device tree.",
                    impact=(
                        "All GPIO consumers will fail to probe; "
                        "card-detect, reset, and enable GPIOs will be unavailable."
                    ),
                    suggestion=(
                        "Include the SoC-level DTSI that defines periphs-pinctrl "
                        "and aobus-pinctrl, e.g. meson-gxbb.dtsi."
                    ),
                    location="/soc/pinctrl",
                    affected_nodes=[kind],
                )
            )

        return violations


class ML202GPIOBankVoltageMismatch(BaseRule):
    """ML-202: Pads supplied above every mainline board.

    No bank is fixed to 1.8 V: meson-sm1-odroid.dtsi switches TF_IO, the
    vqmmc-supply of the SD card on bank GPIOC, between 1.8 V and 3.3 V.  Mainline
    states no pad limit, so the highest vqmmc-supply of its boards is the reference.
    """

    code = "ML-202"
    name = "GPIO Bank Supply Too High"
    description = (
        "The supply of an Amlogic pin controller or of one of its banks may not exceed "
        "the highest IO voltage used by the mainline boards of the SoC."
    )
    severity = "error"

    # The same on all 67 boards of GXBB, GXL, G12A, G12B and SM1; used for the others
    _ANY_SOC = {"microvolt": 3_300_000, "boards": 67}

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        used = mainline_data(context.soc_name).get("max_vqmmc_supply", self._ANY_SOC)
        return [self._create_violation(
            message=(
                f"{prop} of pin controller node {node.name!r} is up to {volts / 1e6:.2f} V "
                f"({regulator.name}); the highest IO voltage on {used['boards']} mainline "
                f"boards is {used['microvolt'] / 1e6:.2f} V. Please check the schematic."
            ),
            impact="No mainline board runs the pads of this SoC at such a voltage.",
            suggestion="Check the schematic, then correct the regulator or the reference.",
            location=node.path,
            affected_nodes=[node.name, regulator.name],
        ) for node, prop, regulator, volts in pad_supplies_above(model, used["microvolt"])]


class ML203AOPinctrlCrossing(BaseRule):
    """ML-203: GPIOAO pin referenced via periphs-pinctrl instead of aobus-pinctrl.

    In a device tree: a device on the AO bus that takes its pins from
    periphs-pinctrl.  Its UARTs, IR receiver, I2C and PWM have pins of
    aobus-pinctrl on all mainline boards; cec@100 has cec_ao_a_h_pins of the other
    one (meson-g12-common.dtsi) and is left out.  Some pads of the other domain carry
    AO signals too: uart_ao_b_z_pins of periphs-pinctrl in meson-axg.dtsi has the
    function "uart_ao_b_z" (meson-axg-amper-gateway-am-gz80x.dts of Armbian).
    """

    code = "ML-203"
    name = "AO GPIO Pinctrl Crossing"
    description = (
        "GPIOAO bank pins must be configured via the aobus-pinctrl node. "
        "Referencing them through periphs-pinctrl will silently fail and the "
        "pin state will be undefined after system suspend."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for node_name, node in model.devices.items():
            name_lower = node_name.lower()
            if "gpioao" not in name_lower and "ao_gpio" not in name_lower:
                continue

            for pinctrl in _iter_phandle_names(node.properties.get("pinctrl-0")):
                if "ao" in pinctrl.lower():
                    continue
                violations.append(
                    self._create_violation(
                        message=(
                            f"GPIOAO node {node_name!r} references pinctrl provider "
                            f"{pinctrl!r} instead of aobus-pinctrl."
                        ),
                        impact=(
                            "After suspend the periphs domain is powered down; "
                            "GPIOAO pin state will be reset unexpectedly."
                        ),
                        suggestion=(
                            "Change the pinctrl-0 phandle for this node to reference "
                            "the aobus-pinctrl node."
                        ),
                        location=f"/{node_name}",
                        affected_nodes=[node_name],
                    )
                )

        for node in ao_devices(model):
            if node.name.startswith("cec@"):
                continue
            for ref, group, _ in model.phandle_args(node.properties.get("pinctrl-0", []), None):
                owner = group.parent if group is not None else None
                if owner is None or not any(
                        c.endswith("-periphs-pinctrl") for c in iter_compatibles(owner)):
                    continue
                if any("_ao_" in str(mux.properties.get("function", "")) for mux in group.children):
                    continue
                violations.append(self._create_violation(
                    message=(
                        f"AO-domain device {node.name!r} takes its pins "
                        f"({model.ref_name(ref, group)}) from periphs-pinctrl, not from "
                        f"aobus-pinctrl."
                    ),
                    impact="The signals of this device do not reach the pads of that group.",
                    suggestion="Use a pin group of the aobus-pinctrl node.",
                    location=node.path,
                    affected_nodes=[node.name],
                ))
        return violations
