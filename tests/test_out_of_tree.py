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
        for i in range(6)) + "};\n"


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


# As in rk3399-nanopi4-common.dtsi of FriendlyElec's 6.1 kernel; dtc 1.8.1 builds it
POWER_KEY = "/ { k { p { a; }; }; }; / { /delete-node/ k; %s k { p { x = <1>; x = <2>; }; }; };"


@pytest.mark.parametrize("body,valid", [
    (POWER_KEY % "", True),
    (POWER_KEY.replace("p { a; };", "") % "", False),
    ("/ { k { p { x = <1>; x = <2>; }; }; };", False),
    (POWER_KEY % "k { }; }; / { /delete-node/ k;", True),  # deleted twice
    ("/ { l: k { q { }; }; }; /delete-node/ &l; / { k { x = <1>; x = <2>; }; };", True),
])
def test_property_twice_in_a_node_that_replaces_a_deleted_one(body, valid):
    if valid:
        assert check(body)["nodes"]
    else:
        with pytest.raises(SourceError, match="defined twice"):
            check(body)


def test_property_twice_in_a_missing_block():
    # mt7981a-comfast-cf-e393ax.dts of OpenWrt: valid if &spi0 exists
    body = "&spi0 { #address-cells = <1>; #address-cells = <1>; };"
    assert check(body, skip_missing=True)["missing_labels"] == ["spi0"]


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


def test_child_selects_the_pads_of_its_uart():
    # mt7622-smartrg-sdg-841-t6.dts of OpenWrt
    body = """/ { pinctrl { u: uart3-pins { mux { function = "%s"; groups = "x"; }; }; };
      serial@11005000 { compatible = "mediatek,mt7622-uart"; reg = <0x11005000 0x100>;
        bluetooth { compatible = "mediatek,mt7915-bluetooth"; pinctrl-0 = <&u>; }; }; };"""
    assert no_pins(body % "uart", "mediatek,mt7622") == []
    assert no_pins(body % "gpio", "mediatek,mt7622") == ["serial@11005000"]


def test_pwm_whose_user_is_missing():
    # sun50i-h6-orangepi-3-lts.dts of Armbian: ac200_pwm_clk selects the pad
    body = ('/ { pwm@300a000 { compatible = "allwinner,sun50i-h6-pwm"; reg = <0x300a000 0x400>; '
            '#pwm-cells = <3>; }; };')
    assert "PIN-301" in codes(check(body, "allwinner,sun50i-h6"))
    missing = '&ac200_pwm_clk { status = "okay"; };'
    assert "PIN-301" not in codes(check(body + missing, "allwinner,sun50i-h6", skip_missing=True))


def test_everything_in_a_missing_block_may_lack_properties():
    # mt7987a-glinet-gl-mt3600be.dts of OpenWrt
    body = "&pcie0 { status = \"okay\"; pcie@0,0 { reg = <0 0 0 0 0>; wifi@0,0 { reg = <0 0 0 0 0>; }; }; };"
    assert codes(check(body, "mediatek,mt7987a", skip_missing=True)) == ["SE-002"]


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
    # by its binding: rk3562.dtsi of Rockchip's kernel
    "/ { p { #power-domain-cells = <1>; #address-cells = <1>; #size-cells = <0>; pd_vdpu@11 { reg = <11>; }; }; };",
    # its domains nest
    "/ { p { #power-domain-cells = <1>; #address-cells = <1>; #size-cells = <0>; "
    "a@9 { reg = <9>; #address-cells = <1>; #size-cells = <0>; pd_vepu@10 { reg = <10>; }; }; }; };",
    # by counting: LEDs of an aw21036
    '/ { l { compatible = "a,leds"; #address-cells = <1>; #size-cells = <0>; %s }; };' % " ".join(
        "led@%d { reg = <%d>; };" % (n, n) for n in range(37)),
    # mt8195.dtsi: two fuse cells in one word
    "/ { usb3-tx-imp@184,1 { reg = <0x184 0x1>; bits = <0 5>; }; };",
    # mt7622.dtsi
    # s4_s905y4_ap222_linux-nand.dts of Khadas: the boot loader fills it in
    "/ { partition@3 { reg = <0 0>; }; };",
    '/ { interrupt-controller@10300000 { compatible = "arm,gic-400"; reg = <0x10310000 0x1000>; }; };',
])
def test_other_ways_to_name_an_address(body):
    assert misnamed(body) == []


