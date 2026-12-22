"""``socc viz pinmap`` and ``socc decompile`` on mainline RK3588 / RK3576 boards.

Needs the same tools as test_mainline_rockchip.py.
"""

import csv
import re
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from mainline_tree import board_files, ensure_tree, preprocess  # noqa: E402
from socc.commands.core import decompile  # noqa: E402
from socc.commands.viz_cmds import viz_group  # noqa: E402

BOARDS = [b.name for b in board_files(ensure_tree())]


def board_text(name):
    tree = ensure_tree()
    return preprocess(tree, next(b for b in board_files(tree) if b.name == name))


def compile_dtb(text, dtb, *flags):
    subprocess.run(["dtc", "-q", *flags, "-I", "dts", "-O", "dtb", "-o", str(dtb)],
                   input=text, universal_newlines=True, check=True)
    return dtb


def run_decompile(source, out, *args):
    result = CliRunner().invoke(decompile, [str(source), "-o", str(out), *args])
    assert result.exception is None, result.output
    return out.read_text(), result.output


def annotations(text):
    """Map "name@addr" to its comment for every annotated node."""
    return dict(re.findall(r"^\s*(?:\w+: )*(\S+@[0-9a-f]+)  /\* (.*) \*/ \{$", text, re.M))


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


# ── decompile ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", BOARDS)
def test_decompile_annotates_mainline_boards(tmp_path, name):
    """Each comment must agree with the board's own gpioN aliases and CRU node."""
    text = board_text(name)
    plain = compile_dtb(text, tmp_path / name.replace(".dts", ".dtb"))
    out, _ = run_decompile(plain, tmp_path / "plain.dts")
    aliases = dict(re.findall(r'^\t\tgpio(\d) = "/(?:\S+/)*(gpio@[0-9a-f]+)";', out, re.M))
    assert len(aliases) == 5
    expected = {node: "GPIO{} (32 pins)".format(bank) for bank, node in aliases.items()}
    cru = re.search(r'^\t+(clock-controller@[0-9a-f]+)  .*\{\n\t+compatible = "rockchip,rk35\d\d-cru"',
                    out, re.M)
    expected[cru.group(1)] = "CRU - Clock Reset Unit"
    assert annotations(out) == expected

    # With __symbols__ (dtc -@) recent dtc versions print "label: node@addr {".
    symbols = compile_dtb(text, tmp_path / name.replace(".dts", "-sym.dtb"), "-@")
    out, _ = run_decompile(symbols, tmp_path / "symbols.dts")
    assert annotations(out) == expected


def test_decompile_only_adds_comments(tmp_path):
    dtb = compile_dtb(board_text("rk3588-rock-5b.dts"), tmp_path / "rk3588.dtb")
    out, _ = run_decompile(dtb, tmp_path / "out.dts")
    assert annotations(out)
    again = compile_dtb(out, tmp_path / "again.dtb")
    assert again.read_bytes() == dtb.read_bytes()


def test_decompile_keeps_the_rest_of_the_line(tmp_path):
    dts = tmp_path / "rk3588.dts"
    dts.write_text("/dts-v1/;\n/ {\n\tgpio0: gpio@fd8a0000 { gpio-controller; };\n};\n")
    out, _ = run_decompile(dts, tmp_path / "out.dts")
    assert "gpio0: gpio@fd8a0000  /* GPIO0 (32 pins) */ { gpio-controller; };\n" in out


def test_decompile_rk3566_uses_the_rk3568_data(tmp_path):
    dts = tmp_path / "board.dts"
    dts.write_text("/dts-v1/;\n/ {\n\tgpio@fdd60000 {\n\t};\n};\n")
    out, _ = run_decompile(dts, tmp_path / "out.dts", "--soc", "rk3566")
    assert annotations(out) == {"gpio@fdd60000": "GPIO0 (32 pins)"}


def test_decompile_soc_auto_is_detected_from_the_file_name(tmp_path):
    dts = tmp_path / "rk3588.dts"
    dts.write_text("/dts-v1/;\n/ {\n\tgpio@fd8a0000 {\n\t};\n};\n")
    out, _ = run_decompile(dts, tmp_path / "out.dts", "--soc", "auto")
    assert annotations(out) == {"gpio@fd8a0000": "GPIO0 (32 pins)"}


@pytest.mark.parametrize("soc", ["sun50i-a64", "meson-g12a", "sm8250"])
def test_decompile_says_when_it_cannot_annotate(tmp_path, soc):
    """Several A64 banks share 0x01c20800, so naming one of them would be wrong."""
    dts = tmp_path / "board.dts"
    dts.write_text("/dts-v1/;\n/ {\n\tpinctrl@1c20800 {\n\t};\n};\n")
    out, output = run_decompile(dts, tmp_path / "out.dts", "--soc", soc)
    assert annotations(out) == {}
    assert "annotated from" not in out
    assert "no peripheral address data for SoC '{}'".format(soc) in output
