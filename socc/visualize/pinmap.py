"""BGA pinout heatmap generator.

Reads BGA ball-assignment data from a SoC YAML constraint file and generates
a self-contained HTML file showing a colour-coded pin map.

YAML BGA section format
-----------------------
::

    bga:
      package: FCBGA-533
      rows: [A, B, C, D, E, F, G, H, J, K, L, M, N, P, R, T, U, V, W, Y, Z, AA, AB]
      cols: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24]
      pins:
        A1:  { type: power,  name: VDD_CPU }
        A2:  { type: ground, name: GND }
        B3:  { type: gpio,   name: GPIO0_A0,  bank: 0, group: A, idx: 0 }
        C4:  { type: io,     name: I2C0_SDA,  function: I2C }
        D5:  { type: hs_io,  name: USB3_TX_P, function: USB3 }
        E6:  { type: nc,     name: NC }

Pin types and their colours
---------------------------
power    → red       (#e74c3c)
ground   → dark grey (#2c3e50)
gpio     → green     (#27ae60)
io       → blue      (#2980b9)    (low-speed: I2C, SPI, UART, PWM …)
hs_io    → purple    (#8e44ad)    (high-speed: PCIe, USB3, MIPI, GMAC …)
ddr      → orange    (#e67e22)
audio    → teal      (#16a085)
jtag     → yellow    (#f1c40f)
nc       → light grey (#bdc3c7)
unknown  → white     (#ecf0f1)
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from socc.model import SoC
from socc.rules.common.pad_rules import rockchip_pad_name as _pad_name
from socc.rules.rockchip.gpio_rules import _flatten, _gpio_claims
from socc.rules._mainline import _DATA_FILE
from socc.rules.rockchip.power_rules import _DATA_FILE as _ROCKCHIP_FILE
from socc.rules.rockchip.power_rules import mainline_data

# Shown on the page and printed by the command: see the header of the YAML files.
UNVERIFIED_NOTICE = (
    "The package name, ball positions and ball names are hand-written and have not been "
    "checked against a datasheet. Do not use them for schematic or layout work."
)


# ────────────────────────────── colour map ──────────────────────────────────

_TYPE_COLORS: Dict[str, Tuple[str, str]] = {
    # type         → (background, text)
    "power":   ("#e74c3c", "#ffffff"),
    "ground":  ("#2c3e50", "#ffffff"),
    "gpio":    ("#27ae60", "#ffffff"),
    "io":      ("#2980b9", "#ffffff"),
    "hs_io":   ("#8e44ad", "#ffffff"),
    "ddr":     ("#e67e22", "#ffffff"),
    "audio":   ("#16a085", "#ffffff"),
    "jtag":    ("#f1c40f", "#2c3e50"),
    "nc":      ("#bdc3c7", "#7f8c8d"),
    "unknown": ("#ecf0f1", "#7f8c8d"),
}

_TYPE_LABELS: Dict[str, str] = {
    "power":   "PWR",
    "ground":  "GND",
    "gpio":    "GPIO",
    "io":      "IO",
    "hs_io":   "HS",
    "ddr":     "DDR",
    "audio":   "AUD",
    "jtag":    "JTAG",
    "nc":      "NC",
    "unknown": "?",
}


def _load_bga_data(soc_name: str, data_dir: Optional[str] = None) -> Dict[str, Any]:
    """Load BGA pin data from the YAML constraint file for *soc_name*.

    Looks in ``{data_dir}/soc/{vendor}/{soc}.yaml``, the file the rules use.

    Returns the ``bga`` section dict, or empty dict if not found.
    """
    soc_lower = soc_name.lower()

    # Validate to prevent path traversal (OWASP A01)
    if not re.match(r'^[a-zA-Z0-9][a-zA-Z0-9_\-]*$', soc_lower):
        return {}

    if data_dir is None:
        # Primary: inside the socc package (included in wheels via package-data)
        here = Path(__file__).parent  # socc/visualize/
        pkg_data = here.parent / "data"  # socc/data/
        if not pkg_data.exists():
            # Fallback: project-root data/ (editable installs, development)
            pkg_data = here.parent.parent / "data"
        data_dir = str(pkg_data)

    # sun50i-a64 is in allwinner/a64.yaml, imx8mp in nxp/imx8mp.yaml
    name = _DATA_FILE.get(soc_lower) or f"rockchip/{_ROCKCHIP_FILE.get(soc_lower, soc_lower)}"
    yaml_path = Path(data_dir) / "soc" / f"{name}.yaml"
    if not yaml_path.exists():
        return {}

    with yaml_path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    bga = dict(data.get("bga") or {})
    bga.update(bga.pop("grid", None) or {})
    if isinstance(bga.get("pins"), list):  # imx8mp.yaml: a list of {pin, name, type}
        bga["pins"] = {entry["pin"]: entry for entry in bga["pins"]}
    return bga


def _socs_with_bga() -> List[str]:
    folder = Path(__file__).parent.parent / "data" / "soc"
    return sorted(path.stem for path in folder.glob("*/*.yaml")
                  if re.search(r"^bga:", path.read_text(encoding="utf-8"), re.M))


# ───────────────────────────── pads used by a board ─────────────────────────

def board_pads_of(model: SoC) -> Dict[str, Dict[str, Any]]:
    """``{pad name: attributes}`` for the pads a board uses, {} if the tree has no names.

    Allwinner ("PB8") and Qualcomm ("gpio12") trees name the pads.  Amlogic trees name
    pin groups ("uart_a_tx"), i.MX trees give register offsets.
    """
    from socc.overlay.merger import used_pads
    pads = rockchip_board_pads(model)
    if pads or model.is_built_on("rockchip"):
        return pads
    for name, uses in used_pads(model).items():
        match = re.fullmatch(r"(P[A-Z]|[a-z]+)(\d+)", name)
        pads[name] = {"bank": match.group(1) if match else "", "pin": match.group(2) if match else "",
                      "function": "; ".join(sorted(uses)),
                      "peripheral": ", ".join(sorted(set().union(*uses.values())))}
    return pads


def rockchip_board_pads(model: SoC) -> Dict[str, Dict[str, Any]]:
    """Return ``{pad name: attributes}`` for the pads a Rockchip board uses.

    Covers the ``rockchip,pins = <bank pin mux &config>`` entries selected by
    ``pinctrl-N`` of enabled nodes, and pads that enabled nodes name in their
    ``*-gpios`` properties only.

    Basis: rk3588-base-pinctrl.dtsi for the entry format and
    rockchip-pinconf.dtsi for the configuration properties; in the latter,
    pcfg_pull_none_drv_level_3 has drive-strength = <3>, a level and not mA.
    """
    pads: Dict[str, Dict[str, List[str]]] = {}

    def add(bank: Any, pin: Any, **values: str) -> None:
        if not (isinstance(bank, int) and isinstance(pin, int) and 0 <= pin < 32):
            return  # PIN-204 reports these
        pad = pads.setdefault(_pad_name(bank, pin), {"bank": [str(bank)], "pin": [str(pin)]})
        for key, value in values.items():
            seen = pad.setdefault(key, [])
            if value and value not in seen:
                seen.append(value)

    enabled = [n for n in model.nodes.values() if model.is_enabled(n)]
    for node in enabled:
        states = [v for p, v in node.properties.items()
                  if p.startswith("pinctrl-") and p[8:].isdigit()]
        for _, group, _ in model.phandle_args(states, None):
            if group is None:
                continue
            cells = _flatten(group.properties.get("rockchip,pins", []))
            for bank, pin, mux, ref in zip(cells[0::4], cells[1::4], cells[2::4], cells[3::4]):
                config = model.resolve(ref)
                props = config.properties if config else {}
                strength = _flatten(props.get("drive-strength", []))
                level = "level " if config and "drv-level" in config.name else ""
                add(bank, pin,
                    function=f"GPIO ({group.name})" if mux == 0 else f"{group.name} (mux {mux})",
                    direction="output" if {"output-high", "output-low"} & set(props)
                    else "input" if "input-enable" in props else "",
                    bias=next((label for prop, label in _BIAS.items() if prop in props), ""),
                    drive_strength=f"{level}{strength[0]}" if strength else "",
                    peripheral=node.path)

    banks = {b["base"]: b["bank"] for b in mainline_data(model.name).get("gpio_banks", [])}
    for node in enabled:
        for controller, pin, _ in _gpio_claims(model, node):
            address = controller.rpartition("@")[2]
            if re.fullmatch("[0-9a-f]+", address) and int(address, 16) in banks:
                bank = banks[int(address, 16)]
                known = isinstance(pin, int) and _pad_name(bank, pin) in pads
                add(bank, pin, function="" if known else "GPIO", peripheral=node.path)

    return {name: {key: "; ".join(values) for key, values in pad.items()}
            for name, pad in pads.items()}


_BIAS = {
    "bias-disable": "none",
    "bias-pull-up": "up",
    "bias-pull-down": "down",
    "bias-bus-hold": "bus-hold",
    "bias-pull-pin-default": "default",
}


def _board_pads_html(pads: Dict[str, Dict[str, Any]]) -> str:
    """Table of all pads the board uses, whether or not a ball is known for them."""
    columns = [("Function", "function"), ("Direction", "direction"), ("Pull", "bias"),
               ("Drive strength", "drive_strength"), ("Used by", "peripheral")]
    head = "".join(f"<th>{title}</th>" for title in ("Pad", *(c[0] for c in columns)))
    body = "\n".join(
        "<tr>" + "".join(f"<td>{html.escape(str(value))}</td>"
                         for value in (name, *(pads[name].get(c[1], "") for c in columns))) + "</tr>"
        for name in sorted(pads))
    return (f"  <h2>Pads used by the board ({len(pads)})</h2>\n"
            "  <p class=\"sub\">Read from the device tree; enabled nodes only.</p>\n"
            f"  <table class=\"pads\"><tr>{head}</tr>\n{body}\n  </table>\n")


# ─────────────────────────────── HTML template ──────────────────────────────

_HTML_HEAD = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title}</title>
  <style>
    body {{ font-family: 'Segoe UI', sans-serif; background: #1a1a2e; color: #eee;
           padding: 20px; }}
    h1   {{ font-size: 1.4rem; margin-bottom: 4px; }}
    p.sub {{ font-size: 0.85rem; color: #aaa; margin-bottom: 16px; }}
    .grid-wrapper {{ overflow-x: auto; }}
    .grid {{
      display: grid;
      gap: 3px;
      grid-template-columns: 24px {col_template};
    }}
    .cell {{
      width: 36px; height: 36px;
      display: flex; align-items: center; justify-content: center;
      border-radius: 50%;
      font-size: 7px; font-weight: 600;
      cursor: default;
      transition: transform .1s;
      border: 1px solid rgba(255,255,255,0.1);
    }}
    .cell:hover {{ transform: scale(1.4); z-index: 10; position: relative; }}
    .header-cell {{
      width: 36px; height: 36px; display: flex; align-items: center;
      justify-content: center; font-size: 9px; font-weight: bold;
      color: #aaa; border-radius: 4px;
    }}
    .legend {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 20px; }}
    .legend-item {{ display: flex; align-items: center; gap: 6px; font-size: 12px; }}
    .legend-dot {{ width: 18px; height: 18px; border-radius: 50%; }}
    .notice {{ background: #5c4400; border-left: 4px solid #f1c40f; padding: 10px 14px;
              margin: 12px 0; font-size: 0.9rem; }}
    h2   {{ font-size: 1.1rem; margin: 24px 0 4px; }}
    table.pads {{ border-collapse: collapse; font-size: 0.8rem; }}
    table.pads th, table.pads td {{ border: 1px solid #444; padding: 3px 8px; text-align: left; }}
    .stats {{ margin: 12px 0; font-size: 0.82rem; color: #aaa; }}
  </style>
</head>
<body>
  <h1>{title}</h1>
  <p class="notice"><strong>Unverified data.</strong> {notice}</p>
  <p class="sub">Package: {package} &nbsp;|&nbsp; Total balls: {total} &nbsp;|&nbsp;
     Defined: {defined} &nbsp;|&nbsp; NC: {nc_count}</p>
  <div class="stats">{stats_html}</div>
  <div class="grid-wrapper">
  <div class="grid">
"""

