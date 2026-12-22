"""
Smart Semantic DTS / DTB Diff
==============================

Compares the hardware content of two device trees, not their text:

  - ``&label`` overrides are merged and expressions evaluated first
  - comments, labels and the order of nodes and properties do not count
  - references are compared by the node they point to, so phandle numbers do
    not count and a .dts can be compared with a .dtb
  - for .dtb files, dtc decompiles the binary before parsing

CLI entry:
  socc smart-diff v1.dtb v2.dtb
  socc smart-diff board_v1.dts board_v2.dts --format markdown -o diff.md
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Set

from socc.model import SoC, IRNode
from socc.refs import Atom, Ref, atoms, references


# ── Errors ────────────────────────────────────────────────────────────────────

class DTBDecodeError(RuntimeError):
    """Raised when a .dtb cannot be decompiled."""


# ── Value formatting ──────────────────────────────────────────────────────────

_PROP_HINTS: Dict[str, Dict[Any, str]] = {
    "max-link-speed": {
        1: "PCIe Gen1 (2.5 GT/s)",
        2: "PCIe Gen2 (5 GT/s)",
        3: "PCIe Gen3 (8 GT/s)",
        4: "PCIe Gen4 (16 GT/s)",
    },
    "status": {"okay": "device enabled", "disabled": "device disabled"},
    "bus-width": {1: "1-bit", 4: "4-bit", 8: "8-bit"},
}


def _fmt_value(key: str, value: Any) -> str:
    """Return a human-readable string for a property value."""
    while isinstance(value, list) and len(value) == 1:
        value = value[0]
    if isinstance(value, (int, str)):
        hint = _PROP_HINTS.get(key, {}).get(value)
        if hint:
            return f"{value!r} ({hint})"
    if key in ("clock-frequency", "assigned-clock-rates") and type(value) is int:
        if value >= 1_000_000:
            return f"{value} ({value / 1_000_000:.1f} MHz)"
        if value >= 1_000:
            return f"{value} ({value / 1_000:.1f} kHz)"
    return repr(value)


# ── DTB decompilation ─────────────────────────────────────────────────────────

def _decompile_dtb(dtb_path: str) -> str:
    """
    Convert a binary .dtb to .dts text using ``dtc``.

    Raises DTBDecodeError if dtc is not available.
    """
    dtc = shutil.which("dtc")
    if not dtc:
        raise DTBDecodeError(
            "dtc (Device Tree Compiler) not found on PATH. "
            "Install it with: apt install device-tree-compiler  "
            "or: brew install dtc"
        )
    result = subprocess.run(
        [dtc, "-I", "dtb", "-O", "dts", "-q", dtb_path],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        raise DTBDecodeError(
            f"dtc failed on {dtb_path}:\n{result.stderr}"
        )
    return result.stdout


# ── Loading ───────────────────────────────────────────────────────────────────

class Tree(NamedTuple):
    model: SoC
    from_dtb: bool
    omit: Set[str]  # labels (or names) marked /omit-if-no-ref/


_OMIT_RE = re.compile(r"/omit-if-no-ref/\s*(?:&(\w+)|((?:\w+\s*:\s*)*)([\w,.+@-]+))")


def load_tree(path: str, preprocess: bool = False, include_dirs: Optional[list] = None) -> Tree:
    """Load a .dts or .dtb file."""
    from socc.parser import dts_to_soc, parse_dts
    from socc.preprocess import (
        UnpreprocessedDTSError, detect_unpreprocessed, is_dtb, preprocess_file,
    )

    from_dtb = is_dtb(path) or path.lower().endswith(".dtb")
    if from_dtb:
        text = _decompile_dtb(path)
    elif preprocess:
        text = preprocess_file(path, include_dirs=include_dirs)
    else:
        text = Path(path).read_text(encoding="utf-8")
        problem = detect_unpreprocessed(text, path)
        if problem:
            raise UnpreprocessedDTSError(problem)
    omit: Set[str] = set()
    for ref, labels, name in _OMIT_RE.findall(text):
        omit.update([ref] if ref else re.findall(r"\w+", labels) or [name])
    return Tree(dts_to_soc(parse_dts(text)), from_dtb, omit)


def _drop_omitted(tree: Tree) -> None:
    """Remove unreferenced /omit-if-no-ref/ nodes, as dtc does when compiling."""
    soc = tree.model
    used = {ref.path for node in soc.nodes.values() for _, ref in references(soc, node)}
    names: Dict[str, Set[str]] = {}
    for label, path in soc.labels.items():
        names.setdefault(path, set()).add(label)
    dropped = [path for path, node in soc.nodes.items()
               if path not in used and tree.omit & names.get(path, {node.name})]
    for path in dropped:
        for child in [p for p in soc.nodes if p == path or p.startswith(path + "/")]:
            del soc.nodes[child]


# ── Comparing values ──────────────────────────────────────────────────────────

def _encodings(value: List[Atom]) -> Iterator[bytes]:
    """Every byte string *value* may stand for.

    The parser keeps no width for ``/bits/ 64 <...>`` and ``[00 ff]``, and dtc
    has to guess from the bytes whether a property holds text or numbers.
    """
    for width in (4, 8, 2, 1):
        for charset in ("utf-8", "latin-1"):
            try:
                yield b"".join(
                    v.encode(charset) + b"\0" if isinstance(v, str)
                    else (v % (1 << 8 * width) if v < 0 else v).to_bytes(width, "big")
                    for v in value)
            except (UnicodeEncodeError, OverflowError):
                continue


def _same_atom(soc_a: SoC, a: Atom, soc_b: SoC, b: Atom) -> bool:
    if isinstance(a, Ref) and isinstance(b, Ref):
        return a.path == b.path and (a.path is not None or a.text == b.text)
    # a vendor property whose cells socc cannot tell apart in a DTB
    if isinstance(a, Ref) and type(b) is int:
        return a.path is not None and soc_b.phandles.get(b) == a.path
    if isinstance(b, Ref) and type(a) is int:
        return b.path is not None and soc_a.phandles.get(a) == b.path
    if type(a) is int and type(b) is int:
        # <(-1)>, or `/bits/ 8 <(-13)>`: same bits, printed unsigned by dtc
        return a == b or (min(a, b) < 0 and abs(a - b) in (1 << 8, 1 << 16, 1 << 32, 1 << 64))
    return type(a) is type(b) and a == b


def _values_equal(soc_a: SoC, a: List[Atom], soc_b: SoC, b: List[Atom]) -> bool:
    if len(a) == len(b) and all(_same_atom(soc_a, x, soc_b, y) for x, y in zip(a, b)):
        return True
    if any(isinstance(v, Ref) for v in a + b) or (
            len(a) == len(b) and all(type(v) is int for v in a + b)):
        return False
    a, b = ([] if v == [True] else v for v in (a, b))
    return not set(_encodings(a)).isdisjoint(_encodings(b))


def _shown(value: List[Atom]) -> Any:
    """Plain value for the report; a phandle is shown as ``&{/path}``."""
    out = [(v.text if v.text.startswith(("&", "/")) or v.path is None else f"&{{{v.path}}}")
           if isinstance(v, Ref) else v for v in value]
    return out[0] if len(out) == 1 else out


# ── Diff engine ───────────────────────────────────────────────────────────────

@dataclass
class DiffEntry:
    kind:       str            # "CHANGED" | "ADDED" | "REMOVED"
    path:       str            # node path
    prop:       Optional[str]  # None if the whole node was added/removed
    value_a:    Any = None
    value_b:    Any = None
    hint:       str = ""       # human-readable interpretation
    contains:   Set[str] = field(default_factory=set)  # properties of an added/removed node


@dataclass
class SmartDiffReport:
    path_a:  str
    path_b:  str
    entries: List[DiffEntry] = field(default_factory=list)

    @property
    def changed_count(self) -> int:
        return sum(1 for e in self.entries if e.kind == "CHANGED")

    @property
    def added_count(self) -> int:
        return sum(1 for e in self.entries if e.kind == "ADDED")

    @property
    def removed_count(self) -> int:
        return sum(1 for e in self.entries if e.kind == "REMOVED")

    @property
    def total(self) -> int:
        return len(self.entries)


_PHANDLE_PROPS = frozenset({"phandle", "linux,phandle"})


def _whole_node(kind: str, node: IRNode) -> DiffEntry:
    """One entry for an added or removed node with everything below it."""
    stack, below = [node], -1
    contains: Set[str] = set()
    while stack:
        current = stack.pop()
        below += 1
        contains.update(current.properties)
        stack.extend(current.children)
    hint = "New node in B" if kind == "ADDED" else "Entire node removed in B"
    return DiffEntry(kind=kind, path=node.path, prop=None, contains=contains,
                     hint=hint + (f", with {below} child nodes" if below else ""))


def diff_trees(soc_a: SoC, soc_b: SoC) -> List[DiffEntry]:
    """Compute the semantic diff between two trees, sorted by node path."""
    entries: List[DiffEntry] = []
    for path in sorted(set(soc_a.nodes) | set(soc_b.nodes)):
        node_a, node_b = soc_a.nodes.get(path), soc_b.nodes.get(path)
        if node_a is None or node_b is None:
            kind, node, other = (("ADDED", node_b, soc_a) if node_a is None
                                 else ("REMOVED", node_a, soc_b))
            # below an added or removed node there is nothing more to say
            if node.parent is None or node.parent.path in other.nodes:
                entries.append(_whole_node(kind, node))
            continue

        for prop in sorted(set(node_a.properties) | set(node_b.properties)):
            if prop in _PHANDLE_PROPS:
                continue
            if prop not in node_b.properties:
                entries.append(DiffEntry(
                    kind="REMOVED", path=path, prop=prop,
                    value_a=_shown(atoms(soc_a, node_a, prop)),
                    hint="Property removed in B",
                ))
            elif prop not in node_a.properties:
                entries.append(DiffEntry(
                    kind="ADDED", path=path, prop=prop,
                    value_b=_shown(atoms(soc_b, node_b, prop)),
                    hint="Property added in B",
                ))
            else:
                va, vb = atoms(soc_a, node_a, prop), atoms(soc_b, node_b, prop)
                if not _values_equal(soc_a, va, soc_b, vb):
                    entries.append(DiffEntry(
                        kind="CHANGED", path=path, prop=prop,
                        value_a=_shown(va), value_b=_shown(vb),
                        hint=_make_hint(prop, _shown(va), _shown(vb)),
                    ))
    return entries


def _make_hint(prop: str, va: Any, vb: Any) -> str:
    """Generate a human-readable interpretation for a property change."""
    change = f"{_fmt_value(prop, va)} → {_fmt_value(prop, vb)}"
    if prop == "max-link-speed":
        return f"PCIe link speed changed: {change}"
    if prop == "status":
        return f"Device status: {change}"
    if prop in ("clock-frequency", "assigned-clock-rates"):
        return f"Clock rate: {change}"
    if prop == "bus-width":
        return f"Bus width: {change}"
    if prop == "reg":
        return "Register address or size changed"
    if prop.endswith("-microvolt"):
        return f"Voltage changed: {change}. Compare it with the schematic."
    if prop in ("interrupts", "interrupts-extended", "interrupt-parent", "interrupt-map"):
        return "Interrupt routing changed"
    if prop == "compatible":
        return "Compatible string changed: another driver may bind"
    return ""


# ── Main entry point ──────────────────────────────────────────────────────────

def smart_diff(path_a: str, path_b: str, preprocess: bool = False,
               include_dirs: Optional[list] = None) -> SmartDiffReport:
    """
    Load two device tree files (any mix of .dts / .dtb), parse them
    semantically, and return a SmartDiffReport.
    """
    tree_a = load_tree(path_a, preprocess, include_dirs)
    tree_b = load_tree(path_b, preprocess, include_dirs)
    if tree_a.from_dtb != tree_b.from_dtb:
        _drop_omitted(tree_b if tree_a.from_dtb else tree_a)
    return SmartDiffReport(path_a=path_a, path_b=path_b,
                           entries=diff_trees(tree_a.model, tree_b.model))


# ── Renderers ─────────────────────────────────────────────────────────────────

_COLOR = {
    "CHANGED": "\033[1;33m",   # yellow
    "ADDED":   "\033[1;32m",   # green
    "REMOVED": "\033[1;31m",   # red
    "RESET":   "\033[0m",
    "BOLD":    "\033[1m",
    "DIM":     "\033[2m",
    "CYAN":    "\033[1;36m",
}


def render_diff_text(
    report: SmartDiffReport, use_color: bool = True
) -> str:
    C = _COLOR if use_color else {k: "" for k in _COLOR}
    lines: List[str] = []

    banner = "SOCC SMART SEMANTIC DIFF"
    lines.append(f"{C['BOLD']}{'─' * 65}{C['RESET']}")
    lines.append(f"{C['BOLD']}{banner}{C['RESET']}")
    lines.append(f"{C['BOLD']}{'─' * 65}{C['RESET']}")
    lines.append(f"  A : {report.path_a}")
    lines.append(f"  B : {report.path_b}")
    lines.append(
        f"  Δ : {C['CHANGED']}{report.changed_count} changed{C['RESET']}  "
        f"{C['ADDED']}{report.added_count} added{C['RESET']}  "
        f"{C['REMOVED']}{report.removed_count} removed{C['RESET']}"
    )
    lines.append("")

    if not report.entries:
        lines.append(
            f"{C['ADDED']}[✓] Trees are semantically identical.{C['RESET']}"
        )
    else:
        cur_path = ""
        for e in report.entries:
            if e.path != cur_path:
                cur_path = e.path
                lines.append(f"\n{C['BOLD']}{e.path}{C['RESET']}")

            sc = C.get(e.kind, "")
            sym = {"CHANGED": "~", "ADDED": "+", "REMOVED": "-"}.get(e.kind, "?")

            if e.prop is None:
                lines.append(f"  {sc}[{sym}] <node> {e.kind.lower()}{C['RESET']}")
            elif e.kind == "CHANGED":
                lines.append(
                    f"  {sc}[~] {e.prop}{C['RESET']}"
                )
                lines.append(
                    f"      {C['REMOVED']}A: {_fmt_value(e.prop, e.value_a)}{C['RESET']}"
                )
                lines.append(
                    f"      {C['ADDED']}B: {_fmt_value(e.prop, e.value_b)}{C['RESET']}"
                )
            elif e.kind == "ADDED":
                lines.append(
                    f"  {sc}[+] {e.prop} = {_fmt_value(e.prop, e.value_b)}{C['RESET']}"
                )
            else:
                lines.append(
                    f"  {sc}[-] {e.prop} = {_fmt_value(e.prop, e.value_a)}{C['RESET']}"
                )

            if e.hint:
                lines.append(
                    f"      {C['DIM']}💡 {e.hint}{C['RESET']}"
                )

    lines.append(f"\n{C['BOLD']}{'─' * 65}{C['RESET']}")
    return "\n".join(lines)


def render_diff_markdown(report: SmartDiffReport) -> str:
    lines: List[str] = []
    lines.append(f"# Smart Semantic Diff")
    lines.append(f"")
    lines.append(f"| | |")
    lines.append(f"|---|---|")
    lines.append(f"| **A** | `{report.path_a}` |")
    lines.append(f"| **B** | `{report.path_b}` |")
    lines.append(f"| **Changed** | {report.changed_count} |")
    lines.append(f"| **Added** | {report.added_count} |")
    lines.append(f"| **Removed** | {report.removed_count} |")
    lines.append(f"")

    if not report.entries:
        lines.append("**Trees are semantically identical.**")
        return "\n".join(lines)

    cur_path = ""
    for e in report.entries:
        if e.path != cur_path:
            cur_path = e.path
            lines.append(f"## `{e.path}`")
            lines.append("")

        sym = {"CHANGED": "~", "ADDED": "+", "REMOVED": "-"}.get(e.kind, "?")
        if e.prop is None:
            lines.append(f"- `[{sym}]` *entire node {e.kind.lower()}*")
        elif e.kind == "CHANGED":
            lines.append(
                f"- `[~]` **{e.prop}**: "
                f"`{_fmt_value(e.prop, e.value_a)}` → "
                f"`{_fmt_value(e.prop, e.value_b)}`"
            )
        elif e.kind == "ADDED":
            lines.append(
                f"- `[+]` **{e.prop}** = `{_fmt_value(e.prop, e.value_b)}`"
            )
        else:
            lines.append(
                f"- `[-]` **{e.prop}** = `{_fmt_value(e.prop, e.value_a)}`"
            )
        if e.hint:
            lines.append(f"  - 💡 {e.hint}")

    lines.append("")
    return "\n".join(lines)


def render_diff_json(report: SmartDiffReport) -> str:
    data = {
        "a": report.path_a,
        "b": report.path_b,
        "summary": {
            "changed": report.changed_count,
            "added":   report.added_count,
            "removed": report.removed_count,
        },
        "entries": [
            {
                "kind":    e.kind,
                "path":    e.path,
                "prop":    e.prop,
                "value_a": str(e.value_a) if e.value_a is not None else None,
                "value_b": str(e.value_b) if e.value_b is not None else None,
                "hint":    e.hint,
            }
            for e in report.entries
        ],
    }
    return json.dumps(data, indent=2)
