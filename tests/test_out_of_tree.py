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


# SoC blocks as a vendor kernel describes them; mainline knows none of these strings
def vendor_blocks(vendor="rockchip"):
    return "/ { " + "".join(
        'v%d@%x { compatible = "%s,vendor-block-%d"; reg = <0x%x 0x100>; }; ' % (
            i, 0xE0000000 + i * 0x10000, vendor, i, 0xE0000000 + i * 0x10000)
        for i in range(4)) + "};\n"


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


# ── PIN-301: a bus without pinctrl-0 ─────────────────────────────────────────

def bus(name, compatible, pins="", more=""):
    unit = name.partition("@")[2]
    return '/ { %s { compatible = "%s"; reg = <0x%s 0x100>; %s %s }; };\n' % (
        name, compatible, unit, 'pinctrl-0 = <&g>;' if pins else "", more)


PINS = '/ { pinctrl { g: g { }; }; };\n'


def no_pins(body, soc):
    return [f["message"].split(" (")[0].rsplit(" ", 1)[1]
            for f in check(PINS + body, soc)["findings"] if f["code"] == "PIN-301"]


@pytest.mark.parametrize("node", [
    'spi { compatible = "spi-gpio"; sck-gpios = <&g 1 0>; };',  # meson-gxm-t95z-plus.dts, Armbian
    'i2c-rpbus-1 { compatible = "fsl,i2c-rpbus"; };',           # imx8dx-mek-rpmsg.dts, NXP
    'hwspinlock@fe5a0000 { compatible = "rockchip,hwspinlock"; reg = <0xfe5a0000 0x100>; };',
    'geniqup@9c0000 { compatible = "qcom,geni-se-i2c-master-hub"; reg = <0x9c0000 0x100>; };',  # sm8550.dtsi
])
def test_not_a_controller_with_pads(node):
    for soc in ("amlogic,s912", "rockchip,rk3588", "qcom,sm8250"):
        assert no_pins("/ { %s };" % node, soc) == [], soc


def test_mainline_like_board_needs_pins():
    for soc in ("rockchip,rk3588", "allwinner,sun50i-h616", "fsl,imx8mp"):
        assert no_pins(bus("i2c@5002c00", "a,x-i2c"), soc) == ["i2c@5002c00"]


@pytest.mark.parametrize("body,expected", [
    # rk3566-box-demo-v10.dts: no board of Rockchip's kernel gives pins to its only SFC
    (bus("spi@fe300000", "rockchip,sfc"), []),
    (bus("i2c@1000", "a,i2c", pins=True) + bus("i2c@2000", "a,i2c"), ["i2c@2000"]),
    (bus("i2c@1000", "a,i2c", pins=True) + bus("i2c@2000", "a,i2c") + bus("i2c@3000", "a,i2c"), []),
    # mesons4_s905y4 boards: ttyS0 is only in bootargs
    (bus("serial@1000", "a,uart", pins=True) + bus("serial@2000", "a,uart"), []),
    ('/ { chosen { stdout-path = "/serial@1000"; }; };'
     + bus("serial@1000", "a,uart", pins=True) + bus("serial@2000", "a,uart"), ["serial@2000"]),
    # imx8-ss-dma.dtsi: a PWM without user; one that sets a core voltage
    (bus("pwm@1000", "a,pwm", pins=True) + bus("pwm@2000", "a,pwm", more="#pwm-cells = <0>;"), []),
    (bus("pwm@1000", "a,pwm", pins=True) + bus("pwm@2000", "a,pwm").replace(
        "pwm@2000 {", "p2: pwm@2000 { #pwm-cells = <0>;") +
     '/ { r { compatible = "pwm-regulator"; pwms = <&p2>; }; };', []),
    (bus("pwm@1000", "a,pwm", pins=True) + bus("pwm@2000", "a,pwm").replace(
        "pwm@2000 {", "p2: pwm@2000 { #pwm-cells = <0>;") +
     '/ { b { compatible = "pwm-backlight"; pwms = <&p2>; }; };', ["pwm@2000"]),
])
def test_other_trees_are_compared_with_themselves(body, expected):
    assert no_pins(vendor_blocks() + body, "rockchip,rk3568") == expected
    assert no_pins(body, "brcm,bcm4708") == expected  # no data about this SoC


