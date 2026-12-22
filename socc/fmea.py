"""Failure Mode and Effects Analysis (FMEA) blast-radius engine.

Given a regulator or device node name, simulates a complete power failure and
returns the *blast radius* — the transitive set of regulators, devices, and
clock paths that cascade offline as a result.

Usage from CLI:
    socc simulate failure vcc_3v3_sys board.dts
Usage from Python:
    from socc.fmea import simulate_failure
    report = simulate_failure(model, "vcc_3v3_sys")
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

from socc import dt
from socc.model import SoC


# ── Keywords for node classification ─────────────────────────────────────────

_BOOT_CRITICAL: FrozenSet[str] = frozenset({
    "cpu", "arm", "a55", "a76", "a78", "cortex", "cluster",
    "ddr", "dram", "lpddr", "sdram", "memory",
    "emmc", "spi-nor", "nor-flash", "boot",
    "pmic", "pmu",
})
_CPU_KEYWORDS:  FrozenSet[str] = frozenset({"cpu", "arm", "a55", "a76", "a78", "cortex", "cluster"})
_DDR_KEYWORDS:  FrozenSet[str] = frozenset({"ddr", "dram", "lpddr", "sdram", "mem"})
_BUS_NAMES:     FrozenSet[str] = frozenset({"i2c", "spi", "serial", "uart", "pcie", "usb", "mmc", "ufs", "ufshc"})


def _kw(name: str, kws: FrozenSet[str]) -> bool:
    n = name.rsplit("/", 1)[-1].lower()  # the node itself, not the buses above it
    return any(k in n if k != "arm" else re.search(r"(?<![a-z])arm", n) for k in kws)


def _is_bus(name: str) -> bool:
    """True for a bus controller by its generic name (DT specification 2.2.2)."""
    base = name.rsplit("/", 1)[-1].lower().split("@")
    return len(base) == 2 and base[0] in _BUS_NAMES


# ── Report data structures ────────────────────────────────────────────────────


@dataclass
class CascadeStep:
    """A single node in the failure propagation chain."""
    name: str
    node_type: str          # "regulator" | "device" | "clock"
    failure_mode: str       # human-readable
    depth: int              # cascade depth from origin (0 = origin)


@dataclass
class FMEAReport:
    """Complete blast-radius report for a single failure event."""

    # ── Input ─────────────────────────────────────────────────────────────────
    failed_node: str
    failed_node_type: str           # "regulator" | "device" | "unknown"

    # ── Power cascade ─────────────────────────────────────────────────────────
    cascading_power_failures: List[str] = field(default_factory=list)
    # Regulators that lose power as a direct consequence of the failure

    # ── Device impact ─────────────────────────────────────────────────────────
    offline_devices: List[str] = field(default_factory=list)
    # Device names that go offline (supplied by affected regulators)

    # ── Clock impact ──────────────────────────────────────────────────────────
    frozen_clocks: List[str] = field(default_factory=list)
    # Clock signals whose provider is among the offline devices

    # ── Bus impact ────────────────────────────────────────────────────────────
    affected_buses: List[str] = field(default_factory=list)
    # I2C, SPI, PCIe etc. controllers that go offline

    partial_pmics: Dict[str, List[str]] = field(default_factory=dict)
    # PMICs that lose some inputs: path -> *-supply properties
    candidates: List[str] = field(default_factory=list)
    # Similar names when the node was not found

    # ── Classification ────────────────────────────────────────────────────────
    severity: str = "UNKNOWN"       # "NO_DEPENDENTS" | "DEGRADED" | "CRITICAL" | "FATAL"
    is_cpu_affected: bool = False
    is_ddr_affected: bool = False
    is_boot_critical: bool = False

    # ── Full chain for display ────────────────────────────────────────────────
    cascade_steps: List[CascadeStep] = field(default_factory=list)


# ── Graph helpers ─────────────────────────────────────────────────────────────


def _devices_on_failed_rails(soc: SoC, failed_regs: List[str]) -> List[str]:
    """Return devices whose supply chain includes any failed regulator."""
    failed_set = set(failed_regs)
    offline: List[str] = []

    rail_paths = {r.path for r in soc.power_tree.nodes.values() if r.path}
    for dev, node in dt.devices(soc):
        if node.path in rail_paths:
            continue  # listed as a regulator
        supplies = soc.device_supplies.get(dev, [])
        if any(s.strip().lstrip("&") in failed_set for s in supplies):
            offline.append(dev)

    # also honour consumers listed on the Regulator objects themselves
    enabled = {dev for dev, _ in dt.devices(soc)}
    for reg_name in failed_regs:
        reg = soc.power_tree.nodes.get(reg_name)
        for consumer in reg.consumers if reg else ():
            c = consumer.strip().lstrip("&")
            if c not in offline and c in enabled and soc.devices[c].path not in rail_paths:
                offline.append(c)

    return offline


def _clocks_from_offline_devices(soc: SoC, offline_devices: List[str]) -> List[str]:
    """Return clock names whose provider is an offline device."""
    offline_set = set(offline_devices)
    return [
        clk_name
        for clk_name, clk in soc.clock_tree.clocks.items()
        if clk.provider in offline_set
    ]


def _assess_severity(report: FMEAReport) -> str:
    if report.is_cpu_affected or report.is_ddr_affected:
        return "FATAL"
    if report.is_boot_critical:
        return "CRITICAL"
    if report.cascading_power_failures or len(report.offline_devices) >= 3:
        return "CRITICAL" if len(report.offline_devices) >= 5 else "DEGRADED"
    if report.offline_devices or report.frozen_clocks or report.partial_pmics:
        return "DEGRADED"
    return "NO_DEPENDENTS"


# ── Public API ────────────────────────────────────────────────────────────────


def _resolve(soc: SoC, name: str) -> Tuple[str, str]:
    """Return (key, "regulator" | "device" | "unknown") for exactly *name*.

    Accepts the key itself, a label, a path, a node name or a regulator-name.
    Never guesses: the result of another rail would look like an answer.
    """
    rails = soc.power_tree.nodes
    if name in rails:
        return name, "regulator"
    if name in soc.devices:
        return name, "device"
    path = soc.labels.get(name.lstrip("&"))
    if path is None:
        paths = [p for p, n in soc.nodes.items() if p == "/" + name.strip("/") or n.name == name
                 or n.properties.get("regulator-name") == name]
        path = paths[0] if len(paths) == 1 else None
    if path is not None:
        for key, reg in rails.items():
            if reg.path == path:
                return key, "regulator"
        for key, node in soc.devices.items():
            if node.path == path:
                return key, "device"
    return name, "unknown"


def simulate_failure(soc: SoC, node_name: str) -> FMEAReport:
    """Simulate a total failure of *node_name* and return the blast-radius report.

    *node_name* can be:
    - A regulator name (from ``soc.power_tree.nodes``)
    - A device name (from ``soc.devices``)
    - A DTS path like ``/regulators/vcc_3v3_sys`` (resolved to a name)

    The function does **not** mutate the model.
    """
    lookup, node_type = _resolve(soc, node_name)

    if node_type == "unknown":
        # The node does not exist in the model (e.g. a typo'd rail name).
        # Return an explicit NOT_FOUND report: nothing was simulated.
        report = FMEAReport(failed_node=node_name, failed_node_type="unknown")
        report.severity = "NOT_FOUND"
        word = node_name.strip("/").split("/")[-1].lower()
        names = [*soc.power_tree.nodes, *soc.devices]
        report.candidates = [n for n in names if word and word in n.lower()][:8] or \
            difflib.get_close_matches(word, names, n=5)
        return report

    report = FMEAReport(failed_node=lookup, failed_node_type=node_type)

    # ── Power cascade ─────────────────────────────────────────────────────────
    if node_type == "regulator":
        start, affected_devices = [lookup], []
    else:
        # Everything below the device goes with it: the outputs of a PMIC, the
        # devices on an I2C controller
        below = soc.devices[lookup].path + "/"
        start = [n for n, r in soc.power_tree.nodes.items() if r.path.startswith(below)]
        affected_devices = [lookup] + [
            dev for dev, node in dt.devices(soc)
            if node.path.startswith(below) and "compatible" in node.properties]
    all_failed, report.partial_pmics = dt.failed_rails(soc, start)
    for depth, reg in enumerate(all_failed):
        report.cascade_steps.append(CascadeStep(reg, "regulator", "loss-of-power", depth))
    report.cascading_power_failures = [r for r in all_failed if r != lookup]
    affected_devices += [d for d in _devices_on_failed_rails(soc, all_failed)
                         if d not in affected_devices
                         and soc.devices[d].path not in report.partial_pmics]

    # ── Device classification ─────────────────────────────────────────────────
    report.offline_devices = affected_devices
    for dev in affected_devices + [lookup]:
        if _kw(dev, _CPU_KEYWORDS):
            report.is_cpu_affected = True
            report.is_boot_critical = True
        if _kw(dev, _DDR_KEYWORDS):
            report.is_ddr_affected = True
            report.is_boot_critical = True
        if _kw(dev, _BOOT_CRITICAL):
            report.is_boot_critical = True
        if _is_bus(dev) and dev not in report.affected_buses:
            report.affected_buses.append(dev)

    # Also classify the failed regulator itself by name
    if _kw(lookup, _CPU_KEYWORDS):
        report.is_cpu_affected = True
        report.is_boot_critical = True
    if _kw(lookup, _DDR_KEYWORDS):
        report.is_ddr_affected = True
        report.is_boot_critical = True
    if _kw(lookup, _BOOT_CRITICAL):
        report.is_boot_critical = True

    # ── Clock cascade ─────────────────────────────────────────────────────────
    report.frozen_clocks = _clocks_from_offline_devices(soc, report.offline_devices)
    for clk in report.frozen_clocks:
        report.cascade_steps.append(
            CascadeStep(clk, "clock", "clock-freeze", len(report.cascade_steps))
        )

    # ── Overall severity ──────────────────────────────────────────────────────
    report.severity = _assess_severity(report)
    return report


def render_fmea_report(report: FMEAReport, use_color: bool = True) -> str:
    """Return a human-readable FMEA report string (ANSI colour optional)."""
    import click   # only for styling

    sev_color = {
        "FATAL":     ("red",     True),
        "CRITICAL":  ("red",     False),
        "DEGRADED":  ("yellow",  False),
        "NO_DEPENDENTS": ("yellow", False),
        "NOT_FOUND": ("yellow",  True),
    }.get(report.severity, ("white", False))

    lines: List[str] = []
    hdr = f"[FMEA REPORT]  Simulated failure: {report.failed_node!r}"
    if use_color:
        lines.append(click.style(hdr, fg=sev_color[0], bold=sev_color[1]))
    else:
        lines.append(hdr)

    lines.append("")
    lines.append(f"  Node type : {report.failed_node_type}")
    sev_label = report.severity
    if use_color:
        sev_label = click.style(report.severity, fg=sev_color[0], bold=True)
    lines.append(f"  Severity  : {sev_label}")
    lines.append("")

    # ── Power cascade ─────────────────────────────────────────────────────────
    if report.cascading_power_failures:
        lines.append("  Cascading Power Failures:")
        for r in report.cascading_power_failures:
            bullet = click.style("  ●", fg="red") if use_color else "  ●"
            lines.append(f"{bullet}  {r}  →  loses supply voltage")
        lines.append("")

    # ── Offline devices ───────────────────────────────────────────────────────
    if report.offline_devices:
        lines.append(f"  Offline Devices  ({len(report.offline_devices)} total):")
        for dev in report.offline_devices:
            icon = "💀" if _kw(dev, _CPU_KEYWORDS | _DDR_KEYWORDS) else "✗"
            if not use_color:
                icon = "X"
            lines.append(f"    {icon}  {dev}")
        lines.append("")

    if report.partial_pmics:
        lines.append("  PMICs that lose some of their inputs (the device tree does not say")
        lines.append("  which outputs depend on them, so their outputs are not counted):")
        for path, props in report.partial_pmics.items():
            lines.append(f"       {path}: {', '.join(props)}")
        lines.append("")

    # ── Frozen clocks ─────────────────────────────────────────────────────────
    if report.frozen_clocks:
        lines.append(f"  Frozen Clocks  ({len(report.frozen_clocks)} total):")
        for clk in report.frozen_clocks[:8]:
            lines.append(f"       {clk}")
        if len(report.frozen_clocks) > 8:
            lines.append(f"       … and {len(report.frozen_clocks)-8} more")
        lines.append("")

    # ── Affected buses ────────────────────────────────────────────────────────
    if report.affected_buses:
        lines.append(f"  Affected Buses: {', '.join(report.affected_buses)}")
        lines.append("")

    # ── Flags ─────────────────────────────────────────────────────────────────
    if report.is_cpu_affected:
        flag = click.style("  ⚠  CPU cluster may halt!", fg="red", bold=True) if use_color else "  !! CPU cluster may halt!"
        lines.append(flag)
    if report.is_ddr_affected:
        flag = click.style("  ⚠  A supply or device named after DDR/DRAM is affected.", fg="red", bold=True) if use_color else "  !! A supply or device named after DDR/DRAM is affected."
        lines.append(flag)
    if report.is_boot_critical:
        flag = click.style("  ⚠  Boot-critical subsystem affected — the system may not boot.", fg="red", bold=True) if use_color else "  !! Boot-critical subsystem affected — the system may not boot."
        lines.append(flag)

    # ── Conclusion ────────────────────────────────────────────────────────────
    lines.append("")
    conclusions = {
        "FATAL":    "FATAL: a CPU or DRAM supply is affected.",
        "CRITICAL": "CRITICAL: boot devices or at least five devices are affected.",
        "DEGRADED": "DEGRADED: some peripherals stop working.",
        "NO_DEPENDENTS": (
            "The device tree names no enabled consumer. Rails often feed parts that it "
            "does not describe, so this does not mean that the rail can fail without effect."
        ),
        "NOT_FOUND": (
            f"Node {report.failed_node!r} was NOT FOUND in the model — "
            f"no failure was simulated. Check the spelling against the "
            f"regulator and device names in the DTS."
            + (f" Similar: {', '.join(report.candidates)}." if report.candidates else "")
        ),
    }
    conclusion = conclusions.get(report.severity, "Unknown impact.")
    if use_color:
        lines.append(click.style(f"  Conclusion: {conclusion}", fg=sev_color[0], bold=sev_color[1]))
    else:
        lines.append(f"  Conclusion: {conclusion}")

    return "\n".join(lines)
