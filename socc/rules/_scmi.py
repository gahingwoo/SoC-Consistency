"""SoC functions that firmware offers through SCMI instead of a register block.

imx95.dtsi has no clock controller, IOMUXC or CPU supply of its own.  The node
"arm,scmi" below /firmware has protocol@14 (scmi_clk, #clock-cells), protocol@19
(scmi_iomuxc) and protocol@13 (scmi_perf, power domain of every CPU).
imx8ulp.dtsi uses "arm,scmi-smc" for power domains and sensors only, so each
protocol is looked up on its own.
"""

from typing import Optional

from socc.model import SoC, IRNode

from .base import iter_compatibles

POWER, PERF, CLOCK, SENSOR, PINCTRL = 0x11, 0x13, 0x14, 0x15, 0x19


def is_scmi_protocol(node: IRNode, number: int) -> bool:
    reg = node.properties.get("reg")
    return (
        reg in (number, [number]) and node.parent is not None
        # nord-gearvm.dtsi: "qcom,scmi-smc"
        and any(c == "arm,scmi" or c.startswith(("arm,scmi-", "qcom,scmi-"))
                for c in iter_compatibles(node.parent))
    )


def scmi_protocol(model: SoC, number: int) -> Optional[IRNode]:
    """The enabled node of SCMI protocol *number*, or None."""
    return next((node for node in model.nodes.values()
                 if is_scmi_protocol(node, number) and model.is_enabled(node)), None)
