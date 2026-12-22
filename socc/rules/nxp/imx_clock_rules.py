"""NXP i.MX clock rules (IMX-1xx series).

The i.MX 8M / 9 families derive every internal clock from a single 24 MHz
reference oscillator (25 MHz on i.MX 8MQ) routed through the Clock Control Module (CCM).  Two
mistakes break the clock tree before the kernel even reaches DRAM init:

IMX-101  CCM clock controller node missing
    Without ``fsl,imx*-ccm`` no peripheral can obtain a clock; every driver
    that calls ``clk_get()`` fails to probe.

IMX-102  Reference oscillator missing
    The CCM PLLs lock against the external crystal.  If the root
    oscillator is absent the PLL reference is undefined and clock rates are
    nonsensical.
"""

import re
from typing import Iterator, List, Tuple

from socc.model import SoC, Violation
from .._scmi import CLOCK, scmi_protocol
from ..base import BaseRule, CheckContext


def _compat_of(node) -> str:
    val = getattr(node, "properties", {}).get("compatible", "")
    if isinstance(val, (list, tuple)):
        return " ".join(str(v) for v in val).lower()
    return str(val).lower()


class IMX101CCMControllerMissing(BaseRule):
    """IMX-101: CCM (Clock Control Module) provider node missing.

    On i.MX95 firmware owns the CCM: the clock provider of imx95.dtsi is the SCMI
    clock protocol, ``scmi_clk: protocol@14`` with ``#clock-cells``.  On i.MX 8QM and
    8QXP the SCU does: imx8qxp.dtsi has "fsl,scu-clk" in its "fsl,imx-scu" node.
    """

    code = "IMX-101"
    name = "CCM Clock Controller Missing (i.MX)"
    description = (
        "The i.MX Clock Control Module (CCM) is the single root clock provider. "
        "Without an fsl,imx*-ccm node every peripheral clock is unavailable and "
        "drivers fail to probe."
    )
    severity = "error"

    _CCM_TOKENS = (
        "fsl,imx8mp-ccm", "fsl,imx8mq-ccm", "fsl,imx8mm-ccm", "fsl,imx8mn-ccm",
        "fsl,imx93-ccm", "fsl,imx95-ccm", "fsl,imx8ulp-cgc1", "imx-ccm", "-ccm", "fsl,scu-clk",
    )

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if model.is_overlay:
            return violations  # the clock tree is in the base

        # A CCM may surface either as a device node or as a registered clock
        # provider in the clock tree.
        found = any(
            any(tok in _compat_of(node) for tok in self._CCM_TOKENS)
            or "ccm" in name.lower()
            # imx8mp.dtsi, clk: clock-controller@30380000: model.devices has no
            # *clock* nodes
            for name, node in (model.nodes or model.devices).items() if model.is_enabled(node)
        )
        if not found:
            found = any("ccm" in p.lower() for p in model.clock_tree.providers)
        if not found:
            firmware = scmi_protocol(model, CLOCK)
            found = firmware is not None and "#clock-cells" in firmware.properties

        if not found:
            violations.append(
                self._create_violation(
                    message=(
                        "No i.MX CCM clock controller (fsl,imx*-ccm) or SCMI clock protocol found. "
                        "The root clock provider is absent from the device tree."
                    ),
                    impact=(
                        "Every peripheral that requests a clock fails to probe; "
                        "the board hangs early in boot with -EPROBE_DEFER storms."
                    ),
                    suggestion=(
                        "Add the CCM node, e.g.:\n"
                        "  clk: clock-controller@30380000 {\n"
                        "      compatible = \"fsl,imx8mp-ccm\";\n"
                        "      #clock-cells = <1>;\n"
                        "      clocks = <&osc_24m>;\n"
                        "  };"
                    ),
                    location="/soc",
                    affected_nodes=["ccm"],
                )
            )

        return violations


def _is_oscillator(model: SoC, node, megahertz: int) -> bool:
    freq = node.properties.get("clock-frequency")
    if isinstance(freq, (list, tuple)) and freq:
        freq = freq[0]
    return ("fixed-clock" in _compat_of(node) and freq == megahertz * 1_000_000
            and model.is_enabled(node))


def _missing_oscillators(model: SoC) -> Iterator[Tuple[str, int]]:
    """Yield (name, MHz) of the reference oscillators the clock controller lacks.

    The CCM names them: clock-names has "osc_24m" in imx8mm.dtsi, imx8mn.dtsi,
    imx8mp.dtsi and imx91_93_common.dtsi, and "osc_25m" and "osc_27m" in imx8mq.dtsi.
    imx8ulp.dtsi (sosc) and imx95.dtsi (clock controller in firmware) just have a
    fixed 24 MHz clock.
    """
    nodes = (model.nodes or model.devices).values()
    named = False
    for ccm in nodes:
        if not re.search(r"-ccm\b", _compat_of(ccm)) or not model.is_enabled(ccm):
            continue
        names = ccm.properties.get("clock-names", [])
        names = names if isinstance(names, list) else [names]
        inputs = [node for _, node, _ in model.phandle_args(
            ccm.properties.get("clocks", []), "#clock-cells")]
        for i, name in enumerate(names):
            match = re.fullmatch(r"osc_(\d+)m", str(name))
            if match:
                named = True
                node = inputs[i] if i < len(inputs) else None
                if node is None or not _is_oscillator(model, node, int(match[1])):
                    yield name, int(match[1])
    if not named and not any(_is_oscillator(model, node, 24) for node in nodes):
        yield "osc_24m", 24


class IMX102ReferenceOscMissing(BaseRule):
    """IMX-102: Reference oscillator missing."""

    code = "IMX-102"
    name = "Reference Oscillator Missing (i.MX)"
    description = (
        "The CCM PLLs lock against an external crystal, 24 MHz or, on i.MX 8MQ, 25 MHz. "
        "If the root oscillator is absent every derived clock rate is undefined."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if model.is_overlay:
            return violations  # the clock tree is in the base

        for name, megahertz in _missing_oscillators(model):
            violations.append(
                self._create_violation(
                    message=(
                        f"No enabled {megahertz} MHz reference oscillator ({name}) found.  "
                        "The PLL reference clock is undefined."
                    ),
                    impact=(
                        "PLL output frequencies cannot be computed; UART baud "
                        "rates, DRAM timing, and all derived clocks will be wrong."
                    ),
                    suggestion=(
                        "Add the fixed oscillator and feed it to the CCM:\n"
                        f"  {name}: clock-{name.replace('_', '-')} {{\n"
                        "      compatible = \"fixed-clock\";\n"
                        "      #clock-cells = <0>;\n"
                        f"      clock-frequency = <{megahertz}000000>;\n"
                        "  };"
                    ),
                    location="/",
                    affected_nodes=[name],
                )
            )

        return violations


def register_nxp_clock_rules(registry, soc_name: str) -> None:
    """Register NXP i.MX clock rules."""
    registry.register(IMX101CCMControllerMissing(), soc_name)
    registry.register(IMX102ReferenceOscMissing(), soc_name)
