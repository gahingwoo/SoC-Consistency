"""Mistakes in a board file that a review by mutation found socc to miss.

Each test has the smallest tree with the mistake, and next to it the shape in
mainline that must stay without a finding.
"""

import re

import pytest
from click.testing import CliRunner

from socc.cli import cli
from socc.commands._shared import build_registry
from socc.engine import Checker
from socc.irqcheck import check_irq
from socc.memmap import check_memory
from socc.parser.dts_mapper import dts_to_soc
from socc.parser.dts_parser import parse_dts

REGISTRY = build_registry()


def tree(body, compatible="rockchip,rk3588", name="rk3588"):
    return dts_to_soc(parse_dts(
        '/dts-v1/;\n/ { compatible = "%s"; #address-cells = <1>; #size-cells = <1>;\n%s\n};'
        % (compatible, body)), name)


def codes(body, compatible="rockchip,rk3588", name="rk3588"):
    """[(code, location)] of ``socc check``, without informational findings."""
    model = tree(body, compatible, name)
    return [(v.code, v.location) for v in Checker(REGISTRY).check(model, name)
            if v.severity != "info"]


# ── analyze memory ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("cells", ["#pwm-cells = <3>;", "#iommu-cells = <0>;", "#phy-cells = <0>;"])
def test_window_that_covers_a_small_peripheral(cells):
    """i2c@ff3d0000 of rk3399 with a size of 0x100000 runs into pwm@ff420010."""
    body = """i2c@ff3d0000 { compatible = "rockchip,rk3399-i2c"; reg = <0xff3d0000 %s>; };
              small@ff420010 { compatible = "x,y"; reg = <0xff420010 0x10>; """ + cells + " };"
    assert [i.rule_id for i in check_memory(tree(body % "0x100000")).issues] == ["MM-002"]
    assert not check_memory(tree(body % "0x1000")).issues


def test_window_that_covers_its_own_iommu():
    """gpu@5000000 of sc7180, moved by 0x10000, runs into the IOMMU it names."""
    body = """gpu@5000000 { compatible = "qcom,adreno"; reg = <%s 0x40000>; %s = <&other 0>; };
              other: other@5040000 { compatible = "x,y"; reg = <0x5040000 0x10000>;
                                     #iommu-cells = <1>; #clock-cells = <1>; };"""
    moved = check_memory(tree(body % ("0x5010000", "iommus")))
    assert [i.rule_id for i in moved.issues] == ["MM-002"]
    assert not check_memory(tree(body % ("0x5000000", "iommus"))).issues
    # sc7180.dtsi, gmu@506a000: a clock controller of its own inside
    assert not check_memory(tree(body % ("0x5010000", "clocks"))).issues


# ── analyze irq ──────────────────────────────────────────────────────────────

GIC = """interrupt-parent = <&gic>;
         gic: interrupt-controller@17a00000 { compatible = "arm,gic-v3"; reg = <0x17a00000 0x10000>;
                                              interrupt-controller; #interrupt-cells = <3>; };"""


def test_controllers_of_one_wrapper_have_their_own_lines():
    """i2c@994000 with the interrupt of serial@99c000, both in geniqup@9c0000 (sm8450)."""
    body = GIC + """
        geniqup@9c0000 { compatible = "qcom,geni-se-qup"; reg = <0x9c0000 0x2000>;
            #address-cells = <1>; #size-cells = <1>; ranges;
            i2c@994000 { compatible = "qcom,geni-i2c"; reg = <0x994000 0x4000>; interrupts = <0 %d 4>; };
            serial@99c000 { compatible = "qcom,geni-debug-uart"; reg = <0x99c000 0x4000>; interrupts = <0 608 4>; };
        };"""
    assert [i.rule_id for i in check_irq(tree(body % 608)).issues] == ["IRQ-C01"]
    assert not check_irq(tree(body % 602)).issues


