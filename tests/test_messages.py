"""What the user is shown: the right line, a straight underline, links that exist."""

import json
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from socc.bom import audit_bom, parse_bom_csv
from socc.cli import cli
from socc.commands._shared import build_registry
from socc.diagnostics import render_source_snippet
from socc.parser import dts_to_soc, parse_dts

ROOT = Path(__file__).resolve().parent.parent
SOC = """/dts-v1/;
/ { compatible = "rockchip,rk3588";
\tdcdc: regulator@42 {
\t\tregulator-min-microvolt = <800000>;
\t\tregulator-max-microvolt = <900000>;
\t};
};
"""
BOARD = """%s&%s {
\tregulator-min-microvolt = <950000>;
};
"""


def run(*args):
    return CliRunner().invoke(cli, [str(a) for a in args])


def line_of(path, *options):
    result = run("check", path, "--no-cache", "--format", "json", *options)
    text = result.output[result.output.index("\n{\n"):] if "\n{\n" in result.output else result.output
    found = json.loads(text[text.index("{"):text.rindex("}") + 1])
    line, = [v["line"] for v in found["violations"] if v["code"] == "PD-012"]
    return line


@pytest.mark.parametrize("name", ["dcdc", "{/regulator@42}"])
def test_line_is_that_of_the_board_block(tmp_path, name):
    dts = tmp_path / "rk3588-x.dts"
    dts.write_text(SOC + BOARD % ("/* &dcdc { }; */\n", name))
    assert line_of(dts) == 9


def test_line_in_source_that_is_preprocessed(tmp_path):
    (tmp_path / "soc.dtsi").write_text(SOC)
    dts = tmp_path / "rk3588-x.dts"
    dts.write_text('// board\n\n#include "soc.dtsi"\n\n' + BOARD % ("", "dcdc"))
    assert line_of(dts, "--preprocess") == 5


@pytest.mark.parametrize("node,block", [("/* socc-ignore: PD-012 */ ", ""), ("", "/* socc-ignore: PD-012 */\n")])
def test_comment_counts_at_the_node_and_at_the_block(tmp_path, node, block):
    dts = tmp_path / "rk3588-x.dts"
    dts.write_text(SOC.replace("\tdcdc:", f"\t{node}\n\tdcdc:" if node else "\tdcdc:") + BOARD % (block, "dcdc"))
    result = run("check", dts, "--no-cache")
    assert "PD-012" not in result.output and result.exit_code == 0


def test_underline_stands_below_text_with_tabs(tmp_path):
    dts = tmp_path / "x.dts"
    dts.write_text("/ {\n\t\tnode {\n\t\t};\n};\n")
    lines = render_source_snippet(str(dts), 2, color=False).split("\n")
    at = next(i for i, line in enumerate(lines) if "node {" in line)
    source, underline = lines[at].expandtabs(8), lines[at + 1].expandtabs(8)
    assert underline.index("~") == source.index("node")


def test_every_rule_has_an_anchor():
    text = (ROOT / "docs" / "rules.md").read_text(encoding="utf-8")
    anchors = re.findall(r'<a id="([^"]+)"', text)
    assert len(anchors) == len(set(anchors))
    assert {r.code.lower() for r in build_registry().list_all_rules()} <= set(anchors)


def test_sarif_links_exist(tmp_path):
    dts = tmp_path / "rk3588-x.dts"
    dts.write_text(SOC + BOARD % ("", "dcdc"))
    out = tmp_path / "o.sarif"
    run("check", dts, "--no-cache", "--format", "sarif", "-o", out)
    text = (ROOT / "docs" / "rules.md").read_text(encoding="utf-8")
    rules = json.loads(out.read_text())["runs"][0]["tool"]["driver"]["rules"]
    assert rules and all(f'<a id="{r["helpUri"].split("#")[1]}">' in text for r in rules)


def test_bom_part_at_another_address(tmp_path):
    model = dts_to_soc(parse_dts("""/dts-v1/; / { i2c@1 { #address-cells = <1>; #size-cells = <0>;
        rtc@68 { compatible = "maxim,ds3231"; reg = <0x68>; };
        chip@20 { compatible = "acme,abcd1234"; reg = <0x20>; }; }; };"""))
    table = tmp_path / "bom.csv"
    table.write_text("RefDes,PartNumber,Interface,Address\nU1,DS3231SN,I2C,0x51\nU2,ABCD1234-R,I2C,0x21\n")
    known, other = audit_bom(model, parse_bom_csv(str(table)))
    assert (known.severity, other.severity) == ("WARNING", "INFO")
    assert "at another one: /i2c@1/rtc@68 (address 0x68" in known.message
    assert "at another one: /i2c@1/chip@20 (address 0x20" in other.message
    assert "not in the chip database" not in other.message
