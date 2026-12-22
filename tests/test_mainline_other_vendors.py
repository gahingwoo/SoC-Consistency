"""``socc check`` against all mainline Allwinner, Amlogic, i.MX and Qualcomm
boards whose SoC has a data file.

Needs git (network on first use; see scripts/mainline_tree.py), dtc, and clang
or gcc.  A missing prerequisite is a failure, not a skip.
"""

import inspect
import json
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_expected  # noqa: E402
import gen_soc_data  # noqa: E402
import mainline_tree  # noqa: E402
from mainline_tree import ensure_tree, preprocess  # noqa: E402
from socc.commands._shared import detect_soc_from_model  # noqa: E402
from socc.commands.core import check  # noqa: E402

# SoC -> SoC names its boards are detected as
DETECTED_AS = {
    "allwinner/a527": {"sun55i-a527", "sun55i-a523"},
    "allwinner/a64": {"sun50i-a64"},
    "allwinner/d1": {"sun20i-d1"},
    "allwinner/h5": {"sun50i-h5"},
    "allwinner/h3": {"sun8i-h3", "sun8i-h2-plus"},
    "allwinner/h6": {"sun50i-h6"},
    "allwinner/h616": {"sun50i-h616"},
    "amlogic/a1": {"amlogic-a1"},
    "amlogic/a4": {"amlogic-a4"},
    "amlogic/a5": {"amlogic-a5"},
    "amlogic/axg": {"meson-axg"},
    "amlogic/c3": {"amlogic-c3"},
    "amlogic/g12a": {"meson-g12a"},
    "amlogic/g12b": {"meson-g12b"},
    "amlogic/gxbb": {"meson-gxbb"},
    "amlogic/gxl": {"meson-gxl"},
    "amlogic/gxm": {"meson-gxm"},
    "amlogic/s4": {"amlogic-s4"},
    "amlogic/sm1": {"meson-sm1"},
    "amlogic/t7": {"amlogic-t7"},
    "nxp/imx8mm": {"imx8mm"},
    "nxp/imx8mn": {"imx8mn"},
    "nxp/imx8mp": {"imx8mp"},
    "nxp/imx8mq": {"imx8mq"},
    "nxp/imx8ulp": {"imx8ulp"},
    "nxp/imx93": {"imx93"},
    "nxp/imx95": {"imx95"},
    "qualcomm/msm8996": {"msm8996"},
    "qualcomm/msm8998": {"msm8998"},
    "qualcomm/qcs6490": {"qcs6490"},
    "qualcomm/qcs9100": {"qcs9100"},
    "qualcomm/sc7180": {"sc7180"},
    "qualcomm/sc7280": {"sc7280"},
    "qualcomm/sc8280xp": {"sc8280xp"},
    "qualcomm/sdm845": {"sdm845"},
    "qualcomm/sm8150": {"sm8150"},
    "qualcomm/sm8250": {"sm8250"},
    "qualcomm/sm8350": {"sm8350"},
    "qualcomm/sm8450": {"sm8450"},
}

# Every finding on every board, from scripts/gen_expected.py.  The reasons are in
# scripts/reviewed_findings.py.
EXPECTED = json.loads((ROOT / "tests" / "mainline_expected.json").read_text(encoding="utf-8"))

BOARDS = [(soc, board.name) for soc in gen_soc_data.SOCS
          for board in gen_soc_data.board_files(ensure_tree(), soc)]


def expected_errors(board):
    return [row.split(" ")[1:] for row in EXPECTED["check"].get(board, []) if row.startswith("error ")]


def run_check(path, *options):
    """Run the real command; return (detected SoC, error findings)."""
    # click before 8.2 keeps stderr apart only on request
    split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
    result = CliRunner(**split).invoke(
        check, [str(path), "--no-cache", "--format", "json", *options])
    assert "raised an exception" not in result.stderr, result.stderr
    errors = [v for v in json.loads(result.stdout)["violations"] if v["severity"] == "error"]
    assert result.exit_code == (3 if errors else 0)
    return re.search(r"\(SoC: (\S+)\)", result.stderr).group(1), errors


