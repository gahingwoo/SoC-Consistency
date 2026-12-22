"""audit matrix, audit overlay and sim trace read kernel source like the other commands."""

import re
import shutil
import sys
from pathlib import Path

from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from mainline_tree import DTS_DIR, ensure_tree  # noqa: E402
from socc.cli import cli  # noqa: E402


def run(*args):
    result = CliRunner().invoke(cli, [str(a) for a in args])
    assert result.exception is None or isinstance(result.exception, SystemExit), (args, result.exc_info)
    return result.exit_code, result.output


OVERLAY = """/dts-v1/;
/plugin/;
#include <dt-bindings/gpio/gpio.h>
&i2c1 { status = "okay"; adc@48 { compatible = "x,a"; reg = <0x48>;
        reset-gpios = <&gpio1 2 GPIO_ACTIVE_LOW>; }; };
"""


def test_overlay_and_trace(tmp_path):
    board = ensure_tree() / DTS_DIR / "rk3588-rock-5b.dts"
    overlay = tmp_path / "adc.dtso"
    overlay.write_text(OVERLAY)
    code, output = run("audit", "overlay", board, overlay)
    assert code == 1 and "--preprocess" in output
    options = ("--preprocess", "--include", ensure_tree(), "--no-color")
    code, output = run("audit", "overlay", board, overlay, *options)
    assert code == 0 and "No overlay conflicts" in output
    code, output = run("sim", "trace", "adc@48", board, overlay, *options)
    assert code == 0 and re.search(r"2\. adc\.dtso +: .*first set", output)


def test_matrix(tmp_path):
    source = ensure_tree() / DTS_DIR
    for name in ("rk3588-rock-5b.dts", "rk3588-rock-5b-plus.dts"):
        shutil.copy(source / name, tmp_path / name)
    code, output = run("audit", "matrix", tmp_path, "--no-color")
    assert code == 1 and output.count("Use --preprocess.") == 2 and "No cross-SKU issues" not in output
    code, output = run("audit", "matrix", tmp_path, "--preprocess", "--include", ensure_tree(), "--no-color")
    assert code == 0 and "2 DTS file(s) parsed" in output
