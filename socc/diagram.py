"""Architecture diagram generator.

``socc generate-diagram board.dts --format mermaid``
``socc generate-diagram board.dts --format plantuml``
``socc generate-diagram board.dts --format dot``

Translates the in-memory ``SoC`` model into a human-readable topology
diagram that can be embedded in GitHub READMEs, Obsidian notes,
lab reports, or architecture documents.

────────────────────────────────────────────────────────────────────────────
Diagram types
────────────────────────────────────────────────────────────────────────────
  power     — Regulator supply tree  (who powers whom)
  clock     — Clock distribution tree
  bus       — I²C, SPI and MDIO controllers with the devices on them
  full      — All three: one graph in PlantUML and DOT, one block each in Mermaid

Only enabled nodes are drawn.

────────────────────────────────────────────────────────────────────────────
Supported output formats
────────────────────────────────────────────────────────────────────────────
  mermaid   — Mermaid.js graph (embeddable in GitHub Markdown, Obsidian)
  plantuml  — PlantUML component diagram
  dot       — Graphviz DOT language
"""

from __future__ import annotations

import re
from typing import Dict, List, Tuple

from socc import dt
from socc.model import SoC


# ── Graph of the enabled parts ────────────────────────────────────────────────


class _Graph:
    """Nodes with unique IDs and labelled edges, independent of the format."""

    def __init__(self) -> None:
        self.nodes: Dict[str, Tuple[str, str, str]] = {}  # key → (id, label, kind)
        self.edges: List[Tuple[str, str, str]] = []  # (from key, to key, label)

    def node(self, key: str, label: str, kind: str) -> None:
        if key not in self.nodes:
            base = re.sub(r"[^A-Za-z0-9_]", "_", key).strip("_") or "node"
            taken = {n[0] for n in self.nodes.values()}
            ident, count = base, 1
            while ident in taken:
                count += 1
                ident = f"{base}_{count}"
            self.nodes[key] = (ident, label, kind)

    def edge(self, a: str, b: str, label: str = "") -> None:
        if (a, b, label) not in self.edges:
            self.edges.append((a, b, label))


def _enabled_rails(soc: SoC) -> List[str]:
    return sorted(name for name in soc.power_tree.nodes
                  if dt.regulator_node(soc, name) is None
                  or soc.is_enabled(dt.regulator_node(soc, name)))


def _add_power(graph: _Graph, soc: SoC) -> None:
    rails = _enabled_rails(soc)
    paths = {soc.power_tree.nodes[name].path for name in rails}
    for name in rails:
        graph.node(f"rail {name}", f"{name}\n{dt.voltage_text(soc, name)}", "rail")
    for name in rails:
        parent = soc.power_tree.nodes[name].parent
        if parent in rails:
            graph.edge(f"rail {parent}", f"rail {name}")
    for key, node in dt.devices(soc):
        for supply in soc.device_supplies.get(key, []) if node.path not in paths else ():
            if supply in rails:
                graph.node(f"dev {node.path}", node.name, "device")
                graph.edge(f"rail {supply}", f"dev {node.path}", "powers")


def _add_clocks(graph: _Graph, soc: SoC) -> None:
    for name, clk in sorted(soc.clock_tree.clocks.items()):
        rate = f"\n{clk.rate / 1e6:g} MHz" if clk.rate else ""
        graph.node(f"clk {name}", f"{name}{rate}", "clock")
    for name, clk in sorted(soc.clock_tree.clocks.items()):
        if clk.parent in soc.clock_tree.clocks:
            graph.edge(f"clk {clk.parent}", f"clk {name}")
    for key, node in dt.devices(soc):
        for ref in soc.device_clocks.get(key, []):
            source = ref if ref in soc.clock_tree.clocks else ref.split(":", 1)[0]
            graph.node(f"clk {source}", source, "clock")
            graph.node(f"dev {node.path}", node.name, "device")
            graph.edge(f"clk {source}", f"dev {node.path}", "clocks")