def check_source_and_dtb(directory, name, text):
    dts = Path(directory) / name
    dts.write_text(text)
    dtb = dts.with_suffix(".dtb")
    subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
    return run_check(dts), run_check(dtb, "--preprocess")


def survey(tree, directory, name):
    text = preprocess(tree, tree / directory / name)
    with tempfile.TemporaryDirectory() as tmp:
        return check_source_and_dtb(tmp, name, text)


@pytest.fixture(scope="session")
def pool():
    with ProcessPoolExecutor() as executor:
        yield executor


@pytest.fixture(scope="session")
def results(pool):
    """Check every board once, in parallel."""
    tree = ensure_tree()
    dirs = [gen_soc_data.SOCS[soc].directory for soc, _ in BOARDS]
    names = [name for _, name in BOARDS]
    return dict(zip(names, pool.map(survey, [tree] * len(names), dirs, names)))


# ── every mainline board ─────────────────────────────────────────────────────

def test_board_list():
    assert EXPECTED["commit"] == mainline_tree.MAINLINE_COMMIT, "run scripts/gen_expected.py"
    boards = {soc: [board for s, board in BOARDS if s == soc] for soc in gen_soc_data.SOCS}
    assert set(EXPECTED["boards"]) == {"rockchip", *gen_soc_data.ALL_SOCS}
    assert {soc: EXPECTED["boards"][soc] for soc in boards} == boards
    assert set(boards) == set(DETECTED_AS)


def test_unreviewed_findings_are_listed():
    """Listed, not forbidden: the monthly update of the pin finds new boards."""
    rows = [(kind, board, row) for kind in ("check", "analyze")
            for board, found in EXPECTED[kind].items() for row in found]
    assert EXPECTED["check_dtb"] == EXPECTED["analyze_dtb"] == {}
    assert EXPECTED["unreviewed"] == [
        f"{board}: {row}" for kind, board, row in rows if not gen_expected.is_reviewed(kind, board, row)]


@pytest.mark.parametrize("soc,board", BOARDS)
def test_mainline_board(soc, board, results):
    for detected, errors in results[board]:  # source, then compiled
        assert detected in DETECTED_AS[soc]
        assert sorted([e["code"], e["location"]] for e in errors) == sorted(expected_errors(board))


# ── injected errors: each is found, for its own reason and nothing else ──────

A64 = "sun50i-a64-pinebook.dts"
H616 = "sun50i-h616-orangepi-zero2.dts"
G12A = "meson-g12a-sei510.dts"
G12B = "meson-g12b-odroid-n2.dts"
IMX = "imx8mp-evk.dts"
SC7180 = "sc7180-idp.dts"
SM8250 = "sm8250-hdk.dts"
H5 = "sun50i-h5-nanopi-neo2.dts"
D1 = "sun20i-d1-nezha.dts"
AXG = "meson-axg-s400.dts"
T7 = "amlogic-t7-a311d2-an400.dts"
MQ = "imx8mq-evk.dts"
MM = "imx8mm-evk.dts"
ULP = "imx8ulp-evk.dts"
IMX93 = "imx93-11x11-evk.dts"
IMX95 = "imx95-19x19-evk.dts"
MSM8996 = "apq8096-db820c.dts"
MSM8998 = "msm8998-mtp.dts"
SM8150 = "sm8150-hdk.dts"
SM8450 = "sm8450-hdk.dts"
SC7280 = "sc7280-idp.dts"
QCS9100 = "qcs9100-ride.dts"
OTHER = '&%s { compatible = "a,b"; };'
TRIP = "/ { thermal-zones { %s { trips { %s { %s }; }; }; }; };"

