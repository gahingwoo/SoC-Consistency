"""
DTS Zombie-Node Garbage Collector
===================================

Lists the nodes that are *disabled* and that nothing in use refers to.  Such a
node costs DTB size only.  It is a candidate for removal, not an error: a
bootloader or an overlay may still enable it.

The analyser:
  1. Takes every enabled node as live.
  2. Follows the references of live nodes (labels, paths and, in a DTB,
     phandles).  A reference into a disabled node keeps that whole node.
  3. Reports each remaining ``status = "disabled"`` node once, together with
     its children.  Other states ("reserved": in use by firmware) are kept.

CLI entry:
  socc analyze gc board.dts
  socc analyze gc board.dts --format text|json
  socc analyze gc board.dts --threshold 4   # exit 1 when >= 4 are found
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List

from socc.model import SoC, IRNode
from socc.model.soc import _flatten
from socc.refs import references


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class ZombieNode:
    name:      str
    path:      str
    status:    str
    ref_count: int   # references from other unused nodes
    # Estimated size of the compiled node with its children
    est_bytes: int = 0


@dataclass
class GCReport:
    zombie_nodes:   List[ZombieNode] = field(default_factory=list)
    alive_count:    int = 0
    zombie_count:   int = 0
    est_saved_bytes: int = 0

    @property
    def pass_result(self) -> bool:
        return self.zombie_count == 0


# ── Node size estimator ──────────────────────────────────────────────────────

def _value_bytes(value: Any) -> int:
    if value is True:
        return 0
    return sum(len(v.encode("utf-8", "replace")) + 1
               if isinstance(v, str) and not v.startswith("&") else 4
               for v in _flatten(value))


def _estimate_node_bytes(node: IRNode) -> int:
    """Size of *node* in the structure block of a flattened device tree.

    A node takes a begin token, its name and an end token, a property three
    header cells and its value, all padded to 4 bytes.  Property names are
    shared by all nodes and not counted.
    """
    def pad(size: int) -> int:
        return (size + 3) & ~3

    return (8 + pad(len(node.name) + 1)
            + sum(12 + pad(_value_bytes(v)) for v in node.properties.values()))


# ── Main entry point ──────────────────────────────────────────────────────────

def _subtree(node: IRNode) -> Iterator[IRNode]:
    yield node
    for child in node.children:
        yield from _subtree(child)


def run_gc(soc: SoC) -> GCReport:
    """Return the disabled nodes that no node in use refers to."""
    # Every node that is not enabled, mapped to its topmost disabled ancestor.
    owner: Dict[str, str] = {}
    for node in soc.nodes.values():
        if not soc.is_enabled(node):
            top = node
            while top.parent is not None and not soc.is_enabled(top.parent):
                top = top.parent
            owner[node.path] = top.path

    targets = {path: [ref.path for _, ref in references(soc, node) if ref.path]
               for path, node in soc.nodes.items()}
    kept = set()
    queue = [path for path in soc.nodes if path not in owner]
    while queue:
        for target in targets[queue.pop()]:
            top = owner.get(target)
            if top is not None and top not in kept:
                kept.add(top)
                queue += [n.path for n in _subtree(soc.nodes[top])]

    report = GCReport()
    unused = set()
    for path in sorted(set(owner.values()) - kept):
        node = soc.nodes[path]
        if _flatten(node.properties.get("status"))[0] != "disabled":
            continue
        members = {n.path: n for n in _subtree(node)}
        unused.update(members)
        report.zombie_nodes.append(ZombieNode(
            name=node.name,
            path=path,
            status="disabled",
            ref_count=sum(t in members for source, refs in targets.items()
                          if source not in members for t in refs),
            est_bytes=sum(_estimate_node_bytes(n) for n in members.values()),
        ))
    report.alive_count = len(soc.nodes) - len(unused)
    report.zombie_count = len(report.zombie_nodes)
    report.est_saved_bytes = sum(z.est_bytes for z in report.zombie_nodes)
    return report


# ── Renderer ──────────────────────────────────────────────────────────────────

_COLOR = {
    "WARN":  "\033[1;33m",
    "OK":    "\033[1;32m",
    "RED":   "\033[1;31m",
    "RESET": "\033[0m",
    "BOLD":  "\033[1m",
    "DIM":   "\033[2m",
    "CYAN":  "\033[1;36m",
}


def render_gc_text(report: GCReport, use_color: bool = True) -> str:
    C = _COLOR if use_color else {k: "" for k in _COLOR}
    lines: List[str] = []

    banner = "SOCC DTS ZOMBIE-NODE GARBAGE COLLECTOR"
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    lines.append(f"{C['BOLD']}{banner}{C['RESET']}")
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    lines.append(f"  Alive nodes   : {C['BOLD']}{report.alive_count}{C['RESET']}")
    lines.append(
        f"  Zombie nodes  : "
        f"{C['WARN'] if report.zombie_count else C['OK']}"
        f"{report.zombie_count}{C['RESET']}"
    )
    if report.est_saved_bytes:
        kb = report.est_saved_bytes / 1024
        lines.append(
            f"  Est. DTB savings: {C['CYAN']}{report.est_saved_bytes} bytes"
            f" (~{kb:.1f} KiB){C['RESET']}"
        )
    lines.append("")

    if not report.zombie_nodes:
        lines.append(f"{C['OK']}[✓] No zombie nodes found.{C['RESET']}")
    else:
        lines.append(
            f"{C['WARN']}[CLEANUP] Found {report.zombie_count} disabled nodes "
            f"that nothing in use refers to.{C['RESET']}"
        )
        for z in sorted(report.zombie_nodes, key=lambda n: n.path):
            lines.append(
                f"  {C['DIM']}•{C['RESET']} {z.path}"
            )
            lines.append(
                f"    {C['DIM']}Status: {z.status}{C['RESET']}  "
                f"{C['DIM']}refs: {z.ref_count}  "
                f"~{z.est_bytes} bytes{C['RESET']}"
            )
        lines.append("")
        lines.append(
            f"  {C['DIM']}💡 Removing them makes the DTB about "
            f"{report.est_saved_bytes / 1024:.1f} KiB smaller. Keep a node that a "
            f"bootloader or an overlay enables.{C['RESET']}"
        )

    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    return "\n".join(lines)


def render_gc_json(report: GCReport) -> str:
    return json.dumps({
        "alive_count":    report.alive_count,
        "zombie_count":   report.zombie_count,
        "est_saved_bytes": report.est_saved_bytes,
        "zombies": [
            {
                "name":      z.name,
                "path":      z.path,
                "status":    z.status,
                "ref_count": z.ref_count,
                "est_bytes": z.est_bytes,
            }
            for z in report.zombie_nodes
        ],
    }, indent=2)
