"""REF-101 to REF-104, GEN-403, THM-006 and PIN-201: faults that a board author makes, and
the valid forms next to them, which must stay silent.

Needs git (network on first use; see scripts/mainline_tree.py), dtc, and clang or gcc.
"""

import json
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from mainline_tree import ensure_tree, preprocess  # noqa: E402
from socc.api import check_source  # noqa: E402

NEW = {"REF-101", "REF-102", "REF-103", "REF-104", "GEN-403", "THM-006", "PIN-201"}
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


# ── REF-102 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("nodes, severity", [
    ('mmc@9 { reg = <9 1>; compatible = "a,b"; vmmc-supply = <&off>; };', "error"),
    ('dev@9 { reg = <9 1>; compatible = "a,b"; vdd-supply = <&off>; };', "warning"),
    ('r { compatible = "regulator-fixed"; regulator-name = "r"; vin-supply = <&off>; };', "error"),
    ('x: x@8 { reg = <8 1>; compatible = "x,x"; #power-domain-cells = <0>; status = "disabled"; };'
     ' dev@9 { reg = <9 1>; compatible = "a,b"; power-domains = <&x>; };', "error"),
    ('x: x@8 { reg = <8 1>; compatible = "x,x"; #reset-cells = <0>; status = "disabled"; };'
     ' dev@9 { reg = <9 1>; compatible = "a,b"; resets = <&x>; };', "warning"),
    ('x: x@8 { reg = <8 1>; compatible = "x,x"; #clock-cells = <0>; status = "disabled"; };'
     ' dev@9 { reg = <9 1>; compatible = "a,b"; clocks = <&x>; };', "warning"),
    ('x: x@8 { reg = <8 1>; compatible = "x,x"; #pwm-cells = <1>; status = "disabled"; };'
     ' fan { compatible = "pwm-fan"; pwms = <&x 0>; };', "error"),
    ('x: x@8 { reg = <8 1>; compatible = "x,x"; #phy-cells = <0>; status = "disabled"; };'
     ' usb@9 { reg = <9 1>; compatible = "a,b"; phys = <&x>; };', "warning"),
    ('x: x@8 { reg = <8 1>; compatible = "x,x"; gpio-controller; #gpio-cells = <2>; status = "disabled"; };'
     ' keys { compatible = "gpio-keys"; k { gpios = <&x 0 0>; }; };', "warning"),
    ('x: x@8 { reg = <8 1>; compatible = "x,x"; interrupt-controller; #interrupt-cells = <1>;'
     ' status = "disabled"; };'
     ' dev@9 { reg = <9 1>; compatible = "a,b"; interrupts-extended = <&x 3>; };', "warning"),
    ('x: seq { compatible = "mmc-pwrseq-simple"; status = "disabled"; };'
     ' mmc@9 { reg = <9 1>; compatible = "a,b"; mmc-pwrseq = <&x>; };', "error"),
    # The port of a PHY alone: the USB core goes on without (usb/core/phy.c)
    ('usb@9 { reg = <9 1>; compatible = "a,b"; phys = <&port>; };', "info"),
    ('sata@9 { reg = <9 1>; compatible = "a,b"; phys = <&port>; };', "warning"),
])
def test_disabled_provider(nodes, severity):
    assert [(f["code"], f["severity"]) for f in both(tree(nodes))] == [("REF-102", severity)]


GONE = ('x: x@8 { reg = <8 1>; compatible = "x,x"; #iommu-cells = <0>; #dma-cells = <0>; #clock-cells = <0>;'
        ' #phy-cells = <0>; #reset-cells = <0>; status = "%s"; };')


