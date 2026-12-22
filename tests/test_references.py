"""REF-101: faults that a board author makes, and
the valid forms next to them, which must stay silent.

Needs git (network on first use; see scripts/mainline_tree.py), dtc, and clang or gcc.
"""

import json
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from mainline_tree import ensure_tree, preprocess  # noqa: E402
from socc.api import check_source  # noqa: E402

NEW = {"REF-101"}
EXPECTED = json.loads((ROOT / "tests" / "mainline_expected.json").read_text(encoding="utf-8"))


def findings(data, name="x.dts"):
    return [f for f in check_source(data, name)["findings"] if f["code"] in NEW]


def compiled(text):
    return subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", "-"], input=text.encode(),
                          check=True, stdout=subprocess.PIPE).stdout


@lru_cache(maxsize=None)
def board(name):
    tree = ensure_tree()
    return preprocess(tree, next((tree / "arch").glob(f"arm*/boot/dts/*/{name}")))


HEADER = """/dts-v1/;
/ { compatible = "acme,board", "%s"; #address-cells = <1>; #size-cells = <1>;
  gic: gic@1 { reg = <1 1>; compatible = "arm,gic-v3"; interrupt-controller; #interrupt-cells = <3>; };
  clk: clk@2 { reg = <2 1>; compatible = "x,clk"; #clock-cells = <1>; #reset-cells = <1>;
    #power-domain-cells = <1>; };
  osc: osc { compatible = "fixed-clock"; #clock-cells = <0>; clock-frequency = <1>; };
  gp: gpio@3 { reg = <3 1>; compatible = "x,gpio"; gpio-controller; #gpio-cells = <2>; %s };
  phy: phy@4 { reg = <4 1>; compatible = "x,phy"; #phy-cells = <0>;
    port: port { #phy-cells = <0>; status = "disabled"; }; };
  mbox: mbox@5 { reg = <5 1>; compatible = "x,mbox"; #mbox-cells = <1>; ch: ch { }; };
  pwm: pwm@6 { reg = <6 1>; compatible = "x,pwm"; #pwm-cells = <2>; };
  off: reg-off { compatible = "regulator-fixed"; regulator-name = "off"; status = "disabled"; };
  on: reg-on { compatible = "regulator-fixed"; regulator-name = "on"; };
  %s
};
"""


def tree(body, soc="ti,am625", gpio=""):
    return HEADER % (soc, gpio, body)


def both(text):
    """Findings, equal for the source and the compiled tree."""
    source, binary = findings(text.encode()), findings(compiled(text), "x.dtb")
    def key(f):  # PIN-201 names the GPIO, for which a compiled tree has no label
        return f["code"], f["severity"], f["code"] != "PIN-201" and f["location"]
    assert list(map(key, source)) == list(map(key, binary))
    return source


def codes(text):
    return [f["code"] for f in both(text)]


DEVICE = 'dev@9 { reg = <9 1>; compatible = "a,b"; %s };'


# ── REF-101 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("props", [
    "clocks = <&clk>;", "clocks = <&clk>, <&clk 5>;", "clocks = <&osc 7>, <&clk 5>;",
    "clocks = <&osc>, <&clk 5 6>;", "resets = <&clk 1>, <&clk>;", "reset-gpios = <&gp 4>;",
    "reset-gpios = <&gp 4>, <&gp 5 0>;", "pwms = <&pwm 0>;", "phys = <&phy 77>;",
    "resets = <&gp 1>;", "clocks = <&gp 1>;", "mboxes = <&mbox>;",
    "interrupts-extended = <&gic 0 5>;", "interrupt-parent = <&gic>; interrupts = <0 5 4 0>;",
])
def test_wrong_number_of_cells(props):
    found = both(tree(DEVICE % props))
    assert [(f["code"], f["severity"]) for f in found] == [("REF-101", "error")]
    assert found[0]["location"] == "/dev@9"


@pytest.mark.parametrize("props", [
    "clocks = <&clk 5>, <&osc>;", "clocks = <0>, <&clk 5>, <0>;", "clocks = <&clk 0>;",
    "clocks = <&clk 5>, <0 0>;",
    # k3-am62-main.dtsi: the argument is a phandle
    "mboxes = <&mbox &ch>;",
    "reset-gpios = <&gp 4 0>, <&gp 5 0>;", "snps,nr-gpios = <4>;", "interrupts-extended = <&gic 0 5 4>;",
    "interrupt-parent = <&gic>; interrupts = <0 5 4 0 6 4>;",
    # of_parse_phandle_with_optional_args(): a cell node without #nvmem-cell-cells
    "nvmem-cells = <&ch>, <&ch>;",
])
def test_right_number_of_cells(props):
    assert codes(tree(DEVICE % props)) == []


@pytest.mark.parametrize("props, code", [
    ("power-domains = <&gp 1>;", "PD-010"), ("power-domains = <&clk>;", "PD-010"),
    ("iommus = <&gp>;", "DMA-002"),
])
def test_one_mistake_is_one_finding(props, code):
    text = tree(DEVICE % props)
    assert codes(text) == []
    assert code in [f["code"] for f in check_source(text.encode(), "x.dts")["findings"]]


def test_cells_of_disabled_devices_and_hogs_do_not_count():
    assert codes(tree(DEVICE % 'clocks = <&clk>; status = "disabled";')) == []
    assert codes(tree("", gpio="hog { gpio-hog; gpios = <3 0>; output-high; };")) == []


def test_one_digit_too_few_names_provider_and_counts():
    message = findings(tree(DEVICE % "clocks = <&clk>, <&clk 5>;").encode())[0]["message"]
    assert "0 cells" in message and "#clock-cells of clk@2 is 1" in message


# ── all of them ──────────────────────────────────────────────────────────────

def test_mainline_has_only_reviewed_findings():
    """Only a few boards have mistakes of these kinds."""
    rows = [row for table in ("check", "check_dtb") for board_rows in EXPECTED[table].values()
            for row in board_rows]
    assert not [row for row in rows if row.split()[1] in NEW - {"REF-101", "REF-102", "REF-103"}]
    assert not EXPECTED["unreviewed"]
