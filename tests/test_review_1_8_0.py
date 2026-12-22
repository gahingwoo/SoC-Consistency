"""Defects found in the review before 1.8.0; nothing here needs a kernel tree."""

import inspect
import json
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

import socc.rules
from socc.api import check_source
from socc.cli import cli
from socc.explain import mainline_compatibles
from socc.rules import _vendor_tree
from socc.rules._mainline import _DATA_FILE, mainline_data
from socc.rules.common.thermal_rules import _HIGHEST_TRIP_MC

HEAD = '/dts-v1/;\n/ { #address-cells = <1>; #size-cells = <1>; compatible = "x,board", "%s"; };\n'


def check(body, soc="rockchip,rk3588"):
    return check_source((HEAD % soc + body).encode(), "board.dts")


def codes(body, soc="rockchip,rk3588"):
    return [f["code"] for f in check(body, soc)["findings"]]


def run(*args):
    # click before 8.2 keeps stderr apart only on request
    split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
    return CliRunner(**split).invoke(cli, list(map(str, args)))


def vendor_blocks(vendor):
    return "/ { " + "".join(
        'v%d@%x { compatible = "%s,vendor-block-%d"; reg = <0x%x 0x100>; }; ' % (
            i, 0xE0000000 + i * 0x10000, vendor, i, 0xE0000000 + i * 0x10000)
        for i in range(5)) + "};\n"


# ── which tree is a vendor tree ──────────────────────────────────────────────

@pytest.mark.parametrize("soc,chips", [
    # Chips of the SoC's vendor without a mainline arm64 board; drivers and bindings exist,
    # e.g. Documentation/devicetree/bindings/iio/light/ti,opt4001.yaml
    ("ti,am625", ("ti,opt4001", "ti,tmp421", "ti,dac7612", "ti,lm3532", "ti,bq27441")),
    ("fsl,imx8mp", ("nxp,new-rtc", "nxp,new-codec", "nxp,new-touch", "nxp,new-pmic")),
])
def test_chips_of_the_soc_vendor_do_not_make_a_vendor_tree(soc, chips):
    bus = "/ { i2c@1000 { reg = <0x1000 0x100>; #address-cells = <1>; #size-cells = <0>; %s }; };" % "".join(
        'c@%x { compatible = "%s"; reg = <0x%x>; part { compatible = "%s-part"; }; }; ' % (i, c, i, c)
        for i, c in enumerate(chips, 0x40))
    result = check(bus, soc)
    assert not result["vendor_tree"] and result["note"] == ""
    assert check(bus + vendor_blocks(soc.split(",")[0]), soc)["vendor_tree"]


def test_mainline_names_include_all_boards_of_the_vendors():
    # broadcom/northstar2/ns2.dtsi, broadcom/bcmbca/bcm4908.dtsi; rk3288.dtsi, imx6q.dtsi, am33xx.dtsi
    assert {"brcm,ns2-genpll-scr", "brcm,bcm4908-enet", "rockchip,rk3288-dw-mshc", "fsl,imx6q-ccm",
            "ti,am3352-uart"} <= mainline_compatibles()


# ── the user learns what was not checked ─────────────────────────────────────

@pytest.mark.parametrize("output", ["json", "sarif", "annotations", "file"])
def test_every_report_says_what_a_vendor_tree_leaves_out(tmp_path, output):
    board = tmp_path / "board.dts"
    report = tmp_path / "report.txt"

    def text(body):
        board.write_text(HEAD % "rockchip,rk3588" + body)
        options = ("-o", report) if output == "file" else ("--format", output)
        result = run("check", board, "--no-cache", *options)
        return report.read_text() if output == "file" else result.stdout

    found, clean = text(vendor_blocks("rockchip")), text("")
    note = "written for a vendor kernel, or for a mainline kernel newer than"
    assert note in found and note not in clean
    if output == "json":
        assert note in json.loads(found)["note"] and json.loads(clean)["note"] == ""
    if output == "sarif":
        (invocation,) = json.loads(found)["runs"][0]["invocations"]
        assert invocation["executionSuccessful"] is True
        assert note in invocation["toolExecutionNotifications"][0]["message"]["text"]
        assert "invocations" not in json.loads(clean)["runs"][0]


