"""Find SoC peripherals by what the device tree says, not by parts of a name.

Shared by the vendor rules AW-101 and ML-101.
"""

import re
from typing import Iterator

from socc.model import SoC, IRNode

from .base import iter_compatibles

# Node names that state the function (DT specification 2.2.2)
_CLOCKED_RE = re.compile(r"(i2c|spi|serial|uart|mmc|ethernet|emac|usb)\d*(@.*)?")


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
