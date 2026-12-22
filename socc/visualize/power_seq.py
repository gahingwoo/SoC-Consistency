"""ASCII-art power-sequencing waveform renderer.

Usage::

    from socc.visualize.power_seq import render_power_sequence
    print(render_power_sequence(model, use_color=True))

Each rail is drawn from the time its input is ready, followed by its declared
enable delay.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from socc import dt
from socc.model import SoC


# ──────────────────────────── colour helpers ────────────────────────────────

def _maybe_style(text: str, use_color: Optional[bool], **kwargs) -> str:
    """Wrap *text* with click.style only when colour is available."""
    if not use_color:
        return text
    try:
        import click
        return click.style(text, **kwargs)
    except Exception:
        return text


# ──────────────────────────── sequencing logic ──────────────────────────────

def _start_and_ready(model: SoC, rails: List[str]) -> Dict[str, Tuple[int, int]]:
    """rail → (earliest start, ready) in us, from the delays in the device tree.

    A rail starts when its vin-supply is ready.  The order in which a PMIC
    turns on its outputs is in its OTP, not in the device tree.
    """
    times: Dict[str, Tuple[int, int]] = {}

    nodes = model.power_tree.nodes
    for rail in rails:
        chain: Dict[str, None] = {}  # rail and its inputs whose times are not known yet
        name: Optional[str] = rail
        while name in nodes and name not in times and name not in chain:
            chain[name] = None
            name = nodes[name].parent
        ready = times[name][1] if name in times else 0
        for each in reversed(list(chain)):
            times[each] = (ready, ready + dt.enable_delay_us(model, each))
            ready = times[each][1]
    return times


def _depths(model: SoC, rails: List[str]) -> Dict[str, int]:
    """rail → number of rails from it up to the first one, itself included."""
    nodes = model.power_tree.nodes
    depths: Dict[str, int] = {}
    for rail in rails:
        chain: Dict[str, int] = {}
        name: Optional[str] = rail
        while name in nodes and name not in depths and name not in chain:
            chain[name] = len(chain)
            name = nodes[name].parent
        above = depths.get(name, 0) if name is not None else 0
        in_loop = len(chain) - chain[name] if name in chain else 0
        for each, position in reversed(list(chain.items())):
            if in_loop and position >= chain[name]:
                depths[each] = above = in_loop
            else:
                above += 1
                depths[each] = above
    return depths


def _type_of(model: SoC, name: str) -> str:
    node = dt.regulator_node(model, name)
    if node is not None and any(c.startswith("regulator-") for c in dt.compatibles(node)):
        return "fixed" if "regulator-fixed" in dt.compatibles(node) else "gpio"
    return model.power_tree.nodes[name].type


# ──────────────────────────── waveform drawing ──────────────────────────────

_BAR_CHAR   = "█"
_RAMP_CHAR  = "░"
_BLANK_CHAR = " "
_BAR_WIDTH  = 48     # characters for the full timeline


def _time_to_col(t_us: int, max_t: int) -> int:
    """Map time *t_us* to a column index [0, _BAR_WIDTH]."""
    if max_t <= 0:
        return 0
    ratio = min(t_us / max_t, 1.0)
    return int(ratio * _BAR_WIDTH)


def render_power_sequence(
    model: SoC,
    use_color: Optional[bool] = None,
    title: Optional[str] = None,
) -> str:
    """Render an ASCII-art power-startup waveform for *model*.

    Args:
        model: Populated SoC model.
        use_color: Whether to emit ANSI colour codes (None = auto-detect).
        title: Optional diagram title (defaults to model.name).

    Returns:
        Multi-line string ready for ``print()``.
    """
    if use_color is None:
        try:
            import click
            use_color = True
        except ImportError:
            use_color = False

    tree = model.power_tree
    rails = [name for name in tree.nodes
             if dt.regulator_node(model, name) is None
             or model.is_enabled(dt.regulator_node(model, name))]

    if not rails:
        return f"No power regulators found in model for {model.name}."

    times = _start_and_ready(model, rails)

    depths = _depths(model, rails)
    rails.sort(key=lambda name: (times[name][0], depths[name], times[name][1], name))
    max_time = max(max(ready for _, ready in times.values()), 1000)  # at least 1 ms range

    # ── header ────────────────────────────────────────────────────────────
    title_str = title or f"Power Rail Startup Sequence — {model.name}"
    sep       = "=" * len(title_str)
    lines: List[str] = [
        _maybe_style(title_str, use_color, bold=True),
        sep,
        "",
    ]

    # ── timeline ruler ────────────────────────────────────────────────────
    name_w = max(max(map(len, rails)) + 2, 14)
    step = next(s for e in range(9) for s in (10 ** e, 2 * 10 ** e, 5 * 10 ** e) if max_time / s <= 6)
    ticks = list(range(0, max_time + 1, step))

    # Place each tick label/marker at the same column its time maps to on
    # the bars, so ruler and bars share one linear scale.
    width = name_w + _BAR_WIDTH + 12
    top_cells = [" "] * width
    mid_cells = [" "] * width
    for t in ticks:
        col   = name_w + _time_to_col(t, max_time)
        label = f"{t}"
        for j, ch in enumerate(label):
            if col + j < width:
                top_cells[col + j] = ch
        if col < width:
            mid_cells[col] = "|"
    ruler_top = "".join(top_cells).rstrip()
    ruler_mid = "".join(mid_cells).rstrip()

    _prefix = "TIME (µs) →  "
    lines.append(_maybe_style(_prefix + ruler_top[len(_prefix):], use_color, dim=True))
    lines.append(_maybe_style(ruler_mid, use_color, dim=True))
    lines.append("")

    # ── per-rail rows ─────────────────────────────────────────────────────
    for name in rails:
        reg = tree.nodes[name]
        start, ready = times[name]
        col_start = _time_to_col(start, max_time)
        col_ready = _time_to_col(ready, max_time)
        if ready > start:
            col_ready = max(col_ready, col_start + 1)
        bar = (_BLANK_CHAR * col_start + _RAMP_CHAR * (col_ready - col_start)
               + _BAR_CHAR * (_BAR_WIDTH - col_ready + 1))
        low, high = dt.voltage_range(model, name)
        volts = [v for v in (low, high) if v is not None]
        v_mid = sum(volts) / len(volts) if volts else 0.0
        color = "green" if v_mid >= 3.0 else "cyan" if v_mid >= 1.5 else "yellow"
        parent_str = f"  →{reg.parent}" if reg.parent else ""
        delay_str = f"  +{ready - start}µs" if ready > start else ""
        annotation = _maybe_style(
            f"  {dt.voltage_text(model, name)}  [{_type_of(model, name)}]{parent_str}{delay_str}",
            use_color, dim=True
        )
        name_col = _maybe_style(name.ljust(name_w), use_color, bold=True)
        lines.append(f"{name_col}{_maybe_style(bar, use_color, fg=color)}{annotation}")

    lines.append("")
    lines.append(
        _maybe_style(
            "Legend: " + _maybe_style("█ active", use_color, fg="green")
            + "  " + _RAMP_CHAR + " enable delay  " + _BLANK_CHAR + " input not ready",
            use_color, dim=True
        )
    )
    lines.append(
        _maybe_style(
            "Colors: green ≥3V  cyan 1.5–2.9V  yellow <1.5V or not stated",
            use_color, dim=True,
        )
    )

    lines.append(
        "Times are the earliest that vin-supply, regulator-enable-ramp-delay and startup-delay-us\n"
        "allow. The power-on order of PMIC outputs is not in the device tree."
    )

    return "\n".join(lines)
