"""Warnings of ``socc check`` on mainline boards: every one left was reviewed.

Covers the boards of tests/test_mainline_other_vendors.py and all Rockchip boards,
from source and compiled.  Needs git (network on first use; see
scripts/mainline_tree.py), dtc, and clang or gcc.  A missing prerequisite is a
failure, not a skip.
"""

import inspect
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from pathlib import Path

import pytest
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_rockchip_data  # noqa: E402
import gen_soc_data  # noqa: E402
from mainline_tree import DTS_DIR, ensure_tree, preprocess  # noqa: E402
from socc.commands.core import check  # noqa: E402
from socc.parser.dts_mapper import dts_to_soc  # noqa: E402
from socc.parser.dts_parser import parse_dts  # noqa: E402
from socc.rules.common.compat_rules import _DEPRECATED_BINDINGS  # noqa: E402

# (code, node name) -> number of boards, all of which were read in the dts sources.
EXPECTED_VENDORS = {
    # vdc_5v has regulator-max-microvolt = <500000> in sdm845-db845c.dts, a zero short
    ("PD-007", "lt9611-vdd18-regulator"): 1,
    # core regulators without vin-supply on boards whose other regulators have one
    ("PD-007", "bridge-1p2-regulator"): 1,
    ("PD-007", "vdd-cpux-regulator"): 2,
    # OPP table, but no cpu-supply that names the fan53555 on the board:
    # imx8mm-prt8mm.dts and imx8mq-nitrogen.dts
    ("IMX-201", "soc"): 2,
    # GPIO-switched rails of one peripheral that are regulator-always-on
    ("PWR-101", "reg-usdhc2-vmmc"): 1,
    # A comment in imx8mm-tx8m-1610-moduline-mini-111.dts gives the reason: the rail
    # also feeds a modem that has no node.
    ("PWR-101", "regulator-3v3-communication"): 1,
    ("PWR-101", "regulator-ab2-ana-pwr"): 2,
    ("PWR-101", "regulator-audio-1v8"): 3,
    ("PWR-101", "regulator-audio-pwr"): 3,
    ("PWR-101", "regulator-camera"): 1,
    ("PWR-101", "regulator-ethphy"): 13,
    ("PWR-101", "regulator-fec-phy"): 1,
    ("PWR-101", "regulator-hdmi-5v"): 22,
    ("PWR-101", "regulator-sd-3v3"): 1,
    ("PWR-101", "regulator-tflash-vdd"): 7,
    ("PWR-101", "regulator-usbhub-pwr-1v8"): 1,
    ("PWR-101", "regulator-vcc-5v"): 7,
    ("PWR-101", "regulator-wifi-1v8"): 1,
    ("PWR-101", "regulator-wifi-bt"): 1,
    ("PWR-101", "regulator-wifi-en"): 1,
    # PMIC outputs named avdd-csi, vcc-wifi-1, vcc-phy, vcc-eth-mmc and vbat-wifi-a.  A comment in
    # sun50i-a64-bananapi-m64.dts says that vcc-phy (dc1sw) also feeds pads.
    ("PWR-101", "aldo1"): 1,
    ("PWR-101", "cldo2"): 1,
    ("PWR-101", "dc1sw"): 1,
    ("PWR-101", "dcdce"): 2,
    ("PWR-101", "dldo1"): 2,
    # rk817 and rk818 of meson-g12b-odroid-go-ultra.dts, without wakeup-source
    ("PWR-102", "pmic@1c"): 1,
    ("PWR-102", "pmic@20"): 1,
}
EXPECTED_ROCKCHIP = {
    ("PD-007", "regulator-vdd-arm"): 1,
    ("PD-007", "regulator-vdd-center"): 1,
    ("PD-007", "regulator-vdd-core"): 1,
    ("PD-007", "regulator-vdd-log"): 2,
    ("PD-007", "regulator@40"): 1,
    ("PD-007", "regulator@41"): 1,
    ("PWR-101", "GPIO-switched rail"): 89,
    ("PWR-102", "pmic@1b"): 3,  # rk808 of three rk3368 boards
}
assert sum(EXPECTED_VENDORS.values()) == 81 and sum(EXPECTED_ROCKCHIP.values()) == 99


