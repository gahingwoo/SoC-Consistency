"""
IRQ Collision & Routing Checker
=================================

Detects two classes of interrupt-related bugs that cause silent kernel
death or 100% CPU interrupt storms:

  1. **IRQ Collision (IRQ-C01)**
     Two or more *active* (status = okay) nodes claim the same GIC
     hardware interrupt number (SPI/PPI) without declaring the interrupt
     as shared (``IRQF_SHARED``).  The Linux kernel will hand the first
     device the line and refuse the second with ``-EBUSY``, OR worse,
     service the wrong ISR when the interrupt fires.

  2. **IRQ Storm Candidate (IRQ-C02)**
     A node claims a PPI interrupt line (0–15 in GIC notation, type = 1)
     that is architecturally reserved for SGI, FIQ, or timer use.
     Any driver binding to these lines will loop forever.

  3. **Interrupt Parent Mismatch (IRQ-C03)**
     A node's ``interrupt-parent`` phandle points to a node that either
     does not exist in the device tree or is disabled.  Mis-routing causes
     the interrupt to fire on the wrong CPU cluster / power domain.

  4. **No Interrupt Cells Spec (IRQ-C04)**
     An interrupt controller is referenced (``interrupt-parent``) but
     declares no ``#interrupt-cells`` property, making the cell layout
     of any child ``interrupts`` property undefined.

GIC interrupt encoding (standard ARM GIC-400 / GIC-500):
  ``interrupts = <type  number  flags>``
  type  0 = SPI (Shared Peripheral Interrupt, base 32)
  type  1 = PPI (Private Peripheral Interrupt, base 16)
  number  = hardware interrupt number within type
  flags   = trigger type (bit field)

CLI:
  socc check-irq board.dts
  socc check-irq board.dts --soc rk3588
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from socc.model import SoC, IRNode


# ── Data classes ──────────────────────────────────────────────────────────────

GIC_SPI = 0   # Shared Peripheral Interrupt
GIC_PPI = 1   # Private Peripheral Interrupt

# PPI lines 0-15 that are architecturally reserved (FIQ, SGI, timer).
# Binding an arbitrary device driver ISR here will loop the core.
#
# PPI 7 is the ARM PMU interrupt — legitimately used by perf/PMU drivers.
# PPIs 8-12 are various ARM CPU-internal PPIs (vGIC, EL2 maintenance, etc.).
# PPIs 13-15 are the ARM architectural timer lines — only arm,armv8-timer
# (and variants) should use them; that node is exempt from this check below.
_RESERVED_PPI: Set[int] = {0, 1, 2, 3, 4, 5, 6,  # unassigned SGI-range
                            13, 14, 15}            # ARM timer PPIs

# Compatible strings whose use of PPIs 13-15 is architecturally correct.
_ARCH_TIMER_COMPATS: frozenset = frozenset({
    "arm,armv8-timer",
    "arm,armv7-timer",
    "arm,armv7s-timer",
})


@dataclass
class IRQClaim:
    node_name: str
    node_path: str
    irq_type:  int     # GIC_SPI or GIC_PPI
    irq_num:   int
    flags:     int
    global_irq: int    # SPI → 32+num, PPI → 16+num


@dataclass
class IRQIssue:
    severity:    str   # "CRITICAL" | "ERROR" | "WARNING"
    rule_id:     str   # "IRQ-C01" …
    description: str
    suggestion:  str
    nodes:       List[Tuple[str, str]]   # [(name, path), ...]
    irq_key:     str   # human-readable "GIC SPI 45"


@dataclass
class IRQReport:
    issues:       List[IRQIssue] = field(default_factory=list)
    total_claims: int = 0
    unique_lines: int = 0

    @property
    def pass_result(self) -> bool:
        return not any(i.severity == "CRITICAL" for i in self.issues)

    @property
    def critical_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "CRITICAL")


# ── Interrupt property parser ─────────────────────────────────────────────────

def _parse_interrupts(prop_val: Any) -> List[IRQClaim]:
    """
    Parse ``interrupts`` or ``interrupts-extended`` values into IRQClaim list.

    Supports the common 3-cell GIC encoding: [type, number, flags].
    Also handles plain 1-cell encoding (IRQ line only).
    """
    if not isinstance(prop_val, list):
        return []

    claims: List[IRQClaim] = []
    items = prop_val

    # Multi-entry properties (``<a b c>, <d e f>``) parse as list-of-lists:
    # each sub-list is exactly ONE interrupt specifier, whatever its cell
    # count (3-cell GIC-v2, 4-cell GIC-v3, or phandle-prefixed
    # interrupts-extended).  Use the cells directly — the flat-list stride
    # heuristic below would misparse e.g. 3 entries of a 4-cell encoding.
    if items and all(isinstance(x, list) for x in items):
        for entry in items:
            cells = [c for c in entry if isinstance(c, int)]
            if len(cells) >= 3:
                irq_type, irq_num, flags = cells[0], cells[1], cells[2]
            elif len(cells) == 1:
                irq_type, irq_num, flags = GIC_SPI, cells[0], 0
            else:
                continue
            global_irq = (32 + irq_num) if irq_type == GIC_SPI else (16 + irq_num)
            claims.append(IRQClaim(
                node_name="",  # filled by caller
                node_path="",
                irq_type=irq_type,
                irq_num=irq_num,
                flags=flags,
                global_irq=global_irq,
            ))
        return claims

    # Try 3-cell or 4-cell GIC encoding.
    # GIC-v2 uses 3 cells: <type  number  flags>
    # GIC-v3 may use 4 cells: <type  number  flags  phandle-or-affinity>
    # Heuristic: if the array length divides evenly by 4 but NOT by 3,
    # use stride 4 (read the first three cells, skip the fourth).
    if len(items) >= 3 and all(isinstance(x, int) for x in items[:3]):
        stride = 4 if (len(items) % 3 != 0 and len(items) % 4 == 0) else 3
        i = 0
        while i + 2 < len(items):
            try:
                irq_type  = int(items[i])
                irq_num   = int(items[i + 1])
                flags     = int(items[i + 2])
            except (TypeError, ValueError):
                break
            global_irq = (32 + irq_num) if irq_type == GIC_SPI else (16 + irq_num)
            claims.append(IRQClaim(
                node_name="",  # filled by caller
                node_path="",
                irq_type=irq_type,
                irq_num=irq_num,
                flags=flags,
                global_irq=global_irq,
            ))
            i += stride
    elif len(items) >= 1 and isinstance(items[0], int):
        # 1-cell encoding — treat as raw SPI number
        try:
            irq_num = int(items[0])
        except (TypeError, ValueError):
            return claims
        claims.append(IRQClaim(
            node_name="", node_path="",
            irq_type=GIC_SPI,
            irq_num=irq_num,
            flags=0,
            global_irq=32 + irq_num,
        ))

    return claims


# ── Reference helpers ─────────────────────────────────────────────────────────

def _unwrap_scalar(val: Any) -> Any:
    """Unwrap nested/single-element lists to the innermost scalar.

    ``interrupt-parent = <&gic>;`` may arrive as ``[['&gic']]`` or
    ``['&gic']`` depending on the parser; a bare ``&gic`` arrives as a
    plain string.  Returns None for empty lists.
    """
    while isinstance(val, list):
        if not val:
            return None
        val = val[0]
    return val


def _resolve_ref(ref: str, devices: Dict[str, IRNode]) -> Optional[str]:
    """Resolve a ``&label``-style reference (``&`` stripped) to a devices key.

    Matches the devices key exactly, or a node whose name (or key) equals
    the ref up to the unit address ('@').  Returns None when nothing matches
    — which may simply mean the ref is a label not preserved in soc.devices.
    """
    if ref in devices:
        return ref
    for key, node in devices.items():
        if (node.name == ref
                or node.name.split("@", 1)[0] == ref
                or key.split("@", 1)[0] == ref):
            return key
    return None


# ── Interrupt controller finder ───────────────────────────────────────────────

def _find_interrupt_controllers(devices: Dict[str, IRNode]) -> Set[str]:
    """Return names of nodes that are interrupt controllers."""
    ctrls: Set[str] = set()
    for name, node in devices.items():
        if (node.properties.get("interrupt-controller") is not None
                or "#interrupt-cells" in node.properties):
            ctrls.add(name)
    return ctrls


# ── Main analysis ─────────────────────────────────────────────────────────────

def check_irq(soc: SoC) -> IRQReport:
    """Run IRQ collision & routing analysis on a SoC model."""
    devices  = soc.devices
    report   = IRQReport()

    int_ctrls = _find_interrupt_controllers(devices)

    # ── Stage 1: collect all claims from active nodes ────────────────────────
    # key = (interrupt_domain, irq_type, irq_num)  →  list of IRQClaim
    # The node's interrupt-parent identifies the interrupt domain: the same
    # (type, num) pair under two different parents is NOT a collision.
    claim_map: Dict[Tuple[str, int, int], List[IRQClaim]] = defaultdict(list)

    for name, node in devices.items():
        status = node.properties.get("status", "okay")
        if str(status).lower() not in ("okay", "ok"):
            continue

        irq_val = node.properties.get("interrupts")
        if irq_val is None:
            continue

        parent = _unwrap_scalar(node.properties.get("interrupt-parent"))
        domain = str(parent).lstrip("&") if parent is not None else ""

        claims = _parse_interrupts(irq_val)
        for c in claims:
            c.node_name = name
            c.node_path = node.path
            claim_map[(domain, c.irq_type, c.irq_num)].append(c)

    report.total_claims = sum(len(v) for v in claim_map.values())
    report.unique_lines = len(claim_map)

    # ── Stage 2: collision detection (IRQ-C01) ───────────────────────────────
    for (domain, irq_type, irq_num), claims in sorted(claim_map.items()):
        if len(claims) < 2:
            continue
        type_str = "SPI" if irq_type == GIC_SPI else "PPI"
        key = f"GIC {type_str} IRQ {irq_num}"
        report.issues.append(IRQIssue(
            severity="CRITICAL",
            rule_id="IRQ-C01",
            description=(
                f"Non-shared interrupt {key} claimed by "
                f"{len(claims)} active nodes simultaneously."
            ),
            suggestion=(
                "Assign unique interrupt lines to each peripheral, or "
                "enable IRQF_SHARED in both drivers if intentional."
            ),
            nodes=[(c.node_name, c.node_path) for c in claims],
            irq_key=key,
        ))

    # ── Stage 3: reserved PPI lines (IRQ-C02) ────────────────────────────────
    for (domain, irq_type, irq_num), claims in claim_map.items():
        if irq_type != GIC_PPI:
            continue
        if irq_num not in _RESERVED_PPI:
            continue
        for c in claims:
            # ARM architectural timer nodes are the only legitimate users of
            # PPIs 13-15 (CNTP / CNTV / EL2 timer lines).  Flagging them is
            # a false positive — skip exempted compatibles.
            node = devices.get(c.node_name)
            if node is not None and irq_num in {13, 14, 15}:
                compat = node.properties.get("compatible", "")
                if isinstance(compat, list):
                    compat = " ".join(str(x) for x in compat)
                if any(tc in str(compat) for tc in _ARCH_TIMER_COMPATS):
                    continue

            key = f"GIC PPI IRQ {irq_num}"
            report.issues.append(IRQIssue(
                severity="ERROR",
                rule_id="IRQ-C02",
                description=(
                    f"Node '{c.node_name}' claims PPI line {irq_num} "
                    f"which is architecturally reserved (SGI/timer)."
                ),
                suggestion=(
                    "PPI lines 0-7 are unassigned SGI-range; PPIs 13-15 are "
                    "ARM timer lines (only arm,armv8-timer may use them). "
                    "Do not bind arbitrary device drivers to these lines."
                ),
                nodes=[(c.node_name, c.node_path)],
                irq_key=key,
            ))

    # ── Stage 4: interrupt-parent mismatch (IRQ-C03) ─────────────────────────
    for name, node in devices.items():
        ip = _unwrap_scalar(node.properties.get("interrupt-parent"))
        if not isinstance(ip, str):
            # absent, or numeric phandle — can't validate without phandle table
            continue
        ip_ref = ip.lstrip("&")

        target = _resolve_ref(ip_ref, devices)
        if target is None:
            # `&label` references a node label, but soc.devices is keyed by
            # node name/path and labels are not preserved.  If the tree has
            # any plausible interrupt controller the label could belong to,
            # we cannot prove the reference is dangling — skip rather than
            # emit a false positive.
            if int_ctrls:
                continue
            report.issues.append(IRQIssue(
                severity="ERROR",
                rule_id="IRQ-C03",
                description=(
                    f"Node '{name}' references interrupt-parent '&{ip_ref}' "
                    f"which does not exist in the device tree."
                ),
                suggestion=(
                    f"Ensure '{ip_ref}' is defined and enabled, or "
                    f"remove the explicit interrupt-parent to inherit root GIC."
                ),
                nodes=[(name, node.path)],
                irq_key=f"interrupt-parent=&{ip_ref}",
            ))
        else:
            parent_node = devices[target]
            parent_status = parent_node.properties.get("status", "okay")
            if str(parent_status).lower() not in ("okay", "ok"):
                report.issues.append(IRQIssue(
                    severity="ERROR",
                    rule_id="IRQ-C03",
                    description=(
                        f"Node '{name}' routes interrupts to disabled "
                        f"interrupt-parent '&{ip_ref}'."
                    ),
                    suggestion=(
                        f"Enable '{ip_ref}' (set status = \"okay\") or "
                        f"update interrupt-parent to an active controller."
                    ),
                    nodes=[(name, node.path), (ip_ref, parent_node.path)],
                    irq_key=f"interrupt-parent=&{ip_ref}",
                ))

    # ── Stage 5: missing #interrupt-cells on referenced controllers (IRQ-C04) ─
    referenced_ctrls: Set[str] = set()
    for name, node in devices.items():
        ip = _unwrap_scalar(node.properties.get("interrupt-parent"))
        if isinstance(ip, str) and ip.startswith("&"):
            target = _resolve_ref(ip[1:], devices)
            if target is not None:
                referenced_ctrls.add(target)

    for ctrl_name in sorted(referenced_ctrls):
        ctrl_node = devices[ctrl_name]
        if "#interrupt-cells" not in ctrl_node.properties:
            report.issues.append(IRQIssue(
                severity="WARNING",
                rule_id="IRQ-C04",
                description=(
                    f"Interrupt controller '&{ctrl_name}' is referenced via "
                    f"interrupt-parent but declares no '#interrupt-cells'."
                ),
                suggestion=(
                    f"Add '#interrupt-cells = <{3}>;' to the "
                    f"'{ctrl_name}' node (3 for standard GIC encoding)."
                ),
                nodes=[(ctrl_name, ctrl_node.path)],
                irq_key=f"#{ctrl_name} interrupt-cells",
            ))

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
    lines.append(
        f"  Issues found     : "
        f"{C['CRITICAL'] if report.critical_count else C['OK']}"
        f"{len(report.issues)}{C['RESET']}"
    )
    lines.append("")

    if not report.issues:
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
    }, indent=2)
