"""Tell a vendor kernel's device tree (BSP) from one written for mainline Linux.

Several rules compare a board with what the mainline boards of its SoC have in
common: which nodes the SoC .dtsi enables, which get pins, how many blocks share a
rail.  A vendor kernel has its own .dtsi and drivers, so there the comparison says
nothing.  The tree itself shows which one it is: mainline has a compatible string
for the SoC blocks it describes, a vendor tree has dozens that mainline does not
know ("rockchip,mpp-service", "allwinner,sunxi-pwm", "amlogic, meson-v2-pwm").

Counted over the boards of mainline c912c0c963de: the 766 boards of the supported
SoCs have 0 to 3 such strings.  Out of mainline, Armbian's boards for kernel 6.12 to
7.4 have 0 to 4, those of Rockchip's 6.1 and 6.12 kernel 6 to 70, of NXP's 6.12 kernel 7
or more, and of Amlogic's 5.4 and Allwinner's 4.9 kernel 40 or more.  A SoC that socc has
no data for counts as unknown as well, which is right: there is nothing to compare with.
"""

from __future__ import annotations

import re
from typing import Tuple

from socc.explain import _bindings
from socc.model import SoC

from ._mainline import _DATA_DIR, _DATA_FILE
from .base import iter_compatibles

_SOC_VENDORS = re.compile(r"(allwinner|amlogic|brcm|fsl|mediatek|nxp|qcom|rockchip),")
_MANY = 6


def unknown_blocks(model: SoC) -> Tuple[str, ...]:
    """Compatible strings of SoC vendors that no supported mainline board uses."""
    if model.unknown_blocks is None:
        found = {}
        for node in model.nodes.values():
            if node.parent is None:
                continue  # the name of the board
            compatibles = iter_compatibles(node)
            if (any(_SOC_VENDORS.match(c) for c in compatibles)
                    and not any(c in _bindings() for c in compatibles)):
                found[compatibles[0]] = True
        model.unknown_blocks = tuple(found)
    return model.unknown_blocks


def is_like_mainline(model: SoC, soc_name: str) -> bool:
    """True if the board can be compared with the mainline boards of its SoC.

    Without a data file nothing is known about the SoC, and a rule that says "unlike
    mainline" or uses an assumed limit would only guess.  Hand-built models, which
    have no nodes, are taken as they are.
    """
    if not model.nodes:
        return True
    known = soc_name in _DATA_FILE or (
        _DATA_DIR / "rockchip" / f"{'rk3568' if soc_name == 'rk3566' else soc_name}.yaml").is_file()
    return known and not is_vendor_tree(model)


def is_vendor_tree(model: SoC) -> bool:
    """True if the device tree is not written against the mainline .dtsi of its SoC."""
    return len(unknown_blocks(model)) >= _MANY
