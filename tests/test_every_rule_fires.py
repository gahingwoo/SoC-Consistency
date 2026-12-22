"""Every registered rule reports a fault of its own kind on a real board.

A rule that looks for node names or properties that no board has passes all other
tests: it is silent on correct boards and on broken ones.  Here each rule has a
fault that is added to a clean mainline board, checked from source and compiled.  A
new rule without an entry fails test_table_is_complete.

Needs git (network on first use; see scripts/mainline_tree.py), dtc, and clang or gcc.
"""

import inspect
import json
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import pytest
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from mainline_tree import ensure_tree, preprocess  # noqa: E402
from socc.commands._shared import build_registry  # noqa: E402
from socc.commands.core import check  # noqa: E402

RK3588, RK3399 = "rk3588-rock-5b.dts", "rk3399-rockpro64.dts"
A64, H6 = "sun50i-a64-pinebook.dts", "sun50i-h6-pine-h64.dts"
G12B, A1 = "meson-g12b-odroid-n2.dts", "meson-a1-ad401.dts"
IMX8MP, SM8250, SDM845 = "imx8mp-evk.dts", "sm8250-hdk.dts", "sdm845-db845c.dts"
A100, AM625, SM8550 = "sun50i-a100-allwinner-perf1.dts", "k3-am625-sk.dts", "sm8550-hdk.dts"

LOOP = """/ { r1: r1 { compatible = "regulator-fixed"; regulator-name = "a"; vin-supply = <&r2>; };
    r2: r2 { compatible = "regulator-fixed"; regulator-name = "b"; vin-supply = <&r1>; }; };"""
ON_5V = """/ { t: t { compatible = "regulator-fixed"; regulator-name = "t";
    regulator-max-microvolt = <5000000>; }; }; &%s { %s = <&t>; };"""
FACTOR = ('%s: %s { compatible = "fixed-factor-clock"; #clock-cells = <0>; clocks = <&%s>;'
          " clock-div = <%d>; clock-mult = <1>; };")
GONE = '&%s { compatible = "a,b"; };'
TRIP = '%s { type = "%s"; temperature = <%d>; hysteresis = <0>; };'
TWO_RATES = """&%s { assigned-clocks = <&%s 60>; assigned-clock-rates = <24000000>; };
    &%s { assigned-clocks = <&%s 60>; assigned-clock-rates = <25000000>; };"""


def limits(yaml):
    return ("--constraints", yaml)


def netlist(rows):
    return ("--netlist", "pin,net\n" + rows)


def without_vddao(text):
    return re.sub("(?i)vdd(io)?[-_]?ao|ao_5v", "vddx", text)


