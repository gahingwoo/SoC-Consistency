"""NXP i.MX GPIO / pinmux rules (IMX-3xx series).

On i.MX 8M / 9 the IOMUXC block owns every pad mux and pad-control setting,
and GPIO is exposed through fixed 32-bit banks (gpio1 … gpioN).

IMX-301  IOMUXC pin controller missing
    Without fsl,imx*-iomuxc no ``pinctrl-0`` group can be applied; every pin
    keeps its power-on default and most peripherals are unroutable.

IMX-302  GPIO pin index out of range
    A GPIO bank has 32 lines or fewer.  A GPIO specifier in the tree that names
    another line fails at probe.
"""

import re
from typing import Dict, List

from socc.bounds import check_bounds
from socc.model import SoC, Violation
from .._scmi import PINCTRL, scmi_protocol
from ..base import BaseRule, CheckContext, iter_compatibles


class IMX301IomuxcMissing(BaseRule):
    """IMX-301: IOMUXC pin controller node missing.

    On i.MX95 firmware owns the IOMUXC: the pin controller of imx95.dtsi is the
    SCMI pin control protocol, ``scmi_iomuxc: protocol@19``.
    """

    code = "IMX-301"
    name = "IOMUXC Pin Controller Missing (i.MX)"
    description = (
        "The i.MX IOMUXC block provides all pad mux and pad-control settings. "
        "Without it no pinctrl group can be applied and peripherals are unroutable."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        # imx8mp.dtsi: iomuxc is "fsl,imx8mp-iomuxc"; the register file next to it,
        # "fsl,imx8mp-iomuxc-gpr", controls no pads
        found = model.is_overlay or any(
            re.search(r"-iomuxc\d?$", compat)  # imx8ulp.dtsi: iomuxc1
            for node in (model.nodes or model.devices).values() if model.is_enabled(node)
            for compat in iter_compatibles(node)
        ) or scmi_protocol(model, PINCTRL) is not None

        if not found:
            violations.append(
                self._create_violation(
                    message=(
                        "No IOMUXC pin controller (fsl,imx*-iomuxc) or SCMI pin control protocol found.  "
                        "Pin multiplexing cannot be configured."
                    ),
                    impact=(
                        "Every pinctrl-0 reference is unresolved; UART, I2C, SDHC "
                        "and Ethernet pads keep their reset defaults and the "
                        "corresponding peripherals do not work."
                    ),
                    suggestion=(
                        "Add the IOMUXC node, e.g.:\n"
                        "  iomuxc: pinctrl@30330000 {\n"
                        "      compatible = \"fsl,imx8mp-iomuxc\";\n"
                        "      reg = <0x30330000 0x10000>;\n"
                        "  };"
                    ),
                    location="/soc",
                    affected_nodes=["iomuxc"],
                )
            )

        return violations


class IMX302GpioPinOutOfRange(BaseRule):
    """IMX-302: GPIO pin index does not exist in the bank.

    In a device tree the lines are those of ``gpio-ranges``, as in BND-001: gpio1 to
    gpio3 of imx8mp.dtsi have 30, 21 and 30 of 32.
    """

    code = "IMX-302"
    name = "GPIO Pin Index Out of Range (i.MX)"
    description = (
        "A GPIO specifier must use a line that exists in the bank.  i.MX GPIO banks "
        "are 32 bits wide, and some have fewer lines."
    )
    severity = "error"

    _BANK_WIDTH = 32

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Validate GPIO pin indices of the tree and of the constraint metadata.

        Constraint format:
            {
                "gpio_allocation": {
                    "uart1_rts": {"bank": "gpio5", "pin": 10},
                    "led_status": {"bank": "gpio3", "pin": 40}
                }
            }
        """
        violations: List[Violation] = [
            self._create_violation(
                message=f"{issue.node_name}: {issue.prop_name}: {issue.description}.",
                impact="The controller has no such line; the request fails at probe.",
                suggestion=issue.suggestion,
                location=issue.node_path,
                affected_nodes=[issue.node_name, issue.resource],
            )
            for issue in check_bounds(model).issues if issue.rule_id == "BND-001"
        ]

        constraints = context.metadata.get("constraints", {})
        gpio_alloc: Dict[str, dict] = constraints.get("gpio_allocation", {})
        if not gpio_alloc:
            return violations

        for signal, cfg in gpio_alloc.items():
            pin = cfg.get("pin", -1)
            bank = cfg.get("bank", "gpio?")
            if isinstance(pin, int) and pin >= self._BANK_WIDTH:
                violations.append(
                    self._create_violation(
                        message=(
                            f"GPIO signal {signal!r} uses {bank} pin {pin}, "
                            f"but i.MX banks have only {self._BANK_WIDTH} lines "
                            f"(0-{self._BANK_WIDTH - 1})."
                        ),
                        impact=(
                            "The driver dereferences a nonexistent GPIO line and "
                            "panics at probe, or silently controls the wrong pad."
                        ),
                        suggestion=(
                            f"Use a pin index in 0-{self._BANK_WIDTH - 1}, or move "
                            f"the signal to the correct bank if it belongs to a "
                            f"different GPIO controller."
                        ),
                        location=f"/{bank}",
                        affected_nodes=[signal, bank],
                    )
                )

        return violations


def register_nxp_gpio_rules(registry, soc_name: str) -> None:
    """Register NXP i.MX GPIO / pinmux rules."""
    registry.register(IMX301IomuxcMissing(), soc_name)
    registry.register(IMX302GpioPinOutOfRange(), soc_name)
