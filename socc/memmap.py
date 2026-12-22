"""
Memory Map Overlap Scanner
==========================

Decodes the ``reg`` of every node with the cell sizes of its parent, translates
the addresses to CPU addresses through the ``ranges`` of every bus above it, and
reports enabled nodes that claim the same addresses.

  MM-001  two nodes claim the identical window
  MM-002  one window lies inside a window of another node
  MM-003  two windows overlap in part
  MM-004  zero-size window
  MM-005  suspiciously large window
  MM-007  window outside the ranges of its bus, so no CPU address leads to it

A register window that no ``ranges`` leads to the CPU is not in this map: I2C,
SPI and MDIO addresses, flash partitions, NVMEM cells, offsets inside a syscon.

Only enabled nodes (status of the node and of all its ancestors) are compared.
SoC files describe one block in several ways and leave the board to enable one
of them, so a disabled node claims nothing.  The report says how many windows
were left out for this reason.

CLI entry:
  socc analyze memory board.dts
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple

from socc.model import SoC, IRNode
from socc.model.soc import _flatten
from socc.rules._mainline import mainline_data
from socc.rules._vendor_tree import has_unknown_driver, is_vendor_tree
from socc.rules.base import iter_compatibles
from socc.rules.common.reg_rules import _cell_count, _incomplete_reg, reg_regions


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class MemRegion:
    """A single contiguous window of CPU addresses claimed by a DTS node."""
    node_name: str
    node_path: str
    base:  int          # inclusive start address
    size:  int          # byte length
    end:   int          # exclusive end  (base + size)
    index: int = 0      # which <reg> tuple this came from (multi-reg nodes)
    node:  Optional[IRNode] = field(default=None, repr=False)


@dataclass
class MemIssue:
    """A detected memory map problem."""
    severity: str        # "FATAL" | "ERROR" | "WARNING" | "INFO"
    rule_id:  str        # e.g. "MM-001"
    node_a:   MemRegion
    node_b:   Optional[MemRegion]  # None for single-node issues
    description: str
    suggestion:  str


@dataclass
class MemMapReport:
    """Full report from check_memory()."""
    regions:      List[MemRegion] = field(default_factory=list)  # enabled nodes
    issues:       List[MemIssue]  = field(default_factory=list)
    fatal_count:  int = 0
    error_count:  int = 0
    warning_count: int = 0
    disabled:     List[MemRegion] = field(default_factory=list)  # not compared
    unmapped:     int = 0  # windows without a CPU address (I2C, partitions, ...)
    unknown:      int = 0  # findings left out, see _is_for_unknown_driver()
    undecoded:    List[str] = field(default_factory=list)  # paths; reg does not fit the cell sizes

    # Quick helpers
    @property
    def total_issues(self) -> int:
        return len(self.issues)

    @property
    def pass_result(self) -> bool:
        # A window that was not decoded was not compared either
        return self.fatal_count == 0 and self.error_count == 0 and not self.undecoded


# ── Address translation ───────────────────────────────────────────────────────

# Treat regions larger than this as "whole address space" (catch 0xffffffff typos)
_MAX_PLAUSIBLE_SIZE = 0x2000_0000  # 512 MiB


def _number(cells: List[int]) -> int:
    """Combine big-endian 32-bit cells into a single integer."""
    value = 0
    for cell in cells:
        value = value << 32 | cell & 0xFFFF_FFFF
    return value


def _split_address(cells: List[int]) -> Tuple[int, int]:
    """Return (address space, address).

    A 3-cell address has flags in its first cell.  On PCI, bits 25-24 select
    configuration, I/O or memory space (IEEE 1275 PCI binding, 2.2.1.1); 32-bit
    and 64-bit memory are one space.
    """
    if len(cells) < 3:
        return 0, _number(cells)
    return min(cells[0] >> 24 & 3, 2), _number(cells[1:])


def _through_ranges(bus: IRNode, space: int, address: int) -> Optional[Tuple[int, int]]:
    """Translate an address on *bus* to the bus above it.

    Follows of_translate_one() in drivers/of/address.c: no ``ranges`` means the
    children are not reachable from above, an empty one maps 1:1.
    """
    ranges = bus.properties.get("ranges")
    if ranges is None:
        return None
    if ranges is True:
        return space, address
    cells = _flatten(ranges)
    n_child = _cell_count(bus, "#address-cells", 2)
    n_parent = _cell_count(bus.parent, "#address-cells", 2)
    step = n_child + n_parent + _cell_count(bus, "#size-cells", 1)
    if len(cells) % step or not all(type(cell) is int for cell in cells):
        return None
    for i in range(0, len(cells), step):
        entry = cells[i:i + step]
        child_space, start = _split_address(entry[:n_child])
        size = _number(entry[n_child + n_parent:])
        if child_space == space and start <= address < start + size:
            parent_space, base = _split_address(entry[n_child:n_child + n_parent])
            return parent_space, base + address - start
    return None


def cpu_regions(node: IRNode) -> List[Optional[Tuple[int, int]]]:
    """``(CPU address, size)`` for each reg entry; None for one not in the CPU map."""
    return [_translate(node.parent, *entry) for entry in _bus_regions(node)]


def _bus_regions(node: IRNode) -> List[Tuple[int, int, int]]:
    """``(space, address, size)`` for each reg entry, as seen on the bus of *node*."""
    parent = node.parent
    if parent is None or not _cell_count(parent, "#size-cells", 1):
        return []  # a number on some other bus, e.g. an I2C address or a CPU id
    if _cell_count(parent, "#address-cells", 2) != 3:
        return [(0, start, size) for start, size in reg_regions(node)]
    cells = _flatten(node.properties.get("reg", []))
    step = 3 + _cell_count(parent, "#size-cells", 1)
    entries = [cells[i:i + step] for i in range(0, len(cells) - step + 1, step)]
    if parent.properties.get("device_type") == "pci":
        # Without the top bit the entry is the size of a BAR that gets its
        # address at boot (wifi@0,0 in rk3399-gru-scarlet-dumo.dts); space 0 is
        # the configuration space, which is not memory.
        entries = [entry for entry in entries if entry[0] >> 31 and entry[0] >> 24 & 3]
    return [_split_address(entry[:3]) + (_number(entry[3:]),) for entry in entries]


def _translate(bus: IRNode, space: int, address: int, size: int) -> Optional[Tuple[int, int]]:
    while bus.parent is not None:
        position = _through_ranges(bus, space, address)
        if position is None:
            return None
        space, address = position
        bus = bus.parent
    # The top of a source fragment may be an unresolved `&label` node.
    return (address, size) if bus.path == "/" else None


def _is_outside_ranges(bus: IRNode, space: int, address: int) -> bool:
    """True if a non-empty ``ranges`` on the way up has no entry for the address."""
    while bus.parent is not None:
        position = _through_ranges(bus, space, address)
        if position is None:
            return isinstance(bus.properties.get("ranges"), list)
        space, address = position
        bus = bus.parent
    return False


def _is_no_cpu_address(soc: SoC, node: IRNode, index: int, address: int) -> bool:
    """True for a window that Linux never maps, so that no ``ranges`` has to cover it."""
    compatibles = iter_compatibles(node)
    if "ti,sci-intr" in compatibles and "ti,sci" in node.properties:
        # The registers of the TI interrupt router belong to the firmware (binding
        # interrupt-controller/ti,sci-intr.yaml), and drivers/irqchip/irq-ti-sci-intr.c maps
        # none.  interrupt-controller@a00000 is in the ranges of no K3 .dtsi.
        return True
    if not index or "msi-controller" not in node.properties:
        return False
    # The PCI address that devices write their MSIs to (binding
    # interrupt-controller/brcm,bcm2712-msix.yaml): 0xfffffff000 of
    # msi-controller@1000131000 in bcm2712.dtsi, which is a PCI address in the dma-ranges
    # of the host bridge that has it as msi-parent.
    return any(
        start <= address < start + size
        for bridge in soc.nodes.values()
        if bridge.properties.get("device_type") == "pci"
        and any(target is node for _, target, _ in soc.phandle_args(
            bridge.properties.get("msi-parent", []), "#msi-cells"))
        for _, start, size in _child_windows(bridge, "dma-ranges"))


def _child_windows(bus: IRNode, name: str) -> List[Tuple[int, int, int]]:
    """``(space, address, size)`` on *bus* for each entry of its ``ranges`` or ``dma-ranges``."""
    cells = _flatten(bus.properties.get(name, []))
    n_child = _cell_count(bus, "#address-cells", 2)
    n_parent = _cell_count(bus.parent, "#address-cells", 2)
    step = n_child + n_parent + _cell_count(bus, "#size-cells", 1)
    if len(cells) % step or not all(type(cell) is int for cell in cells):
        return []
    return [_split_address(cells[i:i + n_child]) + (_number(cells[i + n_child + n_parent:i + step]),)
            for i in range(0, len(cells), step)]


def build_regions(soc: SoC) -> List[MemRegion]:
    """Windows of all enabled nodes, at CPU addresses."""
    return _scan(soc).regions


def _scan(soc: SoC) -> MemMapReport:
    report = MemMapReport()
    for node in soc.nodes.values():
        if "reg" not in node.properties or node.parent is None:
            continue
        enabled = soc.is_enabled(node)
        if _incomplete_reg(node) or not all(
                type(cell) is int for cell in _flatten(node.properties["reg"])):
            if enabled:
                report.undecoded.append(node.path)
            continue
        for index, entry in enumerate(_bus_regions(node)):
            region = _translate(node.parent, *entry)
            if region is None:
                space, address, size = entry
                if (enabled and _is_outside_ranges(node.parent, space, address)
                        and not _is_no_cpu_address(soc, node, index, address)):
                    report.issues.append(_outside_issue(node, index, address, size))
                else:
                    report.unmapped += 1
                continue
            base, size = region
            (report.regions if enabled else report.disabled).append(MemRegion(
                node_name=node.name, node_path=node.path, base=base, size=size,
                end=base + size, index=index, node=node))
    return report


def _outside_issue(node: IRNode, index: int, address: int, size: int) -> MemIssue:
    """No enabled node of any mainline (v7.4) board has such a window."""
    return MemIssue(
        severity="ERROR", rule_id="MM-007",
        node_a=MemRegion(node.name, node.path, address, size, address + size, index, node),
        node_b=None,
        description=(
            f"Window outside the bus: no ranges entry above {node.path} "
            f"covers 0x{address:08X}"
        ),
        suggestion="Correct the base address, or the ranges of the bus.",
    )


# ── Overlaps that are part of the design ──────────────────────────────────────
#
# Each criterion below is a statement the device tree itself makes.  The files
# named are the mainline (v7.4) sources that need it.

# Properties that name another node, and the cells that follow the phandle.  A
# table, because the phandles in a compiled tree are plain numbers.
_REFERENCES = {
    "clocks": "#clock-cells", "power-domains": "#power-domain-cells",
    "resets": "#reset-cells", "phys": "#phy-cells", "iommus": "#iommu-cells",
    "phy-handle": None, "remote-endpoint": None, "qcom,gmu": None,
}
# Those that make a block inside the window of a device a part of it.  Every
# device also names its IOMMU, resets and PHYs, so a window that is too large
# would otherwise be excused for exactly the blocks it runs into.
_OWN_PARTS = {name: _REFERENCES[name] for name in (
    "clocks", "power-domains", "phy-handle", "qcom,gmu")}

# A window this small is a few registers, not a peripheral of its own.
_REGISTER_SLICE = 0x100


def _is_ram(region: MemRegion) -> bool:
    return (region.node.properties.get("device_type") == "memory"
            or region.node_name.partition("@")[0] == "memory") and region.node_path.count("/") == 1


def _is_reserved(region: MemRegion) -> bool:
    return region.node.parent.path == "/reserved-memory"


def _is_syscon(region: MemRegion) -> bool:
    return "syscon" in iter_compatibles(region.node)


def _inside(inner: MemRegion, outer: MemRegion) -> bool:
    return outer.base <= inner.base and inner.end <= outer.end


def _is_ancestor(a: MemRegion, b: MemRegion) -> bool:
    return b.node_path.startswith(a.node_path + "/")


def refers_to(soc: SoC, a: IRNode, b: IRNode,
              references: Dict[str, Optional[str]] = _REFERENCES) -> bool:
    """True if *a* or a node below it has a phandle to *b* or a node below it."""
    def subtree(node: IRNode) -> Iterator[IRNode]:
        yield node
        for child in node.children:
            yield from subtree(child)

    def targets(node: IRNode) -> Iterator[IRNode]:
        for name, cells_name in references.items():
            for _, target, _ in soc.phandle_args(node.properties.get(name, []), cells_name):
                if target is not None:
                    yield target

    nodes = list(subtree(a))
    if "qcom,gmu" in references:
        # The GMU is the management half of the GPU: gpu@3d00000 covers
        # clock-controller@3d64000, which only its GMU names (glymur.dtsi).
        nodes += [gmu for _, gmu, _ in soc.phandle_args(
            a.properties.get("qcom,gmu", []), None) if gmu is not None]
    return any(target.path == b.path or target.path.startswith(b.path + "/")
               for node in nodes for target in targets(node))


class _Overlaps:
    """Decides whether two overlapping windows are a conflict."""

    def __init__(self, soc: SoC, regions: List[MemRegion]):
        self.soc = soc
        self.reserved = self._merge([r for r in regions if _is_reserved(r)])
        # Windows that the mainline .dtsi of the SoC gives to two nodes, or twice to one;
        # generated by scripts/gen_soc_data.py.
        self.in_dtsi: Set[Tuple[int, int, FrozenSet[str]]] = {
            (row["base"], row["size"], frozenset(row["nodes"]))
            for row in mainline_data(soc.name).get("shared_windows", [])}

    @staticmethod
    def _merge(regions: List[MemRegion]) -> List[Tuple[int, int]]:
        merged: List[Tuple[int, int]] = []
        for r in sorted(regions, key=lambda r: r.base):
            if merged and r.base <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], r.end))
            else:
                merged.append((r.base, r.end))
        return merged

    def _is_reserved_for_use(self, r: MemRegion) -> bool:
        i = bisect_right(self.reserved, (r.base, float("inf"))) - 1
        return i >= 0 and r.end <= self.reserved[i][1]

    def by_design(self, a: MemRegion, b: MemRegion) -> bool:
        if (a.base, a.size) == (b.base, b.size) and (
                a.base, a.size, frozenset((a.node_path, b.node_path))) in self.in_dtsi:
            return True
        if a.node is b.node:
            # One driver maps all its windows.  rk3576.dtsi gives each of the
            # four GIC frames, 4 to 8 KiB apart, a size of 64 KiB.
            return (a.base, a.size) != (b.base, b.size)
        ram = _is_ram(a), _is_ram(b)
        reserved = _is_reserved(a), _is_reserved(b)
        if any(ram) or any(reserved):
            if all(ram) or all(reserved):
                # The kernel reports the latter as "OVERLAP DETECTED!"
                # (__rmem_check_for_overlap() in drivers/of/of_reserved_mem.c).
                return False
            if (ram[0] or reserved[0]) and (ram[1] or reserved[1]):
                return True  # /reserved-memory is a part of /memory
            # A device may live in RAM that is reserved for it: framebuffer@... in
            # /chosen, sram@7f50e00 in amlogic-c3.dtsi.
            return self._is_reserved_for_use(b if ram[0] or reserved[0] else a)
        for outer, inner in ((a, b), (b, a)):
            if _is_ancestor(outer, inner) and _inside(inner, outer):
                return True  # part of its parent: syscon, simple-mfd, sram
        # The reg of a simple-bus is the window that its ranges map; no driver
        # claims it.  ethernet@c9410000 in meson-gx.dtsi has registers in
        # bus@c8834000, usb@32f10108 in imx8mp.dtsi is in bus@32c00000.
        if any("simple-bus" in iter_compatibles(r.node) for r in (a, b)):
            return True
        same_primary = a.base == b.base and not a.index and not b.index
        if same_primary:
            return False  # two nodes for one block, whatever they are
        for x, other in ((a, b), (b, a)):
            # A syscon is a register area that several drivers use (binding
            # mfd/syscon-common.yaml): syscon@fd58a000 and syscon@fd58c000 in
            # rk3588-base.dtsi, or the hhi window of vpu@d0100000 in
            # meson-gx.dtsi, which is mapped with "it may be a shared register
            # zone" (drivers/gpu/drm/meson/meson_drv.c).
            if _is_syscon(x) and (_is_syscon(other) or other.index or other.size < _REGISTER_SLICE):
                return True
            # An extra window in a block the device refers to: cx_mem of
            # gpu@3d00000 is in its qcom,gmu (hamoa.dtsi).
            if x.index and refers_to(self.soc, x.node, other.node):
                return True
        for inner, outer in ((a, b), (b, a)):
            if not _inside(inner, outer):
                continue
            # A few registers of a block, described by a node of their own if it
            # provides clocks or the like (clk@1c20164 in sun7i-a20.dtsi) or given to
            # another device as an extra window (sata-ecc in fsl-lx2160a.dtsi).
            if inner.size < _REGISTER_SLICE and (inner.index or _is_provider(inner.node)):
                return True
            # Not even that, one register: console@8340020 has 2 bytes of
            # fsl-mc@80c000000 (fsl-ls208xa.dtsi).
            if inner.size <= 8:
                return True
            # The block uses a part of itself that has its own node: gmu@506a000
            # has clocks = <&gpucc>, and clock-controller@5090000 lies in it
            # (sc7180.dtsi); gmu@596a000 names clock-controller@5990000 in
            # power-domains (agatti.dtsi); mdio@1c0b080 in ethernet@1c0b000
            # (sun4i-a10.dtsi).
            if refers_to(self.soc, outer.node, inner.node, _OWN_PARTS):
                return True
            if _is_clock_controller(inner.node):
                # Frequency hopping, a part of the PLL controller around it:
                # clock-controller@10209f00 in syscon@10209000 (mt6795.dtsi).
                if _is_syscon(outer) and _is_clock_controller(outer.node):
                    return True
                # An extra window that begins with the clock controller of the block:
                # "cfg" of scp@10500000 and clock-controller@10720000 (mt8195.dtsi).
                if outer.index and outer.base == inner.base and outer.size > inner.size:
                    return True
            # An extra window that is named after the block it covers:
            # qfprom_physical of hdmi-tx@9a0000 has qfprom@74000 (msm8996.dtsi).
            if outer.index and _names_window(outer, inner):
                return True
        return False


def _is_clock_controller(node: IRNode) -> bool:
    return "#clock-cells" in node.properties or node.name.partition("@")[0] == "clock-controller"


def _is_provider(node: IRNode) -> bool:
    """Clock, reset and interrupt controllers, and mailbox@404 inside the hhi
    window of vpu@d0100000 (meson-gx.dtsi).

    Not PWM, IOMMU or PHY nodes: they are peripherals of their own, although
    e.g. pwm@ff420010 has just 16 bytes (rk3399-base.dtsi).
    """
    return any(name in node.properties for name in (
        "#clock-cells", "#reset-cells", "#interrupt-cells", "#mbox-cells"))


def _names_window(window: MemRegion, block: MemRegion) -> bool:
    return block.node_name.partition("@")[0] in _reg_name(window).split("_")


def _is_flash_window(r: MemRegion) -> bool:
    """An extra window that maps a memory behind the controller, as large as a bus lets through.

    The 4 GiB at 0x500000000 of spi@fc40000 (k3-am62-main.dtsi) are an entry of their own in
    the ranges of bus@f0000 (k3-am62.dtsi, "FSS0 DAT3").  An address decoder has its
    window at a multiple of its size, which a typing error in the size hardly keeps.
    """
    if not r.index or r.base % r.size:
        return False
    space, address, size = _bus_regions(r.node)[r.index]
    bus = r.node.parent
    while bus.parent is not None:
        if isinstance(bus.properties.get("ranges"), list):
            return any(entry == space and start <= address and address + size <= start + length
                       for entry, start, length in _child_windows(bus, "ranges"))
        bus = bus.parent
    return False


# ── Sweep-line overlap detection ──────────────────────────────────────────────

def detect_overlaps(soc: SoC, regions: List[MemRegion]) -> List[MemIssue]:
    """
    Run a sweep-line pass over sorted regions and return all overlap issues,
    except the overlaps that are part of the design.
    """
    issues: List[MemIssue] = []
    overlaps = _Overlaps(soc, regions)

    # Sort by base address ascending
    sorted_r = sorted(regions, key=lambda r: (r.base, r.end))

    # Sweep: each region is checked against all previously-seen regions whose
    # end address has not yet passed our current base.
    active: List[MemRegion] = []

    for r in sorted_r:
        # Drop regions that ended before our base
        active = [a for a in active if a.end > r.base]

        for a in active:
            # Overlapping: a.base <= r.base < a.end  (since active regions
            # all start <= r.base and end > r.base)
            overlap_start = max(a.base, r.base)
            overlap_end   = min(a.end,  r.end)
            overlap_bytes = overlap_end - overlap_start

            if overlap_bytes <= 0:
                # Zero-byte intersection (e.g. a zero-size region sitting
                # inside another window) is not a real overlap.
                continue
            if overlaps.by_design(a, r):
                continue

            if a.base == r.base and a.size == r.size:
                severity = "FATAL"
                rule_id  = "MM-001"
                desc = (
                    f"Identical window: {a.node_path} and {r.node_path} claim "
                    f"[0x{a.base:08X} – 0x{a.end - 1:08X}]"
                )
                sug = "One of these nodes is a duplicate or misconfigured alias."
            elif overlap_bytes == r.size or overlap_bytes == a.size:
                # Containment in either direction: the smaller window sits
                # entirely inside the larger one.
                inner, outer = (r, a) if overlap_bytes == r.size else (a, r)
                severity = "FATAL"
                rule_id  = "MM-002"
                desc = (
                    f"Full containment: {inner.node_path} "
                    f"[0x{inner.base:08X}+0x{inner.size:X}] "
                    f"sits entirely inside {outer.node_path} "
                    f"[0x{outer.base:08X}+0x{outer.size:X}]"
                )
                sug = "Verify the base address of the inner and the size of the outer window."
            else:
                severity = "ERROR"
                rule_id  = "MM-003"
                desc = (
                    f"Partial overlap of 0x{overlap_bytes:X} bytes: "
                    f"{a.node_path} [0x{a.base:08X}–0x{a.end - 1:08X}] ∩ "
                    f"{r.node_path} [0x{r.base:08X}–0x{r.end - 1:08X}]"
                )
                sug = (
                    "Check the base addresses and size cells. The second driver that "
                    "requests its window gets -EBUSY."
                )

            issues.append(MemIssue(
                severity=severity,
                rule_id=rule_id,
                node_a=a,
                node_b=r,
                description=desc,
                suggestion=sug,
            ))

        active.append(r)

    return _merge_ram_issues(issues)


def windows_in_dtsi(soc: SoC) -> List[Dict[str, Any]]:
    """Windows that a SoC .dtsi gives to two nodes under one reg-name, or twice to one node.

    For scripts/gen_soc_data.py.  A board that copies a window looks the same, so this has
    to be known per SoC: "hd" of hdmi@7ef00700 and hdmi@7ef05700 (bcm2711.dtsi; "This is
    shared between both HDMI controllers" in drivers/gpu/drm/vc4/vc4_hdmi.c), and the
    first two windows of clock@70110000 ("DFLL control" and "I2C output control" in
    tegra210.dtsi).  Disabled nodes count: a board may enable them.  Not pcie@1c08000 and
    pcie-ep@1c08000 (sm8450.dtsi): with the same first window they are one block, of which
    a board can enable one node.
    """
    report = _scan(soc)
    overlaps = _Overlaps(soc, report.regions)
    overlaps.in_dtsi = set()
    same: Dict[Tuple[int, int], List[MemRegion]] = {}
    first: Dict[str, int] = {}
    for region in report.regions + report.disabled:
        same.setdefault((region.base, region.size), []).append(region)
        if not region.index:
            first[region.node_path] = region.base
    rows = []
    for (base, size), regions in sorted(same.items()):
        for i, a in enumerate(regions):
            for b in regions[i + 1:]:
                if size and (a.node is b.node or (
                        a.index and b.index and _reg_name(a) == _reg_name(b) != ""
                        and first.get(a.node_path) != first.get(b.node_path))) and (
                        not overlaps.by_design(a, b)):
                    rows.append({"base": base, "size": size,
                                 "nodes": sorted({a.node_path, b.node_path})})
    return rows


def _reg_name(region: MemRegion) -> str:
    names = _flatten(region.node.properties.get("reg-names", []))
    return str(names[region.index]) if region.index < len(names) else ""


def _merge_ram_issues(issues: List[MemIssue]) -> List[MemIssue]:
    """One finding instead of one per device if RAM reaches into the registers.

    memory@0 { reg = <0 0x40000000>; } in bcm2837-rpi-3-b.dts covers all 30 register
    windows from 0x3f000000.
    """
    merged: List[MemIssue] = []
    first: Dict[Tuple[str, int], MemIssue] = {}
    others: Dict[Tuple[str, int], List[str]] = {}
    for issue in issues:  # in the order of the addresses
        ram, inner = issue.node_a, issue.node_b
        if issue.rule_id != "MM-002" or inner is None or not _is_ram(ram) or (
                _is_ram(inner) or _is_reserved(inner) or not _inside(inner, ram)):
            merged.append(issue)
            continue
        key = ram.node_path, ram.index
        if key in first:
            others.setdefault(key, []).append(f"{inner.node_name} (0x{inner.base:X})")
        else:
            first[key] = issue
            merged.append(issue)
    for key, names in others.items():
        issue = first[key]
        issue.description += (f", and so do {len(names)} more windows: "
                              + ", ".join(names[:4]) + (", ..." if len(names) > 4 else ""))
        issue.suggestion = (
            "Correct the size of the memory node, or the addresses of these devices: RAM must "
            "not cover registers. If the boot loader fills in the size, write 0.")
    return merged


def detect_single_node_problems(regions: List[MemRegion]) -> List[MemIssue]:
    """Detect zero-size and suspiciously large single-node issues."""
    issues: List[MemIssue] = []
    # wifi@17a10040 in kodiak.dtsi has reg = <0 0x17a10040 0 0x0>: not a window
    # but the address it writes its MSIs to (binding net/wireless/qcom,ath11k.yaml,
    # ath11k_ahb_setup_msi_resources()).  It is GICA_SETSPI_NSR, offset 0x40 in
    # the 64 KiB frame that follows GICD, which has the same register.
    msi_addresses = {r.base + offset for r in regions
                     if not r.index and "arm,gic-v3" in iter_compatibles(r.node)
                     for offset in (0x40, 0x10040)}
    for r in regions:
        if _is_ram(r):
            continue  # any size; often 0, which the boot loader fills in
        if r.size == 0 and r.base in msi_addresses:
            continue
        if r.size == 0:
            issues.append(MemIssue(
                severity="WARNING",
                rule_id="MM-004",
                node_a=r, node_b=None,
                description=(
                    f"Zero-size region at 0x{r.base:08X} in {r.node_path}"
                ),
                suggestion=(
                    "reg size cell is 0 — copy-paste error or placeholder? "
                    "A driver cannot ioremap this window; it can only use the address."
                ),
            ))
        elif r.size > _MAX_PLAUSIBLE_SIZE and not _is_reserved(r) and not _is_flash_window(r):
            # Reserved RAM has no such limit: harq-buffer@800000000 in
            # qdu1000-idp.dts has 2 GiB.
            issues.append(MemIssue(
                severity="WARNING",
                rule_id="MM-005",
                node_a=r, node_b=None,
                description=(
                    f"Suspiciously large region: {r.node_path} "
                    f"claims 0x{r.size:X} bytes "
                    f"(>= {_MAX_PLAUSIBLE_SIZE // 0x100_000} MiB)"
                ),
                suggestion=(
                    "Verify the size cell — a missing trailing zero turns "
                    "0x10000 (64 KiB) into 0x100000 (1 MiB), and so on."
                ),
            ))
    return issues


def _is_for_unknown_driver(issue: MemIssue) -> bool:
    """True for a finding in a vendor kernel's tree on a block that mainline does not have.

    Its driver may well expect the window: npu@fdab0000 has iommu@fdab9000 inside and
    /clocks has several nodes for one register in Rockchip's 6.1 rk3588s.dtsi, and
    /dvb-demux covers most of the registers in Amlogic's 5.4 kernel.  On 249 boards
    of eight such kernels 8,798 of 8,904 findings were on such blocks.
    No driver makes up for RAM over registers or for a window outside the bus.
    """
    regions = [r for r in (issue.node_a, issue.node_b) if r is not None]
    return (issue.rule_id != "MM-007" and not any(_is_ram(r) for r in regions)
            and any(has_unknown_driver(r.node) for r in regions))


# ── Main entry point ──────────────────────────────────────────────────────────

def check_memory(soc: SoC) -> MemMapReport:
    """
    Full memory map audit: build regions, run overlap + sanity checks,
    return a MemMapReport.
    """
    report = _scan(soc)

    report.issues += (
        detect_overlaps(soc, report.regions)
        + detect_single_node_problems(report.regions)
    )
    if is_vendor_tree(soc):
        kept = [issue for issue in report.issues if not _is_for_unknown_driver(issue)]
        report.unknown = len(report.issues) - len(kept)
        report.issues = kept

    # Sort: FATAL → ERROR → WARNING
    _order = {"FATAL": 0, "ERROR": 1, "WARNING": 2, "INFO": 3}
    report.issues.sort(key=lambda i: _order.get(i.severity, 9))

    report.fatal_count   = sum(1 for i in report.issues if i.severity == "FATAL")
    report.error_count   = sum(1 for i in report.issues if i.severity == "ERROR")
    report.warning_count = sum(1 for i in report.issues if i.severity == "WARNING")
    return report


# ── Renderer ──────────────────────────────────────────────────────────────────

_COLOR = {
    "FATAL":   "\033[1;35m",  # bold magenta
    "ERROR":   "\033[1;31m",  # bold red
    "WARNING": "\033[1;33m",  # bold yellow
    "INFO":    "\033[1;36m",  # bold cyan
    "RESET":   "\033[0m",
    "BOLD":    "\033[1m",
    "DIM":     "\033[2m",
    "GREEN":   "\033[1;32m",
}


def render_memmap_report(report: MemMapReport, use_color: bool = True) -> str:
    C = _COLOR if use_color else {k: "" for k in _COLOR}
    lines: List[str] = []

    banner = "SOCC MEMORY MAP OVERLAP SCANNER"
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    lines.append(f"{C['BOLD']}{banner}{C['RESET']}")
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    lines.append(
        f"  Regions scanned : {C['BOLD']}{len(report.regions)}{C['RESET']}"
    )
    lines.append(
        f"  Not compared    : {len(report.disabled)} of disabled nodes, "
        f"{report.unmapped} without a CPU address (I2C, partitions, ...)"
    )
    lines.append(
        f"  Issues found    : "
        f"{C['FATAL']}{report.fatal_count} FATAL{C['RESET']}  "
        f"{C['ERROR']}{report.error_count} ERROR{C['RESET']}  "
        f"{C['WARNING']}{report.warning_count} WARNING{C['RESET']}"
    )
    if report.unknown:
        lines.append(
            f"  Left out        : {report.unknown} on blocks of a vendor kernel that mainline does "
            f"not have; socc cannot tell if their drivers expect it"
        )
    for path in report.undecoded:
        lines.append(
            f"  {C['WARNING']}Not decoded{C['RESET']}     : {path}: "
            f"reg does not fit #address-cells and #size-cells of the parent"
        )
    lines.append("")

    if not report.issues and not report.undecoded and not report.regions:
        lines.append("No enabled node has a window at a CPU address; nothing was compared.")
    elif not report.issues and not report.undecoded:
        lines.append(f"{C['GREEN']}[✓] No memory map conflicts detected.{C['RESET']}")
    else:
        for issue in report.issues:
            sc = C.get(issue.severity, "")
            lines.append(
                f"{sc}[{issue.severity}] {issue.rule_id}{C['RESET']} "
                f"{issue.description}"
            )
            if issue.node_b:
                lines.append(
                    f"  {C['DIM']}Node A: {issue.node_a.node_path}"
                    f"  [0x{issue.node_a.base:08X} – 0x{issue.node_a.end - 1:08X}]"
                    f"  size=0x{issue.node_a.size:X}{C['RESET']}"
                )
                lines.append(
                    f"  {C['DIM']}Node B: {issue.node_b.node_path}"
                    f"  [0x{issue.node_b.base:08X} – 0x{issue.node_b.end - 1:08X}]"
                    f"  size=0x{issue.node_b.size:X}{C['RESET']}"
                )
            else:
                lines.append(
                    f"  {C['DIM']}{issue.node_a.node_path}"
                    f"  base=0x{issue.node_a.base:08X}"
                    f"  size=0x{issue.node_a.size:X}{C['RESET']}"
                )
            lines.append(f"  {C['DIM']}→ {issue.suggestion}{C['RESET']}")
            lines.append("")

    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    status = (
        f"{C['GREEN']}PASS{C['RESET']}" if report.pass_result
        else f"{C['FATAL']}FAIL{C['RESET']}"
    )
    lines.append(f"  Result: {status}")
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    return "\n".join(lines)
