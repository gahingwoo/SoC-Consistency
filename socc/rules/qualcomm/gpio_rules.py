"""Qualcomm TLMM (Top Level Mode Multiplexer) / GPIO rules.

Qualcomm SoCs consolidate all GPIO into a single TLMM controller.
Unlike Rockchip (multi-bank) or Allwinner (PIO banks), TLMM exposes
all pins through one node.

Common mistakes:
- TLMM node missing entirely
- Drive-strength exceeding 16 mA HDRV limit
- TLMM supplied above the IO voltage mainline boards use
"""

import re
from typing import List

from socc.dt import console
from socc.model import SoC, Violation
from socc.model.soc import _flatten
from .._mainline import mainline_data
from .._peripherals import pad_supplies_above
from ..base import BaseRule, CheckContext, iter_compatibles


class QC201TLMMControllerMissing(BaseRule):
    """QC-201: TLMM GPIO controller node not found."""

    code = "QC-201"
    name = "TLMM GPIO Controller Missing"
    description = (
        "Qualcomm platforms use a single Top Level Mode Multiplexer (TLMM) for "
        "all GPIO and pin control.  Its absence breaks all pinmux configurations."
    )
    severity = "error"

    # "qcom,sdm845-pinctrl" (sdm845.dtsi) or "qcom,sm8450-tlmm" (sm8450.dtsi);
    # "qcom,sm8250-lpass-lpi-pinctrl" only has the audio pads.
    _TLMM_RE = re.compile(r"^qcom,.+(?<!-lpi)-(pinctrl|tlmm)$")

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        found = any(
            self._TLMM_RE.match(compat)
            for node in (model.nodes or model.devices).values() if model.is_enabled(node)
            for compat in iter_compatibles(node)
        )

        if not found and not model.is_overlay:
            violations.append(
                self._create_violation(
                    message=(
                        "No Qualcomm TLMM (qcom,*-pinctrl or qcom,*-tlmm) GPIO controller node found. "
                        "All pinmux configurations will be silently ignored by the kernel."
                    ),
                    impact=(
                        "Peripheral pin assignments (UART, I2C, SPI, display, camera) "
                        "will not be applied; devices may probe but behave incorrectly."
                    ),
                    suggestion=(
                        "Add the TLMM controller node:\n"
                        "  tlmm: pinctrl@3400000 {\n"
                        "    compatible = \"qcom,sdm845-pinctrl\";\n"
                        "    reg = <0 0x03400000 0 0xc00000>;\n"
                        "    gpio-controller;\n"
                        "    #gpio-cells = <2>;\n"
                        "    interrupt-controller;\n"
                        "    #interrupt-cells = <2>;\n"
                        "  };"
                    ),
                    location="/soc",
                    affected_nodes=["tlmm"],
                )
            )

        return violations


class QC202TLMMVoltageConflict(BaseRule):
    """QC-202: TLMM pads supplied above every mainline board.

    Mainline states no pad limit.  The IO voltage its boards give is that of the
    SD card: sdm845-db845c.dts, vqmmc-supply = <&vreg_l13a_2p95>.  Only supplies of
    the TLMM node count; a GPIO expander may well run at 3.3 V.
    """

    code = "QC-202"
    name = "TLMM Supply Too High"
    description = (
        "A supply of the Qualcomm TLMM may not exceed the highest IO voltage used by "
        "the mainline boards of the SoC."
    )
    severity = "error"

    # sdm845 and sm8250; used for SoCs without data
    _ANY_SOC = {"microvolt": 2_960_000, "boards": 15}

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


class QC203UARTDebugNodeMissing(BaseRule):
    """QC-203: Debug UART (GENI-SE or BAM UART) not declared, or not enabled.

    A stdout-path names an enabled UART, e.g. ``stdout-path = "serial0:115200n8"`` and
    ``&uart12 { status = "okay"; }`` in sm8250-hdk.dts.  Of the mainline boards two name
    a disabled one (x1e80100-medion-sprchrgd-14-s1.dts) and six "framebuffer0", which
    exists nowhere (sm4250-oneplus-billie2.dts).  Boards without a stdout-path
    (sm8250-xiaomi-pipa.dts) are not reported.
    """

    code = "QC-203"
    name = "Debug UART Node Missing"
    description = (
        "Qualcomm boards typically expose a debug UART via the GENI Serial Engine (GSI). "
        "Without an enabled uart node that chosen/stdout-path names, early boot messages are invisible."
    )
    severity = "info"

    _UART_COMPATIBLES = (
        "geni-uart",  # parts of the names: nord-gearvm.dtsi has one of its own
        "geni-debug-uart",  # ipq5210.dtsi
        "qcom,msm-uartdm",
        "snps,dwc3",  # allow USB debug as fallback
    )

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        chosen = model.nodes.get("/chosen")
        path = _flatten(chosen.properties.get("stdout-path", [])) if chosen else []
        if path and not model.is_overlay:
            uart, _ = console(model)
            if uart is None or not model.is_enabled(uart):
                violations.append(self._create_violation(
                    message=(
                        f"chosen/stdout-path names {str(path[0])!r}, "
                        + ("which is no node or alias of this tree." if uart is None else
                           f"but {uart.path} is not enabled.")
                    ),
                    impact="Boot failures are silent; the console shows nothing.",
                    suggestion="Enable the UART, or correct stdout-path or the serial alias.",
                    location=uart.path if uart is not None else "/chosen",
                    affected_nodes=[uart.name] if uart is not None else ["chosen"],
                ))
                return violations

        has_uart = any(
            any(
                uart_compat in compat
                for compat in iter_compatibles(node)
                for uart_compat in self._UART_COMPATIBLES
            )
            for node in model.devices.values()
        )

        if not has_uart and not any("uart" in dev.lower() for dev in model.devices):
            violations.append(
                self._create_violation(
                    message=(
                        "No UART debug node (qcom,geni-uart or qcom,msm-uartdm) found. "
                        "Early boot console output is unavailable."
                    ),
                    impact="Boot failures are silent; kernel crashes and driver errors cannot be diagnosed.",
                    suggestion=(
                        "Add a UART node and set chosen/stdout-path:\n"
                        "  uart@a90000 {\n"
                        "    compatible = \"qcom,geni-uart\";\n"
                        "    reg = <0 0x00a90000 0 0x4000>;\n"
                        "    status = \"okay\";\n"
                        "  };\n"
                        "  chosen { stdout-path = \"uart@a90000:115200n8\"; };"
                    ),
                    location="/soc",
                    affected_nodes=["uart"],
                )
            )

        return violations


def register_qualcomm_gpio_rules(registry, soc_name: str) -> None:
    """Register Qualcomm GPIO/TLMM rules."""
    registry.register(QC201TLMMControllerMissing(), soc_name)
    registry.register(QC202TLMMVoltageConflict(), soc_name)
    registry.register(QC203UARTDebugNodeMissing(), soc_name)
