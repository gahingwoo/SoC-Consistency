"""Problems of 1.7.1 that showed up on the web page."""

import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_soc_data  # noqa: E402
from mainline_tree import DTS_DIR, ensure_tree, preprocess  # noqa: E402
from socc import boards  # noqa: E402
from socc.cli import cli  # noqa: E402
from socc.engine import Checker  # noqa: E402
from socc.commands._shared import build_registry  # noqa: E402
from socc.parser import dts_to_soc, parse_dts  # noqa: E402
from socc.smartdiff import smart_diff  # noqa: E402


def model(text, soc="unknown"):
    return dts_to_soc(parse_dts(text), soc)


def chip(path, compatible, enabled=True):
    return {"path": path, "compatible": compatible, "enabled": enabled}


TWO_HUBS = """/dts-v1/; / { %s {
    usb@11200000 { usb@0 { hub@1 { compatible = "usb451,8025"; }; }; };
    usb@11290000 { usb@0 { hub@1 { compatible = "%s"; }; }; }; }; };"""


@pytest.mark.parametrize("bus", ["soc", "soc@0"])
def test_chips_with_the_same_bus_and_address_are_told_apart(bus):
    """As on mt8390-grinn-genio-700-sbc.dts."""
    board = {"peripherals": [chip("/soc/usb@11200000/usb@0/hub@1", "usb451,8025"),
                             chip("/soc/usb@11290000/usb@0/hub@1", "usb5e3,610")]}
    assert boards.compare(board, model(TWO_HUBS % (bus, "usb5e3,610"))) == []
    difference, = boards.compare(board, model(TWO_HUBS % (bus, "a,b")))
    assert (difference.kind, difference.path) == ("other", f"/{bus}/usb@11290000/usb@0/hub@1")


def test_a_missing_chip_is_not_replaced_by_its_namesake():
    board = {"peripherals": [chip("/soc/usb@1/usb@0/hub@1", "a,hub"), chip("/soc/usb@2/usb@0/hub@1", "b,hub")]}
    text = '/dts-v1/; / { soc { usb@2 { usb@0 { hub@1 { compatible = "b,hub"; }; }; }; }; };'
    difference, = boards.compare(board, model(text))
    assert (difference.kind, difference.path) == ("missing", "/soc/usb@1/usb@0/hub@1")


def test_chip_below_another_bus_layout_or_name_is_still_found():
    board = {"peripherals": [chip("/soc/bus@fe000000/i2c@10/rtc@51", "nxp,pcf8563"), chip("/i2c@20/gpio@21", "a,b")]}
    text = """/dts-v1/; / { i2c@10 { hym8563@51 { compatible = "nxp,pcf8563"; }; };
        soc { i2c@20 { gpio@21 { compatible = "a,b"; }; }; }; };"""
    assert boards.compare(board, model(text)) == []


@pytest.mark.parametrize("options", [[], ["-@"]])
def test_source_equals_its_own_binary(options, tmp_path):
    """dtc -@ keeps the /omit-if-no-ref/ nodes that nothing refers to."""
    dts, dtb = tmp_path / "rk3588-rock-5b.dts", tmp_path / "board.dtb"
    dts.write_text(preprocess(ensure_tree(), ensure_tree() / DTS_DIR / dts.name))
    subprocess.run(["dtc", "-q", *options, "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
    assert smart_diff(str(dts), str(dtb)).entries == []
    assert smart_diff(str(dtb), str(dts)).entries == []


@pytest.mark.parametrize("directory,name,device,groups,others", [
    (DTS_DIR, "rk3588-rock-5b.dts", "uart7", ["&uart7m1_xfer"], ["uart2"]),
    (gen_soc_data.ALLWINNER, "sun50i-a64-pinebook.dts", "uart0", ["&uart0_pb_pins"], ["uart1"]),
    (gen_soc_data.FREESCALE, "imx8mp-evk.dts", "i2c1", ["&pinctrl_i2c1"], ["i2c2"]),
    (gen_soc_data.QCOM, "sc7180-idp.dts", "uart8", ["&qup_uart8_default"], ["uart3"]),
])
def test_advice_names_a_pin_group_that_exists(directory, name, device, groups, others):
    text = preprocess(ensure_tree(), ensure_tree() / directory / name)
    tree = model(text + f'\n&{device} {{ status = "okay"; /delete-property/ pinctrl-0; }};\n')
    found, = [v for v in Checker(build_registry()).check(tree, "unknown") if v.code == "PIN-301"]
    for group in groups:
        assert group in found.suggestion
    for other in others:
        assert other not in found.suggestion
    for word in found.suggestion.replace(",", " ").replace(".", " ").split():
        assert not word.startswith("&") or f"{word[1:]}:" in text


def test_advice_without_a_fitting_group_and_no_finding_on_a_spinlock():
    tree = model("""/dts-v1/; / { uart5: serial@1 { compatible = "x,uart"; reg = <0 1 0 1>; };
        spinlock@2a000000 { compatible = "ti,am64-hwspinlock"; reg = <0 0x2a000000 0 0x1000>; };
        pinctrl { uart55-pins { pins = "a"; }; }; };""")
    found, = [v for v in Checker(build_registry()).check(tree, "unknown") if v.code == "PIN-301"]
    assert found.location == "/serial@1" and "&" not in found.suggestion


@pytest.mark.parametrize("command", ["memory", "irq"])
@pytest.mark.parametrize("compatible,note", [
    ("ti,am642", "the SoC is not known"), ("allwinner,sun55i-a733", "not tested on mainline boards with"),
    ("rockchip,rk3588", None)])
def test_analyze_says_when_the_soc_was_not_tested(command, compatible, note, tmp_path):
    dts = tmp_path / "board.dts"
    dts.write_text(f'/dts-v1/; / {{ compatible = "x,y", "{compatible}"; }};')
    output = CliRunner().invoke(cli, ["analyze", command, str(dts)]).output
    assert (note in output and "may be a mistake of socc" in output) if note else "Note:" not in output


def test_edge_that_chips_share_is_reported_without_calling_it_impossible(tmp_path):
    dts = tmp_path / "imx8mp-hummingboard-iiot.dts"
    dts.write_text(preprocess(ensure_tree(), ensure_tree() / gen_soc_data.FREESCALE / dts.name))
    result = CliRunner().invoke(cli, ["analyze", "irq", str(dts), "--no-color"])
    assert result.exit_code == 1 and "[CRITICAL] IRQ-C01  tca6416_u21 IRQ 7" in result.output
    assert "wired together on purpose, an edge is lost" in result.output