_HTML_FOOT = """\
  </div><!-- .grid -->
  </div><!-- .grid-wrapper -->
  <div class="legend">
{legend_html}
  </div>
{pads_html}</body>
</html>
"""


def _make_legend_html(board: bool = False) -> str:
    items = []
    label_names = {
        "power": "Power rail", "ground": "Ground", "gpio": "GPIO",
        "io": "Low-speed IO", "hs_io": "High-speed IO", "ddr": "DDR",
        "audio": "Audio", "jtag": "JTAG/Debug", "nc": "No Connect", "unknown": "Unknown",
    }
    for typ, (bg, fg) in _TYPE_COLORS.items():
        label = label_names.get(typ, typ)
        items.append(
            f'    <div class="legend-item">'
            f'<div class="legend-dot" style="background:{bg};"></div>'
            f'<span>{html.escape(label)}</span></div>'
        )
    if board:
        items.append(f'    <div class="legend-item"><div class="legend-dot" style="{_USED_STYLE}">'
                     '</div><span>GPIO used by the board</span></div>')
    return "\n".join(items)


_USED_STYLE = "border: 2px solid #fff; box-shadow: 0 0 4px #fff;"


def render_bga_heatmap(
    soc_name: str,
    output_path: str,
    data_dir: Optional[str] = None,
    dts_pinmux: Optional[Dict[str, str]] = None,
    board_pads: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    """Generate an HTML BGA heatmap for *soc_name* and write it to *output_path*.

    Args:
        soc_name: SoC identifier (e.g. ``"rk3568"``).
        output_path: Destination HTML file path.
        data_dir: Override for the ``data/`` directory.  Auto-detected when *None*.
        dts_pinmux: Optional ``{pin: function}`` dict from DTS mapper — used to
                    cross-reference and highlight misconfigured pads.
        board_pads: Optional result of :func:`rockchip_board_pads`; marks the
                    GPIO balls in use and adds a table of all pads.

    Returns:
        Path to the generated HTML file (same as *output_path*).

    Raises:
        ValueError: If no BGA data is available for *soc_name*.
    """
    bga_data = _load_bga_data(soc_name, data_dir)

    if not bga_data:
        raise ValueError(
            f"No BGA layout data found for '{soc_name}'. "
            f"Only {', '.join(_socs_with_bga())} have one; "
            f"--format csv lists the pads that a board uses."
        )

    rows: List[str] = bga_data.get("rows", [])
    cols: List[Any] = bga_data.get("cols", [])
    pins_data: Dict[str, Any] = bga_data.get("pins", {})
    package: str = bga_data.get("package", "N/A")

    if not rows or not cols:
        raise ValueError(f"BGA data for '{soc_name}' is missing 'rows' or 'cols' lists.")

    dts_pinmux = dts_pinmux or {}
    board_pads = board_pads or {}

    # ── statistics ────────────────────────────────────────────────────────
    total  = len(rows) * len(cols)
    defined = sum(1 for v in pins_data.values() if v and v.get("type", "unknown") != "unknown")
    nc_count = sum(1 for v in pins_data.values() if v and v.get("type") == "nc")

    type_counts: Dict[str, int] = {}
    for v in pins_data.values():
        t = (v or {}).get("type", "unknown")
        type_counts[t] = type_counts.get(t, 0) + 1
    stats_parts = [f"{t}: {c}" for t, c in sorted(type_counts.items())]
    stats_html  = html.escape("  |  ".join(stats_parts))

    # ── build grid HTML ───────────────────────────────────────────────────
    col_template = " ".join(["36px"] * len(cols))
    title = f"{soc_name.upper()} BGA Pinout Heatmap"

    head = _HTML_HEAD.format(
        title=html.escape(title),
        col_template=col_template,
        package=html.escape(package),
        total=total,
        defined=defined,
        nc_count=nc_count,
        stats_html=stats_html,
        notice=html.escape(UNVERIFIED_NOTICE),
    )

    cells: List[str] = []

    # Column header row
    cells.append('<div class="header-cell"></div>')  # top-left corner blank
    for col in cols:
        cells.append(f'<div class="header-cell">{html.escape(str(col))}</div>')

    # Data rows
    for row_label in rows:
        # Row label
        cells.append(f'<div class="header-cell">{html.escape(str(row_label))}</div>')
        for col in cols:
            ball_id = f"{row_label}{col}"
            pin_info = pins_data.get(ball_id) or {}
            pin_type = pin_info.get("type", "unknown")
            pin_name = pin_info.get("name", ball_id)

            bg, fg = _TYPE_COLORS.get(pin_type, _TYPE_COLORS["unknown"])
            short   = _TYPE_LABELS.get(pin_type, "?")

            # DTS cross-reference: highlight mismatches
            border_style = ""
            if dts_pinmux and ball_id in dts_pinmux:
                dts_fn = dts_pinmux[ball_id]
                if pin_info and not _functions_match(pin_name, dts_fn):
                    border_style = "border: 2px solid #ff0; box-shadow: 0 0 4px #ff0;"

            tooltip = html.escape(f"{ball_id}: {pin_name}")
            if dts_pinmux and ball_id in dts_pinmux:
                tooltip += html.escape(f"  [DTS: {dts_pinmux[ball_id]}]")

            pad = board_pads.get(pin_name)
            if pad:
                border_style = _USED_STYLE
                tooltip += html.escape(f"  [DTS: {pad['function']}, used by {pad['peripheral']}]")

            cells.append(
                f'<div class="cell" title="{tooltip}" '
                f'style="background:{bg};color:{fg};{border_style}">'
                f'{html.escape(short)}</div>'
            )

    legend_html = _make_legend_html(bool(board_pads))
    pads_html = _board_pads_html(board_pads) if board_pads else ""

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        fh.write(head)
        fh.write("\n".join(cells))
        fh.write(_HTML_FOOT.format(legend_html=legend_html, pads_html=pads_html))

    return str(out_path)


def _functions_match(pin_name: str, dts_function: str) -> bool:
    """Loose check: does *pin_name* match the DTS function string?"""
    a = pin_name.lower().replace("_", "").replace("-", "")
    b = dts_function.lower().replace("_", "").replace("-", "")
    return a == b or a.startswith(b) or b.startswith(a)