def test_note_names_every_rule_that_treats_vendor_trees_differently():
    listed = {code for rules in (_vendor_tree._SILENT, _vendor_tree._RELAXED)
              for found in rules.values() for code in found} | set(_vendor_tree._SILENT_UNLESS_ROCKCHIP)
    used = set()
    for path in Path(socc.rules.__file__).parent.rglob("*.py"):
        for block in re.split(r"^class ", path.read_text(encoding="utf-8"), flags=re.M)[1:]:
            code = re.search(r'^    code = "([\w-]+)"', block, flags=re.M)
            if code and re.search(r"is_vendor_tree\(|is_like_mainline\(|unprotected_masters\(|"
                                  r"are_second_source\(", block.split("\ndef ")[0]):
                used.add(code.group(1))
    assert used == listed
    assert "ML-002" in check(vendor_blocks("amlogic"), "amlogic,meson-g12b")["note"]
    assert "ML-002" not in check(vendor_blocks("rockchip"))["note"]


def test_analyze_says_that_the_tree_is_a_vendor_tree(tmp_path):
    board = tmp_path / "board.dts"
    for command in ("memory", "irq"):
        for body, vendor in ((vendor_blocks("rockchip"), True), ("", False)):
            board.write_text(HEAD % "rockchip,rk3588" + body)
            assert ("vendor kernel" in run("analyze", command, board).stderr) == vendor


# ── faults that a vendor tree or missing data hid ────────────────────────────

ZONE = ("%s { thermal-sensors = <&s>; trips { a { type = \"passive\"; temperature = <85000>; }; "
        "c { type = \"%s\"; temperature = <%d>; }; }; }; ")
ZONES = "/ { s: s@1 { reg = <1 1>; #thermal-sensor-cells = <0>; }; thermal-zones { %s }; };"


@pytest.mark.parametrize("soc", ["rockchip,px30", "rockchip,rk3308", "allwinner,sun55i-a527",
                                 "rockchip,rk3288"])
def test_trip_far_too_high_on_a_soc_without_a_limit(soc):
    # 1.7.1 used 125 °C for these; px30.dtsi has 115 °C
    assert "THM-001" in codes(ZONES % ZONE % ("soc-thermal", "critical", 1150000), soc)
    assert "THM-001" not in codes(ZONES % ZONE % ("soc-thermal", "critical", 125000), soc)


def test_highest_trip_is_that_of_the_data():
    assert _HIGHEST_TRIP_MC == max(
        mainline_data(soc).get("max_trip", {}).get("millicelsius", 0) for soc in _DATA_FILE)


@pytest.mark.parametrize("zone,others,missing", [
    ("cpu-thermal", "gpu-thermal", True),       # imx8mp.dtsi has critical trips in both
    ("cpu0-thermal", "cpu1-thermal", True),     # imx8qm.dtsi
    ("cpuss0-thermal", "cpu0-thermal", False),  # sm8550.dtsi: not a CPU
    ("cpub_idle_zone", "cpub_thermal_zone", False),  # sun60iw2p1.dtsi: one CPU, two zones
])
def test_cpu_zone_of_a_vendor_tree_without_critical_trip(zone, others, missing):
    body = ZONES % (ZONE % (zone, "passive", 90000) + ZONE % (others, "critical", 95000))
    assert ("THM-002" in codes(vendor_blocks("fsl") + body, "fsl,imx8mp")) == missing