def findings(path, *options):
    """Run the real command; return [(severity, code, location, message)]."""
    # click before 8.2 keeps stderr apart only on request
    split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
    result = CliRunner(**split).invoke(
        check, [str(path), "--no-cache", "--format", "json", *options])
    assert "raised an exception" not in result.stderr, result.stderr
    return [(v["severity"], v["code"], v["location"], v["message"])
            for v in json.loads(result.stdout)["violations"]]


def source_and_dtb(directory, name, text):
    dts = Path(directory) / name
    dts.write_text(text)
    dtb = dts.with_suffix(".dtb")
    subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
    return findings(dts), findings(dtb, "--preprocess")


def survey(tree, directory, name):
    with tempfile.TemporaryDirectory() as tmp:
        return source_and_dtb(tmp, name, preprocess(tree, tree / directory / name))


@lru_cache(maxsize=None)
def boards():
    tree = ensure_tree()
    vendors = [(gen_soc_data.SOCS[soc].directory, board.name) for soc in gen_soc_data.SOCS
               for board in gen_soc_data.board_files(tree, soc)]
    rockchip = [(DTS_DIR, board.name) for board in sorted((tree / DTS_DIR).glob("*.dts"))
                if not gen_rockchip_data.lacks_arm_file(tree, board)]
    return vendors, rockchip


@pytest.fixture(scope="session")
def results():
    """Check every board once, in parallel."""
    tree = ensure_tree()
    rows = [row for group in boards() for row in group]
    with ProcessPoolExecutor() as pool:
        runs = pool.map(survey, [tree] * len(rows), *zip(*rows))
        return dict(zip((name for _, name in rows), runs))


def test_board_count():
    vendors, rockchip = boards()
    assert (len(vendors), len(rockchip)) == (540, 226)  # without rk3399pro-rock-pi-n10.dts


@pytest.mark.parametrize("form", [0, 1], ids=["source", "dtb"])
def test_vendor_warnings(form, results):
    found = Counter()
    for _, name in boards()[0]:
        found.update((code, location.rsplit("/", 1)[1])
                     for severity, code, location, _ in results[name][form] if severity == "warning")
    assert found == EXPECTED_VENDORS


@pytest.mark.parametrize("form", [0, 1], ids=["source", "dtb"])
def test_rockchip_warnings(form, results):
    found = Counter()
    for _, name in boards()[1]:
        for severity, code, location, _ in results[name][form]:
            node = location.rsplit("/", 1)[1]
            if severity == "warning":
                found[code, "GPIO-switched rail"
                      if code == "PWR-101" and re.match(r"regulator-|vcc5v0-host$", node) else node] += 1
    assert found == EXPECTED_ROCKCHIP


def test_warnings_make_no_promise_about_voltages(results):
    for runs in results.values():
        for severity, code, _, message in runs[0]:
            assert severity != "warning" or not re.search(r"\b(safe|burn|damage)", message), message


def test_one_trace_finding_per_board(results):
    for runs in results.values():
        for found in runs:
            assert sum(code == "SEC-203" for _, code, _, _ in found) <= 1


# ── injected faults: each is reported, and nothing else changes ──────────────

A64 = "sun50i-a64-pinebook.dts"
A64_PINE = "sun50i-a64-pine64.dts"
H3 = "sun8i-h3-orangepi-pc.dts"
H6 = "sun50i-h6-pine-h64.dts"
H616 = "sun50i-h616-orangepi-zero2.dts"
G12B = "meson-g12b-odroid-n2.dts"
IMX = "imx8mp-evk.dts"
SC7180 = "sc7180-idp.dts"
SDM845 = "sdm845-db845c.dts"
SM8250 = "sm8250-hdk.dts"
SM8450 = "sm8450-hdk.dts"
MSM8996 = "msm8996-mtp.dts"
QCS9100 = "qcs9100-ride.dts"
MQ = "imx8mq-evk.dts"
ULP = "imx8ulp-evk.dts"
IMX93 = "imx93-11x11-evk.dts"
IMX95 = "imx95-19x19-evk.dts"
H5 = "sun50i-h5-orangepi-pc2.dts"
RK3399 = "rk3399-rockpro64.dts"
RK3588 = "rk3588-rock-5b.dts"

