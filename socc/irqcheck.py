"""
IRQ Collision & Routing Checker
=================================

Resolves the interrupts of every enabled node to a line of an interrupt
controller, the way the DT specification does (inherited ``interrupt-parent``,
``interrupts-extended``, ``interrupt-map``), and reports:

  1. **IRQ Collision (IRQ-C01)**
     Two or more enabled nodes claim the same line although nothing in the
     device tree says that they share it.  One of them gets ``-EBUSY`` or the
     interrupts of the other.  Lines that are shared by design are listed in
     ``IRQReport.shared`` with the reason.  CRITICAL, but a WARNING for external
     chips on one edge-triggered pin, which some boards do on purpose.

  2. **Reserved PPI (IRQ-C02)**
     A node that is not a per-CPU device of the architecture (timer, PMU, GIC)
     claims a private interrupt that belongs to those.

  3. **Interrupt Parent Mismatch (IRQ-C03)**
     The interrupt controller of a node does not exist or is disabled.

  4. **Interrupt Cells (IRQ-C04)**
     The interrupt controller has no ``#interrupt-cells`` (WARNING), or the
     length of ``interrupts`` is not a multiple of it (ERROR).

Every interrupt controller is a domain of its own: pin 7 of gpio1 is neither
pin 7 of gpio2 nor SPI 7.

GIC interrupt encoding: ``interrupts = <type  number  flags  [partition]>``
  type  0 = SPI (Shared Peripheral Interrupt, base 32)
  type  1 = PPI (Private Peripheral Interrupt, base 16), one per CPU
  number  = hardware interrupt number within type
  flags   = trigger type (bit field), for a GICv2 PPI also the CPU mask
  partition = phandle of the CPUs a GICv3 PPI is for

CLI:
  socc analyze irq board.dts
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple

from socc.dt import alias_index
from socc.memmap import cpu_regions, refers_to
from socc.model import SoC, IRNode
from socc.model.soc import _flatten
from socc.rules._mainline import mainline_data
from socc.rules._vendor_tree import has_unknown_driver, is_vendor_tree
from socc.rules.base import iter_compatibles
from socc.rules.common.interrupt_rules import _share_by_design
from socc.rules.common.reg_rules import _cell_count


# ── Data classes ──────────────────────────────────────────────────────────────

GIC_SPI = 0   # Shared Peripheral Interrupt
GIC_PPI = 1   # Private Peripheral Interrupt
_GIC_TYPES = {0: "SPI", 1: "PPI", 2: "ESPI", 3: "EPPI"}

# PPIs that a device outside the CPU has no business with.  PPIs 7-12 are not
# checked: PMU, GIC maintenance, virtual and hypervisor timers.
_RESERVED_PPI: Set[int] = {0, 1, 2, 3, 4, 5, 6, 13, 14, 15}


def _is_per_cpu_device(node: IRNode) -> bool:
    """The devices that PPIs exist for: architectural timer, PMU and the GIC.

    sc7180.dtsi has the timer on PPIs 0 to 3 and "arm,armv8-pmuv3" on PPI 5.
    """
    return _is_gic(node) or any(c.startswith("arm,") and c.endswith(("-timer", "-pmu", "-pmuv3"))
                                for c in iter_compatibles(node))


@dataclass
class IRQClaim:
    node_name: str
    node_path: str
    irq_type:  int     # GIC_SPI or GIC_PPI
    irq_num:   int
    flags:     int
    global_irq: int    # SPI → 32+num, PPI → 16+num
    node:      Optional[IRNode] = field(default=None, repr=False)
    repeated:  bool = False  # the node lists the line more than once


@dataclass
class IRQIssue:
    severity:    str   # "CRITICAL" | "ERROR" | "WARNING"
    rule_id:     str   # "IRQ-C01" …
    description: str
    suggestion:  str
    nodes:       List[Tuple[str, str]]   # [(name, path), ...]
    irq_key:     str   # human-readable "GIC SPI 45"


@dataclass
class SharedLine:
    """A line that several enabled nodes claim by design, or that socc cannot judge."""
    irq_key: str
    reason:  str
    nodes:   List[Tuple[str, str]]   # [(name, path), ...]
    judged:  bool = True             # False: see _unknown_driver()


@dataclass
class IRQReport:
    issues:       List[IRQIssue] = field(default_factory=list)
    total_claims: int = 0
    unique_lines: int = 0
    shared:       List[SharedLine] = field(default_factory=list)

    @property
    def pass_result(self) -> bool:
        return not any(i.severity in ("CRITICAL", "ERROR") for i in self.issues)

    @property
    def critical_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "CRITICAL")


# ── Interrupt property parser ─────────────────────────────────────────────────

@dataclass
class _Line:
    """One interrupt specifier, resolved to its controller."""
    controller: Optional[IRNode]  # None: the tree does not contain it
    cells:      List[Any]         # int, or "&label" for a PPI partition


def _is_gic(node: Optional[IRNode]) -> bool:
    # "arm,gic-v3", "arm,cortex-a15-gic", "qcom,msm-qgic2"
    return node is not None and any("gic" in c.split(",")[-1] for c in iter_compatibles(node))


def _split(cells: List[Any], size: int) -> List[List[Any]]:
    return [cells[i:i + size] for i in range(0, len(cells), size)]


def _map_entries(soc: SoC, nexus: IRNode, n_irq: int) -> List[Tuple[List[Any], _Line]]:
    """``interrupt-map`` of a nexus node (DT specification 2.4.3) as (child
    address and interrupt, line it leads to)."""
    cells = nexus.properties.get("interrupt-map")
    # A node that is a controller as well keeps its interrupts: the map of
    # interrupt-controller@14 in fsl-ls1088a.dtsi is for its own driver
    # (of_irq_imap_abusers[] in drivers/of/irq.c).
    if not isinstance(cells, list) or "interrupt-controller" in nexus.properties:
        return []
    cells = _flatten(cells)
    n_child = _cell_count(nexus, "#address-cells", 0) + n_irq
    entries = []
    i = 0
    while i + n_child < len(cells):
        parent = soc.resolve(cells[i + n_child])
        if parent is None:
            break  # the rest cannot be split
        start = i + n_child + 1 + _cell_count(parent, "#address-cells", 0)
        end = start + _cell_count(parent, "#interrupt-cells", 0)
        entries.append((cells[i:i + n_child], _Line(parent, cells[start:end])))
        i = end
    return entries


def _through_map(soc: SoC, node: IRNode, line: _Line) -> _Line:
    """Follow the INTx of a PCI device through its host bridge."""
    nexus = line.controller
    if nexus is None or "interrupt-map" not in nexus.properties:
        return line
    n_addr = _cell_count(nexus, "#address-cells", 0)
    unit = _flatten(node.properties.get("reg", []))[:n_addr]
    key = unit + [0] * (n_addr - len(unit)) + line.cells
    mask = _flatten(nexus.properties.get("interrupt-map-mask", [0xFFFFFFFF] * len(key)))
    for child, target in _map_entries(soc, nexus, len(line.cells)):
        if all(type(c) is int for c in key + child + mask) and all(
                k & m == c & m for k, c, m in zip(key, child, mask)):
            return target
    return line


def _interrupt_lines(soc: SoC, node: IRNode) -> List[_Line]:
    """All interrupts of *node*; without those that cannot be decoded."""
    if "interrupts-extended" in node.properties:  # it takes precedence
        lines = [_Line(target, args) for _, target, args in soc.phandle_args(
            node.properties["interrupts-extended"], "#interrupt-cells") if target is not None]
    elif "interrupts" in node.properties:
        cells = _flatten(node.properties["interrupts"])
        controller = soc.interrupt_parent(node)
        if controller is None:
            # A fragment without the controller: the cells are read as GIC cells.
            size = 1 if len(cells) < 3 else 4 if len(cells) % 3 and not len(cells) % 4 else 3
        else:
            size = _cell_count(controller, "#interrupt-cells", 0)
            if not size or len(cells) % size:
                return []  # reported as IRQ-C04
        lines = [_Line(controller, spec) for spec in _split(cells, size)]
    else:
        lines = []
    # The host bridge requests the lines its INTx go to.
    lines += [line for _, line in _map_entries(
        soc, node, _cell_count(node, "#interrupt-cells", 0))]
    lines = [_through_map(soc, node, line) for line in lines]
    return [line for line in lines
            if line.cells and all(type(c) is int for c in line.cells[:3])
            and not (_is_gic(line.controller) and len(line.cells) > 2
                     and line.cells[0] not in _GIC_TYPES)]


# Two cells that are the bank and the number in it, without flags: serial@7e201000 with
# <2 25> and i2c@7e804000 with <2 21> in bcm2835-common.dtsi (binding
# interrupt-controller/brcm,bcm2835-armctrl-ic.yaml, armctrl_xlate() in
# drivers/irqchip/irq-bcm2835.c).
_BANK_AND_NUMBER = {"brcm,bcm2835-armctrl-ic", "brcm,bcm2836-armctrl-ic"}


def _has_banks(controller: Optional[IRNode]) -> bool:
    return controller is not None and bool(_BANK_AND_NUMBER & set(iter_compatibles(controller)))


def _line_key(soc: SoC, node: IRNode, line: _Line) -> Tuple:
    """Identity of a line: (domain, type, number, partition or bank)."""
    cells, controller = line.cells, line.controller
    if controller is None:
        parent = _flatten(node.properties.get("interrupt-parent", ""))
        domain = str(parent[0]).lstrip("&") if parent else ""
        gic_format = cells[0] in _GIC_TYPES
    else:
        domain = controller.path
        gic_format = _is_gic(controller)
    if len(cells) == 1:
        return domain, None, cells[0], None
    if gic_format and len(cells) >= 3:
        partition = None
        if _is_per_cpu(cells[0]):
            if len(cells) > 3 and cells[3] != 0:
                target = soc.resolve(cells[3])
                partition = target.path if target is not None else cells[3]
        return domain, cells[0], cells[1], partition
    if _has_banks(controller):
        return domain, None, tuple(cells), None
    return domain, None, tuple(cells[:-1]) if len(cells) > 2 else cells[0], None


def _is_per_cpu(irq_type: Optional[int]) -> bool:
    return irq_type in (GIC_PPI, 3)  # 3 is GIC_EPPI


def _describe(soc: SoC, key: Tuple) -> str:
    domain, irq_type, number, partition = key
    if irq_type is not None:
        kind = _GIC_TYPES[irq_type]
        return f"GIC {kind} IRQ {number}" + (f" ({partition})" if partition else "")
    if not domain:
        return f"IRQ {number}"
    label = next((name for name, path in soc.labels.items() if path == domain), domain)
    if isinstance(number, tuple):
        number = "/".join(str(n) for n in number)
    return f"{label} IRQ {number}"


# ── Lines that are shared by design ───────────────────────────────────────────
#
# Each criterion is a statement of the device tree itself.  The files named are
# the mainline (v7.4) sources that need it.

_LEVEL_HIGH, _LEVEL_LOW = 4, 8
_SYSTEMATIC = "all instances of this device share their lines"


def _off_soc(node: IRNode) -> bool:
    """True for a chip on I2C, SPI, MDIO, ..., or a node inside such a chip."""
    current: Optional[IRNode] = node
    while current is not None and current.parent is not None:
        if ("reg" in current.properties and current.parent.path != "/cpus"
                and _cell_count(current.parent, "#size-cells", 1) == 0):
            return True
        current = current.parent
    return False


def _blocks(node: IRNode) -> Set[int]:
    """The 1 KiB blocks that the windows of *node* start in.

    Closer than any two peripherals: serial@1c28000 and serial@1c28400 in
    sun50i-a64.dtsi are 1 KiB apart.
    """
    return {region[0] >> 10 for region in cpu_regions(node) if region is not None and region[1]}


def _dtsi_line(key: Tuple) -> str:
    """Identity of a line that does not depend on labels."""
    domain, irq_type, number, partition = key
    numbers = number if isinstance(number, tuple) else (number,)
    return " ".join(str(part) for part in (domain, irq_type, *numbers, partition) if part is not None)


def _same_device(a: IRNode, b: IRNode) -> bool:
    return iter_compatibles(a)[:1] == iter_compatibles(b)[:1] != []


class _Sharing:
    """Explains why two nodes share a line."""

    def __init__(self, soc: SoC):
        self.soc = soc
        self._systematic: Dict[Tuple[str, str], bool] = {}
        # Pairs that the mainline .dtsi of the SoC puts on one line, and whether
        # that looks like a mistake there; generated by scripts/gen_soc_data.py.
        self._in_dtsi: Dict[Tuple[str, FrozenSet[str]], bool] = {
            (row["line"], frozenset(pair)): row.get("suspect", False)
            for row in mainline_data(soc.name).get("shared_interrupts", [])
            for pair in row["nodes"]}
        # Those pairs are all there are.  Rockchip has no data, as no line of an
        # rk*.dtsi needs an entry (see IRQ-501).
        self.dtsi_is_known = bool(mainline_data(soc.name)) or soc.is_built_on("rockchip")

    def reason(self, a: IRQClaim, b: IRQClaim, key: Tuple,
               claims: List[IRQClaim]) -> Optional[str]:
        if _is_per_cpu(key[1]):
            return self._other_cpus(a, b)
        x, y = a.node, b.node
        if _share_by_design(self.soc, x, y):
            # vop@27d00000 and iommu@27d07e00 (rk3576.dtsi), or a PCIe port and
            # its legacy-interrupt-controller (rk3588-base.dtsi)
            return "a device and its child" if x.parent is y or y.parent is x else (
                "a device and its IOMMU")
        if x.path.startswith(y.path + "/") or y.path.startswith(x.path + "/"):
            return "a PCI host and a device behind it"
        if not self.dtsi_is_known and (self._linked(x, y) or self._linked(y, x)):
            # display-backend@1e60000 is joined to its frontend by the graph (sun7i-a20.dtsi)
            return "one device names the other as its timer or video neighbour"
        if self._parts_of_one_device(x, y):
            return "parts of one device"
        if _off_soc(x) and _off_soc(y):
            return None if self.wrong_pin(a, b, key) else self._wired_or(a, b)
        if _blocks(x) & _blocks(y):
            # timer@1c20c00, watchdog@1c20c90 and rtc@1c20d00 in sun7i-a20.dtsi,
            # serial@21c0500 and serial@21c0600 in fsl-ls1028a.dtsi
            return "registers in the same 1 KiB block"
        if key[2] == 0 and _same_device(x, y) and a.repeated and b.repeated:
            # `<GIC_SPI 0 ...>, /* unused */` for many channels of
            # dma-controller@591f0000 and @599f0000 (imx8-ss-audio.dtsi)
            return "a filler for unused channels"
        if self._is_systematic(x, y, key[0], claims):
            return _SYSTEMATIC
        if self.suspect_in_dtsi(a, b, key) is False:
            return "the mainline .dtsi of the SoC puts both on this line"
        return None

    def suspect_in_dtsi(self, a: IRQClaim, b: IRQClaim, key: Tuple) -> Optional[bool]:
        """None if the pair does not share the line in the .dtsi."""
        return self._in_dtsi.get((_dtsi_line(key), frozenset((a.node_path, b.node_path))))

    def _other_cpus(self, a: IRQClaim, b: IRQClaim) -> Optional[str]:
        """PPIs are banked: the same number on another CPU is another line."""
        masks = a.flags >> 8 & 0xFF, b.flags >> 8 & 0xFF  # GIC_CPU_MASK_RAW
        if all(masks) and not masks[0] & masks[1]:
            return "private interrupts of different CPUs"
        # pmu-a55 and pmu-a78 in kodiak.dtsi: a CPU is one of the two.
        cores = [{c for c in iter_compatibles(claim.node) if c.endswith("-pmu")}
                 for claim in (a, b)]
        if all(cores) and not cores[0] & cores[1]:
            return "private interrupts of different CPUs"
        return None

    def _linked(self, a: IRNode, b: IRNode) -> bool:
        # ptimer-handle: fman@1a00000 and ptp-timer@1afe000 (fsl-ls1043a.dtsi)
        return refers_to(self.soc, a, b, {
            "remote-endpoint": None, "ptimer-handle": None})

    @staticmethod
    def _parts_of_one_device(a: IRNode, b: IRNode) -> bool:
        """Children of a device, as opposed to devices on a bus.

        pwrkey and rtc of the syscon bbnsm@44440000 (imx91_93_common.dtsi),
        the functions of sl28cpld@4a on I2C (fsl-ls1028a-kontron-sl28.dts), the
        contexts of iommu@1ef0000 (msm8916.dtsi).  Not the controllers inside a
        wrapper such as geniqup@9c0000 (sm8450.dtsi): i2c@994000 and
        serial@99c000 have a line each.
        """
        parent = a.parent
        if parent is None or parent is not b.parent or "reg" not in parent.properties:
            return False
        compatibles = iter_compatibles(parent)
        if not compatibles or "simple-bus" in compatibles:
            return False
        if "syscon" in compatibles or "simple-mfd" in compatibles or _off_soc(parent):
            return True
        return "#iommu-cells" in parent.properties

    def wrong_pin(self, a: IRQClaim, b: IRQClaim, key: Tuple) -> Optional[IRQClaim]:
        """The one of two chips whose pinctrl group is for another pin than its interrupt.

        On Rockchip a group names its pads as numbers.  hym8563 of
        rk3588-rock-5b-5bp-5t.dtsi has <&gpio0 RK_PB0 ...> as interrupt and in
        hym8563_int; a chip that got the interrupt of its neighbour in a copy still
        has its own group.  Chips that share a pin have it in both groups, or the
        second one has none.
        """
        controller = self.soc.nodes.get(key[0])
        if controller is None or "rockchip,gpio-bank" not in iter_compatibles(controller):
            return None
        bank = alias_index(self.soc, controller, "gpio")
        if bank is None:
            return None
        pads = [self._gpio_pads(claim.node) for claim in (a, b)]
        for claim, own, other in ((a, *pads), (b, *pads[::-1])):
            if own and (bank, key[2]) not in own and (bank, key[2]) in other:
                return claim
        return None

    def _gpio_pads(self, node: IRNode) -> Set[Tuple[int, int]]:
        """(bank, pin) that pinctrl-0 of *node* selects as GPIO (function 0)."""
        pads: Set[Tuple[int, int]] = set()
        for _, group, _ in self.soc.phandle_args(node.properties.get("pinctrl-0", []), None):
            if group is not None:
                cells = _flatten(group.properties.get("rockchip,pins", []))
                pads |= {(bank, pin) for bank, pin, function in zip(
                    cells[0::4], cells[1::4], cells[2::4]) if function == 0}
        return pads

    @staticmethod
    def _wired_or(a: IRQClaim, b: IRQClaim) -> Optional[str]:
        """Open-drain outputs of external chips on one pin.

        Works for active-low level interrupts, and the kernel shares a line only
        if all users want the same trigger (__setup_irq() in kernel/irq/manage.c):
        the two rk806 in rk3588-evb1-v10.dts, ethernet PHYs, port expanders.
        On an edge-triggered line the edge of the second chip is lost while the
        first one holds the line low.
        """
        if a.flags != b.flags:
            return None
        if a.flags == _LEVEL_LOW:
            return "active-low outputs of external chips, which can be wired together"
        if a.flags == _LEVEL_HIGH and set(iter_compatibles(a.node)) & set(iter_compatibles(b.node)):
            # hid@15 and hid@2c in sdm850-lenovo-yoga-c630.dts, one of which is fitted
            return "alternatives of one external chip"
        return None

    def _is_systematic(self, a: IRNode, b: IRNode, domain: str, claims: List[IRQClaim]) -> bool:
        """True if the SoC gives no instance of this device a line of its own.

        gpio@2300000 to gpio@2330000 in fsl-ls1088a.dtsi have two lines for four
        controllers.  In contrast, imx8mp.dtsi has five timers with their own
        line and a sixth, timer@306e0000, with that of another (SPI 51; NXP's
        MIMX8ML8_cm7.h says GPT6_IRQn = 46).  Two instances are not enough to
        tell a pattern from a typing error; three on one line are, like the
        eleven "arm,smmu-v3-pmcg" on SPI 323 in imx95.dtsi.
        """
        if not _same_device(a, b):
            return False
        if sum(_same_device(a, claim.node) for claim in claims) > 2:
            return True
        name = iter_compatibles(a)[0]
        return self._instances_share(name, domain)

    def is_exception(self, a: IRNode, b: IRNode) -> bool:
        """True if *a* and *b* are one device and a third instance exists."""
        return _same_device(a, b) and sum(
            _same_device(a, node) and bool(_interrupt_lines(self.soc, node))
            for node in self.soc.nodes.values()) > 2

    def _instances_share(self, name: str, domain: str) -> bool:
        cached = self._systematic.get((name, domain))
        if cached is None:
            # Disabled instances describe the SoC as well.
            lines = [{_line_key(self.soc, node, line) for line in _interrupt_lines(self.soc, node)}
                     for node in self.soc.nodes.values()
                     if next(iter(iter_compatibles(node)), None) == name]
            lines = [own for own in lines if own]
            cached = len(lines) > 2 and all(
                any(own & other for j, other in enumerate(lines) if j != i)
                for i, own in enumerate(lines))
            self._systematic[name, domain] = cached
        return cached


def _block_pair(a: IRQClaim, b: IRQClaim) -> FrozenSet[FrozenSet[int]]:
    return frozenset(frozenset(_blocks(claim.node)) for claim in (a, b))


def shared_in_dtsi(soc: SoC) -> List[Dict[str, Any]]:
    """Lines that a SoC .dtsi gives to nodes which nothing else relates.

    For scripts/gen_soc_data.py.  Disabled nodes count: a board may enable them.
    ``suspect`` marks a pair of instances of one device whose other instances
    have a line of their own, like gpt5 and gpt6 in imx8mp.dtsi; the generator
    clears it if a second .dtsi has the same.  The other protocols of the same blocks
    are marked too: i2c@898000 and spi@b98000 next to i2c@898000 and i2c@b98000 in
    hamoa.dtsi.  Pairs of a device whose instances all share are listed as well: if a board
    gets the interrupt of i2c@2000000 in fsl-ls1088a.dtsi wrong, i2c@2020000 and
    i2c@2030000 still share theirs.
    """
    sharing = _Sharing(soc)
    sharing.dtsi_is_known = True
    rows = []
    for key, claims in _collect(soc, list(soc.nodes.values()), enabled_only=False).items():
        reasons = [(a, b, sharing.reason(a, b, key, claims))
                   for i, a in enumerate(claims) for b in claims[i + 1:]]
        pairs = [(a, b) for a, b, reason in reasons if reason in (None, _SYSTEMATIC)]
        exceptions = {_block_pair(a, b) for a, b, reason in reasons
                      if reason is None and sharing.is_exception(a.node, b.node)}
        for suspect in (False, True):
            nodes = [[a.node_path, b.node_path] for a, b in pairs
                     if (_block_pair(a, b) in exceptions) == suspect]
            if nodes:
                rows.append({"line": _dtsi_line(key), "nodes": nodes,
                             **({"suspect": True} if suspect else {})})
    return rows


def lines_of_twins(soc: SoC) -> Set[Tuple[str, str]]:
    """(interrupt number, node name without address) for every line that at least two
    nodes of that name have, e.g. ("36", "gpio") in fsl-ls1088a.dtsi.

    For scripts/gen_soc_data.py, which looks there for the sharing of another SoC.
    """
    twins = set()
    for key, claims in _collect(soc, list(soc.nodes.values()), enabled_only=False).items():
        names = [claim.node_name.partition("@")[0] for claim in claims]
        twins |= {(_dtsi_line(key).split()[-1], name) for name in names if names.count(name) > 1}
    return twins


# ── Main analysis ─────────────────────────────────────────────────────────────

def _collect(soc: SoC, nodes: List[IRNode],
             enabled_only: bool = True) -> Dict[Tuple, List[IRQClaim]]:
    """Claims of all enabled nodes per line, one per node and line."""
    claims: Dict[Tuple, List[IRQClaim]] = defaultdict(list)
    for node in nodes:
        if enabled_only and not soc.is_enabled(node):
            continue
        for line in _interrupt_lines(soc, node):
            key = _line_key(soc, node, line)
            own = next((claim for claim in claims[key] if claim.node is node), None)
            if own is not None:
                own.repeated = True  # channels of dma-controller@33000000 in imx8mm.dtsi
                continue
            irq_type, cells = key[1], line.cells
            banks = _has_banks(line.controller)
            number = key[2] if isinstance(key[2], int) else cells[-1 if banks else -2]
            claims[key].append(IRQClaim(
                node_name=node.name, node_path=node.path,
                irq_type=GIC_SPI if irq_type is None else irq_type,
                irq_num=number,
                flags=0 if len(cells) == 1 or banks else cells[2] if irq_type is not None else cells[-1],
                global_irq=(16 if _is_per_cpu(irq_type) else 32) + number,
                node=node))
    return claims


def _routing_issues(soc: SoC, node: IRNode) -> Iterator[IRQIssue]:
    """IRQ-C03 and IRQ-C04 for one enabled node."""
    props = node.properties
    nodes = [(node.name, node.path)]
    controllers: List[IRNode] = []
    for name, cells_name in (("interrupt-parent", None), ("interrupts-extended", "#interrupt-cells")):
        for ref, target, _ in soc.phandle_args(props.get(name, []), cells_name):
            if target is not None:
                if name == "interrupts-extended":
                    controllers.append(target)
                continue
            if soc.is_overlay:
                continue  # the label is in the base tree
            label = SoC.ref_name(ref, None)
            yield IRQIssue(
                severity="ERROR", rule_id="IRQ-C03",
                description=(
                    f"Node '{node.name}' references interrupt controller '&{label}' "
                    f"in {name}, which does not exist in the device tree."
                ),
                suggestion=(
                    f"Ensure '{label}' is defined, or remove the explicit "
                    f"{name} to inherit the controller of the parent node."
                ),
                nodes=nodes, irq_key=f"{name}=&{label}")
    if "interrupts" in props and "interrupts-extended" not in props:
        parent = soc.interrupt_parent(node)
        if parent is not None:
            controllers.append(parent)
    seen: Set[str] = set()
    for controller in controllers:
        if controller.path in seen:
            continue
        seen.add(controller.path)
        if not soc.is_enabled(controller):
            yield IRQIssue(
                severity="ERROR", rule_id="IRQ-C03",
                description=(
                    f"Node '{node.name}' routes interrupts to the disabled "
                    f"interrupt controller '{controller.name}'."
                ),
                suggestion=(
                    f"Enable '{controller.name}' (set status = \"okay\") or "
                    f"route the interrupt to an active controller."
                ),
                nodes=nodes + [(controller.name, controller.path)],
                irq_key=f"interrupt controller {controller.name}")
        size = _cell_count(controller, "#interrupt-cells", 0)
        if not size:
            yield IRQIssue(
                severity="WARNING", rule_id="IRQ-C04",
                description=(
                    f"Interrupt controller '{controller.name}' is used by "
                    f"'{node.name}' but declares no '#interrupt-cells'."
                ),
                suggestion=(
                    f"Add '#interrupt-cells' to '{controller.name}' "
                    f"(3 for standard GIC encoding)."
                ),
                nodes=[(controller.name, controller.path)] + nodes,
                irq_key=f"#interrupt-cells of {controller.name}")
            continue
        if _is_gic(controller):
            # PPIs have the INTIDs 16 to 31 (Arm GIC architecture, IHI 0069); the
            # extended ones of GICv3 are another type, GIC_EPPI
            number = next((line.cells[1] for line in _interrupt_lines(soc, node)
                           if line.controller is controller and len(line.cells) > 2
                           and line.cells[0] == GIC_PPI and line.cells[1] > 15), None)
            if number is not None:
                yield IRQIssue(
                    severity="ERROR", rule_id="IRQ-C04",
                    description=(
                        f"'{node.name}' uses PPI {number} of '{controller.name}', "
                        f"which only has PPIs 0 to 15."
                    ),
                    suggestion="Write GIC_SPI (0) in the first cell if this is a shared interrupt.",
                    nodes=nodes, irq_key=f"GIC PPI IRQ {number}")
        if "interrupts-extended" not in props:
            cells = _flatten(props["interrupts"])
            count = len(cells)
            gic = _is_gic(controller) and size > 2
            wrong = next((spec[0] for spec in _split(cells, size)
                          if str(spec[0]).startswith("&")
                          or gic and spec[0] not in _GIC_TYPES), None)
            if not count % size and wrong is not None:
                # touch@2c in msm8992-msft-lumia-octagon-talkman.dts has
                # interrupts = <&tlmm 96 IRQ_TYPE_EDGE_FALLING>
                yield IRQIssue(
                    severity="ERROR", rule_id="IRQ-C04",
                    description=(
                        f"interrupts of '{node.name}' starts with {wrong}, which is not an "
                        f"interrupt of '{controller.name}'."
                    ),
                    suggestion=(
                        "Use interrupts-extended to name a controller in the property, "
                        "or set interrupt-parent."
                    ),
                    nodes=nodes, irq_key=f"interrupts of {node.name}")
            if count % size:
                yield IRQIssue(
                    severity="ERROR", rule_id="IRQ-C04",
                    description=(
                        f"interrupts of '{node.name}' has {count} cells, but each "
                        f"interrupt of '{controller.name}' needs {size}."
                    ),
                    suggestion="Give every interrupt the number of cells its controller defines.",
                    nodes=nodes, irq_key=f"#interrupt-cells of {controller.name}")


def _chips_on_one_pin(key: str, chips: List[IRQClaim]) -> Tuple[str, str, str]:
    """Severity and what is wrong with external chips on one line, as far as the tree tells."""
    claimed = f"Interrupt {key} is claimed by {len(chips)} external chips"
    triggers = {chip.flags for chip in chips}
    if len(triggers - {0}) > 1:
        # irq_create_fwspec_mapping() in kernel/irq/irqdomain.c: "type mismatch, failed to map"
        return ("CRITICAL",
                f"{claimed} with different trigger types. Linux sets up a line for one type, "
                f"so all but the first chip get no interrupt.",
                "Correct the pin of one chip. If the outputs are wired together, give all of "
                "them the same active-low trigger, IRQ_TYPE_LEVEL_LOW.")
    if triggers <= {1, 2, 3}:
        # __setup_irq() in kernel/irq/manage.c accepts it if all have IRQF_SHARED, which
        # drivers/iio/light/opt3001.c for example does not pass.  The board may mean it:
        # imx8mp-hummingboard-iiot.dts has "IRQ shared between accelerometer, light-sensor
        # and Tamper input".  Not every GPIO controller has level interrupts:
        # gpio_irq_type() in drivers/gpio/gpio-davinci.c (TI K3) refuses them.
        # So this is a warning: the tree does not tell a mistake from a choice.
        return ("WARNING",
                f"{claimed} as an edge-triggered interrupt. While one chip holds the line, "
                f"another one makes no edge and its interrupt can be lost. The request fails if "
                f"a driver does not allow sharing.",
                "Correct the pin of one chip. If the active-low outputs are wired together on "
                "purpose, use IRQ_TYPE_LEVEL_LOW in all of them. A GPIO controller without level "
                "interrupts cannot share the pin reliably.")
    return ("CRITICAL",
            f"{claimed}, but only active-low level interrupts with the same flags can share a pin.",
            "Correct the pin of one chip, or use IRQ_TYPE_LEVEL_LOW in all of them "
            "if the outputs are wired together.")


def _unknown_driver(a: IRNode, b: IRNode) -> Optional[str]:
    """Why a line is not judged in a vendor kernel's tree, or None.

    Blocks of the SoC often share a line there, and only their drivers tell how:
    iep@27960000 and vdpp@27961000 in Rockchip's 6.1 rk3576.dtsi.  Chips on the board are
    judged in any case, as their pin is the choice of whoever wrote the board file.
    """
    if _off_soc(a) or _off_soc(b):
        return None
    unknown = next((n for n in (a, b) if has_unknown_driver(n)), None)
    return unknown and f"no mainline board has {unknown.name} like this, so its driver is not known"


def check_irq(soc: SoC) -> IRQReport:
    """Run IRQ collision & routing analysis on a SoC model."""
    nodes = list((soc.nodes or soc.devices).values())
    report = IRQReport()
    claim_map = _collect(soc, nodes)
    report.total_claims = sum(len(v) for v in claim_map.values())
    report.unique_lines = len(claim_map)

    # ── collisions (IRQ-C01) ─────────────────────────────────────────────────
    sharing = _Sharing(soc)
    vendor_tree = is_vendor_tree(soc)
    for line, claims in sorted(claim_map.items(), key=lambda item: [str(k) for k in item[0]]):
        if len(claims) < 2:
            continue
        key = _describe(soc, line)
        reasons: List[str] = []
        judged = True
        strangers: List[IRQClaim] = []
        for i, a in enumerate(claims):
            for b in claims[i + 1:]:
                reason = sharing.reason(a, b, line, claims)
                if reason is None and vendor_tree:
                    reason = _unknown_driver(a.node, b.node)
                    judged = judged and reason is None
                if reason is None:
                    strangers += [a, b]
                elif reason not in reasons:
                    reasons.append(reason)
        strangers = [c for c in claims if any(c is s for s in strangers)]
        if not strangers:
            report.shared.append(SharedLine(
                irq_key=key, reason="; ".join(reasons),
                nodes=[(c.node_name, c.node_path) for c in claims], judged=judged))
            continue
        description = (
            f"Interrupt {key} is claimed by {len(strangers)} enabled nodes, "
            f"and the device tree does not relate them."
        )
        suggestion = "Correct the interrupt of the device that uses the wrong line."
        severity = "CRITICAL"
        if all(_off_soc(c.node) for c in strangers):
            severity, description, suggestion = _chips_on_one_pin(key, strangers)
            wrong = next((w for i, a in enumerate(strangers) for b in strangers[i + 1:]
                          for w in [sharing.wrong_pin(a, b, line)] if w is not None), None)
            if wrong is not None:
                severity = "CRITICAL"
                description = (
                    f"Interrupt {key} is claimed by {len(strangers)} external chips, but the "
                    f"pinctrl-0 of {wrong.node_name} selects another pin."
                )
                suggestion = f"Correct the interrupt of {wrong.node_name}, or its pinctrl group."
        if len(strangers) == 2 and sharing.suspect_in_dtsi(*strangers, line):
            description = (
                f"Interrupt {key} is claimed by {strangers[0].node_name} and "
                f"{strangers[1].node_name} in the mainline .dtsi of the SoC, while the "
                f"other instances of this device have a line of their own."
            )
            suggestion = (
                "The mistake is probably in the .dtsi, not in the board file: "
                "compare it with the interrupt table of the SoC manual."
            )
        report.issues.append(IRQIssue(
            severity=severity, rule_id="IRQ-C01",
            description=description, suggestion=suggestion,
            nodes=[(c.node_name, c.node_path) for c in strangers], irq_key=key))

    # ── reserved PPI lines (IRQ-C02) ─────────────────────────────────────────
    for line, claims in claim_map.items():
        if line[1] != GIC_PPI or line[2] not in _RESERVED_PPI:
            continue
        for c in claims:
            if _is_per_cpu_device(c.node):
                continue
            report.issues.append(IRQIssue(
                severity="ERROR", rule_id="IRQ-C02",
                description=(
                    f"Node '{c.node_name}' claims PPI line {c.irq_num}, "
                    f"which is private to each CPU and reserved for its timers and PMU."
                ),
                suggestion=(
                    "Peripherals use SPIs: check the first interrupt cell "
                    "(GIC_SPI is 0, GIC_PPI is 1)."
                ),
                nodes=[(c.node_name, c.node_path)], irq_key=_describe(soc, line)))

    # ── routing (IRQ-C03, IRQ-C04) ───────────────────────────────────────────
    for node in nodes:
        if soc.is_enabled(node):
            report.issues.extend(_routing_issues(soc, node))
    return report


# ── Renderer ──────────────────────────────────────────────────────────────────

_COLOR = {
    "CRITICAL": "\033[1;31m", "ERROR": "\033[1;33m",
    "WARNING":  "\033[33m",   "OK":    "\033[1;32m",
    "BOLD":     "\033[1m",    "RESET": "\033[0m",
    "DIM":      "\033[2m",    "CYAN":  "\033[1;36m",
}


def render_irq_text(report: IRQReport, use_color: bool = True) -> str:
    C = _COLOR if use_color else {k: "" for k in _COLOR}
    lines: List[str] = []
    banner = "SOCC IRQ COLLISION & ROUTING CHECKER"
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    lines.append(f"{C['BOLD']}{banner}{C['RESET']}")
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    lines.append(f"  Active IRQ claims : {report.total_claims}")
    lines.append(f"  Unique IRQ lines  : {report.unique_lines}")
    unjudged = [line for line in report.shared if not line.judged]
    lines.append(f"  Shared by design  : {len(report.shared) - len(unjudged)}")
    if unjudged:
        lines.append(f"  Shared, not judged: {len(unjudged)}")
    lines.append(
        f"  Issues found     : "
        f"{C['CRITICAL'] if report.critical_count else C['OK']}"
        f"{len(report.issues)}{C['RESET']}"
    )
    lines.append("")

    if not report.issues and not report.total_claims:
        lines.append("No enabled node has an interrupt that could be checked.")
    elif not report.issues:
        lines.append(f"{C['OK']}[✓] No IRQ collisions or routing errors found.{C['RESET']}")
    else:
        for issue in report.issues:
            sc = C.get(issue.severity, C["BOLD"])
            lines.append(f"{sc}[{issue.severity}] {issue.rule_id}{C['RESET']}  "
                         f"{C['DIM']}{issue.irq_key}{C['RESET']}")
            lines.append(f"    🔥 {issue.description}")
            for nname, npath in issue.nodes:
                lines.append(f"    {C['DIM']}• {nname} → {npath}{C['RESET']}")
            lines.append(f"    {C['DIM']}💡 {issue.suggestion}{C['RESET']}")
            lines.append("")

    for title, shared in (("Shared by design:", [line for line in report.shared if line.judged]),
                          ("Shared, not judged:", unjudged)):
        if not shared:
            continue
        lines += ["", title]
        for line in shared:
            lines.append(f"  {line.irq_key}: {', '.join(n for n, _ in line.nodes)}"
                         f"  {C['DIM']}({line.reason}){C['RESET']}")

    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    return "\n".join(lines)


def render_irq_json(report: IRQReport) -> str:
    return json.dumps({
        "pass_result":    report.pass_result,
        "total_claims":   report.total_claims,
        "unique_lines":   report.unique_lines,
        "critical_count": report.critical_count,
        "issues": [
            {
                "severity":    i.severity,
                "rule_id":     i.rule_id,
                "irq_key":     i.irq_key,
                "description": i.description,
                "suggestion":  i.suggestion,
                "nodes":       [{"name": n, "path": p} for n, p in i.nodes],
            }
            for i in report.issues
        ],
        "shared_lines": [
            {
                "irq_key": line.irq_key,
                "reason":  line.reason,
                "judged":  line.judged,
                "nodes":   [{"name": n, "path": p} for n, p in line.nodes],
            }
            for line in report.shared
        ],
    }, indent=2)