# ── PIN-301 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("vendor,compat,props,reported", [
    # &sdmmc of rk3588-rock-5b.dts and others after /delete-property/ pinctrl-0
    ("rockchip", "rockchip,rk3588-dw-mshc", "", True),
    ("allwinner", "allwinner,sun50i-a64-mmc", "", True),
    ("allwinner", "allwinner,sun50i-a64-emmc", "non-removable; mmc-hs200-1_8v;", True),
    ("amlogic", "amlogic,meson-gx-mmc", "", True),
    # an SDIO Wi-Fi module
    ("rockchip", "rockchip,rk3588-dw-mshc", "non-removable; cap-sdio-irq;", True),
    # rk3566-box-demo.dts and rk3308-roc-cc.dts, &sdhci and &emmc: no pins
    ("rockchip", "rockchip,rk3568-dwcmshc", "non-removable; mmc-hs200-1_8v;", False),
    ("rockchip", "rockchip,rk3308-dw-mshc", "non-removable; cap-mmc-highspeed;", False),
    # 85 boards such as meson-axg-jethome-jethub-j100.dts; msm8996.dtsi
    ("amlogic", "mmc-pwrseq-emmc", "", False),
    ("qcom", "qcom,mmcc-msm8996", "", False),
    ("rockchip", "rockchip,rk3399-emmc-phy", "", False),
])
def test_mmc_controller_without_pins(vendor, compat, props, reported):
    # a SoC with data: others are only compared with themselves (tests/test_out_of_tree.py)
    soc = {"rockchip": "rk3588", "allwinner": "sun50i-a64", "amlogic": "meson-g12a", "qcom": "sm8250"}[vendor]
    body = 'mmc@fe2c0000 { compatible = "%s"; reg = <0xfe2c0000 0x4000>; %s %s };'
    without = codes(body % (compat, props, ""), f"{vendor},x", soc)
    assert (("PIN-301", "/mmc@fe2c0000") in without) == reported
    pins = "pinctrl-0 = <&sd>; }; sd: sd-pins { "
    assert "PIN-301" not in [code for code, _ in codes(body % (compat, props, pins), f"{vendor},x", soc)]


# ── supplies ─────────────────────────────────────────────────────────────────

def test_input_of_a_regulator_that_is_no_regulator():
    """regulator-vcc3v3-pcie30 of rk3588-rock-5b.dts with vin-supply = <&gpio1>."""
    body = """gpio1: gpio@fec20000 { gpio-controller; #gpio-cells = <2>; };
              vcc5v0: regulator-vcc5v0 { compatible = "regulator-fixed"; };
              regulator-vcc3v3 { compatible = "regulator-fixed"; vin-supply = <&%s>; };"""
    assert codes(body % "gpio1") == [("PD-001", "/regulator-vcc3v3")]
    assert not codes(body % "vcc5v0")


def test_disabled_spmi_bus():
    """&spmi_bus { status = "disabled"; }; the other missing-controller rules look at status."""
    body = 'spmi@c440000 { compatible = "qcom,spmi-pmic-arb"; reg = <0xc440000 0x1100>; status = "%s"; };'
    for status, missing in (("okay", False), ("disabled", True)):
        found = {code for code, _ in codes(body % status, "qcom,sm8250", "sm8250")}
        assert ("QC-002" in found) == missing


@pytest.mark.parametrize("compatible,name,code", [
    ("rockchip,rk3588", "rk3588", "PD-003"), ("fsl,imx8mp", "imx8mp", "PD-003"),
    ("qcom,sm8250", "sm8250", "PD-003"), ("allwinner,sun50i-a64", "sun50i-a64", "AW-003"),
    ("amlogic,g12b", "meson-g12b", "ML-003"),
])
def test_supply_loops_on_every_vendor(compatible, name, code):
    body = """a: regulator-a { compatible = "regulator-fixed"; vin-supply = <&%s>; };
              b: regulator-b { compatible = "regulator-fixed"; %s };"""
    def loops(*args):
        return [c for c, _ in codes(body % args, compatible, name)].count(code)
    assert loops("b", "vin-supply = <&a>;") == 1
    assert loops("a", "") == 1  # copied from the next node, the label not changed
    assert loops("b", "") == 0


def test_core_rail_with_an_input_that_is_none():
    """vin-supply = <&tlmm> of a core rail in sm8250-hdk.dts; v1.7.0 warned."""
    body = """tlmm: pinctrl@f100000 { gpio-controller; #gpio-cells = <2>; };
              vph: vph-pwr { compatible = "regulator-fixed"; };
              s8: regulator-s8c { compatible = "regulator-fixed"; vin-supply = <&vph>; };
              core: regulator-s6c { compatible = "regulator-fixed"; vin-supply = <&%s>;
                  regulator-min-microvolt = <880000>; regulator-max-microvolt = <880000>; };"""
    for source, reported in (("tlmm", True), ("nothing", True), ("core", True), ("vph", False)):
        found = codes(body % source, "qcom,sm8250", "sm8250")
        assert (("PD-007", "/regulator-s6c") in found) == reported, source