DROP = "&%s { /delete-property/ %s; };"
LIMITS = "regulator-min-microvolt = <%d>; regulator-max-microvolt = <%d>;"
VOLTS = "&%s { " + LIMITS + " };"
FIXED = '/ { t: t-reg { compatible = "regulator-fixed"; regulator-name = "%s"; %s }; %s };'
CONSUMER = 'wifi@0 { compatible = "a,b"; vbat-supply = <&t>; };'
OPTEE = "/ { reserved-memory { op: optee@f0000000 { reg = <0 0xf0000000 0 0x200000>; no-map; }; }; };"
OPTEE_1 = OPTEE.replace("reserved-memory {", "reserved-memory { #address-cells = <1>; #size-cells = <1>;").replace(
    "<0 0xf0000000 0 0x200000>", "<0xf0000000 0x200000>")
TRIPS = '/ { thermal-zones { t-thermal { %s thermal-sensors = <&%s>; trips { t0 { type = "passive"; ' \
        'temperature = <80000>; hysteresis = <0>; }; t1 { type = "critical"; temperature = <100000>; ' \
        'hysteresis = <0>; }; }; %s }; }; };'
COOLING = "cooling-maps { m { trip = <&{/thermal-zones/t-thermal/trips/t0}>; cooling-device = <&%s 0 1>; }; };"
NO_IRQ = '/ { tt: tt { compatible = "a,b"; #thermal-sensor-cells = <0>; %s }; };'

NO_COOLING = "/ { thermal-zones { %s { /delete-node/ cooling-maps; }; }; };"
NEW_TRIP = '/ { thermal-zones { %s { trips { new { type = "passive"; temperature = <75000>; hysteresis = <0>; }; }; }; }; };'