INJECTED = [
    # board, DTS, codes, words of the first message
    (A64, "&uart0 { /delete-property/ clocks; };", ["AW-101"], ["'serial@1c28000'", "no clock"]),
    (A64, OTHER % "pio", ["AW-201"], ["No 'pio'"]),
    (A64, "&mmc0 { vmmc-supply = <&uart0>; };", ["AW-001"],
     ["'mmc@1c0f000'", "vmmc-supply", "/soc/serial@1c28000, not a regulator"]),
    (A64, "&reg_eldo1 { regulator-max-microvolt = <5000000>; };", ["AW-202", "AW-202"],
     ["5.00 V", "3.30 V", "mainline sun50i-a64"]),
    (A64, TRIP % ("cpu0-thermal", "cpu-crit", "temperature = <130000>;"), ["THM-001"],
     ["cpu0-thermal", "130°C", "above 110°C"]),
    (A64, "&uart0 { /delete-property/ pinctrl-0; };", ["PIN-301"], ["serial@1c28000"]),
    (H616, OTHER % "pio", ["AW-201"], ["No 'pio'"]),
    (H616, "&uart0 { /delete-property/ clocks; };", ["AW-101"], ["'serial@5000000'"]),
    (G12A, "&uart_AO { /delete-property/ clocks; };", ["ML-101"], ["'serial@3000'", "no clock"]),
    # the clock of the enclosing usb@ffe09000 is the only one usb@ff500000 has
    (G12A, "&usb { /delete-property/ clocks; };", ["ML-101", "ML-101"], ["'usb@ffe09000'"]),
    (G12A, OTHER % "periphs_pinctrl", ["ML-201"], ["periphs-pinctrl"]),
    (G12A, OTHER % "ao_pinctrl", ["ML-201"], ["aobus-pinctrl"]),
    (G12A, "&i2c3 { /delete-property/ pinctrl-0; };", ["PIN-301"], ["i2c@1c000"]),
    (G12A, TRIP % ("cpu-thermal", "cpu-critical", 'type = "passive";'), ["THM-002"], ["cpu-thermal"]),
    (G12B, "&uart_AO { reg = <0x0 0x4000 0x0 0x18>; };", ["MM-006"], ["'serial@3000'", "0x00004000"]),
    (IMX, OTHER % "clk", ["IMX-101"], ["No i.MX CCM"]),
    (IMX, OTHER % "iomuxc", ["IMX-301"], ["No IOMUXC"]),
    (IMX, "&i2c1 { /delete-property/ pinctrl-0; };", ["PIN-301"], ["i2c@30a20000"]),
    (IMX, "&flexcan1 { /delete-property/ pinctrl-0; status = \"okay\"; };", ["PIN-301"], ["can@308c0000"]),
    (IMX, '&isp_0 { power-domain-names = "isp"; };', ["PD-009"],
     ["isp@32e10000", "2 power-domains but 1 power-domain-names"]),
    (IMX, TRIP % ("cpu-thermal", "trip1", "temperature = <106000>;"), ["THM-001"], ["106°C", "above 105°C"]),
    (SC7180, OTHER % "rpmhpd", ["QC-001", "QC-003", "QC-003"], ["No RPMh/RPMPD"]),
    (SC7180, OTHER % "gcc", ["QC-101"], ["No Qualcomm GCC"]),
    (SC7180, OTHER % "tlmm", ["QC-201"], ["No Qualcomm TLMM"]),
    (SC7180, "&uart8 { /delete-property/ pinctrl-0; };", ["PIN-301"], ["serial@a88000"]),
    (SC7180, '&gmu { power-domain-names = "cx"; };', ["PD-009"], ["gmu@506a000", "2 power-domains but 1"]),
    (SC7180, TRIP % ("cpu0-thermal", "cpu-crit", 'type = "hot";'), ["THM-002"], ["cpu0-thermal"]),
    (SM8250, TRIP % ("cpu0-thermal", "cpu-crit", "temperature = <125000>;"), ["THM-001"],
     ["cpu0-thermal", "125°C", "above 110°C"]),
    (H5, OTHER % "pio", ["AW-201"], ["No 'pio'"]),
    (H5, "&uart0 { /delete-property/ clocks; };", ["AW-101"], ["'serial@1c28000'"]),
    (D1, OTHER % "pio", ["AW-201"], ["No 'pio'"]),
    (D1, "&mmc0 { vmmc-supply = <&uart0>; };", ["AW-001"], ["/soc/serial@2500000, not a regulator"]),
    (D1, "/ { v5: v5 { compatible = \"regulator-fixed\"; regulator-name = \"v5\"; "
         "regulator-max-microvolt = <5000000>; }; }; &pio { vcc-pg-supply = <&v5>; };", ["AW-202"],
     ["bank PG", "5.00 V", "3.30 V", "mainline sun20i-d1"]),
    (AXG, OTHER % "pinctrl_aobus", ["ML-201"], ["aobus-pinctrl"]),
    (AXG, "&uart_AO { /delete-property/ clocks; };", ["ML-101"], ["'serial@3000'"]),
    (T7, OTHER % "periphs_pinctrl", ["ML-201"], ["amlogic,*pinctrl"]),
    # only uart_a, the console, has no pins on any T7 board
    (T7, "&{/soc/bus@fe000000} { x: serial@7a000 { compatible = \"amlogic,t7-uart\"; "
         "reg = <0x0 0x7a000 0x0 0x18>; clocks = <&xtal>; }; };", ["PIN-301"], ["serial@7a000"]),
    (MM, OTHER % "clk", ["IMX-101"], ["No i.MX CCM"]),
    (MM, TRIP % ("cpu-thermal", "trip1", "temperature = <116000>;"), ["THM-001"], ["116°C", "above 115°C"]),
    (MQ, OTHER % "iomuxc", ["IMX-301"], ["No IOMUXC"]),
    (MQ, OTHER % "clk", ["IMX-101"], ["No i.MX CCM"]),
    (ULP, OTHER % "iomuxc1", ["IMX-301"], ["No IOMUXC"]),
    (IMX93, OTHER % "clk", ["IMX-101"], ["No i.MX CCM"]),
    # clocks and pins behind SCMI: each protocol counts for itself
    (IMX95, "&scmi_clk { status = \"disabled\"; };", ["IMX-101"], ["SCMI clock protocol"]),
    (IMX95, "&scmi_iomuxc { status = \"disabled\"; };", ["IMX-301"], ["SCMI pin control protocol"]),
    (IMX95, "/ { firmware { scmi { status = \"disabled\"; }; }; };", ["IMX-101", "IMX-301", "REF-102"],
     ["No i.MX CCM"]),  # REF-102: the power domains of 12 devices are behind it as well
    (IMX95, TRIP % ("a55-thermal", "trip1", "temperature = <126000>;"), ["THM-001"],
     ["a55-thermal", "126°C", "above 125°C"]),
    (IMX95, "&lpuart1 { /delete-property/ pinctrl-0; };", ["PIN-301"], ["serial@44380000"]),
    (MSM8996, OTHER % "rpmpd", ["QC-001", "QC-003", "QC-003"], ["No RPMh/RPMPD"]),
    (MSM8996, TRIP % ("cpu0-thermal", "cpu-crit", 'type = "passive";'), ["THM-002"], ["cpu0-thermal"]),
    (MSM8996, "&blsp2_uart2 { /delete-property/ pinctrl-0; };", ["PIN-301"], ["serial@75b0000"]),
    (MSM8998, OTHER % "gcc", ["QC-101"], ["No Qualcomm GCC"]),
    (MSM8998, "&blsp1_uart3 { /delete-property/ pinctrl-0; };", ["PIN-301"], ["serial@c171000"]),
    (SM8150, "&uart13 { /delete-property/ pinctrl-0; };", ["PIN-301"], ["serial@c8c000"]),
    # uart2 without pins is fine as long as it is the console
    (SM8150, '/ { chosen { stdout-path = "serial1:115200n8"; }; };', ["PIN-301"], ["serial@a90000"]),
    (SM8450, OTHER % "tlmm", ["QC-201"], ["No Qualcomm TLMM"]),
    (SM8450, TRIP % ("cpu4-top-thermal", "cpu-crit", 'type = "passive";'), ["THM-002"], ["cpu4-top-thermal"]),
    (SM8450, TRIP % ("aoss0-thermal", "reset-mon-cfg", "temperature = <126000>;"), ["THM-001"],
     ["aoss0-thermal", "126°C", "above 125°C"]),
    (SC7280, "&sound { dai-link@25 { reg = <24>; }; };", ["MM-006"], ["'dai-link@25'", "0x00000018"]),
    (QCS9100, OTHER % "rpmhpd", ["QC-001", "QC-003", "QC-003"], ["No RPMh/RPMPD"]),
    (QCS9100, "/ { thermal-zones { new-thermal { thermal-sensors = <&tsens0 1>; trips { t { "
              'temperature = <90000>; hysteresis = <0>; type = "passive"; }; }; }; }; };',
     ["THM-002"], ["new-thermal"]),
    # hexadecimal I2C address written in decimal
    (SM8250, "&qupv3_id_0 { status = \"okay\"; }; &i2c1 { status = \"okay\"; x@50 { reg = <50>; }; };", ["MM-006"], ["'x@50'", "0x00000032"]),
]

