"""Amlogic Meson GPIO / pinctrl rules.

Amlogic SoCs use two pinctrl nodes:
- periphs-pinctrl  (EE domain, compatible: amlogic,meson-*-periphs-pinctrl)
- aobus-pinctrl    (AO domain, compatible: amlogic,meson-*-aobus-pinctrl)

AO-domain GPIO (GPIOAO bank) must reference aobus-pinctrl; all other banks
use periphs-pinctrl.  Additionally some banks are 1.8V and must not be
driven at 3.3V.
"""

from typing import Iterator, List

from socc.model import SoC, Violation

from ..base import BaseRule, CheckContext, iter_compatibles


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

        if not model.devices or model.is_overlay:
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
    """ML-202: 1.8V GPIO bank driven at 3.3V."""

    code = "ML-202"
    name = "GPIO Bank Voltage Mismatch"
    description = (
        "Amlogic GPIO banks GPIOC and GPIOA operate at 1.8V. "
        "Applying a 3.3V supply to these banks will permanently damage the SoC."
    )
    severity = "error"

    _LOW_VOLTAGE_BANKS = {"gpioc", "gpioa"}

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for node_name, node in model.devices.items():
            name_lower = node_name.lower()

            for prop_name, prop_val in node.properties.items():
                if not prop_name.lower().endswith("-supply"):
                    continue
                prop_lower = prop_name.lower()

                # Bank named in the supply property itself (e.g. vcc-gpioc-supply)
                matched_bank = None
                for bank in self._LOW_VOLTAGE_BANKS:
                    if bank in prop_lower:
                        # 'gpioa' must not match the AO bank (gpioao)
                        if bank == "gpioa" and "gpioao" in prop_lower:
                            continue
                        matched_bank = bank
                        break

                # Otherwise: generic supply on a bank-named node (e.g. 'gpioc')
                if matched_bank is None:
                    for bank in self._LOW_VOLTAGE_BANKS:
                        if bank in name_lower:
                            if bank == "gpioa" and "gpioao" in name_lower:
                                continue
                            matched_bank = bank
                            break
                if matched_bank is None:
                    continue
                bank_label = matched_bank.upper()

                for supply_name in _iter_phandle_names(prop_val):
                    reg = model.power_tree.nodes.get(supply_name)
                    if reg is None:
                        continue
                    voltage = reg.voltage_max
                    if voltage > 1.98:
                        violations.append(
                            self._create_violation(
                                message=(
                                    f"GPIO bank {bank_label} is a 1.8V bank but is supplied "
                                    f"at {voltage:.1f}V by {supply_name!r}."
                                ),
                                impact=(
                                    f"Overvoltage on {bank_label} will cause permanent IO pad damage. "
                                    "Maximum safe voltage is 1.98V."
                                ),
                                suggestion=(
                                    f"Change the VDDIO supply for {bank_label} to a 1.8V output. "
                                    "Verify the vcc-supply phandle in the pinctrl node."
                                ),
                                location=f"/soc/pinctrl/{bank_label}",
                                affected_nodes=[node_name, supply_name],
                            )
                        )

        return violations


class ML203AOPinctrlCrossing(BaseRule):
    """ML-203: GPIOAO pin referenced via periphs-pinctrl instead of aobus-pinctrl."""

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

        return violations