def _add_buses(graph: _Graph, soc: SoC) -> None:
    """I2C, SPI and MDIO controllers with the devices on them."""
    for node in soc.nodes.values():
        address = dt.bus_address(node)
        if dt.bus_of(node) is None or address is None or not soc.is_enabled(node):
            continue
        graph.node(f"dev {node.parent.path}", node.parent.name, "device")
        graph.node(f"dev {node.path}", node.name, "device")
        graph.edge(f"dev {node.parent.path}", f"dev {node.path}", f"0x{address:x}")


_PARTS = {"power": _add_power, "clock": _add_clocks, "bus": _add_buses}


def _graph(soc: SoC, *parts: str) -> _Graph:
    graph = _Graph()
    for part in parts:
        _PARTS[part](graph, soc)
    return graph


# ── Renderers ─────────────────────────────────────────────────────────────────


def _mermaid(soc: SoC, part: str) -> str:
    def text(label: str) -> str:
        # Entities are the escapes of Mermaid labels
        return label.replace("&", "&amp;").replace('"', "&quot;").replace(
            "<", "&lt;").replace(">", "&gt;").replace("\n", "<br/>")

    graph = _graph(soc, part)
    shapes = {"rail": ('["', '"]'), "clock": ('(["', '"])'), "device": ('("', '")')}
    lines = ["graph LR"]
    for ident, label, kind in graph.nodes.values():
        lines.append(f"    n_{ident}{shapes[kind][0]}{text(label)}{shapes[kind][1]}")
    for a, b, label in graph.edges:
        arrow = f'-->|"{text(label)}"|' if label else "-->"
        lines.append(f"    n_{graph.nodes[a][0]} {arrow} n_{graph.nodes[b][0]}")
    if not graph.nodes:
        lines.append(f'    none["no {part} data in the device tree"]')
    return "```mermaid\n" + "\n".join(lines) + "\n```\n"


def _plantuml(soc: SoC, parts: List[str]) -> str:
    def text(label: str) -> str:
        return label.replace('"', "'").replace("\n", "\\n")

    graph = _graph(soc, *parts)
    lines = ["@startuml", "skinparam componentStyle rectangle", "left to right direction"]
    for ident, label, _ in graph.nodes.values():
        lines.append(f'component "{text(label)}" as n_{ident}')
    for a, b, label in graph.edges:
        lines.append(f"n_{graph.nodes[a][0]} --> n_{graph.nodes[b][0]}" + (f" : {text(label)}" if label else ""))
    lines.append("@enduml")
    return "\n".join(lines) + "\n"


def _dot(soc: SoC, parts: List[str]) -> str:
    def quote(label: str) -> str:
        return '"' + label.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'

    graph = _graph(soc, *parts)
    colors = {"rail": "lightyellow", "clock": "lightblue", "device": "lightgreen"}
    lines = ["digraph soc_topology {", "    rankdir=LR;",
             f"    label={quote(soc.name + ' topology')};", "    node [shape=box style=filled];"]
    for ident, label, kind in graph.nodes.values():
        lines.append(f"    n_{ident} [label={quote(label)} fillcolor={colors[kind]}];")
    for a, b, label in graph.edges:
        lines.append(f"    n_{graph.nodes[a][0]} -> n_{graph.nodes[b][0]}"
                     + (f" [label={quote(label)}]" if label else "") + ";")
    lines.append("}")
    return "\n".join(lines) + "\n"


# ── Main API ──────────────────────────────────────────────────────────────────


FORMATS = ("mermaid", "plantuml", "dot")
DIAGRAM_TYPES = ("power", "clock", "bus", "full")


def generate_diagram(soc: SoC, fmt: str = "mermaid",
                     diagram_type: str = "full") -> str:
    """Return the diagram as a string in the requested format.

    Parameters
    ----------
    soc:          Parsed SoC model.
    fmt:          One of 'mermaid', 'plantuml', 'dot'.
    diagram_type: One of 'power', 'clock', 'bus', 'full'.
    """
    fmt = fmt.lower()
    diagram_type = diagram_type.lower()

    parts = list(_PARTS) if diagram_type == "full" else [diagram_type]
    if fmt == "mermaid":
        return "\n".join(_mermaid(soc, part) for part in parts)
    if fmt == "plantuml":
        return _plantuml(soc, parts)
    if fmt == "dot":
        return _dot(soc, parts)

    raise ValueError(f"Unknown format {fmt!r}. Choose from: {FORMATS}")