VALID = [
    # PC at 3.3 V as on sun50i-h64-remix-mini-pc.dts
    (A64, "&pio { vcc-pc-supply = <&reg_dcdc1>; };"),
    (A64, "&uart0 { status = \"disabled\"; /delete-property/ clocks; /delete-property/ pinctrl-0; };"),
    (A64, "/ { usb9-vbus { compatible = \"regulator-fixed\"; regulator-name = \"v\"; }; };"),
    # board thermistor and PMIC sensors have their own limits
    (SC7180, TRIP % ("pm6150-thermal", "x", 'temperature = <155000>; type = "hot"; hysteresis = <0>;')),
    # trips that only notify
    (SC7180, "/ { thermal-zones { n-thermal { thermal-sensors = <&tsens0 1>; trips { t { "
             'temperature = <90000>; hysteresis = <0>; type = "hot"; }; }; }; }; };'),
    # VDD_ARM comes from a regulator of any name, from firmware, or is unknown
    (IMX95, "/ { regulators { BUCK1 { regulator-name = \"VDD_SOC\"; "
            "regulator-min-microvolt = <850000>; regulator-max-microvolt = <850000>; }; }; };"),
    (MQ, "&A53_0 { /delete-property/ cpu-supply; };"),
    # sensor 2 is the PF09 PMIC
    (IMX95, TRIP % ("pf09-thermal", "trip1", "temperature = <160000>;")),
    (SM8450, TRIP % ("aoss0-thermal", "reset-mon-cfg", "temperature = <120000>;")),
    (D1, "&pio { vcc-pb-supply = <&reg_ldoa>; };"),
    (SC7280, "&sound { dai-link@30 { reg = <30>; }; };"),
    (IMX, "/ { can-grp { }; opp-table-qspi { compatible = \"operating-points-v2\"; }; };"),
]