INJECTED = [
    # board, DTS, codes, words of the messages
    (A64, VOLTS % ("reg_dcdc5", 3300000, 3300000), ["AW-002"],
     ["(dcdc5)", "3.30-3.30 V", "dcdc5 output of x-powers,axp803 delivers 0.80-1.84 V"]),
    (A64, VOLTS % ("reg_dcdc2", 1040000, 1500000), ["AW-002"], ["(dcdc2)", "0.50-1.30 V"]),
    (A64, VOLTS % ("reg_dcdc2", 600000, 1300000), ["AW-002"],
     ["(dcdc2)", "differs from all 19 mainline sun50i-a64", "cortex-a53", "1.00-1.30 V"]),
    # sy8106a, no AXP
    (H3, VOLTS % ("reg_vdd_cpux", 1000000, 1800000), ["AW-002"], ["1.80 V", "1.00-1.40 V"]),
    (H616, VOLTS % ("reg_dcdca", 810000, 1300000), ["AW-002"], ["(dcdca)", "cortex-a53"]),

    (SM8250, DROP % ("usb_1_dwc3", "iommus"), ["DMA-001"], ["'usb@a600000'", "every mainline sm8250"]),
    (SM8250, DROP % ("gpu", "iommus"), ["DMA-001"], ["'gpu@3d00000'"]),
    (SDM845, DROP % ("pcie0", "iommu-map"), ["DMA-001", "SEC-201"], ["'pcie@1c00000'"]),
    (SC7180, DROP % ("mdss", "iommus"), ["DMA-001"], ["'display-subsystem@ae00000'"]),
    (H6, DROP % ("mixer0", "iommus"), ["DMA-001"], ["'mixer@100000'"]),
    (H6, OPTEE_1 + DROP % ("mixer0", "iommus"), ["DMA-001", "SEC-201"], ["'mixer@100000'"]),

    (IMX, '&sec_jr0 { status = "okay"; };', ["SEC-202"], ["'jr@1000'", "unlike on mainline boards"]),
    (SM8250, '&soc { crypto@1de0000 { compatible = "qcom,crypto-v5.1"; reg = <0 0x1de0000 0 0x1000>; }; };',
     ["SEC-202"], ["'crypto@1de0000'"]),

    (A64, TRIPS % ("polling-delay-passive = <0>;", "tt", "") + NO_IRQ % "", ["THM-003", "THM-005"],
     ["'t-thermal'", "its sensor has no interrupt"]),
    (A64, TRIPS % ("polling-delay-passive = <250>;", "ths 0", ""), ["THM-005"], ["'t-thermal'"]),
    (SM8250, TRIPS % ("polling-delay-passive = <0>;", "tsens0 0", ""), ["THM-005"], ["'t-thermal'"]),

    # zones that are cooled in the SoC dtsi
    (SM8450, NO_COOLING % "gpu-top-thermal", ["THM-005"], ["'gpu-top-thermal'"]),
    (SM8250, NO_COOLING % "cpu0-thermal", ["THM-005"], ["'cpu0-thermal'"]),
    (MSM8996, NO_COOLING % "gpu-top-thermal", ["THM-005"], ["'gpu-top-thermal'"]),
    (IMX93, NO_COOLING % "cpu-thermal", ["THM-005"], ["'cpu-thermal'"]),
    (IMX95, NO_COOLING % "a55-thermal", ["THM-005"], ["'a55-thermal'"]),
    # a trip of the board in a zone that the dtsi does not cool
    (H616, NEW_TRIP % "cpu-thermal", ["THM-005"], ["'cpu-thermal'"]),
    (QCS9100, NEW_TRIP % "cpu-0-0-0-thermal", ["THM-005"], ["'cpu-0-0-0-thermal'"]),

    (MQ, "&osc_25m { clock-frequency = <24000000>; };", ["IMX-102"], ["25 MHz", "osc_25m"]),
    (MQ, '&osc_27m { status = "disabled"; };', ["IMX-102"], ["27 MHz"]),
    (IMX93, "&osc_24m { /delete-property/ clock-frequency; };", ["IMX-102"], ["24 MHz"]),
    (IMX95, '&osc_24m { status = "disabled"; };', ["IMX-102"], ["24 MHz"]),
    (IMX93, '&{/soc@0/bus@44000000/i2c@44350000/pmic@25} { status = "disabled"; };', ["IMX-201"], ["No enabled PMIC"]),
    (IMX95, '&scmi_perf { status = "disabled"; }; &scmi_devpd { status = "disabled"; };', ["IMX-201"], ["No enabled PMIC"]),
    (ULP, '&scmi_devpd { status = "disabled"; };', ["IMX-201"], ["No enabled PMIC"]),
    (MQ, '&crypto { jr@1000 { status = "okay"; }; };', ["SEC-202"], ["'jr@1000'"]),
    (SM8450, DROP % ("usb_1", "iommus"), ["DMA-001"], ["'usb@a600000'"]),
    (IMX95, DROP % ("usb3_dwc3", "iommus"), ["DMA-001"], ["'usb@4c100000'"]),
    (H5, VOLTS % ("reg_vdd_cpux", 1000000, 1800000), ["AW-002"], ["1.80 V", "mainline sun50i-h5"]),

    (IMX, DROP % ("{/clock-osc-24m}", "clock-frequency"), ["IMX-102"], ["24 MHz"]),
    (IMX, '&{/clock-osc-24m} { status = "disabled"; };', ["IMX-102"], ["24 MHz"]),
    (IMX, '&{/soc@0/bus@30800000/i2c@30a20000/pmic@25} { status = "disabled"; };', ["IMX-201"], ["No enabled PMIC"]),

    # vin of a 3.3 V LDO moved to the CPU rail
    (RK3399, FIXED % ("t", LIMITS % (3300000, 3300000) + " vin-supply = <&vdd_log>;", "") +
     VOLTS % ("vdd_log", 800000, 1200000), ["PD-007"], ["'t-reg'", "3.30 V", "at most 1.20 V"]),
    (RK3399, DROP % ("vdd_log", "pwm-supply"), ["PD-007"], ["'vdd_log'", "names no input supply"]),
    (G12B, DROP % ("vddcpu_a", "pwm-supply"), ["PD-007"], ["'vddcpu_a'"]),

    (A64_PINE, '&reg_aldo1 { regulator-name = "vcc-wifi"; regulator-always-on; %s }; / { %s };' % (
        LIMITS % (2800000, 2800000), CONSUMER.replace("&t", "&reg_aldo1")), ["PWR-101"], ["aldo1", "wifi@0"]),
    (IMX, FIXED % ("t", "regulator-always-on; gpio = <&gpio1 1 0>;", CONSUMER), ["PWR-101"], ["t-reg"]),
    (RK3399, DROP % ("rk808", "wakeup-source"), ["PWR-102"], ["'pmic@1b'"]),

    (SM8250, '&spmi_bus { x@f { compatible = "qcom,smd-rpm-x", "qcom,msm-vidc"; reg = <15 0>; }; };',
     ["COMP-101"], ["'qcom,msm-vidc'"]),
    (RK3399, '/ { h@fe0a0000 { compatible = "rockchip,rk3568-hdmi"; }; };', ["COMP-101"], ["'rockchip,rk3568-hdmi'"]),
    (RK3399, "/ { " + "".join(f"q{i} {{ vcc-supply = <&vcc3v3_sys>; }}; " for i in range(12)) + "};",
     ["PD-005"], ["vcc3v3_sys", "more than 11"]),
    # five more USB3 controllers
    (RK3399, "/ { " + "".join(
        f'u{i} {{ compatible = "snps,dwc3"; clocks = <&cru 1>; }}; ' for i in range(5)) + "};",
     ["BW-101"], ["Estimated"]),
]
INJECTED_ERRORS = [
    (SM8250, OPTEE + "&gpu { memory-region = <&op>; };", "SEC-201", "optee@f0000000"),
    (G12B, FIXED % ("t", LIMITS % (5000000, 5000000), "") + "&periphs_pinctrl { vcc-gpioc-supply = <&t>; };",
     "ML-202", "highest IO voltage on 18 mainline boards is 3.30 V"),
    (SDM845, FIXED % ("t", LIMITS % (3300000, 3300000), "") + "&tlmm { vdd-supply = <&t>; };",
     "QC-202", "highest IO voltage on 12 mainline boards is 2.96 V"),
]

