"""Device Tree Overlay (DTO) conflict detector.

Simulates the Linux kernel's DTS overlay apply logic in memory, then detects
any property, pin-mux, or node-address conflicts that would occur when the
given set of overlays is merged onto the base device tree.

Usage
─────
    from socc.overlay.merger import OverlayMerger

    merger = OverlayMerger("base.dts")
    merger.add_overlay("camera.dtbo")
    merger.add_overlay("display.dtbo")
    conflicts = merger.detect_conflicts()
    merged_model = merger.merged_model(soc_name="rk3588")

Merge Semantics (Linux-compatible)
───────────────────────────────────
1. Each overlay is applied in order, to the nodes that its ``&label`` blocks or
   ``fragment@N`` targets name.  Compiled overlays (.dtbo) are linked through
   ``__fixups__`` like scripts/dtc/libfdt/fdt_overlay.c does.
2. Changing a property of the base is what overlays are for; it is listed, but
   is no conflict.  A property that a previous overlay set to another value is a
   conflict; the last writer wins.
3. A target that does not exist is an error: Linux refuses such an overlay.
4. A pad with two functions, or two devices at one I2C address or SPI chip
   select, is an error if the overlays introduced it.

ConflictRecord fields
─────────────────────
- path        : DTS node path where the conflict occurs
- property    : property name
- change_type : "PROPERTY_OVERRIDE" | "TARGET_NOT_FOUND" | "PINMUX_CONFLICT" | "REG_ALIAS"
- severity    : "error" | "warning"
- source_a    : (filename, value) that first set the property
- source_b    : (filename, value) that tried to override it
- message     : human-readable description
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from socc import dt
from socc.model import SoC
from socc.parser.dts_mapper import dts_to_soc
from socc.parser.dts_parser import DTSParser, decode_source, parse_dts
from socc.visualize.pinmap import rockchip_board_pads


# ─────────────────────────────────────────────────────────────────────────────
# Data structures
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class ConflictRecord:
    """Describes a single DTS overlay merge conflict."""

    path: str                   # DTS node path
    property: str               # conflicting property name
    change_type: str            # see the module docstring
    severity: str               # "error" | "warning"
    source_a: Tuple[str, str]   # (filename, value) — earlier/base value
    source_b: Tuple[str, str]   # (filename, value) — override value
    message: str                # human-readable description
    suggestion: str = ""


# ─────────────────────────────────────────────────────────────────────────────
# Tree helpers
# ─────────────────────────────────────────────────────────────────────────────

Tree = Dict[str, Any]  # node as returned by parse_dts()


def _load(path: str, preprocess: bool = False, include_dirs: Sequence[str] = ()) -> Tree:
    """Parse a .dts, .dtso, .dtb or .dtbo file.

    ``/omit-if-no-ref/`` nodes stay, as ``dtc -@`` keeps them for overlays to refer to.
    """
    from socc.preprocess import UnpreprocessedDTSError, detect_unpreprocessed, is_dtb, preprocess_file
    if is_dtb(path):
        return parse_dts(preprocess_file(path))
    if preprocess:
        text = preprocess_file(path, include_dirs=list(include_dirs))
    else:
        text = decode_source(Path(path).read_bytes())
        problem = detect_unpreprocessed(text, path)
        if problem:
            raise UnpreprocessedDTSError(problem)
    return parse_dts(text, path=path, include_dirs=include_dirs, keep_unreferenced=True)


def _root(tree: Tree) -> Tree:
    for child in tree["children"]:
        if child["name"] in ("/", "{/}"):
            return child
    root = {"type": "node", "name": "/", "label": None, "labels": [],
            "properties": {}, "children": [], "line": None}
    tree["children"].insert(0, root)
    return root


def _walk(node: Tree, path: str = "") -> Iterator[Tuple[str, Tree]]:
    yield path or "/", node
    for child in node["children"]:
        yield from _walk(child, f"{path}/{child['name']}")


def _child(node: Tree, name: str) -> Optional[Tree]:
    return next((c for c in node["children"] if c["name"] == name), None)


def _at(root: Tree, path: str) -> Optional[Tree]:
    node: Optional[Tree] = root
    for part in path.split("/"):
        if part and node is not None:
            node = _child(node, part)
    return node


def _label_symbols(root: Tree) -> None:
    """Turn ``__symbols__`` (dtc -@) back into labels."""
    symbols = _child(root, "__symbols__")
    for label, path in (symbols["properties"].items() if symbols else ()):
        node = _at(root, path) if isinstance(path, str) else None
        if node is not None and label not in node["labels"]:
            node["labels"].append(label)
            node["label"] = node["label"] or label


def _cells(value: Any) -> List[Any]:
    """Cells of a decompiled property; dtc prints some of them as text."""
    parts = dt.flatten(value)
    if not any(isinstance(p, str) and not p.startswith("&") for p in parts):
        return parts
    raw = b"".join(p.encode("latin-1", "replace") + b"\0" for p in map(str, parts))
    return [int.from_bytes(raw[i:i + 4], "big") for i in range(0, len(raw), 4)]


def _phandle(node: Tree) -> int:
    cells = dt.flatten(node["properties"].get("phandle"))
    return cells[0] if cells and type(cells[0]) is int else 0


def _link_compiled(root: Tree, first_free: int) -> None:
    """Undo what dtc did to the references of a compiled overlay.

    Local phandles are renumbered so that they do not meet those of the base
    (``__local_fixups__``), external ones become ``&label`` (``__fixups__``).
    """
    def set_cell(path: str, prop: str, offset: int, change) -> None:
        node = _at(root, path)
        if node is not None and prop in node["properties"]:
            cells = _cells(node["properties"][prop])
            if offset // 4 < len(cells):
                cells[offset // 4] = change(cells[offset // 4])
                node["properties"][prop] = cells

    for _, node in _walk(root):
        if _phandle(node):
            node["properties"]["phandle"] = [_phandle(node) + first_free]
    local = _child(root, "__local_fixups__")
    for path, node in _walk(local) if local else ():
        for prop, offsets in node["properties"].items():
            for offset in _cells(offsets):
                # dtc 1.7 already prints "&label" here
                set_cell(path, prop, offset,
                         lambda cell: cell if isinstance(cell, str) else cell + first_free)
    fixups = _child(root, "__fixups__")
    for label, places in (fixups["properties"].items() if fixups else ()):
        for place in dt.flatten(places):
            path, prop, offset = place.rsplit(":", 2)
            set_cell(path, prop, int(offset), lambda cell: f"&{label}")


def _blocks(tree: Tree) -> Iterator[Tuple[str, Tree]]:
    """Yield ``(target, contents)`` of an overlay; target is a label or a path."""
    for child in tree["children"]:
        if child.get("override"):
            name = child["name"]
            yield (name.strip("{}") if name.startswith("{") else f"&{name}"), child
            continue
        if child["name"] != "/":
            continue
        plain = dict(child, children=[])
        for node in child["children"]:
            contents = _child(node, "__overlay__")
            if contents is not None:
                target = dt.flatten(node["properties"].get("target"))
                path = node["properties"].get("target-path")
                yield str(target[0] if target else path), contents
            elif not node["name"].startswith("__"):
                plain["children"].append(node)
        if plain["children"] or plain["properties"]:
            yield "/", plain


# ─────────────────────────────────────────────────────────────────────────────
# Hardware conflicts in a model
# ─────────────────────────────────────────────────────────────────────────────

_PIN_PROPS = ("pins", "pinmux", "allwinner,pins")


def used_pads(model: SoC) -> Dict[str, Dict[str, Set[str]]]:
    """pad → function → users, for the pin groups that enabled nodes select."""
    if model.is_built_on("rockchip"):
        return {pad: {function: {use["peripheral"]} for function in use["function"].split("; ")}
                for pad, use in rockchip_board_pads(model).items()}
    pads: Dict[str, Dict[str, Set[str]]] = {}
    for node in model.nodes.values():
        if not model.is_enabled(node) or "pinctrl-0" not in node.properties:
            continue
        for _, state, _ in model.phandle_args(node.properties["pinctrl-0"], None):
            for group in ([state] + state.children) if state is not None else ():
                function = str(group.properties.get("function", ""))
                for prop in _PIN_PROPS:
                    for pin in dt.flatten(group.properties.get(prop)):
                        if isinstance(pin, str) and function:
                            pads.setdefault(pin, {}).setdefault(function, set()).add(node.path)
    return pads


def _bus_users(model: SoC) -> Dict[Tuple[str, int], List[str]]:
    """(bus, address or chip select) → enabled devices."""
    users: Dict[Tuple[str, int], List[str]] = {}
    for node in model.nodes.values():
        address = dt.bus_address(node)
        if dt.bus_of(node) in ("i2c", "spi") and address is not None and model.is_enabled(node):
            users.setdefault((node.parent.path, address), []).append(node.path)
    return users


# ─────────────────────────────────────────────────────────────────────────────
# OverlayMerger
# ─────────────────────────────────────────────────────────────────────────────


class OverlayMerger:
    """Merge base DTS + N overlays and detect conflicts."""

    def __init__(self, base_dts: str, preprocess: bool = False, include_dirs: Sequence[str] = ()):
        self._source = (preprocess, include_dirs)
        self._base_path = base_dts
        self._overlay_paths: List[str] = []
        self._tree = _load(base_dts, *self._source)
        _label_symbols(_root(self._tree))
        self._base = copy.deepcopy(self._tree)
        # (path, property) → (value, overlay that set it)
        self._set_by: Dict[Tuple[str, str], Tuple[object, str]] = {}
        self._conflicts: List[ConflictRecord] = []
        # Base properties that an overlay changed: (path, property, old, new, overlay)
        self.overrides: List[Tuple[str, str, str, str, str]] = []

    # ── Public API ────────────────────────────────────────────────────────

    def add_overlay(self, dtbo_path: str) -> "OverlayMerger":
        """Add and apply a DTBO overlay file."""
        self._overlay_paths.append(dtbo_path)
        self._apply(dtbo_path)
        return self

    def detect_conflicts(self) -> List[ConflictRecord]:
        """Return all conflicts found after applying all overlays."""
        return self._conflicts + (self._hardware_conflicts() if self._overlay_paths else [])

    def merged_model(self, soc_name: str = "unknown") -> SoC:
        """Return the SoC model built from the fully merged tree."""
        return dts_to_soc(copy.deepcopy(self._tree), soc_name)

    def report(self, use_color: bool = True) -> str:
        """Return a formatted conflict report string."""
        conflicts = self.detect_conflicts()
        if not conflicts:
            line = "No overlay conflicts detected."
            if self.overrides:
                line += f"  {len(self.overrides)} propert(ies) of the base are changed."
            if use_color:
                try:
                    import click
                    return click.style(line, fg="green", bold=True)
                except ImportError:
                    pass
            return line

        lines: List[str] = []

        def _tag(sev: str) -> str:
            if not use_color:
                return "[E]" if sev == "error" else "[W]"
            try:
                import click
                if sev == "error":
                    return click.style("[E]", fg="red", bold=True)
                return click.style("[W]", fg="yellow")
            except ImportError:
                return "[E]" if sev == "error" else "[W]"

        lines.append(f"\n  {len(conflicts)} overlay conflict(s) found:\n")
        for c in conflicts:
            tag = _tag(c.severity)
            lines.append(f"  {tag} [{c.change_type}] {c.message}")
            lines.append(f"       Earlier value: {c.source_a[1]!r}  ← {c.source_a[0]}")
            lines.append(f"       Later value  : {c.source_b[1]!r}  ← {c.source_b[0]}")
            if c.suggestion:
                lines.append(f"       Suggestion   : {c.suggestion}")
            lines.append("")

        errors = sum(1 for c in conflicts if c.severity == "error")
        warns = len(conflicts) - errors
        summary = f"  Summary: {errors} error(s), {warns} warning(s)"
        if use_color:
            try:
                import click
                col = "red" if errors else "yellow"
                summary = click.style(summary, fg=col, bold=bool(errors))
            except ImportError:
                pass
        lines.append(summary + "\n")
        return "\n".join(lines)

    # ── Internal ──────────────────────────────────────────────────────────

    def _fail(self, src_name: str, change_type: str, path: str, message: str) -> None:
        self._conflicts.append(ConflictRecord(
            path=path, property="<file>", change_type=change_type, severity="error",
            source_a=(Path(self._base_path).name, ""), source_b=(src_name, path), message=message,
        ))

    def _apply(self, dts_path: str) -> None:
        """Parse *dts_path* and merge its blocks into the tree."""
        src_name = Path(dts_path).name
        try:
            overlay = _load(dts_path, *self._source)
        except Exception as e:
            self._fail(src_name, "PROPERTY_OVERRIDE", "/", f"Failed to parse '{src_name}': {e}")
            return

        base = _root(self._tree)
        overlay_root = _root(overlay)
        _label_symbols(overlay_root)
        if any(c["name"] in ("__fixups__", "__local_fixups__") for c in overlay_root["children"]):
            _link_compiled(overlay_root, max(_phandle(n) for _, n in _walk(base)))

        for target, contents in _blocks(overlay):
            found = next(((path, node) for path, node in _walk(base)
                          if path == target or target[:1] == "&" and target[1:] in node["labels"]),
                         None)
            if found is None:
                hint = ("" if target[:1] != "&" or any(n["labels"] for _, n in _walk(base)) else
                        "  The base has no labels: compile it with dtc -@ or use the .dts.")
                self._fail(src_name, "TARGET_NOT_FOUND", target,
                           f"'{src_name}' changes '{target}', which does not exist in the base "
                           f"or an earlier overlay.{hint}")
                continue
            path, node = found
            self._record(path, node, contents, src_name)
            DTSParser([])._merge_node(node, contents, in_tree=False)

    def _record(self, path: str, target: Tree, contents: Tree, src_name: str) -> None:
        """Compare the properties of *contents* with what *target* has now."""
        prefix = "" if path == "/" else path
        for below, node in _walk(contents, prefix):
            present = _at(target, below[len(prefix):])
            before = present["properties"] if present is not None else {}
            for prop, value in node["properties"].items():
                if prop == "phandle":
                    continue
                key = (below, prop)
                old, old_src = self._set_by.get(key, (before.get(prop), ""))
                if prop in before and str(old) != str(value):
                    if old_src == src_name:
                        pass  # the overlay refines its own node
                    elif not old_src:
                        self.overrides.append((below, prop, str(old), str(value), src_name))
                    else:
                        self._conflicts.append(ConflictRecord(
                            path=below,
                            property=prop,
                            change_type="PROPERTY_OVERRIDE",
                            severity="error" if prop in ("reg", "rockchip,pins", *_PIN_PROPS)
                            else "warning",
                            source_a=(old_src, str(old)),
                            source_b=(src_name, str(value)),
                            message=(
                                f"Node '{below}': two overlays set '{prop}' to different "
                                f"values; '{src_name}' wins"
                            ),
                            suggestion="Change the property in one of the overlays only.",
                        ))
                self._set_by[key] = (value, src_name)

    def _hardware_conflicts(self) -> List[ConflictRecord]:
        """Pads and bus addresses with two users that the base does not have."""
        before = dts_to_soc(copy.deepcopy(self._base), "unknown")
        after = self.merged_model()
        names = " + ".join(Path(p).name for p in self._overlay_paths)
        conflicts: List[ConflictRecord] = []
        old_pads = used_pads(before)
        for pad, functions in sorted(used_pads(after).items()):
            if len(functions) < 2 or set(old_pads.get(pad, ())) == set(functions):
                continue
            users = sorted(set().union(*functions.values()))
            conflicts.append(ConflictRecord(
                path=pad, property="pins", change_type="PINMUX_CONFLICT", severity="error",
                source_a=(Path(self._base_path).name, ", ".join(sorted(old_pads.get(pad, ()))) or "unused"),
                source_b=(names, ", ".join(sorted(functions))),
                message=(f"Pin '{pad}' gets more than one function: {', '.join(sorted(functions))} "
                         f"(used by {'; '.join(users)})"),
                suggestion="A pad has one function at a time. Disable one of the users.",
            ))
        old_users = _bus_users(before)
        for key, nodes in sorted(_bus_users(after).items()):
            if len(nodes) > 1 and old_users.get(key) != nodes:
                conflicts.append(ConflictRecord(
                    path=nodes[-1], property="reg", change_type="REG_ALIAS", severity="error",
                    source_a=(Path(self._base_path).name, ", ".join(old_users.get(key, [])) or "unused"),
                    source_b=(names, ", ".join(nodes)),
                    message=f"{len(nodes)} enabled devices use address 0x{key[1]:x} on {key[0]}",
                    suggestion="Disable the device that is not fitted.",
                ))
        return conflicts


__all__ = ["OverlayMerger", "ConflictRecord"]
