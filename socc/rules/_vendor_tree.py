"""Tell a vendor kernel's device tree (BSP) from one written for mainline Linux.

Several rules compare a board with what the mainline boards of its SoC have in
common: which nodes the SoC .dtsi enables, which get pins, how many blocks share a
rail.  A vendor kernel has its own .dtsi and drivers, so there the comparison says
nothing.  The tree itself shows which one it is: mainline has a compatible string
for the SoC blocks it describes, a vendor tree has dozens that mainline does not
know ("rockchip,mpp-service", "allwinner,sunxi-pwm", "amlogic, meson-v2-pwm").

Counted are the strings of the SoC's own vendor that are in no mainline .dts of
c912c0c963de (socc/data/bindings.json), so its boards have none.  Armbian's boards for
kernel 6.12 to 7.4 and OpenWrt's have 0 to 3, for names that changed since.  Those of
Rockchip's 6.1 and 6.12 kernel have 5 to 78, of NXP's 6.12 kernel 7 to 27, of Raspberry
Pi's 6.12 kernel 4 to 8, and of Amlogic's 5.4 and Allwinner's 4.9 kernel 50 or more.
"""

from __future__ import annotations

import re
from typing import Tuple

from socc.explain import mainline_compatibles
from socc.model import SoC

from ._mainline import _DATA_DIR, _DATA_FILE
from .base import iter_compatibles

_SOC_VENDORS = ("allwinner", "amlogic", "brcm", "cix", "fsl", "mediatek", "nvidia", "nxp",
                "qcom", "rockchip", "ti")
_MANY = 4


def unknown_blocks(model: SoC) -> Tuple[str, ...]:
    """Compatible strings of SoC vendors of the SoC vendor that no mainline board uses."""
    if model.unknown_blocks is None:
        found, known = {}, mainline_compatibles()
        vendors = [v for v in _SOC_VENDORS if model.is_built_on(v)] or _SOC_VENDORS
        if "fsl" in vendors or "nxp" in vendors:
            vendors = [*vendors, "fsl", "nxp"]
        own = re.compile(rf"({'|'.join(vendors)}),")
        for node in model.nodes.values():
            if node.parent is None:
                continue  # the name of the board
            compatibles = iter_compatibles(node)
            if (any(own.match(c) for c in compatibles)
                    and not any(c in known for c in compatibles)):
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


def vendor_note(model: SoC) -> str:
    """Tell the user what the check of a vendor tree leaves out; empty for others."""
    if not is_vendor_tree(model):
        return ""
    names = unknown_blocks(model)
    return (f"This device tree is written for a vendor kernel, not for mainline Linux, which does "
            f"not know {len(names)} of its compatible strings, such as {names[0]}. Comparisons with "
            f"the mainline boards of the SoC were left out, so few findings do not mean that "
            f"everything was checked.")