@pytest.mark.parametrize("body,name", [
    ("/ { serial@3000 { reg = <0x4000 0x18>; }; };", "serial@3000"),
    ("/ { mac-address@0 { reg = <0x514 6>; }; };", "mac-address@0"),
    ("/ { mdio { #address-cells = <1>; #size-cells = <0>; ethernet-phy@1 { reg = <0>; }; }; };", "ethernet-phy@1"),
    ("/ { rng@ff0b0000 { reg = <0xff0c0400 0x80>; }; };", "rng@ff0b0000"),
    ("/ { rkvdec@ff36000 { reg = <0xff360000 0x400>; }; };", "rkvdec@ff36000"),  # rk3328.dtsi, 6.1 kernel
    ("/ { usb3-intr@8ec,3 { reg = <0x8ed 0x1>; bits = <0 5>; }; };", "usb3-intr@8ec,3"),  # mt7987a.dtsi, OpenWrt
    ("/ { i2c@1000 { #address-cells = <1>; #size-cells = <0>; rtc@51 { reg = <51>; }; }; };", "rtc@51"),
    # msm8916-motorola-common.dtsi: 0x11 on other boards; ipq8074-hk01.dts: 0x83
    ('/ { r@20 { #address-cells = <1>; #size-cells = <0>; rmi4-f01@1 { reg = <1>; }; rmi4-f11@11 { reg = <11>; }; }; };',
     "rmi4-f11@11"),
    ('/ { a { compatible = "qcom,spmi-vadc"; #address-cells = <1>; #size-cells = <0>; channel@131 { reg = <131>; }; }; };',
     "channel@131"),
    ('/ { t@1000 { compatible = "a,x-i2c"; #address-cells = <1>; #size-cells = <0>; rtc@51 { reg = <51>; }; }; };',
     "rtc@51"),
])
def test_wrong_unit_address(body, name):
    assert misnamed(body) == [name]


def test_missing_cell_sizes_are_named():
    found = check("/ { sfc { flash@0 { reg = <0>; }; }; };")["findings"]
    assert "'sfc' has no #address-cells and #size-cells" in found[0]["message"]


# ── rules that compare with mainline, on trees that are not from there ───────

def found(body, soc, severity=("error", "warning")):
    return [c for c in codes(check(body, soc)) if c not in ("SE-002",)
            and any(f["code"] == c and f["severity"] in severity for f in check(body, soc)["findings"])]


THERMAL = """/ { ts: sensor@100 { reg = <0x100 4>; #thermal-sensor-cells = <1>; };
fan: fan { compatible = "a,fan"; #cooling-cells = <2>; };
thermal-zones { cpu-thermal { thermal-sensors = <&ts 0>; trips {
    c0: c0 { type = "passive"; temperature = <95000>; }; c1 { type = "critical"; temperature = <125000>; }; };
    %s };
  nss-thermal { thermal-sensors = <&ts 1>; trips { t0 { type = "passive"; temperature = <95000>; }; }; }; }; };"""
COOLED = "cooling-maps { map0 { trip = <&c0>; cooling-device = <&fan 0 1>; }; };"


