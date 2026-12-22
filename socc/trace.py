"""DTBO property trace engine.

Usage:
    socc trace /soc/i2c@fe2b0000 base.dts [overlay1.dtbo [overlay2.dtbo ...]]

Shows how a given node's properties evolve as overlay files are applied
on top of the base DTS, so you can spot silent overrides.

Output example:

    [TRACE] Property 'status' on /soc/i2c@fe2b0000:
      1. base.dts           : "disabled"
      2. rock-5b.dts        : "okay"        ← last change
      3. camera.dtbo        : "disabled"    ← SILENT OVERRIDE

For every property that changes across the layer stack, the tool marks
the final value and highlights unexpected reversions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from socc.model import SoC


# ── Data structures ───────────────────────────────────────────────────────────


@dataclass
class PropertyChange:
    """Describes the value of a property at one layer in the stack."""
    layer_index: int
    layer_name: str          # filename (basename)
    layer_path: str          # full path
    value: Any               # the value after this layer
    is_new: bool = False     # first time this property appears
    is_changed: bool = False # different from previous layer


@dataclass
class PropertyTrace:
    """Full trace of a single property across all layers."""
    property_name: str
    node_path: str
    changes: List[PropertyChange] = field(default_factory=list)

    @property
    def final_value(self) -> Any:
        return self.changes[-1].value if self.changes else None

    @property
    def has_silent_override(self) -> bool:
        """True if a later layer reverts a previously set value."""
        if len(self.changes) < 3:
            return False
        # Look for a value that goes A → B → A (or any revert)
        seen: List[Any] = []
        for ch in self.changes:
            if ch.is_changed and seen:
                if ch.value == seen[-2] if len(seen) >= 2 else False:
                    return True
            seen.append(ch.value)
        return False


@dataclass
class TraceReport:
    node_path: str
    layers: List[str]        # ordered list of layer file names
    traces: List[PropertyTrace]
    problems: List[str] = field(default_factory=list)  # overlays that do not apply


class _Deleted:
    def __repr__(self) -> str:
        return "(deleted)"


DELETED = _Deleted()


# ── DTS/overlay loading helpers ───────────────────────────────────────────────


def _find_node(model: SoC, node_path: str) -> Optional[Any]:
    """Find a node by path, label or, if it is unique, node name."""
    name = node_path.strip("/")
    node = model.nodes.get("/" + name) or model.nodes.get(model.labels.get(name.lstrip("&"), ""))
    if node is None:
        named = [n for n in model.nodes.values() if n.name == name.rsplit("/", 1)[-1]]
        node = named[0] if len(named) == 1 else None
    return node


# ── Core trace logic ──────────────────────────────────────────────────────────


def trace_node(
    node_path: str,
    base_dts: str,
    overlays: List[str],
    soc_name: str = "generic",
    preprocess: bool = False,
    include_dirs: Sequence[str] = (),
) -> TraceReport:
    """
    Load *base_dts* and apply each overlay in order.  At each layer, record
    the property values of the node at *node_path*.

    Returns a TraceReport with per-property change history.
    """
    all_layers = [base_dts] + list(overlays)
    layer_names = [Path(p).name for p in all_layers]

    # Accumulate property snapshots per layer using the overlay merger
    snapshots: List[Tuple[str, Dict[str, Any]]] = []

    from socc.overlay.merger import OverlayMerger
    merger = OverlayMerger(base_dts, preprocess, include_dirs)
    for layer_path in all_layers:
        if layer_path is not all_layers[0]:
            merger.add_overlay(layer_path)
        node = _find_node(merger.merged_model(soc_name), node_path)
        snapshots.append((layer_path, dict(node.properties) if node else {}))
    problems = [c.message for c in merger.detect_conflicts() if c.property == "<file>"]

    # Build per-property traces
    all_props: Dict[str, List[Tuple[int, str, str, Any]]] = {}
    # all_props[prop] = [(layer_idx, layer_name, layer_path, value), ...]

    for idx, (lpath, props) in enumerate(snapshots):
        lname = Path(lpath).name
        for prop, val in props.items():
            all_props.setdefault(prop, [])
            all_props[prop].append((idx, lname, lpath, val))
        for prop, entries in all_props.items():
            if prop not in props and entries[-1][3] is not DELETED:
                entries.append((idx, lname, lpath, DELETED))

    traces: List[PropertyTrace] = []
    for prop_name, entries in sorted(all_props.items()):
        pt = PropertyTrace(property_name=prop_name, node_path=node_path)
        prev_val = None
        prev_set = False

        for layer_idx, lname, lpath, val in entries:
            changed = prev_set and (val != prev_val)
            new     = not prev_set
            pt.changes.append(PropertyChange(
                layer_index=layer_idx,
                layer_name=lname,
                layer_path=lpath,
                value=val,
                is_new=new,
                is_changed=changed,
            ))
            prev_val = val
            prev_set = True

        traces.append(pt)

    return TraceReport(
        node_path=node_path,
        layers=layer_names,
        traces=traces,
        problems=problems,
    )


# ── Rendering ─────────────────────────────────────────────────────────────────


def render_trace_report(report: TraceReport, use_color: bool = True) -> str:
    """Render the trace report as a human-readable string."""
    import click

    lines: List[str] = []
    header = f"[TRACE] Node: {report.node_path}"
    lines.append(click.style(header, fg="cyan", bold=True) if use_color else header)
    lines.append(f"  Layers applied ({len(report.layers)}): " + " → ".join(report.layers))
    lines.append("")

    for problem in report.problems:
        lines.append(f"  Error: {problem}")

    if not report.traces:
        msg = "  (node not found in any layer)"
        lines.append(click.style(msg, fg="yellow") if use_color else msg)
        return "\n".join(lines)

    # Show only properties that change across layers (or are interesting)
    interesting = [
        t for t in report.traces
        if any(c.is_changed for c in t.changes)
        or t.changes[0].layer_index > 0  # added by an overlay
        or t.property_name in ("status", "compatible", "reg", "clocks", "pinctrl-0")
    ]
    if not interesting:
        interesting = report.traces  # show all if nothing changed

    for pt in interesting:
        prop_header = f"  Property '{pt.property_name}':"
        lines.append(click.style(prop_header, bold=True) if use_color else prop_header)

        for ch in pt.changes:
            val_str = repr(ch.value) if not isinstance(ch.value, str) else f'"{ch.value}"'
            marker = ""
            if ch.is_changed:
                marker = " ← changed"
                if pt.has_silent_override:
                    marker = " ← SILENT OVERRIDE"
            elif ch.is_new:
                marker = " ← first set"

            line = f"    {ch.layer_index + 1}. {ch.layer_name:<30s} : {val_str}"
            if use_color and marker:
                color = "red" if "SILENT" in marker else "yellow"
                line += click.style(marker, fg=color, bold=True)
            else:
                line += marker
            lines.append(line)
        lines.append("")

    return "\n".join(lines)