@pytest.fixture(scope="session")
def sources():
    tree = ensure_tree()
    where = {name: gen_soc_data.SOCS[soc].directory for soc, name in BOARDS}
    names = {row[0] for row in INJECTED + VALID}
    return {name: preprocess(tree, tree / where[name] / name) for name in names}


def check_changed(board, text):
    with tempfile.TemporaryDirectory() as tmp:
        return check_source_and_dtb(tmp, board, text)


@pytest.fixture(scope="session")
def new_errors(pool, sources, results):
    """{(board, DTS): errors that the unchanged board, see mainline_expected.json, does not have}."""
    cases = [row[:2] for row in INJECTED + VALID]
    texts = [f"{sources[board]}\n{dts}\n" for board, dts in cases]
    changed = {}
    for case, runs in zip(cases, pool.map(check_changed, [board for board, _ in cases], texts)):
        before = {(e["code"], e["location"]) for _, errors in results[case[0]] for e in errors}
        changed[case] = [[e for e in errors if (e["code"], e["location"]) not in before]
                         for _, errors in runs]
    return changed


@pytest.mark.parametrize("board,dts,codes,words", INJECTED)
def test_injected_error_is_reported(board, dts, codes, words, new_errors):
    for errors in new_errors[board, dts]:  # source, then compiled
        assert [e["code"] for e in errors] == codes
        for word in words:
            assert word in errors[0]["message"]