def test_thermal_zones_of_an_unknown_soc():
    # 125 degrees in mt7986a.dtsi and ipq6018.dtsi: no limit of these SoCs is known
    assert found(THERMAL % COOLED, "mediatek,mt7999") == []
    # nothing cools any zone, or none has a critical trip
    assert found(THERMAL % "", "mediatek,mt7999") == ["THM-005"] * 2
    assert "THM-002" in found((THERMAL % COOLED).replace('"critical"', '"passive"'), "mediatek,mt7999")
    # with data for the SoC each zone counts
    assert {"THM-001", "THM-002", "THM-005"} <= set(found(THERMAL % COOLED, "allwinner,sun50i-a64"))


@pytest.mark.parametrize("body,soc,code", [
    # rng@fe378000 of rk3588s.dtsi has another binding in Rockchip's kernel
    ('/ { crypto@fe370000 { compatible = "rockchip,rk3588-crypto"; reg = <0xfe370000 0x100>; }; };',
     "rockchip,rk3588", "SEC-202"),
    ('/ { r@1000 { compatible = "rockchip,rga2"; reg = <0x1000 0x100>; }; };', "rockchip,rk3568", "COMP-101"),
    # icm_acc@68 and icm_gyro@68, rk3576-evb1-v10.dtsi: one chip, two drivers
    ("/ { i2c@1000 { #address-cells = <1>; #size-cells = <0>; a@68 { reg = <0x68>; }; b@68 { reg = <0x68>; }; }; };",
     "rockchip,rk3576", "BUS-404"),
    # px30-evb-ddr3-v10.dtsi allows 0.85 V, mainline boards start at 0.95 V
    ('/ { cpus { #address-cells = <1>; #size-cells = <0>; cpu@0 { device_type = "cpu"; reg = <0>; '
     'compatible = "arm,cortex-a35"; cpu-supply = <&v>; }; }; v: v { regulator-name = "vdd_arm"; '
     "regulator-min-microvolt = <850000>; regulator-max-microvolt = <1350000>; }; };", "rockchip,px30", "PD-011"),
    # kvim4.dts of Khadas
    ('/ { r { compatible = "regulator-fixed"; regulator-name = "5v"; }; };', "amlogic,meson-g12b", "ML-002"),
])
def test_vendor_tree_is_not_compared_with_mainline(body, soc, code):
    assert code in found(body, soc)
    assert code not in found(vendor_blocks(soc.split(",")[0]) + body, soc)


def test_supply_property_without_a_value():
    # sensor0_avdd-supply; in sun55iw3p1.dtsi: compiled, True was read as phandle 1
    body = """/ { s { compatible = "a,s"; sensor0_avdd-supply; }; g: g { phandle = <1>; };
        t { phandle = <2>; }; };"""
    assert "AW-001" not in found(body, "allwinner,sun55i-a527")


def test_ranges_and_queues_of_allwinner_boards():
    # sun55i-t527-longanpi-4b.dtb and sun60i-a733-cubie-a7z.dtb in Armbian's packages
    body = """/ { r: r { compatible = "regulator-fixed"; regulator-name = "dcdc4";
        regulator-min-microvolt = <1000000>; regulator-max-microvolt = <3700000>; };
    pio: pinctrl@2000000 { compatible = "allwinner,sun55i-a523-pinctrl"; reg = <0x2000000 0x800>; vcc-pd-supply = <&r>; };
    m: m { compatible = "allwinner,iommu-v15-sun55iw3"; #iommu-cells = <1>; };
    a@1000 { compatible = "a,a"; reg = <0x1000 1>; iommus = <&m 1>; }; b@2000 { compatible = "a,a"; reg = <0x2000 1>; iommus = <&m 1>; }; };"""
    assert {"AW-202", "AW-301"} <= set(found(body, "allwinner,sun55i-a527"))
    assert found(vendor_blocks("allwinner") + body, "allwinner,sun55i-a527") == []


