"""
ISO 26262 / IEC 61508 Functional-Safety Isolation Auditor

Concept: a "Safety Island" is any DTS node annotated with
  socc,safety-asil = "B"         (or "A", "C", "D")
  or: secure-status = "okay"

For each such node the engine compares, over the enabled devices of the tree:
  1. the supplies up to the root, including the PMIC they come from,
  2. the clocks and the controller they come from,
  3. the interrupt controller,
  4. the GPIO banks of its pads.

What the device tree does not state is reported as not determined.  The result
is input for a safety analysis, not an assessment: a device tree says nothing
about fault rates, diagnostics or the hardware design.

CLI entry:
  socc generate-compliance board.dts --standard iso26262-asil-b
  socc generate-compliance board.dts --standard iec61508-sil2 -o report.md
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Tuple

from socc import dt
from socc.model import SoC, IRNode
from socc.overlay.merger import used_pads


# ─────────────────────────────────────────────────────────────────────────────
# Data model
# ─────────────────────────────────────────────────────────────────────────────

KNOWN_STANDARDS = {
    "iso26262-asil-a": ("ISO 26262", "ASIL A", "Automotive – lowest integrity"),
    "iso26262-asil-b": ("ISO 26262", "ASIL B", "Automotive – moderate integrity"),
    "iso26262-asil-c": ("ISO 26262", "ASIL C", "Automotive – high integrity"),
    "iso26262-asil-d": ("ISO 26262", "ASIL D", "Automotive – highest integrity"),
    "iec61508-sil1":   ("IEC 61508", "SIL 1",  "Industrial – low safety integrity"),
    "iec61508-sil2":   ("IEC 61508", "SIL 2",  "Industrial – medium safety integrity"),
    "iec61508-sil3":   ("IEC 61508", "SIL 3",  "Industrial – high safety integrity"),
    "iec61508-sil4":   ("IEC 61508", "SIL 4",  "Industrial – highest safety integrity"),
}


@dataclass
class IsolationCheck:
    """Result of a single isolation check for one safety-island node."""
    passed: Optional[bool]  # None: the device tree does not say
    category: str         # "power" | "clock" | "interrupt" | "pinmux"
    description: str
    evidence: str         # what was found
    risk: str = ""        # if failed, what the consequence is


@dataclass
class SafetyNodeReport:
    node_path: str
    node_name: str
    asil_level: str
    compatible: str
    checks: List[IsolationCheck] = field(default_factory=list)
    trm_ref: str = ""

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def violation_count(self) -> int:
        return sum(1 for c in self.checks if c.passed is False)


@dataclass
class ComplianceReport:
    dts_path: str
    standard_id: str
    standard_name: str
    asil_level: str
    standard_desc: str
    generated_at: str
    soc_name: str
    safety_nodes: List[SafetyNodeReport] = field(default_factory=list)

    @property
    def total_violations(self) -> int:
        return sum(n.violation_count for n in self.safety_nodes)

    @property
    def overall_pass(self) -> bool:
        return bool(self.safety_nodes) and all(n.passed for n in self.safety_nodes)

    @property
    def result(self) -> str:
        if not self.safety_nodes:
            return "NOT EVALUATED (no safety node)"
        if self.total_violations:
            return f"FAIL ({self.total_violations} violation(s))"
        return "PASS" if self.overall_pass else "NOT DETERMINED (see the checks)"


# ─────────────────────────────────────────────────────────────────────────────
# Safety-node detection
# ─────────────────────────────────────────────────────────────────────────────

def _is_safety_node(node) -> bool:
    """Return True if the DTS node is tagged as safety-critical."""
    props = node.properties
    asil = props.get("socc,safety-asil") or props.get("safety-asil")
    if asil:
        return True
    secure = props.get("secure-status")
    if secure in ("okay", "ok"):
        return True
    # Heuristic: nodes named "can", "braking", "ecu", "safety" in the path
    # As whole words: "ecu" is in "secure"
    return re.search(r"(?<![a-z])(can-bus|braking|ecu|safety)(?![a-z])", node.path.lower()) is not None


def _asil_level(node) -> str:
    props = node.properties
    asil = props.get("socc,safety-asil") or props.get("safety-asil")
    if asil:
        return str(asil).upper().strip('"')
    return "not stated"


# ─────────────────────────────────────────────────────────────────────────────
# Power chain tracing
# ─────────────────────────────────────────────────────────────────────────────

def _power_chain(device_name: str, soc: SoC) -> List[str]:
    """Return the full supply chain from device → root regulator."""
    chain: List[str] = []
    supplies = soc.device_supplies.get(device_name, [])
    visited: Set[str] = set()
    queue = list(supplies)
    while queue:
        supply = queue.pop(0)
        if supply in visited:
            continue
        visited.add(supply)
        chain.append(supply)
        reg = soc.power_tree.nodes.get(supply)
        if reg and reg.parent:
            queue.append(reg.parent)
    return chain


def _check_power_isolation(node: IRNode, safe_chain: List[str], others: Dict[str, IRNode],
                           soc: SoC) -> IsolationCheck:
    """Verify that no non-safe node depends on a supply in the chain."""
    if not safe_chain:
        return IsolationCheck(
            passed=None, category="power",
            description="The device tree names no supply for this node.",
            evidence="No *-supply property",
        )
    violators: List[str] = []
    downstream, _ = dt.failed_rails(soc, safe_chain)
    for name in others:
        shared = [s for s in soc.device_supplies.get(name, []) if s in downstream]
        if shared:
            violators.append(f"{name} depends on '{shared[0]}'")
    for supply in safe_chain:
        rail = dt.regulator_node(soc, supply)
        chip = rail.parent if rail is not None else None
        while chip is not None and "compatible" not in chip.properties:
            chip = chip.parent
        if chip is None or chip.parent is None:
            continue
        same = [n for n, r in soc.power_tree.nodes.items()
                if n not in safe_chain and r.path.startswith(chip.path + "/")]
        if same:
            violators.append(f"{chip.path} also generates {', '.join(same[:3])}")

    chain = " → ".join(safe_chain)
    if not violators:
        return IsolationCheck(
            passed=True, category="power",
            description="No other enabled device in the tree depends on these supplies.",
            evidence=f"Supplies: {chain}",
        )
    return IsolationCheck(
        passed=False, category="power",
        description="Non-safe nodes share the power supply of this node.",
        evidence=f"Supplies: {chain}. " + "; ".join(violators[:5]),
        risk="A fault of the shared regulator or an overload by the other device reaches this node.",
    )


# ─────────────────────────────────────────────────────────────────────────────
# Clock, interrupt and pad sharing
# ─────────────────────────────────────────────────────────────────────────────

def _targets(soc: SoC, node: IRNode, prop: str, cells: str) -> List[Tuple[str, Tuple[int, ...]]]:
    return [(target.path, tuple(args))
            for _, target, args in soc.phandle_args(node.properties.get(prop, []), cells)
            if target is not None]


def _check_clock_isolation(node: IRNode, others: Dict[str, IRNode], soc: SoC) -> IsolationCheck:
    """Verify that no non-safe node uses the same clock controller."""
    clocks = _targets(soc, node, "clocks", "#clock-cells")
    if not clocks:
        return IsolationCheck(
            passed=None, category="clock",
            description="The device tree names no clock for this node.",
            evidence="No clocks property",
        )
    controllers = {path for path, _ in clocks}
    same_clock, same_controller = [], []
    for name, other in others.items():
        theirs = _targets(soc, other, "clocks", "#clock-cells")
        if set(theirs) & set(clocks):
            same_clock.append(name)
        elif controllers & {path for path, _ in theirs}:
            same_controller.append(name)
    evidence = f"Clock controller(s): {', '.join(sorted(controllers))}"
    if not same_clock and not same_controller:
        return IsolationCheck(
            passed=True, category="clock",
            description="No other enabled device in the tree uses this clock controller.",
            evidence=evidence,
        )
    if same_clock:
        evidence += f". Same clock: {', '.join(same_clock[:4])}"
    if same_controller:
        evidence += f". Same controller: {len(same_controller)} device(s), e.g. {', '.join(same_controller[:3])}"
    return IsolationCheck(
        passed=False, category="clock",
        description="Non-safe nodes share a clock controller with this node.",
        evidence=evidence,
        risk="Another driver can change the rate of, or gate, a parent of this clock.",
    )


def _check_interrupt_isolation(node: IRNode, others: Dict[str, IRNode], soc: SoC) -> IsolationCheck:
    """Check that the interrupt controller is not shared with non-safe nodes."""
    controllers = {irq.controller.path for irq in dt.interrupts(soc, node)}
    if not controllers:
        return IsolationCheck(
            passed=True, category="interrupt",
            description="The node has no interrupts.",
            evidence="No interrupts property",
        )
    sharing = [name for name, other in others.items()
               if controllers & {irq.controller.path for irq in dt.interrupts(soc, other)}]
    evidence = f"Interrupt controller(s): {', '.join(sorted(controllers))}"
    if not sharing:
        return IsolationCheck(
            passed=True, category="interrupt",
            description="No other enabled device in the tree uses this interrupt controller.",
            evidence=evidence,
        )
    return IsolationCheck(
        passed=False, category="interrupt",
        description="The interrupt controller is shared with non-safe nodes.",
        evidence=f"{evidence}. Shared with {len(sharing)} device(s), e.g. {', '.join(sharing[:4])}",
        risk="An interrupt storm of another device delays the interrupts of this node.",
    )


def _check_pinmux_isolation(node: IRNode, others: Dict[str, IRNode], soc: SoC) -> IsolationCheck:
    """Check that the GPIO banks of the pads are not shared with non-safe nodes."""
    def bank(pad: str) -> str:
        return re.sub(r"(?<=[A-Za-z])\d+$|_[^_]*$", "", pad)  # GPIO4_C2 → GPIO4, PB8 → PB

    mine: Set[str] = set()
    theirs: Dict[str, Set[str]] = {}
    for pad, uses in used_pads(soc).items():
        users = {path for paths in uses.values() for text in paths for path in text.split("; ")}
        if node.path in users:
            mine.add(bank(pad))
        for path in users & {n.path for n in others.values()}:
            theirs.setdefault(bank(pad), set()).add(path)
    if not mine:
        return IsolationCheck(
            passed=None, category="pinmux",
            description="The pads of this node are not known from the device tree.",
            evidence="No pinctrl group with pad names",
        )
    shared = sorted(mine & set(theirs))
    if not shared:
        return IsolationCheck(
            passed=True, category="pinmux",
            description="No other enabled device in the tree uses pads of these banks.",
            evidence=f"GPIO bank(s): {', '.join(sorted(mine))}",
        )
    return IsolationCheck(
        passed=False, category="pinmux",
        description="GPIO bank shared with non-safe nodes.",
        evidence="; ".join(f"{b}: {', '.join(sorted(theirs[b])[:3])}" for b in shared),
        risk="Pads of one bank share configuration registers and usually the I/O supply.",
    )


# ─────────────────────────────────────────────────────────────────────────────
# Full pipeline
# ─────────────────────────────────────────────────────────────────────────────

def generate_compliance_report(
    soc: SoC,
    dts_path: str = "board.dts",
    standard_id: str = "iso26262-asil-b",
) -> ComplianceReport:
    std_info = KNOWN_STANDARDS.get(standard_id.lower(), (standard_id, "?", "Custom standard"))
    std_name, asil_level, std_desc = std_info

    report = ComplianceReport(
        dts_path=dts_path,
        standard_id=standard_id,
        standard_name=std_name,
        asil_level=asil_level,
        standard_desc=std_desc,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        soc_name=soc.name,
    )

    # Collect all safety-island nodes; disabled devices cannot interfere
    enabled = {name: node for name, node in dt.devices(soc)}
    safety = {name: node for name, node in enabled.items() if _is_safety_node(node)}
    others = {name: node for name, node in enabled.items() if name not in safety}

    for name, node in safety.items():
        node_report = SafetyNodeReport(
            node_path=node.path,
            node_name=node.name,
            asil_level=_asil_level(node),
            compatible=" ".join(dt.compatibles(node)),
        )
        node_report.checks.append(_check_power_isolation(node, _power_chain(name, soc), others, soc))
        node_report.checks.append(_check_clock_isolation(node, others, soc))
        node_report.checks.append(_check_interrupt_isolation(node, others, soc))
        node_report.checks.append(_check_pinmux_isolation(node, others, soc))

        report.safety_nodes.append(node_report)

    return report


# ─────────────────────────────────────────────────────────────────────────────
# Renderers
# ─────────────────────────────────────────────────────────────────────────────

_DISCLAIMER = (
    "This compares entries of the device tree. It is not a safety assessment and does not "
    "show compliance with the standard."
)
_PASS_SYM  = "✓"
_FAIL_SYM  = "✗"
_CAT_LABEL = {
    "power":     "Power Isolation",
    "clock":     "Clock Isolation",
    "interrupt": "Interrupt Isolation",
    "pinmux":    "Pinmux / GPIO Isolation",
}


def render_compliance_markdown(report: ComplianceReport) -> str:
    """Generate a Markdown-formatted ISO 26262 / IEC 61508 isolation report."""
    lines: List[str] = []

    lines.append(f"# {report.standard_name} {report.asil_level} Isolation Report")
    lines.append("")
    lines.append(f"| Field | Value |")
    lines.append(f"|-------|-------|")
    lines.append(f"| Standard | {report.standard_name} — {report.asil_level} ({report.standard_desc}) |")
    lines.append(f"| Source DTS | `{report.dts_path}` |")
    lines.append(f"| SoC | `{report.soc_name}` |")
    lines.append(f"| Generated | {report.generated_at} |")
    lines.append(f"| Overall Result | **{report.result}** |")
    lines.append(f"| Safety-Island Nodes | {len(report.safety_nodes)} |")
    lines.append(f"| Total Violations | {report.total_violations} |")
    lines.append("")

    if not report.safety_nodes:
        lines.append("> **NOTE:** No safety-island nodes detected in this DTS.")
        lines.append("> Add `socc,safety-asil = \"B\";` to your safety-critical nodes.")
        lines.append("> Or use `secure-status = \"okay\";` on protected peripherals.")
        return "\n".join(lines)

    for node_rep in report.safety_nodes:
        result_badge = ("✅ PASS" if node_rep.passed else
                        "❌ FAIL" if node_rep.violation_count else "NOT DETERMINED")
        lines.append(f"---")
        lines.append(f"## Target: `{node_rep.node_path}` ({node_rep.node_name})")
        lines.append("")
        lines.append(f"| Property | Value |")
        lines.append(f"|----------|-------|")
        lines.append(f"| ASIL Level | {node_rep.asil_level} |")
        lines.append(f"| Compatible | `{node_rep.compatible or 'unknown'}` |")
        lines.append(f"| Result | {result_badge} |")
        lines.append("")

        for chk in node_rep.checks:
            sym = {True: _PASS_SYM, False: _FAIL_SYM, None: "?"}[chk.passed]
            label = _CAT_LABEL.get(chk.category, chk.category)
            lines.append(f"### [{sym}] {label}")
            lines.append("")
            lines.append(f"**Finding:** {chk.description}")
            lines.append("")
            lines.append(f"**Evidence:** {chk.evidence}")
            if chk.passed is False and chk.risk:
                lines.append("")
                lines.append(f"> **Risk:** {chk.risk}")
            lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(_DISCLAIMER)
    lines.append("")
    lines.append("*Report generated by [SoC-Consistency](https://github.com/gahingwoo/SoC-Consistency)*")
    return "\n".join(lines)


def render_compliance_text(report: ComplianceReport, use_color: bool = True) -> str:
    """Plain-text (terminal) version of the compliance report."""
    lines: List[str] = []

    _C = {
        "pass":  "\033[1;32m" if use_color else "",
        "fail":  "\033[1;31m" if use_color else "",
        "warn":  "\033[1;33m" if use_color else "",
        "reset": "\033[0m"    if use_color else "",
        "bold":  "\033[1m"    if use_color else "",
    }

    lines.append("=" * 70)
    lines.append(f"  {report.standard_name} {report.asil_level} ISOLATION REPORT")
    lines.append(f"  Standard : {report.standard_desc}")
    lines.append(f"  DTS      : {report.dts_path}")
    lines.append(f"  SoC      : {report.soc_name}")
    lines.append(f"  Date     : {report.generated_at}")
    overall = f"{_C['pass' if report.overall_pass else 'fail']}{report.result}{_C['reset']}"
    lines.append(f"  Result   : {overall}")
    lines.append("=" * 70)

    if not report.safety_nodes:
        lines.append("")
        lines.append(
            f"{_C['warn']}[!] No safety-island nodes found in this DTS.{_C['reset']}"
        )
        lines.append(
            "    Annotate critical nodes with:\n"
            "        socc,safety-asil = \"B\";  /* or A / C / D */"
        )
        return "\n".join(lines)

    for node_rep in report.safety_nodes:
        lines.append("")
        lines.append(f"{_C['bold']}Target: {node_rep.node_path}  [{node_rep.node_name}]{_C['reset']}")
        lines.append(f"  ASIL: {node_rep.asil_level}   Compatible: {node_rep.compatible or 'unknown'}")
        lines.append("")
        for chk in node_rep.checks:
            sym_color = _C[{True: "pass", False: "fail", None: "warn"}[chk.passed]]
            sym = {True: _PASS_SYM, False: _FAIL_SYM, None: "?"}[chk.passed]
            label = _CAT_LABEL.get(chk.category, chk.category)
            lines.append(f"  {sym_color}[{sym}]{_C['reset']} {label}")
            lines.append(f"       {chk.description}")
            lines.append(f"       Evidence: {chk.evidence}")
            if chk.passed is False and chk.risk:
                wrapped = textwrap.fill(
                    chk.risk, width=64,
                    initial_indent="       Risk: ",
                    subsequent_indent="             ",
                )
                lines.append(wrapped)

    lines.append("")
    lines.append(
        f"Result: {report.result}  |  "
        f"{len(report.safety_nodes)} safety node(s) audited  |  "
        f"{report.total_violations} violation(s)"
    )
    lines.append(_DISCLAIMER)
    return "\n".join(lines)
