"""Asymmetric Multi-Processing (AMP) cross-core conflict detector.

Usage:
    socc amp-audit linux.dts zephyr.dts

Two separate OS images can conflict over the same hardware resources when
they are deployed in an AMP configuration (e.g., Linux + Zephyr on an
RK3588 big/LITTLE cluster, or Linux + FreeRTOS on i.MX).

This module loads both DTS models independently, then detects:

AMP-001  Shared IRQ number used by both OS images
AMP-002  GPIO pin claimed by both OS images (same pin, different function)
AMP-003  Power domain that Linux can gate while the RTOS uses it
AMP-004  Register range or system memory used by both OS images
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

from socc import dt
from socc.model import SoC, IRNode
from socc.visualize.pinmap import rockchip_board_pads


# ── Data structures ───────────────────────────────────────────────────────────


@dataclass
class AMPConflict:
    code: str               # "AMP-001", …
    severity: str           # "FATAL", "ERROR", "WARNING"
    resource_type: str      # "IRQ", "GPIO", "POWER_DOMAIN", "MMIO"
    resource_id: str        # human-readable resource name
    linux_node: str         # device name in Linux DTS
    rtos_node: str          # device name in RTOS DTS
    message: str
    impact: str
    suggestion: str


# ── Helpers ───────────────────────────────────────────────────────────────────


def _irq_key(irq: dt.Interrupt) -> Optional[Tuple[str, str]]:
    """(key, readable name) of an interrupt line that only one OS can own.

    GIC PPIs (timer, PMU) exist once per CPU, so both sides use the same number
    for different interrupts.  A line of another controller is known by the
    controller and its first cell (gpio.txt: the pin).
    """
    if dt.is_gic(irq.controller):
        if irq.cells and irq.cells[0] == 0:
            return f"gic:{irq.cells[1]}", f"GIC SPI {irq.cells[1]}"
        return None
    if not irq.cells or type(irq.cells[0]) is not int:
        return None
    where = dt.regions(irq.controller)
    key = f"{where[0][0]:#x}" if where else irq.controller.path
    return f"{key}:{irq.cells[0]}", f"line {irq.cells[0]} of {irq.controller.name}"


def _overlap(a: Tuple[int, int], b: Tuple[int, int]) -> bool:
    return a[0] < b[0] + max(b[1], 1) and b[0] < a[0] + max(a[1], 1)


def _is_memory(node: IRNode) -> bool:
    return node.properties.get("device_type") == "memory" or node.name.split("@")[0] == "memory"


def _shared_block(node: IRNode) -> bool:
    """Blocks that both sides have to touch: clocks, resets, power, pins, GPIO."""
    return ("syscon" in dt.compatibles(node) or "pinctrl" in node.name
            or any(p in node.properties for p in (
                "#clock-cells", "#reset-cells", "#power-domain-cells", "gpio-controller")))


# ── AMP-001: Shared IRQ ───────────────────────────────────────────────────────


def _find_irq_conflicts(linux: SoC, rtos: SoC) -> List[AMPConflict]:
    conflicts: List[AMPConflict] = []

    owners: Dict[str, str] = {}   # line → device name
    for name, node in dt.devices(linux):
        for irq in dt.interrupts(linux, node):
            key = _irq_key(irq)
            if key:
                owners.setdefault(key[0], name)

    seen: Set[Tuple[str, str]] = set()
    for rtos_name, rtos_node in dt.devices(rtos):
        for interrupt in dt.interrupts(rtos, rtos_node):
            key = _irq_key(interrupt)
            if key and key[0] in owners and (key[0], rtos_name) not in seen:
                seen.add((key[0], rtos_name))
                irq = key[1]
                linux_name = owners[key[0]]
                conflicts.append(AMPConflict(
                    code="AMP-001",
                    severity="FATAL",
                    resource_type="IRQ",
                    resource_id=irq,
                    linux_node=linux_name,
                    rtos_node=rtos_name,
                    message=(
                        f"{irq} is claimed by both Linux ({linux_name!r}) "
                        f"and RTOS ({rtos_name!r})."
                    ),
                    impact=(
                        "Only one OS can own an interrupt line.  The other misses its "
                        "events, or both acknowledge the same one."
                    ),
                    suggestion=(
                        f"Assign {irq} exclusively to one core/OS via the "
                        f"interrupt controller's routing configuration.  "
                        f"Alternatively, use inter-processor communication (RPMsg "
                        f"or OpenAMP) to proxy events from the IRQ owner to the "
                        f"other OS."
                    ),
                ))

    return conflicts


# ── AMP-002: GPIO pin conflict ────────────────────────────────────────────────


def _pins(model: SoC) -> Dict[str, str]:
    """Pads and their function: on Rockchip those that enabled nodes select."""
    if model.is_built_on("rockchip"):
        return {pad: use.get("function", "") for pad, use in rockchip_board_pads(model).items()}
    return model.pinmux_config


def _find_gpio_conflicts(linux: SoC, rtos: SoC) -> List[AMPConflict]:
    conflicts: List[AMPConflict] = []

    linux_pins = _pins(linux)   # pin → function
    rtos_pins  = _pins(rtos)

    for pin in sorted(set(linux_pins) & set(rtos_pins)):
        lf = linux_pins[pin]
        rf = rtos_pins[pin]
        # Different functions on the same pin → hard conflict
        if lf != rf:
            conflicts.append(AMPConflict(
                code="AMP-002",
                severity="FATAL",
                resource_type="GPIO",
                resource_id=pin,
                linux_node=f"{pin}={lf}",
                rtos_node=f"{pin}={rf}",
                message=(
                    f"GPIO pin {pin!r} is configured differently: "
                    f"Linux expects function {lf!r}, RTOS expects {rf!r}."
                ),
                impact=(
                    "The physical pin multiplexer can only be in one state.  "
                    "Whichever OS writes the pinmux last will silently break "
                    "the other OS's peripheral."
                ),
                suggestion=(
                    f"Reserve pin {pin!r} for exactly one OS.  If both need "
                    f"the pin, use a firmware mailbox to request ownership "
                    f"before use, or route the signal through a bus-wide "
                    f"isolation cell."
                ),
            ))
        # Same function but both OS try to manage it — warn
        else:
            conflicts.append(AMPConflict(
                code="AMP-002",
                severity="WARNING",
                resource_type="GPIO",
                resource_id=pin,
                linux_node=f"{pin}={lf}",
                rtos_node=f"{pin}={rf}",
                message=(
                    f"GPIO pin {pin!r} (function {lf!r}) is claimed by "
                    f"both Linux and RTOS with the same function — potential "
                    f"double-initialisation."
                ),
                impact=(
                    "Two OS images will both attempt to configure the pinmux, "
                    "which may produce a race condition at boot."
                ),
                suggestion=(
                    f"Assign GPIO pin {pin!r} to exactly one OS.  The other "
                    f"should remove the pinctrl entry."
                ),
            ))

    return conflicts


# ── AMP-003: Power domain conflict ───────────────────────────────────────────


_ALWAYS_ON_KEYWORDS: FrozenSet[str] = frozenset({
    "always-on", "regulator-always-on", "wakeup-source",
})


def _find_power_conflicts(linux: SoC, rtos: SoC) -> List[AMPConflict]:
    """Find power domains Linux may gate that RTOS assumes are always on."""
    conflicts: List[AMPConflict] = []

    def domains(model: SoC, node: IRNode) -> List[Tuple[str, Tuple[int, ...]]]:
        return [(target.path, tuple(args)) for _, target, args in model.phandle_args(
            node.properties.get("power-domains", []), "#power-domain-cells")
            if target is not None]

    users: Dict[Tuple[str, Tuple[int, ...]], str] = {}
    gated: Dict[str, str] = {}  # path → Linux device with a power domain
    for name, node in dt.devices(linux):
        for domain in domains(linux, node):
            users.setdefault(domain, name)
            gated[node.path] = name

    linux_pm_gated: Dict[str, str] = {}   # RTOS device → Linux device
    for name, node in dt.devices(rtos):
        for domain in domains(rtos, node):
            if domain in users:
                linux_pm_gated.setdefault(name, users[domain])
        if node.path in gated and any(kw in node.properties for kw in _ALWAYS_ON_KEYWORDS):
            linux_pm_gated.setdefault(name, gated[node.path])

    for rtos_dev, linux_dev in linux_pm_gated.items():
        conflicts.append(AMPConflict(
            code="AMP-003",
            severity="ERROR",
            resource_type="POWER_DOMAIN",
            resource_id=rtos_dev,
            linux_node=linux_dev,
            rtos_node=rtos_dev,
            message=(
                f"RTOS device {rtos_dev!r} depends on a power domain that Linux "
                f"turns off when {linux_dev!r} is idle."
            ),
            impact=(
                "If Linux powers down the domain via Runtime PM, the RTOS "
                "peripheral will lose power mid-operation, potentially "
                "causing a hard fault or memory corruption."
            ),
            suggestion=(
                f"Mark the shared power domain as 'regulator-always-on' "
                f"in the Linux DTS, or configure the power-domain controller "
                f"to refuse power-off requests while the RTOS is active."
            ),
        ))

    return conflicts


# ── AMP-004: MMIO overlap ─────────────────────────────────────────────────────


def _find_mmio_conflicts(linux: SoC, rtos: SoC) -> List[AMPConflict]:
    conflicts: List[AMPConflict] = []

    def blocks(model: SoC):
        for name, node in dt.devices(model):
            # The GIC is made to be shared; a bus only contains other blocks
            if (dt.is_gic(node) or _is_memory(node)
                    or {"simple-bus", "simple-pm-bus"} & set(dt.compatibles(node))):
                continue
            for region in dt.regions(node):
                yield name, node, region

    linux_blocks = list(blocks(linux))
    reported: Set[str] = set()
    for rtos_name, rtos_node, region in blocks(rtos):
        if rtos_name in reported:
            continue
        hits = [b for b in linux_blocks if _overlap(region, b[2])]
        if not hits:
            continue
        linux_name, linux_node, _ = next((b for b in hits if b[2][0] == region[0]), hits[0])
        reported.add(rtos_name)
        shared = _shared_block(rtos_node) or _shared_block(linux_node)
        conflicts.append(AMPConflict(
            code="AMP-004",
            severity="WARNING" if shared else "ERROR",
            resource_type="MMIO",
            resource_id=f"0x{region[0]:x}",
            linux_node=linux_name,
            rtos_node=rtos_name,
            message=(
                f"MMIO range 0x{region[0]:x}+0x{region[1]:x} is mapped "
                f"by both Linux ({linux_name!r}) and RTOS ({rtos_name!r})."
            ),
            impact=(
                "Both sides use this controller (clocks, resets, power, pins or GPIO). "
                "Writes to the same register can undo each other."
                if shared else
                "Two OS images driving the same peripheral registers will "
                "corrupt each other's state."
            ),
            suggestion=(
                "Let one OS own the controller, or make sure that the two never "
                "change the same register."
                if shared else
                "Set status = \"disabled\" for the device in one of the two trees.  If both "
                "need access, implement an RPC protocol over shared memory "
                "(RPMsg / OpenAMP) where one OS owns the hardware."
            ),
        ))

    # RTOS memory inside Linux memory needs a reserved-memory node on the Linux side
    linux_ram = [r for _, n in dt.devices(linux) if _is_memory(n) for r in dt.regions(n)]
    reserved = [r for n in linux.nodes.values()
                if n.parent is not None and n.parent.name == "reserved-memory"
                for r in dt.regions(n)]
    for name, node in dt.devices(rtos):
        for start, size in dt.regions(node) if _is_memory(node) else ():
            if (any(_overlap((start, size), r) for r in linux_ram)
                    and not any(r[0] <= start and start + size <= r[0] + r[1] for r in reserved)):
                conflicts.append(AMPConflict(
                    code="AMP-004",
                    severity="ERROR",
                    resource_type="MEMORY",
                    resource_id=f"0x{start:x}",
                    linux_node="memory",
                    rtos_node=name,
                    message=f"RTOS memory 0x{start:x}+0x{size:x} is also Linux system memory.",
                    impact="Linux may allocate and overwrite the memory of the RTOS.",
                    suggestion=("Add a /reserved-memory node with no-map for this range "
                                "to the Linux tree."),
                ))

    return conflicts


# ── Public API ────────────────────────────────────────────────────────────────


def amp_audit(linux_model: SoC, rtos_model: SoC) -> List[AMPConflict]:
    """Cross-reference *linux_model* and *rtos_model* for AMP conflicts."""
    conflicts: List[AMPConflict] = []
    conflicts.extend(_find_irq_conflicts(linux_model, rtos_model))
    conflicts.extend(_find_gpio_conflicts(linux_model, rtos_model))
    conflicts.extend(_find_power_conflicts(linux_model, rtos_model))
    conflicts.extend(_find_mmio_conflicts(linux_model, rtos_model))
    return conflicts


def render_amp_report(
    conflicts: List[AMPConflict],
    linux_path: str,
    rtos_path: str,
    use_color: bool = True,
) -> str:
    """Render a human-readable AMP audit report."""
    import click
    from pathlib import Path

    lines: List[str] = []
    hdr = (
        f"AMP Conflict Audit  ·  "
        f"Linux: {Path(linux_path).name}  ·  "
        f"RTOS: {Path(rtos_path).name}"
    )
    lines.append(click.style(hdr, fg="cyan", bold=True) if use_color else hdr)
    lines.append("")

    if not conflicts:
        ok_msg = "No AMP conflicts detected."
        lines.append(click.style(ok_msg, fg="green") if use_color else ok_msg)
        return "\n".join(lines)

    _sev_color = {"FATAL": "red", "ERROR": "magenta", "WARNING": "yellow"}

    for c in conflicts:
        tag = f"[{c.severity}] [{c.code}]"
        if use_color:
            tag = click.style(tag, fg=_sev_color.get(c.severity, "white"), bold=True)
        lines.append(f"{tag} {c.message}")
        lines.append(f"  Resource : {c.resource_id}")
        lines.append(f"  Impact   : {c.impact}")
        lines.append(f"  Fix      : {c.suggestion}")
        lines.append("")

    fatals   = sum(1 for c in conflicts if c.severity == "FATAL")
    errors   = sum(1 for c in conflicts if c.severity == "ERROR")
    warnings = sum(1 for c in conflicts if c.severity == "WARNING")
    summary  = f"Summary: {fatals} fatal · {errors} errors · {warnings} warnings"
    color = "red" if fatals else ("magenta" if errors else "yellow")
    lines.append(click.style(summary, fg=color, bold=True) if use_color else summary)

    return "\n".join(lines)