def test_trip_of_a_vendor_kernel():
    # bcm2711-rpi.dtsi of Raspberry Pi's kernel; axg_s400.dts of Khadas
    zone = ("/ { s: s@1 { reg = <1 1>; #thermal-sensor-cells = <0>; }; thermal-zones { cpu-thermal { "
            "thermal-sensors = <&s>; trips { c { type = \"critical\"; temperature = <%d>; }; }; }; }; };")
    for degrees, vendor in ((110000, False), (260000, True)):
        assert "THM-001" in found(zone % degrees, "brcm,bcm2711")
        assert ("THM-001" in found(vendor_blocks("brcm") + zone % degrees, "brcm,bcm2711")) == vendor


def test_security_block_of_another_release():
    body = '/ { crypto@10320000 { compatible = "%s"; reg = <0x10320000 0x1000>; }; };'
    assert "SEC-202" not in found(body % "inside-secure,safexcel-eip97", "mediatek,mt7986a")
    assert "SEC-202" in found(body % "qcom,crypto-v5.1", "mediatek,mt7986a")


def test_duplicate_address_in_another_vendor_kernel():
    # only Rockchip's kernel registers two clients at one address
    body = ("/ { i2c@1000 { #address-cells = <1>; #size-cells = <0>; a@68 { reg = <0x68>; }; "
            "b@68 { reg = <0x68>; }; }; };")
    for vendor, soc in (("amlogic", "meson-g12b"), ("allwinner", "sun50i-h616"), ("fsl", "imx8mp")):
        assert "BUS-404" in found(vendor_blocks(vendor) + body, f"{vendor},{soc}")


def test_chips_of_another_vendor_do_not_make_a_vendor_tree():
    assert not check(vendor_blocks("ti"))["vendor_tree"]


def test_vendor_tree_with_a_voltage_no_board_uses():
    body = ('/ { cpus { #address-cells = <1>; #size-cells = <0>; cpu@0 { device_type = "cpu"; reg = <0>; '
            'compatible = "arm,cortex-a35"; cpu-supply = <&v>; }; }; v: v { regulator-name = "vdd_arm"; '
            "regulator-min-microvolt = <3300000>; regulator-max-microvolt = <3300000>; }; };")
    assert "PD-011" in found(vendor_blocks() + body, "rockchip,px30")


# rk3576-evb1-v10.dtsi: two touch controllers for one connector
TOUCH = """/ { gpio0: gpio@100 { compatible = "rockchip,gpio-bank"; reg = <0x100 1>; #gpio-cells = <2>; };
pinctrl { g: g { rockchip,pins = <0 21 0 &n>, <0 24 0 &n>; }; h: h { rockchip,pins = <0 21 0 &n>, <0 24 0 &n>; }; n: n { }; };
i2c@1000 { compatible = "rockchip,rk3399-i2c"; pinctrl-0 = <&n>; reg = <0x1000 1>; #address-cells = <1>; #size-cells = <0>;
  gt1x@14 { compatible = "a,t"; reg = <0x14>; pinctrl-0 = <&g>; irq-gpios = <&gpio0 21 8>; %s };
  hynitron@5a { compatible = "b,t"; reg = <0x5a>; pinctrl-0 = <&h>; irq-gpios = <&gpio0 21 8>; reset-gpios = <&gpio0 24 0>; }; }; };"""


def test_second_source_parts_of_a_vendor_board():
    both, one = TOUCH % "reset-gpios = <&gpio0 24 0>;", TOUCH % ""
    assert found(vendor_blocks() + both, "rockchip,rk3576") == []
    # one shared pin is a mistake, and mainline describes the parts that are fitted
    assert "PIN-201" in found(vendor_blocks() + one, "rockchip,rk3576")
    assert {"PIN-201", "PIN-203"} <= set(found(both, "rockchip,rk3576"))


