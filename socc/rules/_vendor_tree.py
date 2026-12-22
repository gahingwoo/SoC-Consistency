"""Tell a vendor kernel's device tree (BSP) from one written for mainline Linux.

Several rules compare a board with what the mainline boards of its SoC have in
common: which nodes the SoC .dtsi enables, which get pins, how many blocks share a
rail.  A vendor kernel has its own .dtsi and drivers, so there the comparison says
nothing.  The tree itself shows which one it is: mainline has a compatible string
for the SoC blocks it describes, a vendor tree has dozens that mainline does not
know ("rockchip,mpp-service", "allwinner,sunxi-pwm", "amlogic, meson-v2-pwm").

Counted are the strings of the SoC's own vendor that are in no mainline .dts of
c912c0c963de (socc/data/bindings.json), so its boards have none.  Chips on a board do not
count: TI, NXP, MediaTek and Rockchip sell those too, and "ti,opt4001" is not in any .dts
although mainline has its binding (iio/light/ti,opt4001.yaml).  Armbian's boards for
kernel 6.12 to 7.4 and OpenWrt's have 0 to 3, for names that changed since.  Those of
Rockchip's 6.1 and 6.12 kernel have 5 to 78, of NXP's 6.12 kernel 7 to 27, of Raspberry
Pi's 6.12 kernel 4 to 8, and of Amlogic's 5.4 and Allwinner's 4.9 kernel 50 or more.
A mainline kernel newer than that commit can have as many: from 6.18 to 7.3 the .dtsi of the
i.MX93 got five.  The strings do not tell the two apart, so the note names both.
"""

from __future__ import annotations

import re
from typing import Tuple

from socc.explain import mainline_commit, mainline_compatibles
from socc.model import SoC, IRNode
from socc.model.soc import _flatten

from ._mainline import _DATA_DIR, _DATA_FILE
from .base import iter_compatibles

_SOC_VENDORS = ("allwinner", "amlogic", "brcm", "cix", "fsl", "mediatek", "nvidia", "nxp",
                "qcom", "rockchip", "ti")
_MANY = 4

# What the rules do not do in a vendor tree: codes by vendor of the SoC, "" for all
_SILENT = {"": ("COMP-101", "GEN-401", "SEC-202"), "allwinner": ("AW-301",),
           "amlogic": ("ML-002",), "rockchip": ("PD-005",)}
# On Rockchip's SoCs DMA-001 and SEC-201 look for unused IOMMUs instead, and PIN-201 applies
_SILENT_UNLESS_ROCKCHIP = ("DMA-001", "PIN-201", "SEC-201")
_RELAXED = {"": ("PIN-203", "PIN-301", "THM-001", "THM-002", "THM-005"),
            "allwinner": ("AW-202",), "rockchip": ("BUS-404", "PD-011", "PIN-201")}


def _is_on_a_bus(node: IRNode) -> bool:
    """True for a chip with an address on I2C, SPI, SPMI or MDIO, and for its parts."""
    while node.parent is not None:
        if ("reg" in node.properties and node.parent.name != "cpus"
                and _flatten(node.parent.properties.get("#size-cells", 1)) == [0]):
            return True
        node = node.parent
    return False


def unknown_blocks(model: SoC) -> Tuple[str, ...]:
    """Compatible strings of SoC blocks, of the SoC's vendor, that no mainline board uses."""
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
                    and not any(c in known for c in compatibles)
                    and not _is_on_a_bus(node)):
                found[compatibles[0]] = True
        model.unknown_blocks = tuple(found)
    return model.unknown_blocks


def has_unknown_driver(node: IRNode) -> bool:
    """True if no mainline board uses a compatible string of *node*, or of the node it is
    a part of if it has none itself: /cpu_iomap/io_cbus_base in Amlogic's 5.4 kernel."""
    while node.parent is not None:
        compatibles = iter_compatibles(node)
        if compatibles:
            return not any(c in mainline_compatibles() for c in compatibles)
        node = node.parent
    return False  # the root has the name of the board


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
    silent, relaxed = (
        sorted(code for vendor, codes in rules.items()
               if not vendor or model.is_built_on(vendor) for code in codes)
        for rules in (_SILENT, _RELAXED))
    if not model.is_built_on("rockchip"):
        silent = sorted([*silent, *_SILENT_UNLESS_ROCKCHIP])
    return (f"This device tree is written for a vendor kernel, or for a mainline kernel newer than "
            f"the one socc knows ({mainline_commit()[:12]}), which does not have {len(names)} of its "
            f"SoC blocks, such as {names[0]}. Comparisons with the mainline boards of the SoC were "
            f"left out, so few findings do not mean that everything was checked: "
            f"{', '.join(silent)} did not apply, and {', '.join(relaxed)} reported only what "
            f"is wrong within this tree.")
