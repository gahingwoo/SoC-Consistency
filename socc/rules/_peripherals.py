"""Find SoC peripherals by what the device tree says, not by parts of a name.

unclocked_controllers is shared by the vendor rules AW-101 and ML-101,
pad_supplies_above by ML-202 and QC-202, is_supply by AW-001 and PD-001.
"""

import re
from typing import Iterator, Tuple

from socc.model import SoC, IRNode

from .base import iter_compatibles

# Node names that state the function (DT specification 2.2.2)
_CLOCKED_RE = re.compile(r"(i2c|spi|serial|uart|mmc|ethernet|emac|usb)\d*(@.*)?")


# Devices whose driver registers a regulator for the node itself
_ALSO_REGULATORS = {
    "microchip,ucs1002",         # imx8mq-zii-ultra.dtsi, vbus-supply = <&ucs1002>
    "mediatek,mt8195-hdmi-phy",  # mt8395-genio-common.dtsi, hdmi-pwr-supply = <&hdmi_phy>
}


def is_supply(node: IRNode) -> bool:
    """True if a ``*-supply`` property may name *node*.

    Besides regulators with constraints (``regulator-*``) that is
      sun50i-a64-bananapi-m64.dts    usb-power, "x-powers,axp803-usb-power-supply"
      sunxi-d1s-t113.dtsi            ldoa below regulators@3000150, without constraints;
                                     msm8998-oneplus-common.dtsi, lvs2 below regulators-0
      sc7180.dtsi                    regulator@ff1000, "qcom,sc7180-refgen-regulator"
      imx8mq-evk.dts                 vddh-regulator of an ethernet-phy
      msm8953-flipkart-rimob.dts     lab and ibb below "qcom,pmi8998-lab-ibb"
      sdm845-sony-xperia-tama.dtsi   a panel, which has to probe first; the comment
                                     there calls it an abuse, so it is intended
    """
    compatibles = iter_compatibles(node)
    parent = node.parent
    return (
        any(p.startswith("regulator-") for p in node.properties)
        or "regulator" in node.name or node.name.startswith("panel")
        or any("regulator" in c or c.endswith("-power-supply") or c in _ALSO_REGULATORS
               for c in compatibles)
        # an output without constraints of its own
        or (parent is not None and (
            re.fullmatch(r"regulators(-\d+|@.*)?", parent.name) is not None
            or any(c.endswith("-lab-ibb") for c in iter_compatibles(parent))))
    )


def unclocked_controllers(model: SoC) -> Iterator[IRNode]:
    """Enabled bus controllers of the SoC that have no ``clocks``.

    A controller has a compatible and a register window.  Basis:
      sun55i-a527-cubie-a5e.dts      pmic@36/regulators/aldo1 below i2c@7081400
                                     is a PMIC output, not an I2C controller
      sun8i-h3-orangepi-2.dts        usb1-vbus is a regulator without reg
      meson-gx.dtsi                  eth-mac@34 is an eFuse cell without compatible
      meson-gxbb-kii-pro.dts         ethernet-phy@0 is an address on MDIO
      meson-g12-common.dtsi          usb@ff500000 ("snps,dwc3") gets its clock from
                                     the enclosing usb@ffe09000
    """
    if model.is_overlay:
        return  # clocks may be set in the base tree
    for node in model.nodes.values():
        if (not _CLOCKED_RE.fullmatch(node.name) or not iter_compatibles(node)
                or "reg" not in node.properties or not model.is_enabled(node)):
            continue
        if node.properties.get("clocks") not in (None, True, []) or _is_bus_address(node):
            continue
        parent = node.parent
        if parent is not None and _CLOCKED_RE.fullmatch(parent.name) and "clocks" in parent.properties:
            continue
        yield node


def _is_bus_address(node: IRNode) -> bool:
    """True if reg is an address on I2C, SPI, MDIO or USB, i.e. has no size."""
    return node.parent is not None and node.parent.properties.get("#size-cells") in (0, [0])


def pad_supplies_above(model: SoC, microvolt: int) -> Iterator[Tuple[IRNode, str, IRNode, int]]:
    """Yield (node, property, regulator, its maximum) for pads supplied above *microvolt*.

    The node is an enabled pin controller or a bank inside one.  A GPIO expander on
    I2C ("nxp,pca9539") is none, whatever its node is called.
    """
    for node in model.nodes.values():
        if not model.is_enabled(node) or not any(
                re.search(r"pinctrl|-tlmm$", compat)
                for owner in (node, node.parent) if owner is not None
                for compat in iter_compatibles(owner)):
            continue
        for prop, value in node.properties.items():
            if not prop.endswith("-supply"):
                continue
            for _, regulator, _ in model.phandle_args(value, None):
                volts = regulator.properties.get("regulator-max-microvolt") if regulator else None
                if isinstance(volts, list):
                    volts = volts[0] if volts else None
                if type(volts) is int and volts > microvolt:
                    yield node, prop, regulator, volts