def test_pads_of_other_vendors():
    # as in the BSP of Allwinner: two touch controllers with the same lines
    body = """/ { pio: pinctrl@100 { compatible = "allwinner,sun50i-h616-pinctrl"; reg = <0x100 1>; #gpio-cells = <3>;
        a: a { pins = "PF1", "PF2"; function = "csi"; }; b: b { pins = "PF1", "PF2"; function = "csi"; }; };
    i2c@1000 { compatible = "a,x-i2c"; pinctrl-names = "default"; pinctrl-0 = <&c>; reg = <0x1000 1>;
        #address-cells = <1>; #size-cells = <0>;
        t@14 { compatible = "a,t"; reg = <0x14>; pinctrl-names = "default"%s; pinctrl-0 = <&a>; };
        t@5a { compatible = "b,t"; reg = <0x5a>; pinctrl-names = %s; pinctrl-0 = <&c>; pinctrl-1 = <&b>; }; };
    c: c { }; };"""
    both, stale = body % ("", '"init", "default"'), body % ("", '"default"')
    assert "PIN-203" in found(both, "allwinner,sun50i-h616")
    assert "PIN-203" not in found(stale, "allwinner,sun50i-h616")
    assert "PIN-203" not in found(vendor_blocks("allwinner") + both, "allwinner,sun50i-h616")


def test_no_pins_in_a_brcm_group():
    # bcm2710-rpi-cm0.dts of Raspberry Pi's kernel: `brcm,pins;`
    body = """/ { gpio@100 { compatible = "brcm,bcm2835-gpio"; reg = <0x100 1>;
        a: a { brcm,pins%s; brcm,function = <4>; }; b: b { brcm,pins%s; brcm,function = <4>; }; };
      x { compatible = "a,x"; pinctrl-names = "default"; pinctrl-0 = <&a>; };
      y { compatible = "a,y"; pinctrl-names = "default"; pinctrl-0 = <&b>; }; };"""
    assert "PIN-203" not in found(body % ("", ""), "brcm,bcm2837")
    assert "PIN-203" in found(body % (" = <14 15>", " = <15>"), "brcm,bcm2837")


def test_delayed_gpio_is_no_allwinner_bank():
    # imx8mm-tqma8mqml-mba8mx-lvds-tm070jvhg33.dts
    body = """/ { d: gpio-delays { compatible = "gpio-delay"; #gpio-cells = <3>; gpio-controller; };
      bridge { compatible = "a,b"; enable-gpios = <&d 0 130000 0>; }; };"""
    assert "BND-001" not in found(body, "fsl,imx8mm")


def test_iommu_of_the_controller_in_a_wrapper():
    # x1e80100.dtsi of 6.18
    body = """/ { m: m@1 { compatible = "arm,smmu-v3"; reg = <1 1>; #iommu-cells = <1>; };
      usb@a6f8800 { compatible = "qcom,x1e80100-dwc3"; reg = <0xa6f8800 0x400>; clocks = <0>;
        #address-cells = <1>; #size-cells = <1>;
        usb@a600000 { compatible = "snps,dwc3"; reg = <0xa600000 0x1000>; %s }; }; };"""
    assert "DMA-001" not in found(body % "iommus = <&m 1>;", "qcom,x1e80100")
    assert "DMA-001" in found(body % "", "qcom,x1e80100")


def test_pins_that_linux_does_not_request():
    # rk3399-sapphire-excavator.dtsi: pinctrl-0 inside a key; rk3399-box.dtsi: pins for the firmware
    body = """/ { gpio0: gpio@100 { compatible = "rockchip,gpio-bank"; reg = <0x100 1>; #gpio-cells = <2>; };
    pinctrl { g: g { rockchip,pins = <0 5 0 &n>; }; n: n { }; };
    gpio-keys { compatible = "gpio-keys"; pinctrl-0 = <&g>; key-power { pinctrl-0 = <&g>; gpios = <&gpio0 5 1>; }; };
    rockchip-suspend { compatible = "rockchip,pm-rk3399"; rockchip,power-ctrl-gpios = <&gpio0 5 1>; }; };"""
    assert found(body, "rockchip,rk3399") == []