# (rule, board, fault as DTS or as a function on the text, file for the command line)
FAULTS = [
    # ── common ──
    ("BUS-401", RK3588, '/ { x@feb50000 { compatible = "a,b"; reg = <0x0 0xfeb50000 0x0 0x100>; }; };'),
    ("BUS-402", RK3588, "", limits("bus_frequency: {apb: 1.0e8}\ndevice_bus_freq: {uart0: 2.0e8}")),
    ("BUS-403", RK3588, "", limits("slave_latency: {uart0: {max_latency: 900}}")),
    ("BW-101", RK3588, "/ { " + "".join(
        f'g{i} {{ compatible = "arm,mali-valhall-csf"; reg = <0 {i} 0 1>; }}; ' for i in range(9)) + "};"),
    ("BW-102", A1, '/ { npu@0 { compatible = "a,npu"; reg = <0 0 0 1>; }; };'),
    ("COMP-101", RK3588, '/ { h@1 { compatible = "rockchip,rk3568-hdmi"; reg = <0 1 0 1>; }; };'),
    ("DMA-001", RK3588, "&vop { /delete-property/ iommus; };"),
    ("DMA-002", RK3588, "&rknn_core_0 { iommus = <&uart7>; };"),
    ("GEN-401", RK3588, '/ { zz { compatible = "a,b"; }; };'),
    ("GEN-402", RK3588, "&uart2 { some-prop = <NO_SUCH_MACRO>; };"),
    ("GEN-403", RK3588, '&uart2 { status = "enabled"; };'),
    ("IRQ-501", RK3588, "&uart2 { interrupts = <0 340 4 0>; };"
     ' &uart9 { status = "okay"; interrupts = <0 340 4 0>; };'),
    ("IRQ-502", RK3588, "", limits("interrupt_priority: {timer: {irq: 27, priority: 9}}")),
    ("MEM-301", RK3588, "/ { reserved-memory { a@10000000 { reg = <0 0x10000000 0 0x200000>; };"
     " b@10100000 { reg = <0 0x10100000 0 0x200000>; }; }; };"),
    ("MEM-302", RK3588, "", limits("memory_timing: {ddr0: {tCAS: 90, tRP: 12, tRCD: 12}}")),
    ("MEM-303", RK3588, "", limits("memory_capacity: {ddr: 512, sram: 256, min_ddr_required: 1024}")),
    ("MM-006", RK3588, "&uart2 { reg = <0x0 0xfebb0000 0x0 0x100>; };"),
    ("NET-601", RK3588, "", netlist("GPIO0_B5,I2C1_SCL\n")),
    ("NET-601", A64, "", netlist("PB8,GND\nPB9,UART0_RX\nU7-4,I2C1_SCL\n")),
    ("NET-602", RK3588, "", netlist("GPIO0_B5,UART2_TX\nGPIO4_D7,I2C7_SCL\n")),
    ("PD-007", RK3588, "&vcc_3v3_s3 { vin-supply = <&vdd_npu_s0>; };"),
    ("PD-008", RK3588, "", limits("regulators: {vcc5v0_sys: {max_current_ma: 10}}")),
    ("PD-008", RK3588, "", limits("regulators: {vcc_3v3_s3: {max_current_ma: 100}}\n"
                                  "consumer_current_ma: {mmc@fe2c0000: 300}")),
    ("PD-009", RK3588, '&gpu { power-domain-names = "a", "b"; };'),
    ("PIN-301", RK3588, "&uart2 { /delete-property/ pinctrl-0; };"),
    ("PWR-101", RK3588, '/ { wifi-regulator { compatible = "regulator-fixed"; regulator-name = "wifi";'
     " regulator-always-on; enable-gpios = <&gpio3 31 0>; }; };"),
    ("PWR-102", RK3588, '&i2c1 { p@20 { compatible = "rockchip,rk809"; reg = <0x20>;'
     " interrupt-parent = <&gpio0>; interrupts = <1 2>; }; };"),
    ("REF-101", RK3588, "&uart2 { resets = <&cru>, <&cru 5>; };"),
    ("REF-101", AM625, "&main_i2c1 { interrupts = <0 162>; };"),
    ("REF-102", IMX8MP, '&reg_usdhc2_vmmc { status = "disabled"; };'),
    ("REF-103", SM8250, "&uart12 { /delete-property/ clocks; };"),
    ("REF-104", RK3588, '/ { fan { compatible = "pwm-fan"; }; };'),
    ("SEC-201", RK3588, "/ { reserved-memory { op: optee@8400000 { reg = <0 0x8400000 0 0x200000>;"
     " no-map; }; }; }; &gpu { memory-region = <&op>; };"),
    ("SEC-202", RK3588, '/ { crypto@fe370000 { compatible = "rockchip,rk3588-crypto";'
     " reg = <0 0xfe370000 0 0x1000>; }; };"),
    ("SEC-203", RK3588, '/ { etm@1 { compatible = "arm,coresight-etm4x", "arm,primecell";'
     " reg = <0 1 0 1>; }; };"),
    ("THM-001", RK3588, "/ { thermal-zones { package-thermal { trips { package-crit {"
     " temperature = <130000>; }; }; }; }; };"),
    ("THM-002", RK3588, '/ { thermal-zones { package-thermal { trips { package-crit {'
     ' type = "passive"; }; }; }; }; };'),
    ("THM-003", RK3588, '/ { tt: tt { compatible = "a,b"; #thermal-sensor-cells = <0>; }; thermal-zones {'
     " t-thermal { polling-delay-passive = <0>; thermal-sensors = <&tt>; trips { "
     + TRIP % ("t0", "passive", 80000) + TRIP % ("t1", "critical", 90000) + " }; }; }; };"),
    ("THM-004", RK3588, "/ { thermal-zones { package-thermal { /delete-property/ thermal-sensors; }; }; };"),
    ("THM-005", RK3399, "/ { thermal-zones { t-thermal { thermal-sensors = <&tsadc 0>; trips { "
     + TRIP % ("t0", "passive", 80000) + TRIP % ("t1", "critical", 90000) + " }; }; }; };"),
    ("THM-006", SDM845, "/ { thermal-zones { cpu0-thermal { /delete-node/ trips; }; }; };"),
    # ── Rockchip ──
    ("BND-001", RK3588, "/ { k { reset-gpios = <&gpio1 35 0>; }; };"),
    ("BND-002", RK3588, "&uart2 { dmas = <&dmac0 77>, <&dmac0 9>; };"),
    ("BND-003", RK3588, "/ { bl { pwms = <&pwm1 3 25000 0>; }; };"),
    ("BUS-404", RK3588, "&i2c1 { dup@42 { reg = <0x42>; }; };"),
    ("CK-101", RK3588, "/ { " + FACTOR % ("ca", "ca", "cb", 1) + FACTOR % ("cb", "cb", "ca", 1) + " };"),
    ("CK-102", RK3588, "&uart2 { clocks = <&uart7 1>; };"),
    ("CK-103", RK3588, "", limits("clocks: {xin24m: {min_freq: 1.0e6, max_freq: 2.0e7}}")),
    ("CK-104", RK3588, '/ { zc { compatible = "fixed-clock"; #clock-cells = <0>; clock-frequency = <1>; }; };'),
    ("CK-105", RK3588, "/ { " + FACTOR % ("ca", "ca", "xin24m", 0) + " };"),
    ("CK-106", RK3588, TWO_RATES % ("uart2", "cru", "i2c1", "cru")),
    ("CK-107", RK3588, "&hdmi0 { /delete-property/ clocks; };"),
    ("PD-001", RK3588, "&gpu { mali-supply = <&uart7>; };"),
    ("PD-002", RK3588, "", limits("regulators: {a: {min_voltage: 1}}")),
    ("PD-003", RK3588, LOOP),
    ("PD-004", RK3588, "", limits("regulators: {vdd_npu_s0: {min_voltage: 0.6, max_voltage: 0.9}}")),
    ("PD-005", RK3588, "/ { " + "".join(
        f"q{i} {{ vcc-supply = <&vcc5v0_sys>; }}; " for i in range(30)) + "};"),
    ("PD-006", RK3588, '/ { w { compatible = "regulator-fixed"; regulator-name = "wifi"; }; };'),
    ("PD-010", RK3588, "&gpu { power-domains = <&power 99>; };"),
    ("PD-011", RK3588, "&vdd_npu_s0 { regulator-max-microvolt = <1800000>; };"),
    ("PD-012", RK3588, "&vdd_npu_s0 { regulator-min-microvolt = <960000>; };"),
    ("PIN-201", RK3588, '/ { xa { compatible = "a,b"; reset-gpios = <&gpio4 3 0>; };'
     ' xb { compatible = "a,b"; reset-gpios = <&gpio4 3 0>; }; };'),
    ("PIN-201", G12B, '/ { xa { compatible = "a,b"; enable-gpios = <&gpio 40 0>; };'
     ' xb { compatible = "a,c"; reset-gpios = <&gpio 40 0>; }; };'),
    ("PIN-201", A64, '/ { xa { compatible = "a,b"; enable-gpios = <&pio 4 3 0>; };'
     ' xb { compatible = "a,c"; reset-gpios = <&pio 4 3 0>; }; };'),
    ("PIN-202", RK3588, '/ { touchscreen { compatible = "a,b"; reset-gpios = <&gpio4 3 0>; }; };',
     limits("gpio_voltage: {gpio4_*: 3.3}\ndevice_voltage: {touchscreen: 1.8}")),
    ("PIN-203", RK3588, "&pinctrl { t { tp: tp { rockchip,pins = <4 9 0 &pcfg_pull_none>; }; }; };"
     ' &uart7 { status = "okay"; pinctrl-0 = <&tp>; };'),
    ("PIN-204", RK3588, "&pinctrl { t { g { rockchip,pins = <1 40 0 &pcfg_pull_none>; }; }; };"),
    # ── Allwinner ──
    ("AW-001", A64, "&mmc0 { vmmc-supply = <&uart0>; };"),
    ("AW-002", A64, "&reg_dcdc2 { regulator-max-microvolt = <1500000>; };"),
    ("AW-003", A64, LOOP),
    ("AW-101", A64, "&uart0 { /delete-property/ clocks; };"),
    ("AW-102", A64, TWO_RATES % ("mmc0", "ccu", "mmc1", "ccu")),
    ("AW-102", A64, "&uart0 { assigned-clocks = <&ccu 60>; assigned-clock-rates = <24000000>, <1>; };"),
    ("AW-103", A64, '&r_i2c { status = "okay"; clocks = <&ccu 60>; pinctrl-0 = <&r_i2c_pl89_pins>; };'),
    ("AW-103", A64, "&r_pio { /delete-property/ clocks; };"),
    ("AW-201", A64, GONE % "pio"),
    ("AW-202", A64, "&reg_eldo1 { regulator-max-microvolt = <5000000>; };"),
    ("AW-203", A64, "&uart0 { pinctrl-0 = <&uart0_pb_pins>, <&mmc0_pins>; };"),
    ("AW-301", H6, "&mixer0 { iommus = <&iommu 3>; };"
     " &{/soc/video-codec-g2@1c00000} { iommus = <&iommu 3>; };"),
    # ── Amlogic ──
    ("ML-001", G12B, "&saradc { vref-supply = <&vcc_1v8>; };"),
    ("ML-002", G12B, without_vddao),
    ("ML-003", G12B, LOOP),
    ("ML-101", G12B, "&uart_AO { /delete-property/ clocks; };"),
    ("ML-102", G12B, TWO_RATES % ("sd_emmc_b", "clkc", "sd_emmc_c", "clkc")),
    ("ML-103", G12B, "&uart_AO { clocks = <&xtal>, <&clkc 10>, <&xtal>; };"),
    ("ML-201", G12B, GONE % "periphs_pinctrl"),
    ("ML-202", G12B, ON_5V % ("periphs_pinctrl", "vcc-gpioc-supply")),
    ("ML-203", G12B, "&uart_AO { pinctrl-0 = <&uart_a_pins>; };"),
    ("ML-301", G12B, "&efuse { /delete-property/ secure-monitor; }; /delete-node/ &sm;"),
    # ── i.MX ──
    ("IMX-001", IMX8MP, "&a53_opp_table { opp-2400000000 { opp-hz = /bits/ 64 <2400000000>; }; };"),
    ("IMX-002", IMX8MP, '/ { v1: r1 { compatible = "regulator-fixed"; regulator-name = "VDD_SOC"; };'
     ' r2 { compatible = "regulator-fixed"; regulator-name = "NVCC_DRAM_1V1"; vin-supply = <&v1>; }; };'),
    ("IMX-101", IMX8MP, GONE % "clk"),
    ("IMX-102", IMX8MP, "&osc_24m { clock-frequency = <25000000>; };"),
    ("IMX-201", IMX8MP, '&{/soc@0/bus@30800000/i2c@30a20000/pmic@25} { status = "disabled"; };'),
    ("IMX-202", IMX8MP, "&{/soc@0/bus@30800000/i2c@30a20000/pmic@25/regulators} { /delete-node/ BUCK1; };"),
    ("IMX-301", IMX8MP, GONE % "iomuxc"),
    ("IMX-302", IMX8MP, "", limits("gpio_allocation: {led: {bank: gpio3, pin: 40}}")),
    ("PD-003", IMX8MP, LOOP),
    # ── Qualcomm ──
    ("QC-001", SM8250, GONE % "rpmhpd"),
    ("QC-002", SM8250, '&spmi_bus { status = "disabled"; };'),
    ("QC-003", SM8250, "&rpmhpd { /delete-property/ #power-domain-cells; };"),
    ("QC-101", SM8250, GONE % "gcc"),
    ("QC-102", SM8250, "&gpu_opp_table { opp-9000000000 { opp-hz = /bits/ 64 <9000000000>; }; };"),
    ("QC-103", SDM845, "&adsp_pas { /delete-property/ firmware-name; };"),
    ("QC-201", SM8250, GONE % "tlmm"),
    ("QC-202", SM8250, ON_5V % ("tlmm", "vdd-supply")),
    ("QC-203", SM8250, '&uart12 { status = "disabled"; };'),
    ("PD-003", SM8250, LOOP),
    # ── later SoCs; tests/test_vendors_mainline.py has four or more faults for each of them ──
    ("AW-103", A100, '&r_uart { status = "okay"; clocks = <&ccu 60>; pinctrl-0 = <&r_i2c0_pins>; };'),
    ("BND-001", IMX8MP, "&usdhc2 { cd-gpios = <&gpio2 40 1>; };"),
    ("PD-003", AM625, LOOP),
    ("QC-102", SM8550, "&cpu7_opp_table { opp-4000000000 { opp-hz = /bits/ 64 <4000000000>; }; };"),
    ("QC-103", SM8550, "&remoteproc_adsp { /delete-property/ firmware-name; };"),
]


