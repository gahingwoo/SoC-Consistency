"""``socc viz pinmap`` on mainline RK3588 / RK3576 boards.

Needs the same tools as test_mainline_rockchip.py.
"""

import csv
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from mainline_tree import board_files, ensure_tree, preprocess  # noqa: E402
from socc.commands.viz_cmds import viz_group  # noqa: E402


def board_text(name):
    tree = ensure_tree()
    return preprocess(tree, next(b for b in board_files(tree) if b.name == name))


# ── viz pinmap ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("no_dts", [False, True])
@pytest.mark.parametrize("fmt", ["html", "csv", "xlsx"])
def test_pinmap_creates_the_output_directory(tmp_path, fmt, no_dts):
    if fmt == "xlsx":
        pytest.importorskip("openpyxl")
    dts = tmp_path / "rk3588-rock-5b.dts"
    dts.write_text(board_text(dts.name))
    out = tmp_path / "new" / "dir" / ("pins." + fmt)
    args = ["pinmap", str(dts), "--soc", "rk3588", "--format", fmt, "-o", str(out)]
    result = CliRunner().invoke(viz_group, args + (["--no-dts"] if no_dts else []))
    assert result.exception is None, result.output
    assert out.stat().st_size > 0


def test_pinmap_without_bga_data(tmp_path):
    """rk3576 has no ``bga:`` section: html says so, the csv table does not need it."""
    dts = tmp_path / "board.dts"
    dts.write_text('/dts-v1/; / { pinctrl { uart-pins { pins = "A1"; function = "uart0"; };'
                   ' pinctrl-uart { pins = "A1"; function = "uart0"; }; }; };')
    result = CliRunner().invoke(
        viz_group, ["pinmap", str(dts), "--soc", "rk3576", "-o", str(tmp_path / "p.html")])
    assert result.exit_code == 1
    assert "No BGA layout data found for 'rk3576'" in result.output

    out = tmp_path / "sub" / "p.csv"
    result = CliRunner().invoke(
        viz_group, ["pinmap", str(dts), "--soc", "rk3576", "--format", "csv", "-o", str(out)])
    assert result.exception is None, result.output
    with out.open(newline="") as handle:
        rows = {row["Pin Name"]: row["Alt Function"] for row in csv.DictReader(handle)}
    assert rows["A1"] == "uart0"
