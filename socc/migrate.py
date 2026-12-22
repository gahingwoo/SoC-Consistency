"""Cross-platform DTS migration assistant.

Usage:
    socc migrate --from rk3399_board.dts --to rk3588.dtsi [--soc rk3588]

Reads an old board DTS, extracts the enabled devices on its I2C and SPI buses,
and looks for each one in the DTS of the new SoC.

The output is a ``migration_report`` detailing:

  - ✅ AUTO-MAPPED   : the new tree has the device at the same bus and address
  - ⚠  NEEDS REVIEW : the device has to be added, or is on another bus
  - ❌ UNMAPPABLE    : the new tree has no controller for this kind of bus

Only devices on I2C and SPI buses are looked at: the blocks inside the SoC come
with the .dtsi of the new SoC.

The tool also emits a partial DTS snippet for each migrated device so the
engineer can copy it directly into the new board file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, NamedTuple, Optional, Tuple

from socc import dt
from socc.model import SoC, IRNode


# ── Data structures ───────────────────────────────────────────────────────────


@dataclass
class MigrationEntry:
    """Result of migrating one peripheral to the new SoC."""
    status: str             # "AUTO_MAPPED" | "NEEDS_REVIEW" | "UNMAPPABLE" | "INFO"
    severity: str           # "ok" | "warning" | "error" | "info"
    dev_name: str           # name in old DTS
    compatible: str         # compatible string(s)
    old_bus: str            # "I2C-1", "SPI-0", "unknown" …
    old_address: Optional[int]
    new_bus: str            # bus in new SoC (or "" if unmappable)
    new_address: Optional[int]
    message: str
    suggestion: str
    dts_snippet: str        # partial DTS text to paste into new board file


@dataclass
class MigrationReport:
    old_dts: str
    new_base: str
    entries: List[MigrationEntry] = field(default_factory=list)

    @property
    def auto_mapped(self) -> List[MigrationEntry]:
        return [e for e in self.entries if e.status == "AUTO_MAPPED"]

    @property
    def needs_review(self) -> List[MigrationEntry]:
        return [e for e in self.entries if e.status == "NEEDS_REVIEW"]

    @property
    def unmappable(self) -> List[MigrationEntry]:
        return [e for e in self.entries if e.status == "UNMAPPABLE"]


# ── Helpers ───────────────────────────────────────────────────────────────────


class _Device(NamedTuple):
    node: IRNode
    bus: str              # "i2c" or "spi"
    label: str            # "I2C-7" by alias, else the name of the controller
    address: Optional[int]
    compatibles: List[str]


def _bus_label(model: SoC, controller: IRNode, bus: str) -> str:
    index = dt.alias_index(model, controller, bus)
    if index is not None:
        return f"{bus.upper()}-{index}"
    return (dt.labels_of(model, controller) or [controller.name])[0]


def _bus_devices(model: SoC, enabled: bool = True) -> List[_Device]:
    found = []
    for node in model.nodes.values():
        bus = dt.bus_of(node)
        if (bus in ("i2c", "spi") and node.parent is not None and dt.compatibles(node)
                and (model.is_enabled(node) or not enabled)):
            found.append(_Device(node, bus, _bus_label(model, node.parent, bus),
                                 dt.bus_address(node), dt.compatibles(node)))
    return found


def _controllers(model: SoC, bus: str) -> List[Tuple[str, set]]:
    """(label, used addresses) of each I2C / SPI controller, disabled ones too."""
    return [
        (_bus_label(model, node, bus),
         {dt.bus_address(c) for c in node.children if model.is_enabled(c)})
        for node in model.nodes.values()
        if node.name.split("@")[0] == bus and dt.regions(node) and dt.compatibles(node)
    ]


def _build_dts_snippet(device: _Device) -> str:
    """DTS text for the part of the node that does not depend on the board."""
    lines = [f"{device.node.name} {{",
             "\tcompatible = " + ", ".join(f'"{c}"' for c in device.compatibles) + ";"]
    if device.address is not None:
        lines.append(f"\treg = <0x{device.address:x}>;")
    for prop, value in device.node.properties.items():
        cells = dt.flatten(value)
        if prop.startswith("spi-") or prop in ("wakeup-source", "system-power-controller"):
            if value is True:
                lines.append(f"\t{prop};")
            elif cells and all(type(c) is int for c in cells):
                lines.append(f"\t{prop} = <{' '.join(map(str, cells))}>;")
    board = sorted(p for p in device.node.properties
                   if p.endswith(("-supply", "-gpios", "-gpio")) or p in (
                       "interrupts", "interrupt-parent", "interrupts-extended", "clocks"))
    if board:
        lines.append(f"\t/* set for the new board: {', '.join(board)} */")
    lines.append("};")
    return "\n".join(lines)


# ── Core migration logic ──────────────────────────────────────────────────────


def migrate_dts(old_model: SoC, new_model: Optional[SoC], old_dts: str = "",
                new_base: str = "") -> MigrationReport:
    """Compare *old_model* against *new_model* and produce migration guidance.

    Without *new_model* nothing is known about the buses of the target, so
    every device needs review.
    """
    report = MigrationReport(old_dts=old_dts, new_base=new_base)
    present = _bus_devices(new_model, enabled=False) if new_model is not None else []

    for device in _bus_devices(old_model):
        same = [d for d in present if set(d.compatibles) & set(device.compatibles)]
        match = next((d for d in same if (d.label, d.address) == (device.label, device.address)),
                     same[0] if same else None)
        what = f"{device.node.name} ({', '.join(device.compatibles)}) on {device.label}"
        new_bus = match.label if match else ""
        if new_model is None:
            status = "NEEDS_REVIEW"
            message = f"{what}: pass the tree of the new SoC with --to to look for a bus."
            suggestion = "Add the node to the bus that the new schematic uses."
        elif match and (match.label, match.address) == (device.label, device.address):
            status = "AUTO_MAPPED"
            message = f"{what}: the new tree has it at the same place."
            suggestion = "Compare supplies, GPIOs and interrupts with the new schematic."
        elif match:
            status = "NEEDS_REVIEW"
            message = f"{what}: the new tree has it as {match.node.path} on {match.label}."
            suggestion = "Check which bus and address the new schematic uses."
        else:
            buses = _controllers(new_model, device.bus)
            free = [label for label, used in buses if device.address not in used]
            if buses:
                status = "NEEDS_REVIEW"
                message = f"{what}: not in the new tree."
                suggestion = (f"Add the node to the bus that the new schematic uses. 0x{device.address or 0:x} "
                              f"is free on: {', '.join(free) or 'none'}.")
            else:
                status = "UNMAPPABLE"
                message = f"{what}: the new tree has no {device.bus.upper()} controller."
                suggestion = "Check that --to is a tree with the .dtsi of the new SoC included."
        report.entries.append(MigrationEntry(
            status=status,
            severity={"AUTO_MAPPED": "ok", "NEEDS_REVIEW": "warning"}.get(status, "error"),
            dev_name=device.node.name,
            compatible=", ".join(device.compatibles),
            old_bus=device.label,
            old_address=device.address,
            new_bus=new_bus,
            new_address=match.address if match else None,
            message=message,
            suggestion=suggestion,
            dts_snippet=_build_dts_snippet(device),
        ))
    return report


def render_migration_report(report: MigrationReport, use_color: bool = True) -> str:
    """Render the migration report as a human-readable string."""
    import click
    from pathlib import Path

    lines: List[str] = []
    hdr = (
        f"Migration Report  ·  "
        f"From: {Path(report.old_dts).name}  ·  "
        f"To: {Path(report.new_base).name or '(no target tree)'}"
    )
    lines.append(click.style(hdr, fg="cyan", bold=True) if use_color else hdr)
    lines.append("")

    icons = {
        "AUTO_MAPPED":  "✅",
        "NEEDS_REVIEW": "⚠",
        "UNMAPPABLE":   "❌",
        "INFO":         "ℹ",
    }
    colors = {
        "AUTO_MAPPED":  "green",
        "NEEDS_REVIEW": "yellow",
        "UNMAPPABLE":   "red",
        "INFO":         "blue",
    }

    for entry in report.entries:
        icon = icons.get(entry.status, " ")
        tag = f"[{entry.status}]"
        if use_color:
            tag = click.style(tag, fg=colors.get(entry.status, "white"), bold=True)
        lines.append(f"{icon} {tag}  {entry.message}")
        if entry.suggestion:
            lines.append(f"       Fix : {entry.suggestion}")
        if entry.dts_snippet and entry.status != "INFO":
            lines.append("       DTS snippet:")
            for sl in entry.dts_snippet.splitlines():
                lines.append(f"         {sl}")
        lines.append("")

    auto   = len(report.auto_mapped)
    review = len(report.needs_review)
    unmap  = len(report.unmappable)
    if not report.entries:
        lines.append("No enabled device on an I2C or SPI bus found in the source tree.")
    summary = f"Summary: {auto} auto-mapped · {review} need review · {unmap} unmappable"
    color = "green" if not unmap and not review else ("red" if unmap else "yellow")
    lines.append(click.style(summary, fg=color, bold=True) if use_color else summary)
    return "\n".join(lines)
