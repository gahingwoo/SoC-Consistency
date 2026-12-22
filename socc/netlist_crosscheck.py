"""
EDA Netlist ↔ DTS Cross-Check — "PCB Dead-Short Detector"

Parses EDA netlists (KiCad .net Orcad-format, KiCad S-expr .kicad_sch,
or generic CSV pin→net tables) and cross-references every net/pin
against DTS pinctrl assignments.

The goal: catch the "I2C SDA is physically wired to GND on the PCB but
the DTS says it goes to GPIO4_C2" class of disaster *before* PCB
fabrication.

Supported input formats
-----------------------
* KiCad Orcad / legacy netlist  (.net)   — "(net (code N) (name "I2C3_SDA"))"
* KiCad netlist CSV export       (.csv)   — "RefDes,Pin,Net"
* Generic two-column TSV/CSV     (.tsv)   — "pin_name,net_name"

CLI entry:
  socc crosscheck board.dts schematic.net
  socc crosscheck board.dts schematic.csv --format csv
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from socc import dt
from socc.model import SoC
from socc.overlay.merger import used_pads


# ─────────────────────────────────────────────────────────────────────────────
# Netlist data model
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class NetlistPin:
    ref: str       # component reference, e.g. "U1"
    pin: str       # pin name or number, e.g. "GPIO4_C2" or "12"
    net: str       # net name, e.g. "I2C3_SDA" or "GND" or "VCC_3V3"


@dataclass
class NetlistModel:
    source_file: str
    fmt: str
    pins: List[NetlistPin] = field(default_factory=list)

    def nets_for_pin(self, pin_name: str) -> List[str]:
        """Return all nets connected to pins whose name contains pin_name."""
        pin_low = pin_name.lower()
        return [
            p.net for p in self.pins
            if pin_low in p.pin.lower() or pin_low in p.ref.lower()
        ]

    def pins_on_net(self, net_name: str) -> List[NetlistPin]:
        net_low = net_name.lower()
        return [p for p in self.pins if net_low in p.net.lower()]


# ─────────────────────────────────────────────────────────────────────────────
# Parsers
# ─────────────────────────────────────────────────────────────────────────────

def _parse_kicad_net(text: str) -> List[NetlistPin]:
    """
    Parse KiCad Orcad-format .net file using a simple line/state approach.

    Example fragment:
      (net (code 14) (name "I2C3_SDA")
        (node (ref "U1") (pin "GPIO4_C2") (pinfunction "GPIO4_C2"))
      )
    """
    pins: List[NetlistPin] = []
    current_net: Optional[str] = None

    _name_re = re.compile(r'\(name\s+"?([^"\n)]+)"?\)')
    _node_re = re.compile(
        r'\(node\s+\(ref\s+"?([^"\n)]+)"?\)\s+\(pin\s+"?([^"\n)]+)"?\)'
        r'(?:\s+\(pinfunction\s+"?([^"\n)]+)"?\))?'
    )

    for line in text.splitlines():
        # Track net name
        if "(net " in line:
            m = _name_re.search(line)
            if m:
                current_net = m.group(1).strip()
        elif "(name " in line and current_net is None:
            m = _name_re.search(line)
            if m:
                current_net = m.group(1).strip()
        # Collect node pins
        if current_net and "(node " in line:
            m = _node_re.search(line)
            if m:
                pins.append(NetlistPin(ref=m.group(1).strip(),
                                        # pin is the ball number, e.g. "AF23"
                                        pin=(m.group(3) or m.group(2)).strip(),
                                        net=current_net))

    return pins


def _parse_csv(text: str) -> List[NetlistPin]:
    """
    Parse a CSV netlist.  Expects one of:
      RefDes, Pin, Net          (3-column KiCad export)
      PinName, Net              (2-column generic)
    """
    pins: List[NetlistPin] = []
    reader = csv.reader(io.StringIO(text))
    header_skipped = False
    for row in reader:
        row = [c.strip() for c in row]
        if not row:
            continue
        # Skip header rows
        if not header_skipped:
            if any(h.lower() in ("refdes", "ref", "pin", "net", "pinname") for h in row):
                header_skipped = True
                continue
        header_skipped = True  # treat first data row as data regardless
        if len(row) >= 3:
            pins.append(NetlistPin(ref=row[0], pin=row[1], net=row[2]))
        elif len(row) == 2:
            pins.append(NetlistPin(ref="", pin=row[0], net=row[1]))
    return pins


def parse_netlist(netlist_path: str, fmt: Optional[str] = None) -> NetlistModel:
    """
    Parse a netlist file and return a NetlistModel.

    fmt: "kicad" | "csv" | "auto" (default, detected from extension)
    """
    p = Path(netlist_path)
    text = p.read_text(errors="replace")

    if fmt is None:
        ext = p.suffix.lower()
        if ext in (".net",):
            fmt = "kicad"
        elif ext in (".csv", ".tsv"):
            fmt = "csv"
        else:
            # Try to auto-detect from content
            fmt = "kicad" if "(net " in text[:200] else "csv"

    if fmt == "kicad":
        pins = _parse_kicad_net(text)
    else:
        pins = _parse_csv(text)

    return NetlistModel(source_file=netlist_path, fmt=fmt, pins=pins)


# ─────────────────────────────────────────────────────────────────────────────
# Cross-reference logic
# ─────────────────────────────────────────────────────────────────────────────

# "Dangerous" net names that should never appear as a functional signal
_POWER_RAILS = frozenset({
    "gnd", "vss", "vcc", "vdd", "vcc_3v3", "vcc_1v8", "vcc_5v", "3v3", "1v8", "5v",
    "+3.3v", "+1.8v", "+5v", "ground",
})

# Known safe function nets (ignore during mismatch reporting)
_IGNORE_NETS = frozenset({"unconnected", "nc", "dnp", "reserved"})


def _extract_dts_pinctrl(soc: SoC) -> Dict[str, str]:
    """Return {pad: use} for the pads that enabled devices select."""
    return {pad: "; ".join(f"{function} for {', '.join(sorted(users))}"
                           for function, users in sorted(uses.items()))
            for pad, uses in used_pads(soc).items()}


def _names_pad(pin: str, pad: str) -> bool:
    """True if the netlist pin name contains *pad*; PB1 is not in PB10."""
    return re.search(rf"(?<![a-z0-9]){re.escape(pad.lower())}(?![0-9])", pin.lower()) is not None


@dataclass
class CrossCheckResult:
    severity: str       # "FATAL" | "WARNING" | "INFO"
    rule_id: str
    dts_claim: str      # what the DTS says
    pcb_reality: str    # what the netlist says
    description: str
    fix: str = ""


def crosscheck_netlist_vs_dts(
    soc: SoC,
    netlist: NetlistModel,
) -> List[CrossCheckResult]:
    results: List[CrossCheckResult] = []

    # ── Check 1: Any safety-critical net grounded? ────────────────────────
    for pin in netlist.pins:
        net_low = pin.net.lower().strip()
        if net_low in _IGNORE_NETS:
            continue
        # Is this a functional signal (I2C, SPI, UART, etc.) tied to GND?
        # The functional-ness must be judged from the PIN name/function,
        # while power-rail-ness is judged from the NET name — checking both
        # on the net name is mutually exclusive and would never fire.
        pin_low = (pin.pin or "").lower()
        is_functional = any(
            kw in pin_low
            for kw in ("sda", "scl", "mosi", "miso", "sck", "tx",
                        "can_", "can-", "uart", "spi", "i2c")
        )
        # Unused inputs and chip selects are tied to a rail on purpose
        if re.search(r"(?<![a-z])(rxd?|csn?|cts)(?![a-z])", pin_low):
            is_functional = False
        is_power_rail = net_low in _POWER_RAILS or net_low.startswith("gnd")
        if is_functional and is_power_rail:
            results.append(CrossCheckResult(
                severity="FATAL",
                rule_id="PCB-001",
                dts_claim=f"Signal '{pin.pin}' expected to carry data",
                pcb_reality=f"Pin {pin.ref}/{pin.pin} is connected to '{pin.net}' (power/ground rail)",
                description=(
                    f"The signal '{pin.pin}' is wired to the rail '{pin.net}', so it "
                    "cannot toggle, and an output would drive against the rail."
                ),
                fix=(
                    f"Check {pin.ref} pin {pin.pin} in the schematic, unless it is "
                    "strapped on purpose."
                ),
            ))

    # ── Check 2: DTS pin assignments vs netlist net names ─────────────────
    dts_pins = _extract_dts_pinctrl(soc)
    for dts_pin, func in dts_pins.items():
        # Find this pin in the netlist
        matching = [p for p in netlist.pins if _names_pad(p.pin, dts_pin)]
        if not matching:
            continue
        for m in matching:
            net_low = m.net.lower()
            if net_low in _IGNORE_NETS:
                continue
            # DTS says this pin is used for a functional signal; check that the
            # PCB net name is also a functional signal (not a power rail)
            if net_low in _POWER_RAILS or net_low.startswith("gnd"):
                results.append(CrossCheckResult(
                    severity="FATAL",
                    rule_id="PCB-002",
                    dts_claim=f"DTS: pin {dts_pin} = {func}",
                    pcb_reality=f"Netlist: {m.ref}/{m.pin} → Net '{m.net}' (power/ground)",
                    description=(
                        f"DTS claims {dts_pin} carries '{func}', but the PCB "
                        f"physically wires it to '{m.net}'."
                    ),
                    fix=(
                        f"Either correct the DTS pinctrl to use a different pin, "
                        f"or re-route the PCB to not ground {dts_pin}."
                    ),
                ))

    if dts_pins and not any(_names_pad(p.pin, pad) for pad in dts_pins for p in netlist.pins):
        example = ", ".join(sorted(dts_pins)[:3])
        results.append(CrossCheckResult(
            severity="WARNING",
            rule_id="PCB-000",
            dts_claim=f"DTS uses {len(dts_pins)} pads, e.g. {example}",
            pcb_reality="No pin name in the netlist contains any of these pad names",
            description="The pins of the SoC could not be compared.",
            fix="Export the netlist with pin functions, or name the pins like the pads.",
        ))

    # ── Check 3: VCC supply net voltage consistency ────────────────────────
    reported = set()
    for supply_name in soc.power_tree.nodes:
        v_max = dt.voltage_range(soc, supply_name)[1]
        if not v_max:
            continue
        # Find PCB nets that could match this supply
        net_candidates = [
            p for p in netlist.pins
            if supply_name.lower().replace("_", "-") in p.net.lower()
            or p.net.lower().replace("-", "_") == supply_name.lower()
        ]
        for nc in net_candidates:
            # Check if the connected device pins look like IO pins with known limits
            if "1v8" in nc.net.lower() and v_max > 2.0 and nc.net not in reported:
                reported.add(nc.net)
                results.append(CrossCheckResult(
                    severity="FATAL",
                    rule_id="PCB-003",
                    dts_claim=f"DTS supply '{supply_name}' = {v_max:.2f}V",
                    pcb_reality=f"PCB net '{nc.net}' appears to be a 1.8V domain",
                    description=(
                        f"Supply {supply_name} at {v_max:.2f}V drives a PCB net "
                        f"'{nc.net}' whose name says 1.8V. One of the two is wrong, "
                        "or the net name is misleading."
                    ),
                    fix=(
                        f"Compare 'regulator-max-microvolt' of {supply_name} with the "
                        "schematic before powering the board."
                    ),
                ))

    return results


# ─────────────────────────────────────────────────────────────────────────────
# Renderer
# ─────────────────────────────────────────────────────────────────────────────

_COLORS = {
    "FATAL":   "\033[1;31m",
    "WARNING": "\033[1;33m",
    "INFO":    "\033[1;36m",
    "RESET":   "\033[0m",
}


def render_crosscheck_report(
    results: List[CrossCheckResult],
    netlist_path: str,
    dts_path: str,
    use_color: bool = True,
) -> str:
    lines: List[str] = []

    def c(sev: str, text: str) -> str:
        return f"{_COLORS.get(sev, '')}{text}{_COLORS['RESET']}" if use_color else text

    lines.append("=" * 70)
    lines.append("  SOCC EDA-DTS CROSSCHECK")
    lines.append(f"  DTS     : {dts_path}")
    lines.append(f"  Netlist : {netlist_path}")
    lines.append("=" * 70)

    fatals   = [r for r in results if r.severity == "FATAL"]
    warnings = [r for r in results if r.severity == "WARNING"]
    infos    = [r for r in results if r.severity == "INFO"]

    if not results:
        lines.append(c("INFO", "\n[✓] No netlist/DTS mismatches detected."))
        lines.append("    Note: cross-check coverage depends on how completely the")
        lines.append("    netlist pin names match DTS GPIO references.")
    else:
        for r in results:
            lines.append("")
            lines.append(c(r.severity, f"[{r.severity}] [{r.rule_id}]"))
            lines.append(f"  DTS says  : {r.dts_claim}")
            lines.append(f"  PCB shows : {r.pcb_reality}")
            lines.append(f"  Problem   : {r.description}")
            if r.fix:
                lines.append(f"  Fix       : {r.fix}")

    lines.append("")
    lines.append(
        f"Summary: {len(fatals)} fatal, {len(warnings)} warning(s), {len(infos)} info."
    )
    return "\n".join(lines)