VALID = [
    # DRAM at 1.2 V: no mainline A64 board does it, but the AXP803 can
    (A64, VOLTS % ("reg_dcdc5", 1200000, 1200000)),
    (A64, VOLTS % ("reg_dcdc2", 1040000, 1260000)),
    (SM8250, "&usb_1_dwc3 { status = \"disabled\"; /delete-property/ iommus; };"),
    (SM8250, OPTEE),  # a secure region alone
    (H6, OPTEE_1 + "&ehci0 { status = \"okay\"; };"),
    (IMX, '&i2c2 { crypto@35 { compatible = "atmel,atecc508a"; reg = <0x35>; }; };'),
    (IMX, '&sec_jr0 { status = "disabled"; };'),
    # sensor with an interrupt; zone with a cooling device
    (A64, TRIPS % ("polling-delay-passive = <0>;", "ths 0", COOLING % "cpu0")),
    (A64, TRIPS % ("polling-delay-passive = <250>;", "tt", COOLING % "cpu0") + NO_IRQ % ""),
    # another PMIC that drives cpu-supply
    (IMX, '&{/soc@0/bus@30800000/i2c@30a20000/pmic@25} { compatible = "mps,mp5416"; };'),
    (MQ, '&{/soc@0/bus@30800000/i2c@30a20000/pmic@8} { compatible = "a,pmic"; };'),
    (IMX93, NEW_TRIP % "cpu-thermal"),  # the zone has a cooling device
    # boost from 1.8 V, as vbat_4g in rk3566-pinenote.dtsi
    (RK3399, FIXED % ("t", LIMITS % (3800000, 3800000) + " vin-supply = <&vcc_1v8>;", "")),
    (RK3399, "&vdd_log { /delete-property/ pwm-supply; vin-supply = <&vcc5v0_sys>; };"),
    # rail that also feeds SoC pads
    (A64_PINE, '&reg_aldo1 { regulator-name = "vcc-wifi"; regulator-always-on; %s }; / { %s };'
     " &pio { vcc-pe-supply = <&reg_aldo1>; };" % (
         LIMITS % (2800000, 2800000), CONSUMER.replace("&t", "&reg_aldo1"))),
    # PMIC without wakeup-source anywhere in mainline
    (SM8250, '&i2c1 { p@20 { compatible = "x-powers,axp717"; reg = <0x20>; interrupts-extended = <&tlmm 1 8>; }; };'),
    # GPIO expander at 3.3 V
    (SDM845, FIXED % ("t", LIMITS % (3300000, 3300000), "") +
     '&i2c10 { gpio@20 { compatible = "nxp,pca9539"; reg = <0x20>; vcc_3v3-supply = <&t>; }; };'),
    (SDM845, FIXED % ("t", LIMITS % (1800000, 1800000), "") + "&tlmm { vdd-supply = <&t>; };"),
    (G12B, FIXED % ("t", LIMITS % (3300000, 3300000), "") + "&periphs_pinctrl { vcc-gpioc-supply = <&t>; };"),
]


def check_with(tree, directory, name, dts):
    with tempfile.TemporaryDirectory() as tmp:
        return source_and_dtb(tmp, name, f"{preprocess(tree, tree / directory / name)}\n{dts}\n")


