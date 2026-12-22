"""Boards that are not in mainline Linux: patched kernels and vendor (BSP) trees.

Each source is a reduction of what such a board has; the comment names the file.
Nothing here needs the network or a kernel tree.
"""

import inspect
import json

import pytest
from click.testing import CliRunner

from socc.api import SourceError, check_source
from socc.cli import cli

HEAD = """/dts-v1/;
/ { #address-cells = <1>; #size-cells = <1>; compatible = "x,board", "%s"; %s };
"""


def check(body="", soc="rockchip,rk3588", nodes="", **options):
    return check_source((HEAD % (soc, nodes) + body).encode(), "board.dts", **options)


def codes(result, severity=None):
    return [f["code"] for f in result["findings"] if severity in (None, f["severity"])]


def run(*args):
    # click before 8.2 keeps stderr apart only on request
    split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
    return CliRunner(**split).invoke(cli, ["check", "--no-cache", *map(str, args)])


# ── the source tree lacks something ──────────────────────────────────────────

# As in Armbian's rk3588 boards: &pcieport0 and &ws2812 come from kernel patches
PATCHED = """
&i2c9 { status = "okay"; pmic@1b { compatible = "a,pmic"; reg = <0x1b>;
    regulators { vcc_a: DCDC1 { regulator-min-microvolt = <1000>; regulator-max-microvolt = <1000>; }; }; }; };
/delete-node/ &old;
/ { dev { compatible = "a,b"; vcc-supply = <&vcc_a>; vdd-supply = <&vdd_b>; clocks = <&crux 3>;
          power-domains = <&powerx 2>; iommus = <&mmux>; };
    r1: r1 { compatible = "regulator-fixed"; regulator-name = "r1"; vin-supply = <&vdd_b>;
             regulator-min-microvolt = <900000>; regulator-max-microvolt = <900000>; };
    r2 { compatible = "regulator-fixed"; regulator-name = "r2"; vin-supply = <&r1>; };
    thermal-zones { z-thermal { thermal-sensors = <&tsx 0>; }; }; };
&i2c9 { status = "okay"; };
"""


def test_missing_label_is_refused_and_named():
    with pytest.raises(SourceError, match="&i2c9 not found") as error:
        check(PATCHED)
    assert error.value.missing_labels == ["i2c9", "old", "vdd_b", "crux", "powerx", "mmux", "tsx"]
    assert error.value.missing_includes == error.value.missing_macros == []


@pytest.mark.parametrize("soc", ["rockchip,rk3588", "allwinner,sun50i-a64", "qcom,sm8250"])
def test_board_is_checked_without_the_missing_parts(soc):
    result = check(PATCHED, soc, skip_missing=True)
    assert result["incomplete"] and "&i2c9" in result["note"] and "&vdd_b" in result["note"]
    assert result["missing_labels"][:2] == ["i2c9", "old"]
    assert result["missing"][0] == {"kind": "block", "name": "i2c9", "file": "board.dts", "line": 4}
    # vcc_a stands in the skipped block, so it is not missing
    assert "vcc_a" not in result["missing_labels"]
    assert result["findings"][0]["code"] == "SE-002"
    named = [f["message"] for f in result["findings"][1:]
             if any(name in f["message"] for name in result["missing_labels"])]
    assert named == []
    assert not {"PD-001", "PD-007", "PD-010", "AW-001", "CK-102", "DMA-002", "THM-004"} & set(codes(result))


def test_errors_beside_the_missing_parts_are_found():
    wrong = PATCHED + """/ { r3 { compatible = "regulator-fixed"; regulator-name = "r3";
        regulator-min-microvolt = <2000>; regulator-max-microvolt = <1000>; }; };
        &i2c9 { a@20 { reg = <0x20>; }; b@20 { reg = <0x20>; }; };"""
    assert sorted(codes(check(wrong, skip_missing=True), "error")) == ["BUS-404", "PD-012"]


def test_a_block_that_does_not_enable_its_device_is_not_enabled():
    body = "&i2c9 { a@20 { reg = <0x20>; }; b@20 { reg = <0x20>; }; };"
    assert codes(check(body, skip_missing=True), "error") == []


def test_skip_missing_changes_nothing_for_a_complete_board():
    body = "/ { dev { compatible = \"a,b\"; vcc-supply = <&vcc_typo>; }; };"
    strict, tolerant = check(body), check(body, skip_missing=True)
    assert strict == tolerant and not strict["incomplete"] and strict["note"] == ""
    assert "PD-001" in codes(strict)


def test_missing_files_and_macros():
    # OpenWrt's mt7981 boards use LED_FUNCTION_* of a header its patched .dtsi includes
    body = ('#include "soc.dtsi"\n#include <dt-bindings/leds/common.h>\n'
            "/ { led { function = LED_FUNCTION_WAN; gpios = <&gpio1 RK_PB1 1>; }; };\n")
    with pytest.raises(SourceError, match="soc.dtsi: no such file") as error:
        check(body)
    assert error.value.missing_includes == ["soc.dtsi", "dt-bindings/leds/common.h"]
    result = check(body, skip_missing=True)
    assert result["missing_includes"] == ["soc.dtsi", "dt-bindings/leds/common.h"]
    assert sorted(result["missing_macros"]) == ["LED_FUNCTION_WAN", "RK_PB1"]
    assert result["missing_labels"] == ["gpio1"]
    assert "soc.dtsi" in result["findings"][0]["message"]


def test_missing_dtsi_is_no_missing_controller():
    for soc in ("fsl,imx8mp", "amlogic,meson-g12a", "allwinner,sun50i-a64", "qcom,sm8250"):
        result = check('#include "soc.dtsi"\n&uart2 { status = "okay"; };', soc, skip_missing=True)
        assert result["tested"] and codes(result) == ["SE-002"], soc


def test_unreadable_source_stays_an_error():
    with pytest.raises(SourceError, match="gone.h"):
        check('#include "gone.h"\n/ { a { FOO(1) }; };', skip_missing=True)


def test_command_says_what_is_missing(tmp_path):
    board = tmp_path / "board.dts"
    board.write_text(HEAD % ("rockchip,rk3588", "") + PATCHED)
    refused = run(board)
    assert refused.exit_code == 1 and "--skip-missing" in refused.stderr
    # no filter may turn the report into a clean pass
    done = run(board, "--skip-missing", "--min-severity", "error", "--ignore-rule", "SE-002",
               "--format", "json")
    found = json.loads(done.stdout)["violations"]
    assert [v["code"] for v in found] == ["SE-002"] and "&i2c9" in done.stderr
    assert "All checks passed" not in run(board, "--skip-missing", "--min-severity", "error").stdout
    board.write_text('#include "gone.dtsi"\n' + board.read_text())
    assert "--skip-missing" in run(board, "--preprocess").stderr
    assert "gone.dtsi" in run(board, "--preprocess", "--skip-missing").stdout