REFUSED_BY_DTC = {"GEN-402"}  # so there is no compiled tree with this fault


@lru_cache(maxsize=None)
def source_of(board):
    tree = ensure_tree()
    path = next(p for p in sorted((tree / "arch").glob(f"arm*/boot/dts/*/{board}")))
    return preprocess(tree, path)


def findings(path, options):
    # click before 8.2 keeps stderr apart only on request
    split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
    result = CliRunner(**split).invoke(
        check, [str(path), "--no-cache", "--format", "json", *options])
    assert "raised an exception" not in result.stderr, result.stderr
    return {(v["code"], v["message"], v["location"]) for v in json.loads(result.stdout)["violations"]}


def source_and_dtb(directory, board, text, options=(), refused=False):
    dts, dtb = directory / board, directory / "board.dtb"
    dts.write_text(text)
    result = subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)],
                            stderr=subprocess.PIPE)
    if refused:
        assert result.returncode, "dtc accepts it, so the rule must find it in the binary as well"
        return (findings(dts, options),)
    assert not result.returncode, result.stderr
    return findings(dts, options), findings(dtb, options)


@pytest.fixture(scope="module")
def clean(tmp_path_factory):
    @lru_cache(maxsize=None)
    def check_board(board):
        return source_and_dtb(tmp_path_factory.mktemp("clean"), board, source_of(board))
    return check_board