def test_chip_on_a_missing_bus():
    # rk3528-radxa-e24c-spi.dts of Armbian on 6.18, where &sfc is a patch
    body = '&sfc { status = "okay"; flash@0 { compatible = "jedec,spi-nor"; reg = <0>; }; };'
    assert codes(check(body, "rockchip,rk3528", skip_missing=True)) == ["SE-002"]


def test_guest_of_a_hypervisor_has_no_pins_and_clocks():
    # imx8mm-evk-inmate.dts of NXP, for Jailhouse
    host = '/ { pci@bb800000 { compatible = "%s"; reg = <0xbb800000 0x100000>; }; };'
    uart = bus("serial@30a60000", "fsl,imx8mm-uart")
    assert codes(check(host % "pci-host-ecam-generic" + uart, "fsl,imx8mm"), "error") == []
    assert {"IMX-101", "PIN-301"} <= set(codes(check(host % "a,pcie" + uart, "fsl,imx8mm"), "error"))


# ── MM-006: unit address and reg ─────────────────────────────────────────────

def misnamed(body, soc="rockchip,px30"):
    return [f["message"].split("'")[1] for f in check(body, soc)["findings"] if f["code"] == "MM-006"]


@pytest.mark.parametrize("body", [
    "/ { rng@ff0b0000 { reg = <0xff0b0400 0x80>; }; };",  # px30.dtsi of Rockchip's kernel
    # counted in decimal: rk3562.dtsi of Rockchip's kernel, aw21036 LEDs, ipq8074 ADC channels
    "/ { p { #address-cells = <1>; #size-cells = <0>; pd_vdpu@11 { reg = <11>; }; }; };",
    '/ { l { compatible = "a,leds"; #address-cells = <1>; #size-cells = <0>; led@36 { reg = <36>; }; }; };',
    '/ { a { compatible = "qcom,spmi-vadc"; #address-cells = <1>; #size-cells = <0>; channel@131 { reg = <131>; }; }; };',
    # mt8195.dtsi: two fuse cells in one word
    "/ { usb3-tx-imp@184,1 { reg = <0x184 0x1>; bits = <0 5>; }; };",
    # mt7622.dtsi
    '/ { interrupt-controller@10300000 { compatible = "arm,gic-400"; reg = <0x10310000 0x1000>; }; };',
])
def test_other_ways_to_name_an_address(body):
    assert misnamed(body) == []


@pytest.mark.parametrize("body,name", [
    ("/ { serial@3000 { reg = <0x4000 0x18>; }; };", "serial@3000"),
    ("/ { mac-address@0 { reg = <0x514 6>; }; };", "mac-address@0"),
    ("/ { rng@ff0b0000 { reg = <0xff0c0400 0x80>; }; };", "rng@ff0b0000"),
    ("/ { rkvdec@ff36000 { reg = <0xff360000 0x400>; }; };", "rkvdec@ff36000"),  # rk3328.dtsi, 6.1 kernel
    ("/ { usb3-intr@8ec,3 { reg = <0x8ed 0x1>; bits = <0 5>; }; };", "usb3-intr@8ec,3"),  # mt7987a.dtsi, OpenWrt
    ("/ { i2c@1000 { #address-cells = <1>; #size-cells = <0>; rtc@51 { reg = <51>; }; }; };", "rtc@51"),
    ('/ { t@1000 { compatible = "a,x-i2c"; #address-cells = <1>; #size-cells = <0>; rtc@51 { reg = <51>; }; }; };',
     "rtc@51"),
])
def test_wrong_unit_address(body, name):
    assert misnamed(body) == [name]


def test_missing_cell_sizes_are_named():
    found = check("/ { sfc { flash@0 { reg = <0>; }; }; };")["findings"]
    assert "'sfc' has no #address-cells and #size-cells" in found[0]["message"]