@pytest.mark.parametrize("board,dts", VALID)
def test_valid_change_is_not_reported(board, dts, new_errors):
    assert new_errors[board, dts] == [[], []]


def test_power_domain_provider_without_cells(sources, tmp_path):
    """Every consumer loses its domain as well (PD-010)."""
    text = sources[SC7180] + "\n&rpmhpd { /delete-property/ #power-domain-cells; };\n"
    for _, errors in check_source_and_dtb(tmp_path, SC7180, text):
        codes = [e["code"] for e in errors]
        assert codes.count("QC-003") == 2 and set(codes) == {"QC-003", "PD-010"}


def test_undefined_supply_is_reported(sources, tmp_path):
    """dtc rejects an undefined label, so only the source can be checked."""
    dts = tmp_path / A64
    dts.write_text(sources[A64] + "\n&mmc0 { vmmc-supply = <&no_such_reg>; };\n")
    _, errors = run_check(dts)
    assert [e["code"] for e in errors] == ["AW-001"]
    assert "'no_such_reg', which is not declared" in errors[0]["message"]


def test_missing_core_rail_is_reported(sources, tmp_path):
    """No cpu-supply and no regulator named after VDD_ARM."""
    text = re.sub(r"cpu-supply = <[^>]*>;", "", sources[IMX])
    text = re.sub(r"\bBUCK2\b", "OTHER", text).replace("buck2", "other")
    for _, errors in check_source_and_dtb(tmp_path, IMX, text):
        assert [e["code"] for e in errors] == ["IMX-202"]
        assert "'vdd_arm'" in errors[0]["message"]


@pytest.mark.parametrize("name,soc", [
    ("meson-sm1-s905d3-libretech-cc.dts", "meson-sm1"),
    ("sun50i-h64-remix-mini-pc.dts", "sun50i-a64"),
    ("sun50i-h700-anbernic-rg35xx-h.dts", "sun50i-h616"),
    ("sun55i-h728-x96qpro+.dts", "sun55i-a523"),
    ("qcm6490-idp.dts", "qcs6490"),
    ("amlogic-a5-a113x2-av400.dts", "amlogic-a5"),
    ("amlogic-s7d-s905x5m-bm202.dts", "amlogic-s7d"),
    ("s905x-board.dts", "meson-gxl"),
    ("sun50i-h5-libretech-all-h3-cc.dts", "sun50i-h5"),
    ("sun8i-h2-plus-libretech-all-h3-cc.dts", "sun8i-h2-plus"),
    ("imx952-evk.dts", "imx952"),
    ("mt7986a-bananapi-bpi-r3.dts", "mt7986a"),
    ("k3-am625-sk.dts", "am625"),
    ("fsl-ls1028a-rdb.dts", "ls1028a"),
    ("imx8dxp-tqma8xdp-mba8xx.dts", "imx8qxp"),
    ("tegra234-p3737-0000+p3701-0000.dts", "tegra234"),
    ("bcm2712-d-rpi-5-b.dts", "bcm2712"),
    ("r8a779g0-white-hawk.dts", "unknown"),
    ("board1-rev2.dts", "unknown"),
    ("lemans-evk-camera.dtso", "qcs9100"),
    ("sa8155p-adp.dts", "sm8150"),
])
def test_soc_name_from_file_name(name, soc):
    from socc.commands._shared import auto_detect_soc
    assert auto_detect_soc(name) == soc


def detect_by_compatible(tree, soc):
    board = gen_soc_data.board_files(tree, soc)[0]
    return detect_soc_from_model(gen_soc_data.load(tree, board, "unknown"))


def test_soc_is_detected_without_the_file_name(pool):
    """Only the root compatible tells the SoC."""
    socs = list(gen_soc_data.SOCS)
    detected = dict(zip(socs, pool.map(detect_by_compatible, [ensure_tree()] * len(socs), socs)))
    assert {soc: name for soc, name in detected.items() if name not in DETECTED_AS[soc]} == {}