def test_init_state_of_the_pin_controller_takes_no_pins():
    body = """/ { pinctrl { compatible = "rockchip,rk3588-pinctrl"; pinctrl-names = "%s"; pinctrl-0 = <&g>;
        g: g { rockchip,pins = <1 9 0 &n>; }; n: n { }; };
      a { compatible = "a,a"; pinctrl-0 = <&g>; }; };"""
    assert "PIN-203" not in found(body % "init", "rockchip,rk3588")
    assert "PIN-203" in found(body % "default", "rockchip,rk3588")


def test_pin_state_without_a_name_is_never_selected():
    body = """/ { pinctrl { g: g { rockchip,pins = <1 9 0 &n>; }; h: h { rockchip,pins = <1 8 0 &n>; }; n: n { }; };
      a { compatible = "a,a"; pinctrl-0 = <&g>; };
      b { compatible = "a,b"; pinctrl-names = "default"%s; pinctrl-0 = <&h>; pinctrl-1 = <&g>; }; };"""
    assert "PIN-203" not in found(body.replace('pinctrl-names = "default"%s;', ""), "rockchip,rk3568")
    assert "PIN-203" not in found(body % "", "rockchip,rk3568")
    assert "PIN-203" in found(body % ', "high_speed"', "rockchip,rk3568")


# ── BUS-401 and IRQ-501: one block, several nodes ────────────────────────────

GIC = ('/ { interrupt-parent = <&gic>; gic: i@1 { compatible = "arm,gic-400"; reg = <1 1>; '
       '#interrupt-cells = <3>; }; };')


def block(name, reg, extra=""):
    return '/ { %s { compatible = "a,%s"; reg = <%s>; clocks = <0>; %s }; };' % (
        name, name.partition("@")[0].split()[-1], reg, extra)


@pytest.mark.parametrize("body,expected", [
    # rk3588s.dtsi of Rockchip's 6.1 kernel
    (block("rga@fdb60000", "0xfdb60000 0x1000", "iommus = <&m>;")
     + block("m: iommu@fdb60f00", "0xfdb60f00 0x100", "#iommu-cells = <0>;"), []),
    (block("rga@fdb60000", "0xfdb60000 0x1000")
     + block("m: iommu@fdb60f00", "0xfdb60f00 0x100", "#iommu-cells = <0>;"), ["DMA-001", "BUS-401"]),
    # rk3568.dtsi: the PHY lists the registers of the DSI host
    (block("dsi@fe060000", "0xfe060000 0x10000")
     + block("phy@fe850000", "0xfe850000 0x10000>, <0xfe060000 0x10000"), []),
    # rv1126b-fastboot-emmc.dtsi
    (block("mmc@21470000", "0x21470000 0x4000") + block("thunder-boot-mmc", "0x21470000 0x4000"), []),
    (block("mmc@21470000", "0x21470000 0x4000") + block("spi@21470000", "0x21470000 0x4000"), ["BUS-401"]),
    # rk3568.dtsi: channels of one PWM controller
    (GIC + block("pwm@fe6e0000", "0xfe6e0000 0x10", "interrupts = <0 83 4>;")
     + block("pwm@fe6e0010", "0xfe6e0010 0x10", "interrupts = <0 83 4>;"), []),
    # rk3576.dtsi of Rockchip's 6.12 kernel: the CCI PMU has the error line of pcie0
    (GIC + block("pcie@2a200000", "0x2a200000 0x1000", "interrupts = <0 283 4>, <0 278 4>;")
     + block("pmu@10000", "0x10000 0x1000", "interrupts = <0 271 4>, <0 278 4>;"), ["IRQ-501"]),
])
def test_registers_and_interrupts_of_one_block(body, expected):
    assert sorted(found(vendor_blocks() + body, "rockchip,rk3568")) == sorted(expected)