def test_address_of_a_fitted_chip_on_a_rockchip_vendor_board():
    # Copied into rk3568-nanopi5-rev01.dts: an EEPROM at the address of the PMIC
    bus = ("/ { i2c@1000 { #address-cells = <1>; #size-cells = <0>; %s b@20 { compatible = \"a,b\"; "
           "reg = <0x20>; }; }; dev { compatible = \"a,dev\"; vcc-supply = <&vcc>; }; "
           "vcc: other { regulator-name = \"o\"; }; };")
    pmic = 'pmic@20 { compatible = "a,pmic"; reg = <0x20>; regulators { %s { regulator-name = "vcc"; }; }; };'
    sensor = 'gyro@20 { compatible = "a,gyro"; reg = <0x20>; };'
    blocks = vendor_blocks("rockchip")
    used = bus.replace("vcc: other", "other")
    assert "BUS-404" in codes(blocks + used % (pmic % "vcc: r"), "rockchip,rk3568")
    assert "BUS-404" not in codes(blocks + bus % sensor, "rockchip,rk3568")
    assert "BUS-404" in codes(bus % sensor, "rockchip,rk3568")


def test_unit_address_is_the_page_of_the_first_register_block_only():
    # rng@ff0b0000 of Rockchip's px30.dtsi starts at 0xff0b0400
    assert "MM-006" not in codes("/ { rng@ff0b0000 { reg = <0xff0b0400 0x100>; }; };")
    # sdio2 of bcm2712.dtsi, reg = <0x1100000 0x260>, <0x1100400 0x200>, with a wrong first address
    assert "MM-006" in codes("/ { mmc@1100000 { reg = <0x1110000 0x260>, <0x1100400 0x200>; }; };")


# ── PIN-203: one finding for all pads of the same collision ──────────────────

PADS = """/ { pinctrl { compatible = "rockchip,rk3588-pinctrl"; n: n { };
  g: g { rockchip,pins = %s; }; h: h { rockchip,pins = <0 1 2 &n>, <0 2 2 &n>, <0 3 2 &n>; };
  k: k { rockchip,pins = <0 3 3 &n>; }; };
a@1000 { compatible = "a,a"; reg = <0x1000 1>; pinctrl-0 = <&g>, <&k>; };
b@2000 { compatible = "a,b"; reg = <0x2000 1>; pinctrl-0 = <&h>; }; };"""


def test_pads_of_one_collision_are_one_finding():
    pads = [f for f in check(PADS % "<0 1 1 &n>, <0 2 1 &n>")["findings"] if f["code"] == "PIN-203"]
    assert [f["message"] for f in pads] == [
        "Pads GPIO0_A1 and GPIO0_A2 are selected by 2 enabled devices: /a@1000 (group g), /b@2000 (group h).",
        # another group of the same device is another mistake
        "Pad GPIO0_A3 is selected by 2 enabled devices: /a@1000 (group k), /b@2000 (group h)."]


def test_pads_are_listed_with_their_controller_once():
    body = """/ { pio: pinctrl@100 { compatible = "qcom,ipq5332-tlmm"; reg = <0x100 1>;
        a: a { pins = "gpio8", "gpio9", "gpio10"; function = "sdc"; };
        b: b { pins = "gpio8", "gpio9", "gpio10"; function = "qspi"; }; };
      x@1000 { compatible = "a,x"; reg = <0x1000 1>; pinctrl-names = "default"; pinctrl-0 = <&a>; };
      y@2000 { compatible = "a,y"; reg = <0x2000 1>; pinctrl-names = "default"; pinctrl-0 = <&b>; }; };"""
    (pads,) = [f for f in check(body, "qcom,ipq5332")["findings"] if f["code"] == "PIN-203"]
    assert pads["message"].startswith("Pads gpio8, gpio9 and gpio10 of pinctrl@100 are selected by 2 ")


def test_grouped_finding_names_all_pads():
    from socc.parser import dts_to_soc, parse_dts
    from socc.rules.base import CheckContext
    from socc.rules.common.pad_rules import PIN203PadConflict
    model = dts_to_soc(parse_dts(HEAD % "rockchip,rk3588" + PADS % "<0 1 1 &n>, <0 2 1 &n>"), "rk3588")
    found = PIN203PadConflict().check(model, CheckContext("rk3588"))
    assert found[0].affected_nodes == ["GPIO0_A1", "GPIO0_A2", "/a@1000", "/b@2000"]