def test_overlay_that_extends_a_thermal_zone(tmp_path):
    """Sensor and critical trip are in the base tree."""
    tree = ensure_tree()
    source = tree / gen_soc_data.FREESCALE / "imx93-phyboard-nash-pwm-fan.dtso"
    for detected, errors in check_source_and_dtb(tmp_path, source.name, preprocess(tree, source)):
        assert (detected, errors) == ("imx93", [])


# ── data ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("soc", gen_soc_data.SOCS)
def test_generated_data_is_current(soc, pool):
    text = gen_soc_data.data_file(soc).read_text(encoding="utf-8")
    assert gen_soc_data.splice(text, gen_soc_data.generate(ensure_tree(), soc, pool)) == text


@pytest.mark.parametrize("soc,controller,base", [
    # read off the dtsi by hand, to check the address translation
    ("allwinner/a527", "r_pio", 0x07022000),
    ("amlogic/gxbb", "gpio", 0xC88344B0),  # periphs c8834000 + bank@4b0
    ("amlogic/g12a", "gpio", 0xFF634440),  # apb ff600000 + 34400 + bank@40
    ("amlogic/a4", "gpioao", 0xFE08E704),  # apb4 fe000000 + 8e700 + gpio@4
    ("nxp/imx8mp", "gpio5", 0x30240000),
    ("nxp/imx95", "gpio1", 0x47400000),
    ("allwinner/d1", "pio", 0x02000000),
    ("qualcomm/msm8996", "tlmm", 0x01010000),
    ("qualcomm/sm8250", "tlmm", 0x0F100000),
])
def test_pin_controller_address(soc, controller, base):
    data = yaml.safe_load(gen_soc_data.data_file(soc).read_text(encoding="utf-8"))
    assert {c["name"]: c["base"] for c in data["pin_controllers"]}[controller] == base


def test_files_without_mainline_source_say_so():
    covered = {*gen_soc_data.ALL_SOCS, *gen_soc_data.UNVERIFIED}
    data = ROOT / "socc" / "data" / "soc"
    files = {p.relative_to(data).with_suffix("").as_posix() for p in data.glob("*/*.yaml")}
    assert {f for f in files - covered
            if not f.startswith("rockchip/")} == {f"allwinner/axp{n}" for n in (223, 717, 803)}
    for soc in gen_soc_data.UNVERIFIED:
        assert gen_soc_data.data_file(soc).read_text(encoding="utf-8").startswith("# UNVERIFIED")


# ── mainline checkout ────────────────────────────────────────────────────────

def test_old_checkout_is_neither_reused_nor_changed(tmp_path, monkeypatch):
    """A checkout made for a shorter path list lacks files."""
    monkeypatch.setattr(mainline_tree.Path, "home", lambda: tmp_path)
    monkeypatch.delenv("SOCC_LINUX_TREE", raising=False)
    old = tmp_path / ".cache" / "socc-mainline" / mainline_tree.MAINLINE_COMMIT
    old.mkdir(parents=True)
    (old / "marker").write_text("x")
    current = mainline_tree.cache_dir()
    monkeypatch.setattr(mainline_tree, "SPARSE_PATHS", mainline_tree.SPARSE_PATHS[:1])
    assert len({old, current, mainline_tree.cache_dir()}) == 3

    def lost_race(cwd, *args):  # another process finishes while this one fetches
        if args[0] == "checkout":
            mainline_tree.cache_dir().mkdir()
            (mainline_tree.cache_dir() / "theirs").write_text("x")
        return ""
    monkeypatch.setattr(mainline_tree, "_git", lost_race)
    tree = mainline_tree.ensure_tree()
    assert (tree / "theirs").exists()
    assert sorted(p.name for p in old.parent.iterdir()) == sorted([old.name, tree.name])
    assert [p.name for p in old.iterdir()] == ["marker"]


def test_incomplete_override_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("SOCC_LINUX_TREE", str(tmp_path))
    monkeypatch.setattr(mainline_tree, "_git", lambda *a: mainline_tree.MAINLINE_COMMIT)
    with pytest.raises(RuntimeError, match="lacks arch/|lacks /arch/"):
        mainline_tree.ensure_tree()
