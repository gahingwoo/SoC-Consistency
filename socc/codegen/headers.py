"""Bare-metal C header extractor.

``socc export-headers board.dts [--output soc_hw.h]``

Scans the fully-parsed SoC model and generates a C header file
containing:

  • Base addresses (``#define XXX_BASE_ADDR 0xFE2B0000UL``)
  • IRQ numbers    (``#define XXX_IRQ_NUM   34``)
  • Clock indices  (``#define XXX_CLK       12``)
  • Voltage limits of regulators, where the tree states them

The output compiles with any C99 toolchain and is grouped by peripheral class.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from socc import dt
from socc.model import SoC


# ── Peripheral classifier ─────────────────────────────────────────────────────

_CLASS_MAP: List[Tuple[str, List[str]]] = [
    # (class_label, [compatible / name substrings])
    ("I2C Controllers",     ["i2c", "twi"]),
    ("SPI Controllers",     ["spi", "qspi"]),
    ("UART / Serial",       ["uart", "serial", "pl011", "16550"]),
    ("GPIO Controllers",    ["gpio"]),
    ("Timers / Watchdog",   ["timer", "wdt", "watchdog"]),
    ("DMA Controllers",     ["dma", "pl330"]),
    ("USB Controllers",     ["usb", "ehci", "ohci", "xhci", "dwc3", "otg"]),
    ("Ethernet / GMAC",     ["ethernet", "gmac", "emac", "stmmac"]),
    ("eMMC / SD / NAND",    ["mmc", "emmc", "sdmmc", "sdhci", "nand", "nandc"]),
    ("PCIe Controllers",    ["pcie"]),
    ("Display / VOP",       ["vop", "display", "hdmi", "dsi", "edp", "lvds"]),
    ("Camera / ISP",        ["isp", "csi", "camera", "mipi"]),
    ("Video Codec",         ["vdec", "venc", "rkvdec", "rkvenc"]),
    ("GPU",                 ["gpu", "mali", "panfrost", "bifrost"]),
    ("NPU / AI",            ["npu", "rknn"]),
    ("CAN Bus",             ["can", "flexcan"]),
    ("Audio / SAI",         ["i2s", "sai", "audio", "pdm", "spdif"]),
    ("PWM",                 ["pwm"]),
    ("ADC",                 ["adc", "saradc"]),
    ("Power Management",    ["pmic", "rk808", "rk817", "rk806", "regulator"]),
    ("Security / Crypto",   ["crypto", "trng", "rng", "otp", "efuse", "secure", "tee"]),
    ("Interrupt Controller",["gic", "interrupt-controller"]),
    ("Clock / CRU",         ["cru", "pll", "clk"]),
    ("Memory / DRAM",       ["memory", "dram", "dfi"]),
    ("System / Misc",       []),   # catch-all
]


def _classify(dev_name: str, compat: str) -> str:
    combined = (dev_name + " " + compat).lower()
    for label, keywords in _CLASS_MAP:
        if label == "System / Misc":
            continue
        if any(k in combined for k in keywords):
            return label
    return "System / Misc"


# ── C identifier helpers ──────────────────────────────────────────────────────


def _to_c_ident(s: str) -> str:
    """Convert arbitrary string to a valid, uppercase C identifier."""
    s = re.sub(r"[^A-Za-z0-9_]", "_", s)
    s = re.sub(r"_+", "_", s).strip("_").upper()
    if s and s[0].isdigit():
        s = "DEV_" + s
    return s


def _get_compat(node) -> str:
    return " ".join(dt.compatibles(node)).lower()


def _clock_defines(soc: SoC, node, ident: str) -> List[str]:
    """``<ident>_<clock-name>_CLK``: index of the clock at its controller."""
    lines: List[str] = []
    names = [str(n) for n in dt.flatten(node.properties.get("clock-names"))]
    refs = list(soc.phandle_args(node.properties.get("clocks", []), "#clock-cells"))
    for i, (ref, target, args) in enumerate(refs):
        if len(args) != 1 or type(args[0]) is not int:
            continue  # fixed clock, or an index of more than one cell
        name = names[i] if i < len(names) else str(i)
        lines.append(f"#define {_to_c_ident(f'{ident}_{name}_CLK')}  {args[0]}"
                     f"  /* of {soc.ref_name(ref, target)} */")
    return lines


# ── Per-device header entry ───────────────────────────────────────────────────


def _device_defines(soc: SoC, node, ident: str) -> List[str]:
    """Return a list of ``#define ...`` lines for this device node."""
    lines: List[str] = []

    for i, (base, size) in enumerate(dt.regions(node)):
        n = "" if i == 0 else str(i)
        lines.append(f"#define {ident}{'_' if n else ''}{n}_BASE       "
                     f"0x{base:08X}{'ULL' if base > 0xFFFFFFFF else 'UL'}")
        if size > 0:
            lines.append(f"#define {ident}{'_' if n else ''}{n}_SIZE       "
                         f"0x{size:08X}{'ULL' if size > 0xFFFFFFFF else 'UL'}")

    # GIC interrupt IDs: SPI n is 32 + n, PPI n is 16 + n
    irqs = [dt.gic_number(irq) for irq in dt.interrupts(soc, node)]
    for i, irq in enumerate(irqs):
        if irq is not None:
            lines.append(f"#define {ident}{f'_{i}' if i else ''}_IRQ        {irq}")

    lines += _clock_defines(soc, node, ident)

    freq = dt.flatten(node.properties.get("clock-frequency"))
    if len(freq) == 1 and type(freq[0]) is int and freq[0] > 0:
        lines.append(f"#define {ident}_CLK_HZ     {freq[0]}UL")

    return lines