@pytest.mark.parametrize("nodes", [
    DEVICE % "vdd-supply = <&on>;",
    DEVICE % 'vdd-supply = <&off>; status = "disabled";',
    # Devices work without these: iommu/of_iommu.c, i2c-qcom-geni.c
    GONE % "disabled" + DEVICE % "iommus = <&x>;",
    GONE % "disabled" + DEVICE % 'dmas = <&x>; dma-names = "tx";',
    # vop@fdd90000 of rk3588-base.dtsi: one of several clocks, made by a PHY
    GONE % "disabled" + DEVICE % "clocks = <&clk 1>, <&x>;",
    # Works, but belongs to other software; or Linux enables it if it is there
    GONE % "reserved" + DEVICE % "resets = <&x>;",
    GONE % "fail-needs-probe" + DEVICE % "resets = <&x>;",
    # gmu@3d6a000 in sa8540p-ride.dts: only the disabled GPU needs it
    GONE % "disabled" + 'gmu: gmu@9 { reg = <9 1>; compatible = "a,b"; resets = <&x>; };'
    ' gpu@a { reg = <10 1>; compatible = "a,c"; gmu = <&gmu>; qcom,gmu = <&gmu>; status = "disabled"; };',
])
def test_provider_that_is_not_needed(nodes):
    assert codes(tree(nodes)) == []


def test_one_finding_for_all_users_of_a_provider():
    text = tree("".join(f'd@{n:x} {{ reg = <{n} 1>; compatible = "a,b"; vdd-supply = <&off>; }};'
                        for n in range(16, 40)))
    (found,) = both(text)
    assert "and 19 more" in found["message"]


def test_overlay_does_not_tell_what_is_enabled():
    text = ('/dts-v1/; /plugin/; / { fragment@0 { target-path = "/"; __overlay__ {'
            ' off: r { compatible = "regulator-fixed"; regulator-name = "r"; status = "disabled"; };'
            ' mmc@1 { compatible = "a,b"; reg = <1>; vmmc-supply = <&off>; }; }; }; };')
    assert not [f for f in findings(text.encode(), "x.dtso") if f["code"] == "REF-102"]


# ── REF-103, REF-104 ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("props", [
    'clock-names = "bus";', 'clocks = <&osc>; clock-names = "bus", "core";',
    'resets = <&clk 1>; reset-names = "a", "b";', 'dma-names = "tx", "rx";',
])
def test_name_without_entry(props):
    assert [(f["code"], f["severity"]) for f in both(tree(DEVICE % props))] == [("REF-103", "warning")]


@pytest.mark.parametrize("props", [
    'clocks = <&osc>, <&clk 1>; clock-names = "bus", "core";',
    'clocks = <&osc>, <&clk 1>; clock-names = "bus";',
    'clocks = <&osc>, <0>; clock-names = "bus", "core";',
    'clock-names;', 'interrupts-extended = <&gic 0 1 4>; interrupt-names = "irq", "wakeup";',
    'clock-names = "bus"; status = "disabled";',
])
def test_name_with_entry(props):
    assert codes(tree(DEVICE % props)) == []


def test_wrong_cells_are_not_reported_as_missing_entries_too():
    text = tree(DEVICE % 'clocks = <&clk>, <&osc 7>; clock-names = "bus", "core";')
    assert codes(text) == ["REF-101"]


def test_generic_device_without_resource():
    assert codes(tree('fan { compatible = "pwm-fan"; };')) == ["REF-104"]
    assert codes(tree('fan { compatible = "pwm-fan"; status = "disabled"; };')) == []
    assert codes(tree('fan { compatible = "pwm-fan"; pwms = <&pwm 0 5>; };')) == []


# ── GEN-403 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, severity", [
    ("enabled", "error"), ("on", "error"), ("okey", "error"), ("Okay", "error"),
    ("disable", "info"), ("dsiabled", "info"), ("maybe", "warning"),
])
def test_unknown_status(value, severity):
    found = both(tree(DEVICE % f'status = "{value}";'))
    assert [(f["code"], f["severity"]) for f in found] == [("GEN-403", severity)]


@pytest.mark.parametrize("value", ["okay", "ok", "disabled", "reserved", "fail", "fail-needs-probe"])
def test_known_status(value):
    assert codes(tree(DEVICE % f'status = "{value}";')) == []


# ── THM-006 ──────────────────────────────────────────────────────────────────

def test_cpu_zone_without_trips():
    text = board("sdm845-db845c.dts")
    fault = "\n/ { thermal-zones { cpu0-thermal { /delete-node/ trips; }; }; };\n"
    assert codes(text + fault) == ["THM-006"]
    assert codes(text + fault.replace("cpu0", "aoss0")) == []  # no CPU