@pytest.mark.parametrize("row", FAULTS, ids=lambda row: row[0])
def test_rule_reports_its_fault(row, clean, tmp_path):
    code, board, fault, *files = row
    text = fault(source_of(board)) if callable(fault) else f"{source_of(board)}\n{fault}\n"
    options = []
    for option, content in files:
        path = tmp_path / option.strip("-")
        path.write_text(content)
        options += [option, str(path)]
    for form, before, after in zip(("source", "dtb"), clean(board),
                                   source_and_dtb(tmp_path, board, text, options, code in REFUSED_BY_DTC)):
        new = {finding[0] for finding in after - before}
        assert code in new, f"{code} is silent on the {form}; reported: {sorted(new)}"


def test_table_is_complete():
    """A rule that nobody has seen working is no rule."""
    assert {row[0] for row in FAULTS} == {rule.code for rule in build_registry().list_all_rules()}


@pytest.mark.parametrize("code", [
    "AW-102", "BUS-403", "BW-101", "IMX-002", "MEM-302", "MEM-303", "ML-102", "PD-008", "THM-001"])
def test_unverified_numbers_are_documented(code):
    """These rules rest, in part, on numbers that no source here confirms."""
    text = (ROOT / "docs" / "rules.md").read_text(encoding="utf-8")
    section = text.split("### Rules with unverified numbers", 1)[1].split("\n---", 1)[0]
    assert code in section