# ── Regulator constants ───────────────────────────────────────────────────────


def _regulator_defines(model: SoC) -> List[str]:
    lines: List[str] = []
    for name in sorted(model.power_tree.nodes):
        ident = _to_c_ident(name)
        for suffix, volts in zip(("MIN", "MAX"), dt.voltage_range(model, name)):
            if volts:
                lines.append(f"#define {ident}_{suffix}_UV  {round(volts * 1_000_000)}")
    return lines


def _comment(text: str) -> str:
    return text.replace("*/", "* /")


def _rename_duplicates(groups, duplicates: set) -> None:
    """Number macros that two devices share: I2C1_2_IRQ of i2c1_2 and of i2c1."""
    if not duplicates:
        return
    seen: Dict[str, int] = {}
    for devs in groups.values():
        for _, _, defs in devs:
            for i, line in enumerate(defs):
                macro = line.split()[1]
                if macro in duplicates:
                    seen[macro] = seen.get(macro, 0) + 1
                    if seen[macro] > 1:
                        defs[i] = line.replace(macro, f"{macro}_DUP{seen[macro]}", 1)


# ── Main API ──────────────────────────────────────────────────────────────────


def generate_headers(soc: SoC, dts_name: str = "board.dts",
                     include_clocks: bool = True,
                     include_regulators: bool = True) -> str:
    """Return the full C header file as a string."""

    guard = _to_c_ident(soc.name) + "_SOC_HARDWARE_H"
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Group devices by class
    groups: Dict[str, List[Tuple[str, Any, List[str]]]] = {label: [] for label, _ in _CLASS_MAP}

    labels: Dict[str, str] = {}
    for label, path in soc.labels.items():
        labels.setdefault(path, label)
    used: set = set()
    for node in soc.nodes.values():
        if not (dt.regions(node) or dt.interrupts(soc, node)):
            continue
        # The DTS label is the name in the reference manual (uart2, i2c0)
        ident = base = _to_c_ident(labels.get(node.path) or node.name)
        count = 1
        while ident in used:
            count += 1
            ident = f"{base}_{count}"
        used.add(ident)
        defs = _device_defines(soc, node, ident)
        if defs:
            groups[_classify(node.name, _get_compat(node))].append((ident, node, defs))
    macros = [d.split()[1] for devs in groups.values() for _, _, defs in devs for d in defs]
    _rename_duplicates(groups, {m for m in macros if macros.count(m) > 1})

    # Build output
    out: List[str] = [
        f"/* AUTO-GENERATED BY SoC-Consistency v{_get_version()} — DO NOT EDIT */",
        f"/* Source DTS : {_comment(dts_name)}",
        f"   SoC        : {soc.name}",
        f"   Generated  : {timestamp}",
        "",
        "   Names are the labels of the device tree. Addresses are CPU addresses, _IRQ is the",
        "   GIC interrupt ID, _CLK the index at the clock controller. Interrupts of other",
        "   controllers (GPIO, PMIC) are left out. */",
        "",
        f"#ifndef {guard}",
        f"#define {guard}",
        "",
        "#include <stdint.h>",
        "",
        "/* ── Convenience macros ───────────────────────────────────────────── */",
        "#ifndef BIT",
        "#define BIT(n)  (1UL << (n))",
        "#endif",
        "#ifndef GENMASK",
        "#define GENMASK(h, l)  (((~0UL) << (l)) & (~0UL >> (sizeof(unsigned long)*8-1-(h))))",
        "#endif",
        "#ifndef MiB",
        "#define MiB  (1024UL * 1024UL)",
        "#define GiB  (1024UL * MiB)",
        "#endif",
        "",
    ]

    for label, _ in _CLASS_MAP:
        devs = groups.get(label, [])
        if not devs:
            continue

        out.append(f"/* {'─'*64} */")
        out.append(f"/* {label:^64} */")
        out.append(f"/* {'─'*64} */")
        out.append("")

        for ident, node, defs in devs:
            compat = dt.compatibles(node)
            state = "" if soc.is_enabled(node) else "  disabled in this device tree"
            out.append(f"/* {_comment(node.path)}  [{_comment(compat[0]) if compat else 'n/a'}]{state} */")
            out.extend(defs)
            out.append("")

    # Power / Regulators section
    if include_regulators and model_has_regulators(soc):
        reg_defs = _regulator_defines(soc)
        if reg_defs:
            out.append(f"/* {'─'*64} */")
            out.append(f"/* {'Power Domains / Regulators':^64} */")
            out.append(f"/* {'─'*64} */")
            out.append("")
            out.extend(reg_defs)
            out.append("")

    out.append(f"#endif /* {guard} */")
    return "\n".join(out) + "\n"


def model_has_regulators(soc: SoC) -> bool:
    return bool(soc.power_tree.nodes)


def _get_version() -> str:
    try:
        from socc import __version__
        return __version__
    except Exception:
        return "?"
