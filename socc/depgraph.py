"""
Power & Clock Dependency Graph Analyser
========================================

Builds two directed graphs from the ``*-supply`` and ``clocks`` references of
the tree and reports:

  1. **Cycles.**  Power: a rail that is, through ``vin-supply``, its own
     source.  Clock: the same for nodes with a single output
     (``#clock-cells = <0>``).  A loop through a provider with several outputs
     proves nothing: in sdm845.dtsi the clock controller takes clocks from the
     PCIe PHY and the PHY takes others from it.

  2. **References to a node that does not exist.**

  3. **Fan-out**: a rail or clock with more consumers than a given limit.
     There is no default: many consumers on one rail are normal, and rule
     PD-005 of ``socc check`` compares them with the mainline boards.

CLI entry:
  socc analyze deps board.dts
  socc analyze deps board.dts --fan-out-limit 8
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Set, Tuple

from socc.model import SoC, IRNode
from socc.model.soc import _flatten
from socc.refs import references


# ── Graph representation ──────────────────────────────────────────────────────

@dataclass
class DepNode:
    name:   str
    kind:   str   # "supply" | "clock"
    domain: str   # "power" | "clock"


@dataclass
class DepIssue:
    severity:    str
    rule_id:     str
    description: str
    path:        List[str]   # nodes involved (cycle path or orphan reference)
    suggestion:  str


@dataclass
class DepGraphReport:
    nodes:         List[DepNode]  = field(default_factory=list)
    issues:        List[DepIssue] = field(default_factory=list)
    fatal_count:   int = 0
    error_count:   int = 0
    warning_count: int = 0

    @property
    def pass_result(self) -> bool:
        return self.fatal_count == 0 and self.error_count == 0


# ── Graph builder ─────────────────────────────────────────────────────────────

class DirectedGraph:
    """Minimal adjacency-list directed graph."""

    def __init__(self) -> None:
        self._adj: Dict[str, Set[str]] = defaultdict(set)
        self._nodes: Set[str] = set()

    def add_node(self, name: str) -> None:
        self._nodes.add(name)
        if name not in self._adj:
            self._adj[name] = set()

    def add_edge(self, src: str, dst: str) -> None:
        """Edge: src depends-on dst  (src consumes dst's output)."""
        self.add_node(src)
        self.add_node(dst)
        self._adj[src].add(dst)

    @property
    def nodes(self) -> Set[str]:
        return self._nodes

    def successors(self, node: str) -> Set[str]:
        return self._adj.get(node, set())

    def predecessors(self, node: str) -> List[str]:
        return [n for n, nbrs in self._adj.items() if node in nbrs]

    def fan_out(self, node: str) -> int:
        """How many nodes directly depend on ``node``."""
        return sum(1 for _, nbrs in self._adj.items() if node in nbrs)

    # ── Algorithms ────────────────────────────────────────────────────────────

    def find_cycles(self) -> List[List[str]]:
        """
        Return all elementary cycles as lists of node names (iterative DFS +
        back-edge detection; practical for large DTS graphs without hitting
        Python's recursion limit).

        Each returned list represents a cycle: [A, B, C, A] means A→B→C→A.
        """
        visited: Set[str] = set()
        cycles: List[List[str]] = []
        seen_norm: Set[Tuple[str, ...]] = set()

        for start in sorted(self._nodes):
            if start in visited:
                continue
            visited.add(start)
            # Explicit DFS stack: (node, iterator over its successors)
            stack: List[Tuple[str, Iterator[str]]] = [
                (start, iter(sorted(self._adj.get(start, []))))
            ]
            path: List[str] = [start]
            on_path: Set[str] = {start}

            while stack:
                node, nbrs = stack[-1]
                descended = False
                for nbr in nbrs:
                    if nbr not in visited:
                        visited.add(nbr)
                        stack.append(
                            (nbr, iter(sorted(self._adj.get(nbr, []))))
                        )
                        path.append(nbr)
                        on_path.add(nbr)
                        descended = True
                        break
                    if nbr in on_path:
                        # Back-edge found → extract cycle
                        idx = path.index(nbr)
                        cycle = path[idx:] + [nbr]
                        norm = _normalise_cycle(cycle)
                        if norm not in seen_norm:
                            seen_norm.add(norm)
                            cycles.append(cycle)
                if not descended:
                    stack.pop()
                    path.pop()
                    on_path.discard(node)

        return cycles

    def topological_order(self) -> Optional[List[str]]:
        """Kahn's algorithm. Returns None if a cycle exists."""
        in_degree: Dict[str, int] = {n: 0 for n in self._nodes}
        for src in self._nodes:
            for dst in self._adj.get(src, []):
                in_degree[dst] = in_degree.get(dst, 0) + 1

        queue: deque = deque(n for n, d in in_degree.items() if d == 0)
        order: List[str] = []
        while queue:
            n = queue.popleft()
            order.append(n)
            for nbr in sorted(self._adj.get(n, [])):
                in_degree[nbr] -= 1
                if in_degree[nbr] == 0:
                    queue.append(nbr)
        return order if len(order) == len(self._nodes) else None


def _normalise_cycle(cycle: List[str]) -> Tuple[str, ...]:
    """Rotate cycle to start at the lexicographically smallest node."""
    if not cycle:
        return ()
    # cycle = [A, B, C, A] — last element is repeat of first
    body = cycle[:-1]
    min_idx = body.index(min(body))
    rotated = body[min_idx:] + body[:min_idx]
    return tuple(rotated)


# ── SoC graph construction ────────────────────────────────────────────────────

def _is_supply(prop: str) -> bool:
    return prop.endswith("-supply")


def _is_clock(prop: str) -> bool:
    return prop == "clocks"


def _build_graph(soc: SoC, is_dep) -> DirectedGraph:
    """Edges run from each consumer to its supplier; nodes are tree paths."""
    g = DirectedGraph()
    for path, node in soc.nodes.items():
        for prop, ref in references(soc, node):
            if is_dep(prop) and ref.path:
                g.add_edge(path, ref.path)
    return g


def build_power_graph(soc: SoC) -> DirectedGraph:
    """Consumer -> regulator, for every ``*-supply`` property."""
    return _build_graph(soc, _is_supply)


def build_clock_graph(soc: SoC) -> DirectedGraph:
    """Consumer -> clock provider, for every ``clocks`` property."""
    return _build_graph(soc, _is_clock)


def _single_output(node: IRNode) -> bool:
    return _flatten(node.properties.get("#clock-cells")) == [0]


def _name(soc: SoC, path: str) -> str:
    """The first label of a node, else its path."""
    return next((label for label, target in soc.labels.items() if target == path), path)


# ── Issue checkers ────────────────────────────────────────────────────────────

def check_cycles(soc: SoC, g: DirectedGraph, domain: str) -> List[DepIssue]:
    issues: List[DepIssue] = []
    for cycle in g.find_cycles():
        names = [_name(soc, path) for path in cycle]
        issues.append(DepIssue(
            severity="FATAL",
            rule_id=f"DG-C{'P' if domain == 'power' else 'K'}01",
            description=(
                f"{'Power supply' if domain == 'power' else 'Clock'} "
                f"dependency cycle detected: {' → '.join(names)}"
            ),
            path=names,
            suggestion=(
                "Each of them needs the next one first, so none can start. "
                "One of these references is wrong; compare them with the schematic."
            ),
        ))
    return issues


def check_orphans(soc: SoC, domain: str) -> List[DepIssue]:
    """Find supply and clock references that point to no node."""
    if soc.is_overlay:
        return []  # labels of the base tree are unknown here
    is_dep = _is_supply if domain == "power" else _is_clock
    issues: List[DepIssue] = []
    for path, node in soc.nodes.items():
        for prop, ref in references(soc, node):
            if not is_dep(prop) or ref.path is not None:
                continue
            issues.append(DepIssue(
                severity="ERROR",
                rule_id=f"DG-O{'P' if domain == 'power' else 'K'}01",
                description=(
                    f"{'Supply' if domain == 'power' else 'Clock'} reference to "
                    f"undefined node: {prop} of '{path}' names '{ref.text}'"
                ),
                path=[path, ref.text],
                suggestion=(
                    f"Define '{ref.text}' or correct {prop}. The device cannot get "
                    f"this {'supply' if domain == 'power' else 'clock'}."
                ),
            ))
    return issues


def check_fan_out(soc: SoC, limit: int) -> List[DepIssue]:
    """Warn about a rail or a single clock output with more than ``limit`` consumers."""
    consumers: Dict[Tuple[str, str, Tuple[int, ...]], Set[str]] = defaultdict(set)
    for path, node in soc.nodes.items():
        for prop, value in node.properties.items():
            if _is_supply(prop):
                for _, target, _ in soc.phandle_args(value, None):
                    if target is not None:
                        consumers["power", target.path, ()].add(path)
            elif _is_clock(prop):
                for _, target, args in soc.phandle_args(value, "#clock-cells"):
                    if target is not None:
                        consumers["clock", target.path, tuple(args)].add(path)

    issues: List[DepIssue] = []
    for (domain, source, spec), users in consumers.items():
        if len(users) <= limit:
            continue
        name = " ".join([_name(soc, source), *map(str, spec)])
        issues.append(DepIssue(
            severity="WARNING",
            rule_id=f"DG-F{'P' if domain == 'power' else 'K'}01",
            description=(
                f"High fan-out: '{name}' ({domain}) drives {len(users)} consumers (limit: {limit})"
            ),
            path=[name] + sorted(users)[:6] + (
                [f"... +{len(users) - 6} more"] if len(users) > 6 else []
            ),
            suggestion="Compare these references with the schematic.",
        ))
    return issues


# ── Main entry point ──────────────────────────────────────────────────────────

def check_deps(soc: SoC, fan_out_limit: Optional[int] = None) -> DepGraphReport:
    """Full dependency graph audit. Returns a DepGraphReport."""
    pg = build_power_graph(soc)
    cg = build_clock_graph(soc)
    single = DirectedGraph()
    for path in cg.nodes:
        for target in cg.successors(path):
            if _single_output(soc.nodes[path]) and _single_output(soc.nodes[target]):
                single.add_edge(path, target)

    issues = check_cycles(soc, pg, "power") + check_cycles(soc, single, "clock")
    issues += check_orphans(soc, "power") + check_orphans(soc, "clock")
    if fan_out_limit is not None:
        issues += check_fan_out(soc, fan_out_limit)
    _order = {"FATAL": 0, "ERROR": 1, "WARNING": 2, "INFO": 3}
    issues.sort(key=lambda i: _order.get(i.severity, 9))

    report = DepGraphReport(issues=issues)
    report.nodes = ([DepNode(name=n, kind="supply", domain="power") for n in sorted(pg.nodes)]
                    + [DepNode(name=n, kind="clock", domain="clock") for n in sorted(cg.nodes)])
    report.fatal_count   = sum(1 for i in issues if i.severity == "FATAL")
    report.error_count   = sum(1 for i in issues if i.severity == "ERROR")
    report.warning_count = sum(1 for i in issues if i.severity == "WARNING")
    return report


# ── Renderer ──────────────────────────────────────────────────────────────────

_COLOR = {
    "FATAL":   "\033[1;35m",
    "ERROR":   "\033[1;31m",
    "WARNING": "\033[1;33m",
    "INFO":    "\033[1;36m",
    "RESET":   "\033[0m",
    "BOLD":    "\033[1m",
    "DIM":     "\033[2m",
    "GREEN":   "\033[1;32m",
}


def render_dep_report(
    report: DepGraphReport, use_color: bool = True
) -> str:
    C = _COLOR if use_color else {k: "" for k in _COLOR}
    lines: List[str] = []

    banner = "SOCC POWER & CLOCK DEPENDENCY GRAPH ANALYSER"
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    lines.append(f"{C['BOLD']}{banner}{C['RESET']}")
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    count = {d: sum(n.domain == d for n in report.nodes) for d in ("power", "clock")}
    lines.append(f"  Nodes analysed  : {C['BOLD']}{count['power']}{C['RESET']} power, "
                 f"{C['BOLD']}{count['clock']}{C['RESET']} clock")
    lines.append(
        f"  Issues found    : "
        f"{C['FATAL']}{report.fatal_count} FATAL{C['RESET']}  "
        f"{C['ERROR']}{report.error_count} ERROR{C['RESET']}  "
        f"{C['WARNING']}{report.warning_count} WARNING{C['RESET']}"
    )
    lines.append("")

    if not report.nodes:
        lines.append("No supply or clock references in this tree.")
    elif not report.issues:
        lines.append(
            f"{C['GREEN']}[✓] No dependency cycles or orphan references.{C['RESET']}"
        )
    else:
        for issue in report.issues:
            sc = C.get(issue.severity, "")
            lines.append(
                f"{sc}[{issue.severity}] {issue.rule_id}{C['RESET']} "
                f"{issue.description}"
            )
            if issue.path:
                lines.append(
                    f"  {C['DIM']}Path: {' → '.join(issue.path)}{C['RESET']}"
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