def test_soc_without_any_trips():
    """sun50i-a100.dtsi has none in any zone, and says nothing about the board."""
    assert codes(board("sun50i-a133-liontron-h-a133l.dts")) == []


# ── PIN-201 ──────────────────────────────────────────────────────────────────

PAIR = 'xa { compatible = "a,b"; %s }; xb { compatible = "a,c"; %s };'


def test_gpio_with_two_functions():
    pair = PAIR % ("enable-gpios = <&gp 4 0>;", "reset-gpios = <&gp 4 0>;")
    for soc in ("ti,am625", "qcom,sm8250", "fsl,imx8mp"):
        assert codes(tree(pair, soc)) == ["PIN-201"]


@pytest.mark.parametrize("nodes", [
    PAIR % ("enable-gpios = <&gp 4 0>;", "reset-gpios = <&gp 5 0>;"),
    PAIR % ("enable-gpios = <&gp 4 0>;", 'reset-gpios = <&gp 4 0>; status = "disabled";'),
    # speaker amplifiers with one reset line (sm8450-sony-xperia-nagara.dtsi)
    PAIR.replace("a,c", "a,b") % ("reset-gpios = <&gp 4 0>;", "reset-gpios = <&gp 4 0>;"),
    # rails with one enable line (sun8i-h3-nanopi-duo2.dts)
    'ra { compatible = "regulator-fixed"; regulator-name = "a"; gpio = <&gp 4 0>; };'
    ' rb { compatible = "regulator-gpio"; regulator-name = "b"; enable-gpios = <&gp 4 0>; };',
    # a MAC and its PHY (imx8mn-beacon-kit.dts)
    'mac { compatible = "a,b"; phy-reset-gpios = <&gp 4 0>; p { compatible = "a,c"; reset-gpios = <&gp 4 0>; }; };',
])
def test_gpio_that_may_be_shared(nodes):
    assert codes(tree(nodes)) == []


def test_allwinner_bank_is_part_of_the_pin():
    text = board("sun50i-a64-pinebook.dts")
    pair = '/ { xa { compatible = "a,b"; enable-gpios = <&pio 4 3 0>; };' \
           ' xb { compatible = "a,c"; reset-gpios = <&pio 4 %d 0>; }; };'
    assert codes(text + pair % 5) == []
    (found,) = both(text + pair % 3)
    assert found["code"] == "PIN-201"


def test_wifi_enable_line_named_twice_by_rockchips_kernel():
    """rk3588s-tablet-v11.dts: /sdio-pwrseq and /wireless-wlan describe one Wi-Fi chip."""
    nodes = ('sdio-pwrseq { compatible = "mmc-pwrseq-simple"; reset-gpios = <&gp 4 1>; };'
             ' wireless-wlan { compatible = "wlan-platdata"; WIFI,poweren-gpios = <&gp 4 0>; };')
    assert codes(tree(nodes, "rockchip,rk3588")) == []
    other = nodes.replace("wlan-platdata", "a,b")
    assert codes(tree(other, "rockchip,rk3588")) == ["PIN-201"]


# ── all of them ──────────────────────────────────────────────────────────────

def test_mainline_has_only_reviewed_findings():
    """GEN-403, REF-104, THM-006 and PIN-201 on no mainline board at all."""
    rows = [row for table in ("check", "check_dtb") for board_rows in EXPECTED[table].values()
            for row in board_rows]
    assert not [row for row in rows if row.split()[1] in NEW - {"REF-101", "REF-102", "REF-103"}]
    assert not EXPECTED["unreviewed"]


def test_time_is_linear():
    """Many users of many disabled providers, and long lists."""
    def seconds(count):
        text = tree("".join(
            f'r{n}: r{n} {{ compatible = "regulator-fixed"; regulator-name = "r{n}"; status = "disabled"; }};'
            f' d{n} {{ compatible = "a,b"; vdd-supply = <&r{n}>; clocks = {", ".join(["<&clk 1>"] * 8)};'
            f' clock-names = "a", "b"; reset-gpios = <&gp {n} 0>; }};' for n in range(count)))
        start = time.perf_counter()
        assert len(findings(text.encode())) == count
        return time.perf_counter() - start
    small, large = seconds(500), seconds(4000)
    assert large < 8 * small * 3