@pytest.fixture(scope="session")
def new_findings(results):
    """(board, DTS) -> the warnings and errors it adds, from source and compiled."""
    tree = ensure_tree()
    where = {name: folder for group in boards() for folder, name in group}
    cases = [row[:2] for row in INJECTED + INJECTED_ERRORS + VALID]
    names, changes = zip(*cases)
    with ProcessPoolExecutor() as pool:
        runs = pool.map(check_with, [tree] * len(cases), [where[n] for n in names], names, changes)
        return {case: [[row for row in after if row not in before and row[0] != "info"]
                       for before, after in zip(results[case[0]], run)]
                for case, run in zip(cases, runs)}


@pytest.mark.parametrize("board,dts,codes,words", INJECTED)
def test_injected_fault_is_reported(board, dts, codes, words, new_findings):
    for found in new_findings[board, dts]:
        assert sorted((severity, code) for severity, code, _, _ in found) == [
            ("warning", code) for code in codes], found
        text = "\n".join(message for *_, message in found)
        # a decompiled tree has no labels, only node names
        for word in words:
            assert word in text or word.replace("_", "-").strip("'") in text


@pytest.mark.parametrize("board,dts,code,words", INJECTED_ERRORS)
def test_injected_error_is_reported(board, dts, code, words, new_findings):
    for found in new_findings[board, dts]:
        errors = [row for row in found if row[0] == "error"]
        assert [row[1] for row in errors] == [code], found
        assert words in errors[0][3]


@pytest.mark.parametrize("board,dts", VALID)
def test_valid_change_is_not_reported(board, dts, new_findings):
    assert new_findings[board, dts] == [[], []]


# ── data ─────────────────────────────────────────────────────────────────────

def test_axp_ranges_are_current():
    assert gen_soc_data.AXP_FILE.read_text(encoding="utf-8") == gen_soc_data.generate_axp(ensure_tree())


def test_axp_ranges():
    """Read off axp20x-regulator.c by hand, to check the parser."""
    ranges = gen_soc_data.axp_ranges((ensure_tree() / gen_soc_data.AXP_DRIVER).read_text(encoding="utf-8"))
    assert ranges["axp803"]["dcdc1"] == (1600000, 3400000)  # AXP_DESC
    assert ranges["axp313a"]["dcdc1"] == (500000, 3400000)  # 1600000 + (106 - 88) * 100000
    assert ranges["axp803"]["rtc-ldo"] == (3000000, 3000000)  # AXP_DESC_FIXED
    assert ranges["axp323"] == ranges["axp313a"]
    assert "dc1sw" not in ranges["axp803"]


def test_deprecated_compatibles_are_not_used_by_mainline():
    used = set()
    for path in (ensure_tree() / "arch").rglob("*.dts*"):
        used.update(re.findall(r'"([\w-]+,[\w.+-]+)"', path.read_text(encoding="utf-8")))
    assert used & set(_DEPRECATED_BINDINGS) == set()


def test_comp_101_only_suggests_names_that_mainline_uses():
    from socc.rules.common.compat_rules import _DEPRECATED_BINDINGS
    dts = ensure_tree() / "arch"
    used = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in dts.rglob("*.dts*"))
    for old, entry in _DEPRECATED_BINDINGS.items():
        assert f'"{old}"' not in used
        assert not entry.replacement or f'"{entry.replacement}"' in used, old


def test_pwm_whose_consumer_selects_the_pad():
    """&pwm of sun50i-h6-tanix.dtsi in linux-next: ac200-clk has pwms and pinctrl-0."""
    from socc.engine import Checker
    from socc.commands._shared import build_registry
    source = """/dts-v1/; / { compatible = "a,b", "allwinner,sun50i-h6"; #address-cells = <1>; #size-cells = <1>;
        clk { compatible = "pwm-clock"; pwms = <&pwm 1 42 0>; %s };
        pwm: pwm@300a000 { compatible = "allwinner,sun50i-h6-pwm"; reg = <0x300a000 0x400>; #pwm-cells = <3>; };
        pinctrl@300b000 { compatible = "allwinner,sun50i-h6-pinctrl"; reg = <0x300b000 0x400>;
            pwm1_pin: pwm1-pin { pins = "PB19"; function = "pwm1"; }; }; };"""
    def codes(extra):
        model = dts_to_soc(parse_dts(source % extra), "sun50i-h6")
        return [v.code for v in Checker(build_registry()).check(model, "sun50i-h6")]
    assert "PIN-301" not in codes("pinctrl-0 = <&pwm1_pin>;")
    assert "PIN-301" in codes("")