# ── clocks ───────────────────────────────────────────────────────────────────

def test_clock_rules_on_vendor_nodes():
    # rk3568.dtsi of Rockchip's kernel: the wrapper of a "snps,dwc3" has the clocks; a DSI panel has none
    body = """/ { usbdrd { compatible = "rockchip,rk3568-dwc3"; clocks = <&c>; #address-cells = <1>; #size-cells = <1>;
        usb@fcc00000 { compatible = "snps,dwc3"; reg = <0xfcc00000 0x1000>; }; };
    dsi@1000 { reg = <0x1000 0x100>; #address-cells = <1>; #size-cells = <0>;
        panel@0 { compatible = "simple-panel-dsi"; reg = <0>; }; };
    c: c { compatible = "fixed-clock"; #clock-cells = <0>; clock-frequency = <24000000>; };
    u1 { compatible = "a,u"; clocks = <&c>; }; u2 { compatible = "a,u"; clocks = <&c>; };
    u3 { compatible = "a,u"; clocks = <&c>; }; };"""
    assert found(body, "rockchip,rk3568") == []
    alone = "/ { usb@fcc00000 { compatible = \"snps,dwc3\"; reg = <0xfcc00000 0x1000>; }; };"
    assert found(alone, "rockchip,rk3568") == ["CK-107"]


def test_two_rates_for_one_clock():
    body = """/ { cru: cru { compatible = "a,cru"; #clock-cells = <1>;
        assigned-clocks = <&cru 5>; assigned-clock-rates = <1000>; };
    a { compatible = "a,a"; clocks = <&cru 5>; assigned-clocks = <&cru 5>; assigned-clock-rates = <2000>; };
    b { compatible = "a,b"; clocks = <&cru 5>; assigned-clocks = <&cru 4>, <&cru 5>; assigned-clock-rates = <0>, <%d>; }; };"""
    assert found(body % 2000, "rockchip,rk3568") == []
    result = check(body % 3000, "rockchip,rk3568")
    assert [f["message"] for f in result["findings"] if f["code"] == "CK-106"] == [
        "Clock 'cru 5' is assigned different rates: a (2000 Hz), b (3000 Hz)."]


# ── ML-203 ───────────────────────────────────────────────────────────────────

def test_ao_signals_on_pads_of_the_other_domain():
    # meson-axg.dtsi, uart_ao_b_z_pins, used by meson-axg-amper-gateway-am-gz80x.dts of Armbian
    body = """/ { bus@ff800000 { compatible = "simple-bus"; reg = <0xff800000 0x100000>; ranges;
      #address-cells = <1>; #size-cells = <1>;
      c@0 { compatible = "amlogic,meson-axg-aoclkc"; reg = <0 1>; };
      serial@4000 { compatible = "amlogic,meson-gx-uart"; reg = <0x4000 0x18>; clocks = <&g>; pinctrl-0 = <&g>; }; };
    pinctrl { compatible = "amlogic,meson-axg-periphs-pinctrl"; g: g { mux { function = "%s"; }; }; }; };"""
    assert "ML-203" not in found(body % "uart_ao_b_z", "amlogic,meson-axg")
    assert "ML-203" in found(body % "uart_a", "amlogic,meson-axg")


# ── advice for rails and nodes without a user ────────────────────────────────

RAIL = '/ { x-regulator { compatible = "regulator-fixed"; regulator-name = "%s"; %s }; };'
SWITCH = "gpios = <1 2>; enable-active-high;"