def test_private_interrupt_that_the_gic_does_not_have():
    """GIC_PPI instead of GIC_SPI: interrupts = <1 333 4> in serial@feb50000 (rk3588)."""
    body = GIC + 'serial@feb50000 { compatible = "x,uart"; reg = <0xfeb50000 0x100>; interrupts = <%s 4>; };'
    assert [i.rule_id for i in check_irq(tree(body % "1 333")).issues] == ["IRQ-C04"]
    assert not check_irq(tree(body % "0 333")).issues
    assert not check_irq(tree(body % "3 64")).issues  # an extended PPI of GICv3
    extended = body.replace("interrupts = <", "interrupts-extended = <&gic ")
    assert [i.rule_id for i in check_irq(tree(extended % "1 333")).issues] == ["IRQ-C04"]


def test_copied_interrupt_of_an_external_chip():
    """rtc@51 of rk3588-rock-5b.dts with the interrupt of pmic@0, but its own pinctrl group."""
    body = """aliases { gpio0 = &gpio0; };
        gpio0: gpio@fd8a0000 { compatible = "rockchip,gpio-bank"; reg = <0xfd8a0000 0x100>;
            gpio-controller; #gpio-cells = <2>; interrupt-controller; #interrupt-cells = <2>; };
        pinctrl { a: pmic-pins { rockchip,pins = <0 7 0 0>; }; b: rtc-int { rockchip,pins = <0 8 0 0>; }; };
        i2c@fd880000 { #address-cells = <1>; #size-cells = <0>;
            pmic@0 { compatible = "x,pmic"; reg = <0>; interrupt-parent = <&gpio0>;
                     interrupts = <7 8>; pinctrl-0 = <&a>; };
            rtc@51 { compatible = "x,rtc"; reg = <0x51>; interrupt-parent = <&gpio0>;
                     interrupts = <%d 8>; %s }; };"""
    copied = check_irq(tree(body % (7, "pinctrl-0 = <&b>;")))
    assert [i.rule_id for i in copied.issues] == ["IRQ-C01"]
    assert "pinctrl-0 of rtc@51 selects another pin" in copied.issues[0].description
    assert not check_irq(tree(body % (8, "pinctrl-0 = <&b>;"))).issues
    # wired together, as the two rk806 of rk3588-evb1-v10.dts
    for pins in ("pinctrl-0 = <&a>;", ""):
        report = check_irq(tree(body % (7, pins)))
        assert not report.issues and len(report.shared) == 1


# ── nothing checked is no pass ───────────────────────────────────────────────

def test_output_says_what_was_not_checked(tmp_path):
    board = tmp_path / "board.dts"
    board.write_text('/dts-v1/;\n/ { compatible = "renesas,r8a779g0"; };\n')

    def run(*args):
        result = CliRunner().invoke(cli, [*args, str(board)])
        assert result.exit_code == 0
        return result.output
    assert "the SoC is not known" in run("check", "--no-cache")
    assert "nothing was compared" in run("analyze", "memory", "--no-color")
    assert "✓" not in run("analyze", "memory", "--no-color") + run("analyze", "irq", "--no-color")
    board.write_text('/dts-v1/;\n/ { compatible = "rockchip,rk3588"; };\n')
    assert "the SoC is not known" not in run("check", "--no-cache")


def test_suggested_critical_trip_is_accepted():
    """For sm8250 THM-002 proposed 115 °C, which THM-001 reports: mainline ends at 110 °C."""
    body = """tsens: thermal-sensor@c263000 { compatible = "x,tsens"; reg = <0xc263000 0x1ff>;
                  interrupts = <1>; #thermal-sensor-cells = <1>; };
              thermal-zones { cpu0-thermal { thermal-sensors = <&tsens 1>; trips {
                  t0 { temperature = <%s>; type = "%s"; }; }; }; };"""
    model = tree(body % (90000, "active"), "qcom,sm8250", "sm8250")
    finding = next(v for v in Checker(REGISTRY).check(model, "sm8250") if v.code == "THM-002")
    proposed = re.search(r"temperature = <(\d+)>", finding.suggestion).group(1)
    assert not {"THM-001", "THM-002"} & {
        code for code, _ in codes(body % (proposed, "critical"), "qcom,sm8250", "sm8250")}


# ── rules that only looked at names ──────────────────────────────────────────

