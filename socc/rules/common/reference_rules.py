"""Rules on references between nodes: <&provider specifier ...>.

What Linux does with them is read from drivers/ of c912c0c963de, the mainline commit of
socc's data; each rule names the functions.
"""

from typing import Any, Iterator, List, Optional

from socc.model import SoC, IRNode, Violation
from socc.model.soc import _flatten
from socc.refs import specifier_cells
from socc.rules._vendor_tree import is_vendor_tree
from socc.rules.base import BaseRule, CheckContext, iter_compatibles

_NO_DEVICES = ("/aliases", "/__symbols__", "/__overrides__", "/__fixups__", "/chosen")


def _enabled_nodes(model: SoC) -> Iterator[IRNode]:
    for node in model.nodes.values():
        if node.parent is not None and node.path not in _NO_DEVICES and model.is_enabled(node):
            yield node


# ── REF-101 ──────────────────────────────────────────────────────────────────

# An entry may point to a node without #*-cells: of_nvmem_cell_get() in drivers/nvmem/core.c
# uses of_parse_phandle_with_optional_args(); the USB ports that drivers/usb/core/ledtrig-usbport.c
# reads from trigger-sources have none (bcm4906-netgear-r8000p.dts); tegra210.dtsi names memory
# controllers without #interconnect-cells in actmon@6000c800.
_CELLS_OPTIONAL = {"nvmem-cells", "trigger-sources", "interconnects"}
# drivers/mailbox/omap-mailbox.c: k3-am62-main.dtsi has <&mailbox0_cluster0 &mbox_m4_0>
_PHANDLE_ARGUMENT = {"mboxes"}


def _entry(model: SoC, ref: Any, target: IRNode, args: List[Any]) -> str:
    words = [f"&{model.ref_name(ref, target)}", *(a if isinstance(a, str) else f"{a:#x}" for a in args)]
    return f"<{' '.join(words)}>"


def broken_specifier(model: SoC, node: IRNode, prop: str, cells_prop: str) -> Optional[str]:
    """What is wrong with the entries of *prop*, or None.

    The cells are split as of_phandle_iterator_next() of drivers/of/base.c does it: a zero
    is an empty entry, any other cell the phandle of a node whose *cells_prop* gives the
    number of cells that follow.  In a compiled tree a cell too few shows at the next entry,
    which then begins in the middle.
    """
    cells = _flatten(node.properties[prop])
    compiled = bool(model.phandles) and all(type(c) is int for c in cells)
    previous = None
    i = 0
    while i < len(cells):
        ref = cells[i]
        i += 1
        if ref == 0:
            continue
        is_ref = isinstance(ref, str) and ref.startswith("&")
        if not is_ref and (type(ref) is not int or previous is None and not compiled):
            return None  # a macro (GEN-402), or no list of phandles at all
        target = model.resolve(ref) if is_ref or compiled else None
        raw = _flatten(target.properties.get(cells_prop)) if target is not None else [None]
        if target is not None and raw[0] is None and prop in _CELLS_OPTIONAL:
            if prop == "nvmem-cells":
                raw = [0]
            elif previous is None:
                return None
        # PD-010, DMA-002 and, on Rockchip, CK-102 report a node that is no provider
        elsewhere = (prop in ("power-domains", "iommus")
                     or prop == "clocks" and model.is_built_on("rockchip"))
        if target is not None and raw[0] is None and elsewhere:
            return None
        if previous is not None and not is_ref and type(raw[0]) is not int:
            entry, provider, size = previous
            return (f"after {entry} comes {ref:#x}, which starts no entry; {cells_prop} of "
                    f"{provider.name} is {size}")
        if target is None:
            return None  # leads nowhere: PD-001, GEN-402 and others
        if raw[0] is None:
            if (  # In a compiled tree "snps,nr-gpios = <32>" may equal a phandle
                    compiled and cells_prop == "#gpio-cells"
                    # A driver of a vendor may read bare phandles: pwm@0300a000 in
                    # Allwinner's sun50iw10p1.dtsi lists its channels in pwms
                    or prop == "pwms" and is_vendor_tree(model)):
                return None
            return f"{_entry(model, ref, target, [])} points to {target.path}, which has no {cells_prop}"
        size = raw[0]
        if type(size) is not int:
            return None
        args = cells[i:i + size]
        if prop not in _PHANDLE_ARGUMENT:
            args = args[:next((k for k, a in enumerate(args)
                               if isinstance(a, str) and a.startswith("&")), size)]
        if any(isinstance(a, str) and not a.startswith("&") for a in args):
            return None
        if len(args) < size:
            if compiled and cells_prop == "#gpio-cells" and len(cells) == 1:
                return None
            if prop == "power-domains" and not args:
                return None  # PD-010
            return (f"{_entry(model, ref, target, args)} has {len(args)} "
                    f"cell{'s' * (len(args) != 1)} after the phandle, but {cells_prop} of "
                    f"{target.name} is {size}")
        previous = (_entry(model, ref, target, args), target, size)
        i += size
    return None


class REF101SpecifierLength(BaseRule):
    """REF-101: the cells of a reference do not match the provider.

    Basis: all entries of the 1,234 mainline boards match, except interconnects of sdhc in
    sdx75.dtsi, which lacks the tag cells that #interconnect-cells = <2> asks for, unlike
    all other nodes of that file.
    """

    code = "REF-101"
    name = "Wrong Number of Cells"
    description = "Each entry of clocks, resets, *-gpios and so on needs as many cells as its provider says."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        for node in _enabled_nodes(model):
            for prop in node.properties:
                if prop == "interrupts":
                    problem = self._interrupts(model, node)
                else:
                    cells_prop = specifier_cells(prop)
                    if cells_prop is None or prop == "gpios" and "gpio-hog" in node.properties:
                        continue
                    problem = broken_specifier(model, node, prop, cells_prop)
                if problem is None:
                    continue
                violations.append(self._create_violation(
                    message=f"{node.path}: {prop} cannot be split into entries: {problem}.",
                    impact="Linux takes cells of one entry for another, or finds the list too short; "
                           "the driver gets an error or the wrong resource.",
                    suggestion=f"Write each entry of {prop} as the binding of its provider describes it.",
                    location=node.path,
                    affected_nodes=[node.path],
                ))
        return violations

    @staticmethod
    def _interrupts(model: SoC, node: IRNode) -> Optional[str]:
        """of_irq_parse_one() in drivers/of/irq.c takes #interrupt-cells cells at a time."""
        if "interrupts-extended" in node.properties:
            return None  # it comes first, and Linux does not look at interrupts
        cells = _flatten(node.properties["interrupts"])
        controller = model.interrupt_parent(node)
        size = _flatten(controller.properties.get("#interrupt-cells"))[0] if controller else None
        if type(size) is not int or size < 1 or not cells or len(cells) % size == 0:
            return None
        if any(isinstance(c, str) and not c.startswith("&") for c in cells):
            return None
        return (f"it has {len(cells)} cell{'s' * (len(cells) != 1)}, but #interrupt-cells of "
                f"{controller.name} is {size}")


def register_reference_rules(registry, soc_name: str = "common") -> None:
    """Register the rules on references."""
    registry.register(REF101SpecifierLength(), soc_name)