@pytest.mark.parametrize("name,props,code,words", [
    # regulator_late_cleanup() in drivers/regulator/core.c
    ("vcc3v3_x", SWITCH, "PD-006", "switches it off about 30 seconds after boot"),
    # nothing is odd: it feeds a part without a node, and cannot be switched or is kept on
    ("vcc3v3_x", "", None, None),
    ("vcc_ddr", "regulator-always-on;", None, None),
    ("vcc3v3_x", SWITCH + "regulator-always-on;", None, None),
    # the name says which device should name it
    ("vcc_wifi", "", "PD-006", "as its supply"),
    ("vcc_wifi", SWITCH + "regulator-always-on;", "PWR-101", "no device names it as its supply"),
])
def test_rail_without_a_user(name, props, code, words):
    findings = check(RAIL % (name, props))["findings"]
    assert [f["code"] for f in findings if f["code"] in ("PD-006", "PWR-101")] == ([code] if code else [])
    assert all(f["severity"] == "info" for f in findings)
    assert code is None or words in findings[0]["message"]


def test_switched_rail_of_a_peripheral():
    body = (RAIL % ("vcc_sd", SWITCH + "regulator-always-on;")).replace("x-reg", "x: x-reg")
    body += '/ { mmc@1000 { compatible = "a,b"; reg = <0x1000 1>; vmmc-supply = <&x>; }; };'
    finding, = [f for f in check(body)["findings"] if f["code"] == "PWR-101"]
    assert finding["severity"] == "warning" and "mmc@1000" in finding["message"]
    assert finding["suggestion"].startswith("Keep the property if")


def test_name_that_nothing_defines():
    # meson-g12b-a311d-cainiao-cniot-core.dts and rk3399-orangepi-4.dts of Armbian; dtc refuses both
    body = "/ { a: a { pinctrl-1 = <&no_pins>; }; b { clocks = <&a SCLK_X>, <&no_pins>; names = \"SCLK_Y\"; }; };"
    named = [f["message"] for f in check(body)["findings"] if f["code"] == "GEN-402"]
    assert named == ["Label &no_pins is not defined (used in /b).", "Macro SCLK_X is not defined (used in /b)."]
    # text that looks like a reference, as in __overrides__ of bcm2710-rpi-2-b.dtb
    assert "GEN-402" not in codes(check('/ { __overrides__ { bt = "", "&status"; }; };'))
    # an overlay and a snippet leave names to another file
    for source in ("/dts-v1/;\n/plugin/;\n" + body, body):
        assert "GEN-402" not in codes(check_source(source.encode(), "x.dts"))
    assert "GEN-402" not in codes(check(body + "&gone { };", skip_missing=True))
    assert "GEN-402" not in codes(check('#include "clk.h"\n' + body, skip_missing=True))


def test_unconnected_node():
    lone = '/ { zz { compatible = "a,b"; }; osc { compatible = "fixed-clock"; #clock-cells = <0>; }; };'
    result = check(lone)
    assert [f["message"].split("'")[1] for f in result["findings"] if f["code"] == "GEN-401"] == ["zz"]
    assert "GEN-401" not in codes(check(vendor_blocks() + lone))


def test_no_rule_calls_a_description_dead_code():
    from pathlib import Path

    import socc.rules
    for path in Path(socc.rules.__file__).parent.rglob("*.py"):
        text = path.read_text(encoding="utf-8").lower()
        for words in ("dead code", "maintenance burden", "short-circuit", "remove the unused",
                      "remove the orphaned", "signal quality"):
            assert words not in text, (path.name, words)


def test_result_names_a_vendor_tree(tmp_path):
    result = check(vendor_blocks())
    assert result["vendor_tree"] and len(result["vendor_blocks"]) == 6
    assert result["vendor_blocks"][0] == "rockchip,vendor-block-0"
    assert "Comparisons with the mainline boards of the SoC were left out" in result["note"]
    both = check(vendor_blocks() + PATCHED, skip_missing=True)["note"]
    assert "&i2c9" in both and "vendor kernel" in both
    assert not check()["vendor_tree"] and check()["vendor_blocks"] == []
    board = tmp_path / "board.dts"
    board.write_text(HEAD % ("rockchip,rk3588", "") + vendor_blocks())
    assert "written for a vendor kernel" in run(board).stderr
