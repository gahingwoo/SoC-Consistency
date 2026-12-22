"""Saleae Logic / Logic 2 workspace configuration generator.

Usage:
    socc generate-saleae board.dts  [--output board_saleae.json]

Lists for the enabled I2C, SPI, UART and CAN controllers of a board:

  • Digital channels, labelled after the DTS label of the controller
  • Protocol analyzers with their settings
  • Sample rate recommendations based on bus clock rates

The JSON is a format of socc.  It has not been verified to load in Logic 2; use
it as a list of the buses, channels and analyzer settings to set up.  Which probe
is on which signal is up to you: the channel numbers are only consecutive.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

from socc import dt
from socc.model import SoC


# ── Data structures ───────────────────────────────────────────────────────────


@dataclass
class SaleaeChannel:
    channel_index: int
    label: str
    enabled: bool = True
    digital: bool = True    # True = digital, False = analog


@dataclass
class SaleaeAnalyzer:
    type: str               # "I2C", "SPI", "Async Serial", "CAN"
    label: str
    settings: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SaleaeWorkspace:
    version: str = "2.0"
    sample_rate_hz: int = 8_000_000     # 8 MS/s default
    channels: List[SaleaeChannel] = field(default_factory=list)
    analyzers: List[SaleaeAnalyzer] = field(default_factory=list)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _first_int(node, key: str) -> Optional[int]:
    cells = dt.flatten(node.properties.get(key))
    return cells[0] if cells and type(cells[0]) is int else None


def _recommended_sample_rate(bus_hz: Optional[int], analyzer_type: str) -> int:
    """Return a recommended Saleae sample rate (>= 4× oversampling)."""
    if bus_hz is None:
        # Defaults by protocol
        defaults = {
            "I2C": 8_000_000,
            "SPI": 16_000_000,
            "Async Serial": 4_000_000,
            "CAN": 4_000_000,
        }
        return defaults.get(analyzer_type, 8_000_000)
    oversample = 4 if analyzer_type in ("I2C", "Async Serial") else 8
    # Round up to 2^n MHz
    target = bus_hz * oversample
    rate = 1_000_000
    while rate < target:
        rate *= 2
    return min(rate, 500_000_000)   # cap at 500 MS/s


# ── Generator ─────────────────────────────────────────────────────────────────

_MAX_CHANNELS = 16   # Logic Pro 16

_SIGNALS = {
    "I2C": ("SDA", "SCL"),
    "SPI": ("MOSI", "MISO", "CLK", "CS"),
    "Async Serial": ("TX", "RX"),
    "CAN": ("RX",),   # the logic-level output of the transceiver
}
_CONTROLLERS = {"i2c": "I2C", "spi": "SPI", "serial": "Async Serial", "uart": "Async Serial", "can": "CAN"}


def generate_saleae_workspace(soc: SoC, dts_name: str = "board.dts") -> Dict[str, Any]:
    """Return the channels and analyzers as a JSON-serialisable dict."""
    ws = SaleaeWorkspace(sample_rate_hz=1_000_000)
    notes: List[str] = [
        "This is a list made by socc, not a file of Saleae; it was never loaded in Logic 2.",
        "Channel numbers are consecutive; connect the probes accordingly."]
    left_out: List[str] = []
    console, console_baud = dt.console(soc)

    for node in soc.nodes.values():
        kind = _CONTROLLERS.get(node.name.split("@")[0])
        if kind is None or not soc.is_enabled(node) or not dt.regions(node):
            continue
        name = (dt.labels_of(soc, node) or [node.name])[0].upper()
        signals = _SIGNALS[kind]
        first = len(ws.channels)
        if first + len(signals) > _MAX_CHANNELS:
            left_out.append(name)
            continue
        ws.channels += [SaleaeChannel(first + i, f"{name}_{s}") for i, s in enumerate(signals)]

        settings: Dict[str, Any]
        if kind == "I2C":
            # i2c.txt: clock-frequency; Linux uses 100 kHz without it
            rate = _first_int(node, "clock-frequency") or 100_000
            settings = {"SDA": first, "SCL": first + 1}
        elif kind == "SPI":
            rate = max((_first_int(c, "spi-max-frequency") or 0 for c in node.children), default=0) or None
            settings = {"MOSI": first, "MISO": first + 1, "Clock": first + 2, "Enable": first + 3,
                        "Clock Phase": 0, "Clock Polarity": 0,
                        "Significant Bit": "MSB First", "Bits per Transfer": 8}
            for child in node.children:
                settings["Clock Phase"] |= "spi-cpha" in child.properties
                settings["Clock Polarity"] |= "spi-cpol" in child.properties
        elif kind == "Async Serial":
            known = node is console and console_baud
            rate = console_baud if known else 115_200
            if not known:
                notes.append(f"{name}: 115200 baud is an assumption, the device tree has no rate.")
            settings = {"Input Channel": first, "Bit Rate (Bits/s)": rate, "Bits per Frame": 8,
                        "Stop Bits": 1, "Parity Bit": "No Parity Bit",
                        "Significant Bit": "LSB First", "Signal inversion": "Non Inverted"}
        else:
            rate = 500_000
            notes.append(f"{name}: 500 kbit/s is an assumption, the bit rate is set at run time.")
            settings = {"Input Channel": first, "Bit Rate (Bits/s)": rate}
        ws.sample_rate_hz = max(ws.sample_rate_hz, _recommended_sample_rate(rate, kind))
        ws.analyzers.append(SaleaeAnalyzer(type=kind, label=f"{name} {kind}", settings=settings))

    if left_out:
        notes.append(f"Left out, more than {_MAX_CHANNELS} channels: {', '.join(left_out)}")
    return {
        "version": ws.version,
        "sample_rate_hz": ws.sample_rate_hz,
        "source_dts": dts_name,
        "notes": notes,
        "digital_channels": [
            {"channel_index": c.channel_index, "label": c.label, "enabled": c.enabled}
            for c in ws.channels
        ],
        "analyzers": [
            {"type": a.type, "label": a.label, "settings": a.settings} for a in ws.analyzers
        ],
    }


def render_saleae_workspace(soc: SoC, dts_name: str = "board.dts") -> str:
    """Return the workspace JSON as a formatted string."""
    data = generate_saleae_workspace(soc, dts_name)
    return json.dumps(data, indent=2)
