"""Explain a device tree node or a compatible string — "socc explain".

Everything shown comes from two sources: the board file itself (registers,
clocks, supplies, who refers to the node) and socc/data/bindings.json, which
maps compatible strings to the binding schema of mainline Linux that describes
them (scripts/gen_binding_data.py).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Dict, FrozenSet, List, NamedTuple, Optional, Tuple

from socc.model import SoC, IRNode
from socc.model.soc import _flatten
from socc.refs import references

_DATA = Path(__file__).parent / "data" / "bindings.json"
_BINDINGS_DIR = "Documentation/devicetree/bindings"

# Findings that are not rules of `socc check`: code -> (command, meaning)
ANALYZER_CODES: Dict[str, Tuple[str, str]] = {
    "MM-001": ("socc analyze memory", "Two nodes have the same register window."),
    "MM-002": ("socc analyze memory", "One register window lies inside another."),
    "MM-003": ("socc analyze memory", "Two register windows overlap in part."),
    "MM-004": ("socc analyze memory", "A register window has size zero."),
    "MM-005": ("socc analyze memory", "A register window is suspiciously large."),
    "MM-007": ("socc analyze memory", "No ranges entry of the bus covers the register window."),
    "DG-CP01": ("socc analyze deps", "A regulator is, through vin-supply, its own source."),
    "DG-CK01": ("socc analyze deps", "A clock is, through its parents, its own source."),
    "DG-OP01": ("socc analyze deps", "A *-supply property refers to a node that does not exist."),
    "DG-OK01": ("socc analyze deps", "A clocks property refers to a node that does not exist."),
    "DG-FP01": ("socc analyze deps --fan-out-limit N", "A regulator has more than N consumers."),
    "DG-FK01": ("socc analyze deps --fan-out-limit N", "A clock has more than N consumers."),
    "IRQ-C01": ("socc analyze irq", "Several enabled nodes claim the same interrupt line."),
    "IRQ-C02": ("socc analyze irq", "A node uses a reserved private interrupt (PPI)."),
    "IRQ-C03": ("socc analyze irq", "The interrupt parent is missing or disabled."),
    "IRQ-C04": ("socc analyze irq", "interrupts does not fit the #interrupt-cells of the controller."),
    "PS-001": ("socc sim scenario", "A regulator may not be stable when its consumer probes."),
    "PS-002": ("socc sim scenario", "A regulator is turned off while a consumer is active."),
    "PS-003": ("socc sim scenario", "A regulator is enabled before its parent is stable."),
    "CG-001": ("socc sim scenario", "A clock loses its supply while a consumer is active."),
    "CG-002": ("socc sim scenario", "A parent clock stops while a child clock is in use."),
    "RS-001": ("socc sim scenario", "A reset is released before the provider it needs is ready."),
    "RS-002": ("socc sim scenario", "A device has no resets property."),
    "AMP-001": ("socc audit amp", "Both operating systems use the same interrupt."),
    "AMP-002": ("socc audit amp", "Both operating systems claim the same GPIO pin."),
    "AMP-003": ("socc audit amp", "Linux can turn off a power domain that the RTOS needs."),
    "AMP-004": ("socc audit amp", "Both operating systems map the same registers."),
    "AF-S001": ("socc autofix", "A misspelled status value; Linux treats the node as disabled."),
    "AF-D001": ("socc autofix", "The same string twice in one compatible property."),
    "SE-002": ("socc check --skip-missing", "The board uses labels or files that its source tree "
               "does not have, so only a part of it was checked."),
    "SE-001": ("socc check", "A socc-expect comment names a finding that did not occur."),
}


# ── Mainline bindings ─────────────────────────────────────────────────────────

class Binding(NamedTuple):
    compatible: str
    title: str
    file: str  # path in the kernel tree


@lru_cache(maxsize=1)
def _bindings() -> Dict[str, Binding]:
    found: Dict[str, Binding] = {}
    for file, entry in json.loads(_DATA.read_text(encoding="utf-8")).items():
        if file.startswith("_"):
            continue
        for compatible in entry["compatible"]:
            found.setdefault(compatible,
                             Binding(compatible, entry["title"], f"{_BINDINGS_DIR}/{file}"))
    return found


@lru_cache(maxsize=1)
def mainline_compatibles() -> FrozenSet[str]:
    """All compatible strings that the mainline boards of the supported vendors use."""
    return frozenset(_bindings()) | set(json.loads(_DATA.read_text(encoding="utf-8"))["_undescribed"])


def mainline_commit() -> str:
    return json.loads(_DATA.read_text(encoding="utf-8"))["_source"].rsplit(" ", 1)[-1]


def find_binding(compatibles: List[str]) -> Optional[Binding]:
    """Binding of the first (most specific) known compatible string."""
    return next((_bindings()[c] for c in compatibles if c in _bindings()), None)


def list_knowledge_base() -> str:
    """All known bindings with the compatible strings of the supported boards."""
    by_file: Dict[Tuple[str, str], List[str]] = {}
    for binding in _bindings().values():
        by_file.setdefault((binding.title, binding.file), []).append(binding.compatible)
    lines = [f"{len(_bindings())} compatible strings of mainline boards, "
             f"described by {len(by_file)} bindings", ""]
    for (title, file), names in sorted(by_file.items()):
        lines += [title, f"  {file}", *(f"    {name}" for name in names)]
    return "\n".join(lines)


def render_binding(binding: Binding) -> str:
    return (f"{binding.compatible}\n"
            f"  Hardware block : {binding.title}\n"
            f"  Binding        : {binding.file} (in the Linux source tree)")


# ── Reading a node ────────────────────────────────────────────────────────────

@dataclass
class ExplainResult:
    node_path: str
    labels: List[str]
    compatible: List[str]
    status: str
    binding: Optional[Binding]
    # section title -> lines
    sections: Dict[str, List[str]] = field(default_factory=dict)


def find_nodes(target: str, soc: SoC) -> List[IRNode]:
    """Nodes that *target* may mean: a path, else a label, else a node name,
    else a compatible string, else a part of any of these."""
    target = target.strip().lstrip("&")
    if target in soc.nodes:
        return [soc.nodes[target]]
    if target in soc.labels:
        return [soc.nodes[soc.labels[target]]]
    compatible = {path: [str(c) for c in _flatten(node.properties.get("compatible", []))]
                  for path, node in soc.nodes.items()}
    names: Dict[str, List[str]] = {}
    for label, path in soc.labels.items():
        names.setdefault(path, []).append(label)
    text = target.lower()
    return next(filter(None, (
        [n for n in soc.nodes.values() if n.name == target],
        [n for n in soc.nodes.values() if n.name.split("@")[0] == target],
        [n for p, n in soc.nodes.items() if target in compatible[p]],
        [n for p, n in soc.nodes.items()
         if any(text in s.lower() for s in [p, *names.get(p, []), *compatible[p]])],
    )), [])


def _cell_count(node: Optional[IRNode], prop: str, default: int) -> int:
    value = _flatten(node.properties.get(prop, default)) if node is not None else [default]
    return value[0] if value and type(value[0]) is int else default


def _registers(node: IRNode) -> List[str]:
    cells = [c for c in _flatten(node.properties.get("reg", [])) if type(c) is int]
    # Defaults of the Devicetree Specification, section 2.3.5
    width = _cell_count(node.parent, "#address-cells", 2)
    size = _cell_count(node.parent, "#size-cells", 1)
    step = width + size
    if not step or len(cells) % step:
        return []

    def number(part: List[int]) -> int:
        value = 0
        for cell in part:
            value = value << 32 | cell
        return value

    names = [str(n) for n in _flatten(node.properties.get("reg-names", []))]
    out = []
    for i in range(0, len(cells), step):
        line = f"0x{number(cells[i:i + width]):x}"
        if size:
            line += f", size 0x{number(cells[i + width:i + step]):x}"
        if i // step < len(names):
            line += f"  ({names[i // step]})"
        out.append(line)
    return out


# include/dt-bindings/interrupt-controller/arm-gic.h and irq.h
_GIC_TYPE = {0: "SPI", 1: "PPI", 2: "ESPI", 3: "EPPI"}
_IRQ_FLAGS = {1: "edge rising", 2: "edge falling", 3: "both edges", 4: "level high", 8: "level low"}


def _interrupts(soc: SoC, node: IRNode) -> List[str]:
    entries = []
    if "interrupts-extended" in node.properties:
        entries = [(target, args) for _, target, args in soc.phandle_args(
            node.properties["interrupts-extended"], "#interrupt-cells") if target is not None]
    elif "interrupts" in node.properties:
        parent = soc.interrupt_parent(node)
        step = _cell_count(parent, "#interrupt-cells", 0)
        cells = _flatten(node.properties["interrupts"])
        if parent is not None and step and len(cells) % step == 0:
            entries = [(parent, cells[i:i + step]) for i in range(0, len(cells), step)]
    names = [str(n) for n in _flatten(node.properties.get("interrupt-names", []))]
    out = []
    for i, (parent, cells) in enumerate(entries):
        gic = any(str(c).startswith("arm,gic-") or str(c) == "arm,cortex-a15-gic"
                  for c in _flatten(parent.properties.get("compatible", [])))
        if gic and len(cells) >= 3 and cells[0] in _GIC_TYPE:
            line = f"GIC {_GIC_TYPE[cells[0]]} {cells[1]}"
            if type(cells[2]) is int and cells[2] & 0xF in _IRQ_FLAGS:
                line += f", {_IRQ_FLAGS[cells[2] & 0xF]}"
        else:
            line = f"<{' '.join(map(str, cells))}> of {_describe(soc, parent)}"
        out.append(line + (f"  ({names[i]})" if i < len(names) else ""))
    return out


def _describe(soc: SoC, node: IRNode) -> str:
    label = next((name for name, path in soc.labels.items() if path == node.path), None)
    return f"{label} ({node.path})" if label else node.path


def _providers(soc: SoC, node: IRNode, prop: str, cells: str, names_prop: str) -> List[str]:
    names = [str(n) for n in _flatten(node.properties.get(names_prop, []))]
    out = []
    for i, (ref, target, args) in enumerate(
            soc.phandle_args(node.properties.get(prop, []), cells)):
        line = f"{names[i]}: " if i < len(names) else ""
        line += _describe(soc, target) if target is not None else f"{ref} (not in this tree)"
        out.append(line + (f", index {' '.join(map(str, args))}" if args else ""))
    return out


def _voltage(regulator: IRNode) -> str:
    """Voltage range the DTS gives a regulator, or ""."""
    low, high = (_flatten(regulator.properties.get(f"regulator-{end}-microvolt"))[0]
                 for end in ("min", "max"))
    if type(low) is not int or type(high) is not int:
        return ""
    return f"{low / 1e6:g} V" if low == high else f"{low / 1e6:g}-{high / 1e6:g} V"


def _supplies(soc: SoC, node: IRNode) -> List[str]:
    out = []
    for prop, value in node.properties.items():
        if not prop.endswith("-supply"):
            continue
        for ref, target, _ in soc.phandle_args(value, None):
            if target is None:
                out.append(f"{prop}: {ref} (not in this tree)")
                continue
            volts = _voltage(target)
            out.append(f"{prop}: {_describe(soc, target)}{', ' + volts if volts else ''}")
    return out


def _status(soc: SoC, node: IRNode) -> str:
    own = str(_flatten(node.properties.get("status", "okay"))[0])
    if own not in ("okay", "ok") or soc.is_enabled(node):
        return own
    above = node.parent
    while above.parent is not None and not soc.is_enabled(above.parent):
        above = above.parent
    return f"{own}, but not in use because {above.path} is not enabled"


def explain_node(node: IRNode, soc: SoC) -> ExplainResult:
    """Collect what the board file says about *node*."""
    compatible = [str(c) for c in _flatten(node.properties.get("compatible", []))]
    users: Dict[str, List[str]] = {}
    for other in soc.nodes.values():
        for prop, ref in references(soc, other):
            if ref.path == node.path and prop not in users.setdefault(other.path, []):
                users[other.path].append(prop)
    used_by = [f"{path}: {', '.join(props)}" for path, props in users.items() if props]
    if len(used_by) > 12:
        used_by = used_by[:12] + [f"... and {len(used_by) - 12} more"]
    result = ExplainResult(
        node_path=node.path,
        labels=[label for label, path in soc.labels.items() if path == node.path],
        compatible=compatible, status=_status(soc, node), binding=find_binding(compatible))
    for title, lines in (
        ("Registers (address on the parent bus)", _registers(node)),
        ("Interrupts", _interrupts(soc, node)),
        ("Clocks", _providers(soc, node, "clocks", "#clock-cells", "clock-names")),
        ("Resets", _providers(soc, node, "resets", "#reset-cells", "reset-names")),
        ("Power domains", _providers(soc, node, "power-domains", "#power-domain-cells",
                                     "power-domain-names")),
        ("Supplies", _supplies(soc, node)),
        ("Regulator voltage in this file", [_voltage(node)] if _voltage(node) else []),
        ("DMA", _providers(soc, node, "dmas", "#dma-cells", "dma-names")),
        ("Referred to by", used_by),
    ):
        if lines:
            result.sections[title] = lines
    return result


# ── Renderer ──────────────────────────────────────────────────────────────────

def render_explain(result: ExplainResult) -> str:
    lines = [result.node_path]
    if result.labels:
        lines.append(f"  Label          : {', '.join(result.labels)}")
    if result.compatible:
        lines.append(f"  Compatible     : {', '.join(result.compatible)}")
    lines.append(f"  Status         : {result.status}")
    if result.binding:
        lines += [f"  Hardware block : {result.binding.title}",
                  f"  Binding        : {result.binding.file} (in the Linux source tree)"]
    elif result.compatible:
        lines.append("  Binding        : none known to socc for these compatible strings")
    for title, entries in result.sections.items():
        lines += ["", f"  {title}", *(f"    {entry}" for entry in entries)]
    return "\n".join(lines)
