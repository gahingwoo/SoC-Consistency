"""``socc check`` against mainline RK3588 / RK3576 boards at a pinned commit.

Needs git (network on first use; see scripts/mainline_tree.py), dtc, and clang
or gcc.  A missing prerequisite is a failure, not a skip.
"""

import inspect
import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_rockchip_data  # noqa: E402
from mainline_tree import DTS_DIR, MAINLINE_COMMIT, _git, board_files, ensure_tree, preprocess  # noqa: E402
from socc.commands.core import check  # noqa: E402
from socc.parser.dts_mapper import dts_to_soc  # noqa: E402
from socc.parser.dts_parser import parse_dts  # noqa: E402

BOARDS = [b.name for b in board_files(ensure_tree())]
# From scripts/gen_expected.py; there was no error on any of these boards at v7.4
EXPECTED = json.loads((ROOT / "tests" / "mainline_expected.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def tree():
    return ensure_tree()


@pytest.fixture(scope="session")
def rock5b(tree):
    return preprocess(tree, next(b for b in board_files(tree) if b.name == "rk3588-rock-5b.dts"))


def expected_errors(board):
    return [row for row in EXPECTED["check"].get(board, []) if row.startswith("error ")]


def rows(errors):
    return sorted(f"error {e['code']} {e['location']}" for e in errors)


def cli_runner():
    """Keep stderr apart from stdout; click before 8.2 only does so on request."""
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


def run_check(tmp_path, text, name="rk3588-rock-5b.dts"):
    """Run the real command and return its error findings."""
    dts = tmp_path / name
    dts.write_text(text)
    return check_file(dts)


def run_check_dtb(tmp_path, text, name="rk3588-rock-5b.dts"):
    """Compile with dtc and check the binary, which has no labels."""
    dts = tmp_path / name
    dts.write_text(text)
    dtb = dts.with_suffix(".dtb")
    subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
    return check_file(dtb, "--preprocess")


def check_file(path, *options):
    violations, exit_code = all_findings(path, *options)
    errors = [v for v in violations if v["severity"] == "error"]
    assert exit_code == (3 if errors else 0)
    return errors


def findings(tmp_path, text, name="rk3588-rock-5b.dts"):
    dts = tmp_path / name
    dts.write_text(text)
    return all_findings(dts)[0]


def all_findings(path, *options):
    result = cli_runner().invoke(check, [str(path), "--no-cache", "--format", "json", *options])
    assert "raised an exception" not in result.stderr
    return json.loads(result.stdout)["violations"], result.exit_code


# ── acceptance 1: no error on any mainline board ─────────────────────────────

def test_pinned_tree(tree):
    assert _git(tree, "rev-parse", "HEAD") == MAINLINE_COMMIT
    assert len(BOARDS) > 50


@pytest.mark.parametrize("board", BOARDS)
def test_mainline_board_has_no_error(board, tree, tmp_path):
    source = next(b for b in board_files(tree) if b.name == board)
    errors = run_check(tmp_path, preprocess(tree, source), board)
    assert rows(errors) == expected_errors(board)


@pytest.mark.parametrize("board", BOARDS)
def test_compiled_mainline_board_has_no_error(board, tree, tmp_path):
    source = next(b for b in board_files(tree) if b.name == board)
    errors = run_check_dtb(tmp_path, preprocess(tree, source), board)
    assert rows(errors) == expected_errors(board)


# ── acceptance 2: errors A-G, each for its own reason and nothing else ───────

VOLTS = "&%s { regulator-min-microvolt = <%d>; regulator-max-microvolt = <%d>; };"
UART7_PAD = """
&pinctrl { test { test_pin: test-pin { rockchip,pins = <4 9 0 &pcfg_pull_none>; }; }; };
&uart7 { pinctrl-names = "default"; pinctrl-0 = <&test_pin>; status = "%s"; };
"""

MUTATIONS = {
    "A": (VOLTS % ("vdd_npu_s0", 1800000, 1800000), "PD-011",
          ["'vdd_npu_s0'", "npu", "1.800-1.800 V", "0.550-0.950 V", "mainline rk3588", "schematic"]),
    "B": (VOLTS % ("vdd_gpu_s0", 1500000, 1500000), "PD-011",
          ["'vdd_gpu_s0'", "gpu", "1.500-1.500 V", "0.550-0.950 V", "mainline rk3588", "schematic"]),
    "C": (VOLTS % ("vdd_npu_s0", 950000, 550000), "PD-012",
          ["'vdd_npu_s0'", "regulator-min-microvolt (950000) above regulator-max-microvolt (550000)"]),
    "D": (UART7_PAD % "okay", "PIN-203",
          ["GPIO4_B1", "/serial@feba0000", "/hdmi@fde80000", "hdmi0-tx-on-h"]),
    "E": ("&uart7 { vcc-supply = <&no_such_reg>; };", "PD-001",
          ["serial@feba0000", "'no_such_reg'", "not defined"]),
    "F": ("&i2c1 { dup@42 { reg = <0x42>; }; };", "BUS-404",
          ["0x42", "i2c@fea90000", "regulator@42", "dup@42"]),
    "G": ("/ { gpio-leds { bad { gpios = <&gpio1 35 0>; }; }; };", "BND-001",
          ["bad", "Pin index 35", "gpio1"]),
}


@pytest.mark.parametrize("case", MUTATIONS)
def test_injected_error_is_reported(case, rock5b, tmp_path):
    dts, code, expected = MUTATIONS[case]
    errors = run_check(tmp_path, f"{rock5b}\n{dts}\n")
    assert [e["code"] for e in errors] == [code]
    text = errors[0]["message"]
    for part in expected:
        assert part in text
    for word in ("safe", "burn", "damage"):
        assert word not in json.dumps(errors[0]).lower()


@pytest.mark.parametrize("case", sorted(set(MUTATIONS) - {"E"}))  # dtc itself rejects E
def test_injected_error_is_reported_in_dtb(case, rock5b, tmp_path):
    dts, code, _ = MUTATIONS[case]
    errors = run_check_dtb(tmp_path, f"{rock5b}\n{dts}\n")
    assert [e["code"] for e in errors] == [code]


def test_soc_is_detected_without_a_telling_file_name(rock5b, tmp_path):
    errors = run_check(tmp_path, f"{rock5b}\n{MUTATIONS['A'][0]}\n", "board.dts")
    assert [e["code"] for e in errors] == ["PD-011"]


# ── near misses: only enabled nodes conflict ─────────────────────────────────

@pytest.mark.parametrize("dts", [
    UART7_PAD % "disabled",
    '&i2c1 { dup@42 { reg = <0x42>; status = "disabled"; }; };',
    '&i2c1 { status = "disabled"; dup@42 { reg = <0x42>; }; };',
    "&i2c1 { other@43 { reg = <0x43>; }; };",
    "/ { gpio-leds { fine { gpios = <&gpio1 31 0>; }; }; };",
    VOLTS % ("vdd_npu_s0", 550000, 950000),
    # rk3588-rock-5b-plus.dts: two regulators on one enable GPIO
    "/ { r1 { compatible = \"regulator-fixed\"; regulator-name = \"r1\"; gpio = <&gpio3 31 0>; };"
    "    r2 { compatible = \"regulator-fixed\"; regulator-name = \"r2\"; gpio = <&gpio3 31 0>; }; };",
    "&uart7 { vcc-supply = <&{/regulator-vcc5v0-sys}>; };",
    # chips on I2C have their own channel counts
    "&i2c1 { fan2: fan@2f { compatible = \"microchip,emc2301\"; reg = <0x2f>; #pwm-cells = <3>; }; };"
    "/ { fan-user { pwms = <&fan2 26000 0 1>; }; };",
    # rk356x-base.dtsi: a fixed-clock with pinctrl-0 gets no device in Linux
    "&pinctrl { t { ck: ck { rockchip,pins = <4 9 1 &pcfg_pull_none>; }; }; };"
    "/ { xin32k { compatible = \"fixed-clock\"; pinctrl-0 = <&ck>; #clock-cells = <0>; }; };",
    # an unexpanded macro is no voltage, and must not abort the check
    "&vdd_gpu_s0 { regulator-max-microvolt = <VMAX>; };",
])
def test_valid_change_is_not_reported(dts, rock5b, tmp_path):
    assert run_check(tmp_path, f"{rock5b}\n{dts}\n") == []


# ── references: the wrong target is reported, not only a missing one ─────────

@pytest.mark.parametrize("dts,code,part", [
    ("&rknn_core_0 { iommus = <&no_such_mmu>; };", "DMA-002", "not defined"),
    ("&rknn_core_0 { iommus = <&uart7>; };", "DMA-002", "not an IOMMU controller"),
    ("&rknn_core_0 { power-domains = <&no_such_pd 1>; };", "PD-010", "not defined"),
    ("&rknn_core_0 { power-domains = <&power 99>; };", "PD-010", "power domain 99,"),
    ("&rknn_core_0 { power-domains = <&uart7 1>; };", "PD-010", "not a power domain controller"),
    ("&vdd_npu_s0 { vin-supply = <&no_such_reg>; };", "PD-001", "'no_such_reg'"),
    ("&vdd_gpu_s0 { /delete-property/ regulator-min-microvolt; "
     "regulator-min-microvolt = <1500000>; regulator-max-microvolt = <1500000>; };",
     "PD-011", "1.500-1.500 V"),
    ("&vdd_gpu_s0 { /delete-property/ regulator-min-microvolt; "
     "regulator-max-microvolt = <1800000>; };", "PD-011", "unset-1.800 V"),
    ("&gpu { power-domains = <&power>; };", "PD-010", "without a domain index"),
    ("&gpu { mali-supply = <&uart7>; };", "PD-001", "not a regulator"),
    ("/ { rx-regulator { compatible = \"regulator-fixed\"; regulator-name = \"rx\"; "
     "gpio = <&gpio1 35 0>; }; };", "BND-001", "gpio1"),
    ("&uart7 { cs-gpios = <0>, <&gpio1 35 0>; status = \"okay\"; pinctrl-0 = <&uart7m1_xfer>; };",
     "BND-001", "Pin index 35"),
    ("/ { bl { pwms = <&pwm1 3 25000 0>; }; };", "BND-003", "PWM channel 3"),
    ("/ { ra { compatible = \"regulator-fixed\"; regulator-name = \"ra\"; gpio = <&gpio3 31 0>; };"
     " gb { y-gpios = <&gpio3 31 0>; }; };", "PIN-201", "gpio3_31"),
])
def test_bad_reference(dts, code, part, rock5b, tmp_path):
    errors = run_check(tmp_path, f"{rock5b}\n{dts}\n")
    assert [e["code"] for e in errors] == [code]
    assert part in errors[0]["message"]


def test_overlay_may_use_labels_of_its_base(tmp_path):
    overlay = """/dts-v1/;
/plugin/;
&i2c3 { status = "okay"; sensor@10 {
    reg = <0x10>; vdd-supply = <&vcc_3v3_s3>; clocks = <&cru 5>;
    power-domains = <&power 27>; iommus = <&vop_mmu>; }; };
"""
    assert run_check(tmp_path, overlay, "rk3588-overlay.dts") == []


# Rules that used to be silent or noisy: each must report its own fault, and
# test_mainline_warnings below keeps them quiet on correct boards.
UART7_ON = '&uart7 { status = "okay"; pinctrl-0 = <&uart7m1_xfer>; %s };'
SECURE = "/ { reserved-memory { op: optee@8400000 { reg = <0 0x8400000 0 0x200000>; no-map; }; }; };"
FACTOR = ('%s: %s { compatible = "fixed-factor-clock"; #clock-cells = <0>; clocks = <&%s>;'
          " clock-div = <%d>; clock-mult = <1>; };")
RULE_CASES = [
    ("THM-004", "/ { thermal-zones { package-thermal { /delete-property/ thermal-sensors; }; }; };",
     "package-thermal"),
    ("CK-101", "/ { " + FACTOR % ("ca", "ca", "cb", 1) + FACTOR % ("cb", "cb", "ca", 1) + " };",
     "ca -> cb -> ca"),
    ("CK-105", "/ { " + FACTOR % ("ca", "ca", "xin24m", 0) + " };", "clock-div = 0"),
    ("MM-006", UART7_ON % "reg = <0x0 0xfebb0000 0x0 0x100>;", "0xfebb0000"),
    ("MM-006", UART7_ON % "reg = <0x0 0xfeb90000 0x0 0x20000>;", "0xfeb90000"),
    ("MM-006", UART7_ON % "reg = <0x0 0xfeba0000 0x100>;", "3 cells"),
    ("MM-006", "&i2c1 { rtc@51 { reg = <51>; }; };", "rtc@51"),  # forgotten 0x
    ("BUS-401", '/ { x@feba0000 { compatible = "a,b"; reg = <0x0 0xfeba0000 0x0 0x100>; }; };'
     + UART7_ON % "", "serial@feba0000"),
    ("MEM-301", "/ { reserved-memory { a@10000000 { reg = <0 0x10000000 0 0x200000>; };"
     " b@10100000 { reg = <0 0x10100000 0 0x200000>; }; }; };", "a@10000000"),
    ("IRQ-501", UART7_ON % "interrupts = <0 333 4 0>;", "SPI 333"),
    ("DMA-001", "&vop { /delete-property/ iommus; };", "vop@fdd90000"),
    ("SEC-201", SECURE + "&gpu { memory-region = <&op>; };", "optee@8400000"),
    ("SEC-202", '/ { crypto@fe370000 { compatible = "rockchip,rk3588-crypto"; };};', "crypto@fe370000"),
    ("PIN-204", "&pinctrl { t { g { rockchip,pins = <1 40 0 &pcfg_pull_none>; }; }; };", "no pin 40"),
    ("PIN-204", "&pinctrl { t { g { rockchip,pins = <7 4 0 &pcfg_pull_none>; }; }; };", "no GPIO bank 7"),
    ("PIN-204", "&pinctrl { t { g { rockchip,pins = <4 RK_PB1 0 &pcfg_pull_none>; }; }; };", "RK_PB1"),
    ("BND-001", "/ { k { interrupts-extended = <&gpio1 35 8>; }; };", "interrupts-extended"),
    ("BND-001", "/ { k { interrupt-parent = <&gpio1>; interrupts = <35 8>; }; };", "interrupts"),
    ("BND-001", "&gpio1 { h { gpio-hog; gpios = <35 0>; output-high; }; };", "gpios"),
    # GPIO0_C2 is a PMIC_SLEEP pad: a second peripheral function still conflicts
    # PMIC_SLEEP1 is wired to the rk806
    ("PIN-203", "&pinctrl { t { g: g { rockchip,pins = <0 2 0 &pcfg_pull_none>; }; }; };"
     '&uart7 { status = "okay"; pinctrl-0 = <&g>; };', "GPIO0_A2"),
    ("PIN-203", "&pinctrl { t { g: g { rockchip,pins = <0 18 3 &pcfg_pull_none>; }; }; };"
     '&uart7 { status = "okay"; pinctrl-0 = <&g>; };', "GPIO0_C2"),
    ("PIN-301", '&uart7 { status = "okay"; /delete-property/ pinctrl-0; /delete-property/ pinctrl-names; };',
     "serial@feba0000"),
    ("PIN-301", "&uart2 { /delete-property/ pinctrl-0; };", "serial@feb50000"),  # console
    ("PIN-301", UART7_ON.replace("<&uart7m1_xfer>", "<>") % "", "serial@feba0000"),
    ("PIN-204", "&pinctrl { t { g { rockchip,pins = <1 4 &pcfg_pull_none>; }; }; };", "3 cells"),
    ("THM-004", "/ { thermal-zones { package-thermal { thermal-sensors; }; }; };", "package-thermal"),
    ("IRQ-501", "&uart7 { status = \"okay\"; pinctrl-0 = <&uart7m1_xfer>;"
     " interrupts-extended = <&gic 0 333 4 0>; };", "SPI 333"),
    ("PWR-101", '/ { wifi-regulator { compatible = "regulator-fixed"; regulator-name = "wifi";'
     " regulator-always-on; enable-gpios = <&gpio3 31 0>; }; };", "wifi-regulator"),
    ("PD-006", '/ { wifi-regulator { compatible = "regulator-fixed"; regulator-name = "wifi";'
     " regulator-always-on; }; };", "wifi-regulator"),
    ("PD-005", "/ { " + "".join(
        f"q{i} {{ vcc-supply = <&vcc5v0_sys>; }}; " for i in range(30)) + "};", "vcc5v0_sys"),
    ("PWR-102", '&i2c1 { p@20 { compatible = "rockchip,rk809"; reg = <0x20>;'
     " interrupt-parent = <&gpio0>; interrupts = <1 2>; }; };", "p@20"),
    ("CK-107", "&hdmi0 { /delete-property/ clocks; };", "hdmi@fde80000"),
    ("GEN-401", '/ { zz { compatible = "a,b"; }; };', "zz"),
]


@pytest.mark.parametrize("code,dts,part", RULE_CASES)
def test_rule_reports_its_fault(code, dts, part, rock5b, tmp_path):
    found = findings(tmp_path, f"{rock5b}\n{dts}\n")
    assert any(v["code"] == code and part in v["message"] for v in found), found


def test_macro_does_not_hide_other_errors(rock5b, tmp_path):
    dts = ("/ { a { interrupts-extended = <&gpio1 RK_PB1 8>; }; b { reset-gpios = <&gpio1 40 0>; };"
           " c { thermal-sensors = <>; interrupts = <>; reg = <>; clocks = <X>; }; };")
    assert [e["code"] for e in run_check(tmp_path, f"{rock5b}\n{dts}\n")] == ["BND-001"]


def test_spmi_address_is_not_a_64_bit_number(tmp_path):
    dts = """/dts-v1/; / { compatible = "qcom,sm8250"; spmi@c440000 {
    #address-cells = <2>; #size-cells = <0>; pmic@2 { reg = <2 0>; }; }; };"""
    assert "MM-006" not in [v["code"] for v in findings(tmp_path, dts, "sm8250.dts")]


OTHER_BOARDS = [  # one per remaining Rockchip SoC with generated data
    "px30-evb.dts", "rk3308-evb.dts", "rk3326-odroid-go2.dts", "rk3328-evb.dts",
    "rk3399-rockpro64.dts", "rk3528-radxa-e20c.dts", "rk3562-evb2-v10.dts",
    "rk3566-quartz64-a.dts", "rk3568-rock-3a.dts", "rk3368-px5-evb.dts",
]


@pytest.mark.parametrize("board", OTHER_BOARDS)
def test_other_rockchip_board_has_no_error(board, tree, tmp_path):
    text = preprocess(tree, tree / DTS_DIR / board)
    assert run_check(tmp_path, text, board) == []
    assert run_check_dtb(tmp_path, text, board) == []


@pytest.mark.parametrize("text,part", [
    ("clock: {a: {min_freq: 1}}", "unknown section 'clock'"),
    ("bus_slaves:", "must be a mapping"),
    ("bus_slaves: {a: 5}", "bus_slaves.a"),
    ("memory: {a: {start: x, size: 1}}", "memory.a.start"),
    ("- a", "mapping of sections"),
])
def test_bad_constraints_are_rejected(text, part, rock5b, tmp_path):
    limits, dts = tmp_path / "limits.yaml", tmp_path / "rk3588-x.dts"
    limits.write_text(text)
    dts.write_text(rock5b)
    result = cli_runner().invoke(check, [str(dts), "--constraints", str(limits)])
    assert result.exit_code == 1 and part in result.stderr


def test_constraints_accept_exponents_and_hex(tmp_path):
    from socc.constraints import load_constraints
    path = tmp_path / "limits.yaml"
    path.write_text("clocks: {a: {max_freq: 2.4e9}}\nmemory: {m: {start: '0x10', size: 0x20}}\n")
    assert load_constraints(str(path)) == {
        "clocks": {"a": {"max_freq": 2.4e9}}, "memory": {"m": {"start": 16, "size": 32}}}


def test_included_file_change_is_seen(tmp_path):
    board, common = tmp_path / "rk3588-x.dts", tmp_path / "common.dtsi"
    board.write_text('/dts-v1/;\n#include "common.dtsi"\n')
    body = '/ {{ compatible = "rockchip,rk3588"; r {{ regulator-min-microvolt = <{}>; regulator-max-microvolt = <900000>; }}; }};\n'
    for low, code in ((800000, 0), (950000, 3)):
        common.write_text(body.format(low))
        assert cli_runner().invoke(check, [str(board), "--preprocess"]).exit_code == code


@pytest.mark.parametrize("board", ["rk3588-rock-5b.dts", "rk3588s-orangepi-5.dts", "rk3576-rock-4d.dts"])
def test_mainline_warnings(board, tree, tmp_path):
    source = next(b for b in board_files(tree) if b.name == board)
    found = findings(tmp_path, preprocess(tree, source), board)
    # PWR-101 is true of switchable rails that mainline keeps always-on
    assert [v["message"] for v in found
            if v["severity"] == "warning" and v["code"] != "PWR-101"] == []


def test_constraints_file(rock5b, tmp_path):
    limits = tmp_path / "limits.yaml"
    limits.write_text("regulators:\n  vdd_npu_s0: {min_voltage: 0.6, max_voltage: 0.9}\n")
    dts = tmp_path / "rk3588-rock-5b.dts"
    dts.write_text(rock5b)
    result = cli_runner().invoke(check, [
        str(dts), "--no-cache", "--format", "json", "--constraints", str(limits)])
    messages = [v["message"] for v in json.loads(result.stdout)["violations"] if v["code"] == "PD-004"]
    assert len(messages) == 2 and all("vdd_npu_s0" in m for m in messages)


def test_crashed_rule_is_not_a_pass(tmp_path, monkeypatch):
    from socc.rules.rockchip.power_rules import PD012InvertedVoltageRange

    def crash(self, model, context):
        raise RuntimeError("boom")
    monkeypatch.setattr(PD012InvertedVoltageRange, "check", crash)
    dts = tmp_path / "rk3588-x.dts"
    dts.write_text('/dts-v1/; / { compatible = "rockchip,rk3588"; };')
    result = cli_runner().invoke(check, [str(dts), "--no-cache"])
    assert result.exit_code == 1 and "incomplete" in result.stderr and "PD-012" in result.stderr


OVERLAYS = [
    "rk3588-tiger-haikou-video-demo.dtso", "rk3588-jaguar-can1-can2-uart4.dtso",
    "rk3588-rock-5b-pcie-ep.dtso", "rk3576-rock-4d-radxa-cam4k.dtso",
]
# One that a newer kernel renamed or dropped is left out; the others still tell
OVERLAYS = [name for name in OVERLAYS if (ensure_tree() / DTS_DIR / name).is_file()]
assert OVERLAYS


@pytest.mark.parametrize("name", OVERLAYS)
def test_mainline_overlay_has_no_error(name, tree, tmp_path):
    text = preprocess(tree, tree / DTS_DIR / name)
    assert run_check(tmp_path, text, name) == []
    assert run_check_dtb(tmp_path, text, name) == []


def test_qualcomm_power_controller_is_found(tmp_path):
    dts = """/dts-v1/; / { compatible = "qcom,sm8250";
    rpmhpd: power-controller { compatible = "qcom,sm8250-rpmhpd"; #power-domain-cells = <1>; }; };"""
    assert "QC-001" not in [e["code"] for e in run_check(tmp_path, dts, "sm8250.dts")]


# ── data ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("soc", gen_rockchip_data.SOCS)
def test_generated_data_is_current(soc, tree):
    text = (ROOT / "socc/data/soc/rockchip" / f"{soc}.yaml").read_text(encoding="utf-8")
    assert gen_rockchip_data.splice(text, gen_rockchip_data.generate(tree, soc)) == text


def test_rk3588_addresses():
    import yaml
    data = yaml.safe_load((ROOT / "socc/data/soc/rockchip/rk3588.yaml").read_text(encoding="utf-8"))
    assert [c["base"] for c in data["clock_providers"]] == [0xFD7C0000]
    assert [b["base"] for b in data["gpio_banks"]] == [
        0xFD8A0000, 0xFEC20000, 0xFEC30000, 0xFEC40000, 0xFEC50000]


def test_soc_data_has_one_copy():
    assert not (ROOT / "data/soc").exists()


def test_bootstrap_does_not_replace_existing_data(tree):
    from socc.commands.core import bootstrap
    path = ROOT / "socc/data/soc/rockchip/rk3588.yaml"
    before = path.read_bytes()
    result = cli_runner().invoke(
        bootstrap, ["--from-mainline", str(tree / DTS_DIR), "--soc", "rk3588"])
    assert result.exit_code == 1 and "already exists" in result.stderr
    assert path.read_bytes() == before


# ── parser: constructs mainline boards rely on ───────────────────────────────

def root_of(dts):
    tree = parse_dts("/dts-v1/;\n" + dts)
    assert len(tree["children"]) == 1
    return tree["children"][0]


def test_same_named_nodes_are_merged():
    root = root_of("/ { a: a { s { x = <1>; y = <1>; }; }; };"
                   "&a { s { y = <2>; }; }; / { a { s { z = <3>; }; }; };")
    (node,) = root["children"]
    (child,) = node["children"]
    assert child["properties"] == {"x": [1], "y": [2], "z": [3]}


def test_delete_then_redefine():
    root = root_of("/ { a: a { p = <1>; s { x = <1>; }; }; };"
                   "&a { /delete-property/ p; p = <2>; /delete-node/ s; s { y = <2>; }; };")
    node = root["children"][0]
    assert node["properties"] == {"p": [2]}
    assert node["children"][0]["properties"] == {"y": [2]}


def test_top_level_delete_node():
    assert root_of("/ { a { b: b { }; }; }; /delete-node/ &b;")["children"][0]["children"] == []


def test_every_label_of_a_node_resolves():
    dts = "/dts-v1/; / { one: two: reg@1 { x = <1>; }; }; &one { y = <2>; }; &{/reg@1} { z = <3>; };"
    model = dts_to_soc(parse_dts(dts))
    assert model.resolve("&one") is model.resolve("&two") is model.resolve("&{/reg@1}")
    assert model.resolve("&one").properties == {"x": [1], "y": [2], "z": [3]}


def test_literals_and_names():
    root = root_of("/ { hz = /bits/ 64 <1200000000>; v = <((5000 / 50) & 0xff) 010 1U>;"
                   " 4g-lte-pwren { }; 10 { }; };")
    assert root["properties"] == {"hz": [1200000000], "v": [100, 8, 1]}
    assert [c["name"] for c in root["children"]] == ["4g-lte-pwren", "10"]


def test_cache_key_follows_sources():
    from socc import cache
    package = Path(cache.__file__).parent
    before = cache._code_fingerprint.__wrapped__()
    probe = package / "data" / "soc" / "_fingerprint_probe.yaml"
    probe.write_text("x: 1\n")
    try:
        assert cache._code_fingerprint.__wrapped__() != before
    finally:
        probe.unlink()


def test_string_list_written_by_dtc_1_7_0():
    """dtc 1.7.0 (Ubuntu 24.04) decompiles string lists to one "a\\0b" string."""
    new = dts_to_soc(parse_dts('/dts-v1/; / { compatible = "radxa,rock-5b", "rockchip,rk3588"; };'), "rk3588")
    old = dts_to_soc(parse_dts('/dts-v1/; / { compatible = "radxa,rock-5b\\0rockchip,rk3588"; };'), "rk3588")
    assert old.nodes["/"].properties["compatible"] == new.nodes["/"].properties["compatible"]