def test_ao_uart_with_the_clock_and_pins_of_the_main_domain():
    """uart_AO is the label of serial@3000; ML-103 and ML-203 looked for it as a node name."""
    body = """xtal: xtal-clk { compatible = "fixed-clock"; #clock-cells = <0>; };
        clkc: clkc { compatible = "amlogic,g12b-clkc"; #clock-cells = <1>; };
        periphs { compatible = "amlogic,meson-g12a-periphs-pinctrl"; ee: uart-a { }; };
        bus@ff800000 { compatible = "simple-bus"; reg = <0xff800000 0x100000>; ranges;
            #address-cells = <1>; #size-cells = <1>;
            sys-ctrl@0 { compatible = "simple-mfd"; reg = <0 0x100>;
                clkc_AO: clock-controller { compatible = "amlogic,meson-g12a-aoclkc"; #clock-cells = <1>; };
                pinctrl { compatible = "amlogic,meson-g12a-aobus-pinctrl"; ao: uart-ao-a { }; }; };
            serial@3000 { compatible = "amlogic,meson-gx-uart"; reg = <0x3000 0x18>;
                clocks = <&xtal>, <&%s 4>, <&xtal>; pinctrl-0 = <&%s>; };
            i2c@5000 { compatible = "amlogic,meson-axg-i2c"; reg = <0x5000 0x20>;
                clocks = <&clkc 1>; pinctrl-0 = <&ao>; };
            cec@100 { compatible = "amlogic,meson-gx-ao-cec"; reg = <0x100 0x14>; pinctrl-0 = <&ee>; };
        };"""
    uart = "/bus@ff800000/serial@3000"
    assert codes(body % ("clkc", "ao"), "amlogic,g12b", "meson-g12b") == [("ML-103", uart)]
    assert codes(body % ("clkc_AO", "ee"), "amlogic,g12b", "meson-g12b") == [("ML-203", uart)]
    assert not codes(body % ("clkc_AO", "ao"), "amlogic,g12b", "meson-g12b")


def test_iommu_master_id_in_a_binary():
    """AW-301 took references for labels, but in a .dtb they are numbers."""
    body = """iommu: iommu@30f0000 { compatible = "allwinner,sun50i-h6-iommu"; reg = <0x30f0000 0x10000>;
                                     #iommu-cells = <1>; phandle = <7>; };
              a@1000000 { compatible = "x,a"; reg = <0x1000000 0x1000>; iommus = <%s 0>; };
              b@1c0e000 { compatible = "x,b"; reg = <0x1c0e000 0x1000>; iommus = <%s %d>; };"""
    for ref in ("&iommu", "7"):
        for number, collides in ((0, True), (3, False)):
            found = codes(body % (ref, ref, number), "allwinner,sun50i-h6", "sun50i-h6")
            assert ("AW-301" in {code for code, _ in found}) == collides


@pytest.mark.parametrize("compatible,name", [("qcom,sm8250", "sm8250"), ("rockchip,rk3588", "rk3588")])
def test_device_with_the_interrupt_of_its_phy(compatible, name):
    """Every USB controller names its PHY, but each of the two has a line of its own."""
    body = GIC + """
        usb@fc000000 { compatible = "x,usb"; reg = <0xfc000000 0x1000>; interrupts = <0 %d 4>; phys = <&phy>; };
        phy: phy@fd5d0000 { compatible = "x,phy"; reg = <0xfd5d0000 0x1000>; interrupts = <0 393 4>;
                            #phy-cells = <0>; };"""
    assert [i.rule_id for i in check_irq(tree(body % 393, compatible, name)).issues] == ["IRQ-C01"]
    assert not check_irq(tree(body % 220, compatible, name)).issues


def test_dsi_and_d_phy_of_a64_share_their_line():
    """sun50i-a64.dtsi, dsi@1ca0000 and d-phy@1ca1000; now from the generated list."""
    body = """soc { #address-cells = <1>; #size-cells = <1>; ranges; interrupt-parent = <&gic>;
        gic: interrupt-controller@1c81000 { compatible = "arm,gic-400"; reg = <0x1c81000 0x1000>;
                                            interrupt-controller; #interrupt-cells = <3>; };
        dsi@1ca0000 { compatible = "x,dsi"; reg = <0x1ca0000 0x1000>; interrupts = <0 89 4>; };
        d-phy@1ca1000 { compatible = "x,phy"; reg = <0x1ca1000 0x1000>; interrupts = <0 89 4>; }; };"""
    report = check_irq(tree(body, "allwinner,sun50i-a64", "sun50i-a64"))
    assert not report.issues and len(report.shared) == 1
