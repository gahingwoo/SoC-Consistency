"""Supply and clock errors in a device tree that can keep hardware from working
or put a wrong voltage on it.

``socc sim smoke board.dts``

Only facts stated in the device tree, or taken from the mainline boards recorded
in the SoC data file, lead to a finding:
  1. CPU / GPU / NPU supply above the highest voltage any mainline board uses.
  2. eMMC mode with 1.8 V signalling on an I/O supply that cannot deliver 1.8 V.
  3. Regulator whose vin-supply is disabled.
  4. Device whose supply or power domain is disabled or missing.
  5. Clock above socc's own typical limit (an assumption, marked as such).

A device tree does not contain pad ratings, load currents or the wiring, so
none of this proves that a board is electrically correct.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from socc import dt
from socc.model import SoC
from socc.rules.rockchip._supplies import core_supplies, voltage_limits_uv
from socc.rules.rockchip.power_rules import mainline_data


# ── Data structures ───────────────────────────────────────────────────────────


@dataclass
class CasualtyEvent:
    severity: str                # "FATAL" | "CRITICAL" | "WARNING" | "ADVISORY"
    device_path: str
    device_name: str
    trigger: str                 # one-liner root cause
    physical_impact: str         # what follows from the trigger
    repair: str                  # what the engineer must do


@dataclass
class SmokeSim:
    dts_path: str
    events: List[CasualtyEvent] = field(default_factory=list)

    @property
    def is_safe(self) -> bool:
        return not any(e.severity in ("FATAL", "CRITICAL") for e in self.events)

    @property
    def fatal_count(self) -> int:
        return sum(1 for e in self.events if e.severity == "FATAL")

    @property
    def critical_count(self) -> int:
        return sum(1 for e in self.events if e.severity == "CRITICAL")

    @property
    def warning_count(self) -> int:
        return sum(1 for e in self.events if e.severity == "WARNING")


# ── Analysis passes ───────────────────────────────────────────────────────────

_COMPARE = (
    "Compare the voltage with a mainline board that uses the same part and check "
    "the schematic before powering the board."
)


def _check_core_supply(model: SoC) -> List[CasualtyEvent]:
    """CPU, GPU and NPU supplies above what any mainline board sets.

    The limits are ``supply_ranges`` in the SoC data file, generated from all
    mainline boards by scripts/gen_rockchip_data.py; they are not datasheet
    ratings.  Rule PD-011 of ``socc check`` uses the same numbers.
    """
    ranges = {(r["block"], r["property"]): r
              for r in mainline_data(model.name).get("supply_ranges") or []}
    events: List[CasualtyEvent] = []
    reported = set()
    for supply in core_supplies(model):
        limit = ranges.get((supply.block, supply.prop))
        _, high = voltage_limits_uv(supply.regulator)
        if (limit is None or high is None or high <= limit["max_uv"]
                or supply.regulator.path in reported
                or not model.is_enabled(supply.consumer)):
            continue
        reported.add(supply.regulator.path)
        events.append(CasualtyEvent(
            severity="FATAL",
            device_path=supply.consumer.path,
            device_name=supply.consumer.name,
            trigger=(
                f"{supply.prop} of {supply.consumer.path} comes from {supply.regulator.name}, "
                f"which may go up to {high / 1e6:.4g} V."
            ),
            physical_impact=(
                f"The {limit['boards']} mainline {model.name} boards that describe this supply "
                f"never set more than {limit['max_uv'] / 1e6:.4g} V. This is what mainline uses, "
                "not a datasheet rating."
            ),
            repair=_COMPARE,
        ))
    return events


def _check_io_voltage_mismatch(model: SoC) -> List[CasualtyEvent]:
    """eMMC modes with 1.8 V signalling on a supply that is always higher.

    mmc-controller-common.yaml: mmc-hs200-1_8v and mmc-hs400-1_8v are the modes
    with 1.8 V I/O, vqmmc-supply powers the I/O lines.  1.95 V is the upper end
    of the 1.8 V range, MMC_VDD_165_195 in include/linux/mmc/host.h.
    """
    events: List[CasualtyEvent] = []
    for _, node in dt.devices(model):
        modes = [p for p in ("mmc-hs200-1_8v", "mmc-hs400-1_8v") if p in node.properties]
        for _, regulator, _ in model.phandle_args(node.properties.get("vqmmc-supply"), None):
            low = voltage_limits_uv(regulator)[0] if regulator is not None else None
            if modes and low is not None and low > 1_950_000:
                events.append(CasualtyEvent(
                    severity="FATAL",
                    device_path=node.path,
                    device_name=node.name,
                    trigger=(
                        f"{node.path} has {', '.join(modes)}, but its vqmmc-supply "
                        f"{regulator.name} never goes below {low / 1e6:.4g} V."
                    ),
                    physical_impact=(
                        "The mode needs 1.8 V on the I/O lines. The device tree contradicts "
                        "itself: either the mode or the supply is wrong."
                    ),
                    repair=_COMPARE,
                ))
    return events


def _check_regulator_reverse_supply(model: SoC) -> List[CasualtyEvent]:
    """Enabled regulators whose vin-supply is disabled.

    Linux enables the parent by itself, so a parent without
    regulator-always-on is fine.  A disabled parent never registers, and the
    child then waits for it forever.  No mainline board has this.
    """
    events: List[CasualtyEvent] = []
    for name, reg in model.power_tree.nodes.items():
        node = dt.regulator_node(model, name)
        parent = dt.regulator_node(model, reg.parent) if reg.parent else None
        if (node is None or parent is None or not model.is_enabled(node)
                or model.is_enabled(parent)):
            continue
        events.append(CasualtyEvent(
            severity="CRITICAL",
            device_path=node.path,
            device_name=name,
            trigger=f"Regulator '{name}' is enabled, but its vin-supply '{reg.parent}' is disabled.",
            physical_impact=(
                f"'{reg.parent}' is never registered, so '{name}' and everything it "
                "supplies fail to probe."
            ),
            repair=f"Enable {parent.path} or correct vin-supply of {node.path}.",
        ))
    return events


def _check_clock_overspeed(model: SoC) -> List[CasualtyEvent]:
    """Detect clocks configured above known safe maximums."""
    events: List[CasualtyEvent] = []

    # Typical maxima (MHz) chosen by socc.  They have no source, so every finding
    # says that the limit is an assumption.
    _CLK_MAX_MHZ: Dict[str, float] = {
        "clk_cpu":     2.4e9 / 1e6,
        "clk_gpu":     1.0e9 / 1e6,
        "clk_npu":     1.0e9 / 1e6,
        "aclk_vop":    800.0,
        "dclk_vop":    600.0,
        "clk_uart":    200.0,
        "clk_i2c":     200.0,
        "clk_spi":     200.0,
        "clk_emmc":    200.0,
        "clk_sdmmc":   150.0,
        "clk_pcie":    100.0,
    }

    for clk_name, clk in model.clock_tree.clocks.items():
        freq_hz = getattr(clk, "frequency", None) or getattr(clk, "rate", None)
        if freq_hz is None or freq_hz <= 0:
            continue
        freq_mhz = freq_hz / 1e6

        for key, max_mhz in _CLK_MAX_MHZ.items():
            if key in clk_name.lower() and freq_mhz > max_mhz * 1.05:
                overspeed_pct = (freq_mhz / max_mhz - 1) * 100
                events.append(CasualtyEvent(
                    severity="CRITICAL" if overspeed_pct > 20 else "WARNING",
                    device_path=f"/clocks/{clk_name}",
                    device_name=clk_name,
                    trigger=(
                        f"Clock '{clk_name}' is set to {freq_mhz:.1f} MHz, "
                        f"{overspeed_pct:.0f}% above socc's assumed limit of {max_mhz:.0f} MHz."
                    ),
                    physical_impact=(
                        "The limit is a typical value chosen by socc, not a rating from a "
                        "datasheet. If the real limit is exceeded, the block can fail or "
                        "return wrong data."
                    ),
                    repair=(
                        "Compare the rate with a mainline board of the same SoC and with "
                        "the reference manual."
                    ),
                ))
                break

    return events


def _check_missing_power_domains(model: SoC) -> List[CasualtyEvent]:
    """Enabled devices whose supply or power domain is disabled or missing.

    No supply at all is normal: e.g. snps-dw-apb-uart.yaml has no supply
    property.  A reference that leads nowhere is an error on every board;
    no mainline board has one for a supply.
    """
    if model.is_overlay:
        return []  # the references may lead into the base tree
    events: List[CasualtyEvent] = []
    for node in model.nodes.values():
        if not model.is_enabled(node):
            continue
        for prop, value in node.properties.items():
            if prop == "power-domains":
                cells: Optional[str] = "#power-domain-cells"
            elif prop.endswith("-supply") and prop != "vin-supply":
                cells = None
            else:
                continue
            for ref, target, _ in model.phandle_args(value, cells):
                if target is not None and not dt.is_disabled(target):
                    continue
                name = model.ref_name(ref, target)
                state = "missing from the device tree" if target is None else "disabled"
                events.append(CasualtyEvent(
                    severity="CRITICAL",
                    device_path=node.path,
                    device_name=node.name,
                    trigger=f"{node.path} is enabled, but its {prop} '{name}' is {state}.",
                    physical_impact="The driver never gets its supply, so the device does not probe.",
                    repair=f"Enable '{name}' or point {prop} to the regulator in the schematic.",
                ))
    return events


# ── Main API ──────────────────────────────────────────────────────────────────


def simulate_smoke(soc: SoC, dts_path: str = "board.dts") -> SmokeSim:
    """Run all checks and return a SmokeSim report."""
    sim = SmokeSim(dts_path=dts_path)

    sim.events.extend(_check_core_supply(soc))
    sim.events.extend(_check_io_voltage_mismatch(soc))
    sim.events.extend(_check_regulator_reverse_supply(soc))
    sim.events.extend(_check_clock_overspeed(soc))
    sim.events.extend(_check_missing_power_domains(soc))

    # Sort: FATAL first, then CRITICAL, WARNING, ADVISORY
    _order = {"FATAL": 0, "CRITICAL": 1, "WARNING": 2, "ADVISORY": 3}
    sim.events.sort(key=lambda e: _order.get(e.severity, 4))

    return sim


# ── Renderer ──────────────────────────────────────────────────────────────────

_SEV_ICON = {
    "FATAL":    "🔥",
    "CRITICAL": "⚡",
    "WARNING":  "⚠️ ",
    "ADVISORY": "ℹ️ ",
}

_SEV_LABEL = {
    "FATAL":    "FATAL     ",
    "CRITICAL": "CRITICAL  ",
    "WARNING":  "WARNING   ",
    "ADVISORY": "ADVISORY  ",
}


def render_smoke_report(sim: SmokeSim, use_color: bool = True) -> str:
    lines: List[str] = []

    if sim.is_safe and not sim.warning_count:
        banner = "✅ No supply or clock error found in the device tree"
    else:
        banner = "⚠️  Supply or clock errors found in the device tree"

    lines.append(banner)
    lines.append(f"   DTS: {sim.dts_path}")
    lines.append(
        f"   {sim.fatal_count} FATAL  ·  "
        f"{sim.critical_count} CRITICAL  ·  "
        f"{sim.warning_count} WARNING  ·  "
        f"{len([e for e in sim.events if e.severity == 'ADVISORY'])} ADVISORY"
    )
    lines.append("")

    for i, ev in enumerate(sim.events, 1):
        icon = _SEV_ICON.get(ev.severity, "?")
        label = _SEV_LABEL.get(ev.severity, ev.severity)
        lines.append(f"{'─'*72}")
        lines.append(f"[{icon} {label}] Event #{i}: {ev.device_name}")
        lines.append(f"")
        lines.append(f"  Trigger  : {ev.trigger}")
        lines.append(f"")
        lines.append(f"  Impact   :")
        import textwrap as _tw
        for chunk in _tw.wrap(ev.physical_impact, width=66):
            lines.append(f"    {chunk}")
        lines.append(f"  FIX      : {ev.repair}")
        lines.append(f"")

    lines.append(
        "Note: a device tree has no pad ratings, load currents or wiring, so this "
        "is not a proof\nthat the voltages are right. Check the schematic before "
        "powering new hardware."
    )
    lines.append(f"{'─'*72}")
    return "\n".join(lines)
