"""``socc check`` against all mainline Allwinner, Amlogic, i.MX 8M Plus and
Qualcomm boards whose SoC has a data file.

Needs git (network on first use; see scripts/mainline_tree.py), dtc, and clang
or gcc.  A missing prerequisite is a failure, not a skip.
"""

import fnmatch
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

import gen_soc_data  # noqa: E402
import mainline_tree  # noqa: E402
from mainline_tree import ensure_tree, preprocess  # noqa: E402
from socc.commands.core import check  # noqa: E402

# SoC -> (number of boards, SoC names they are detected as)
EXPECTED_BOARDS = {
    "allwinner/a527": (4, {"sun55i-a527", "sun55i-a523"}),
    "allwinner/a64": (19, {"sun50i-a64"}),
    "allwinner/h3": (26, {"sun8i-h3", "sun8i-h2-plus"}),
    "allwinner/h6": (9, {"sun50i-h6"}),
    "allwinner/h616": (15, {"sun50i-h616"}),
    "amlogic/g12a": (5, {"meson-g12a"}),
    "amlogic/g12b": (18, {"meson-g12b"}),
    "amlogic/gxbb": (11, {"meson-gxbb"}),
    "amlogic/gxl": (21, {"meson-gxl"}),
    "amlogic/sm1": (12, {"meson-sm1"}),
    "nxp/imx8mp": (66, {"imx8mp"}),
    "qualcomm/qcs6490": (9, {"qcs6490"}),
    "qualcomm/sc7180": (50, {"sc7180"}),
    "qualcomm/sdm845": (19, {"sdm845"}),
    "qualcomm/sm8250": (10, {"sm8250"}),
}

# Mistakes in the mainline sources themselves: (boards, code, words of the message).
# A unit address must equal the first reg address (DT specification 2.2.1).
GENUINE = [
    # meson-gx.dtsi: scp-sram@0 { reg = <0x13000 0x400>; }, scp-sram@200 { reg = <0x13400 0x400>; }
    ("meson-gx[bl]*", "MM-006", "'scp-sram@0'"),
    ("meson-gx[bl]*", "MM-006", "'scp-sram@200'"),
    # &sn, &eth_mac and &bid get a new reg but keep the names from meson-gx.dtsi
    ("meson-gxl-s905w-jethome-jethub-j80.dts", "MM-006", "'sn@14'"),
    ("meson-gxl-s905w-jethome-jethub-j80.dts", "MM-006", "'eth-mac@34'"),
    ("meson-gxl-s905w-jethome-jethub-j80.dts", "MM-006", "'bid@46'"),
    # &i2c0 { status = "okay"; } without pins, unlike i2c1, i2c2 and i2c3
    ("meson-g12b-bananapi-cm4-mnt-reform2.dts", "PIN-301", "i2c@1f000"),
    # ethernet-phy@1 { reg = <7>; } and, on orangepi-plus, { reg = <0>; }
    ("sun50i-a64-nanopi-a64.dts", "MM-006", "'ethernet-phy@1'"),
    ("sun8i-h3-nanopi-m1-plus.dts", "MM-006", "'ethernet-phy@1'"),
    ("sun8i-h3-orangepi-plus.dts", "MM-006", "'ethernet-phy@1'"),
    # &uart0 { status = "okay"; } without uart0_ph_pins, which other H616 boards set
    ("sun50i-h618-longanpi-3h.dts", "PIN-301", "serial@5000000"),
    # imx8mp-venice-gw702x.dtsi: fan-controller@0 { reg = <0x0a>; }
    ("imx8mp-venice-gw7[1235]xx-2x.dts", "MM-006", "'fan-controller@0'"),
    ("imx8mp-venice-gw82xx-2x.dts", "MM-006", "'fan-controller@0'"),
    # imx8mp-hummingboard-pulse-common.dtsi: &uart3 { status = "okay"; } without pins,
    # which imx8mp-hummingboard-iiot.dts sets
    ("imx8mp-hummingboard-mate.dts", "PIN-301", "serial@30880000"),
    ("imx8mp-hummingboard-p*.dts", "PIN-301", "serial@30880000"),
    ("imx8mp-hummingboard-ripple.dts", "PIN-301", "serial@30880000"),
    # kodiak.dtsi: xbl-uefi-res@80880000 { reg = <0x0 0x80884000 0x0 0x10000>; }
    ("qc[ms]6490-*", "MM-006", "'xbl-uefi-res@80880000'"),
    # qcm6490-particle-tachyon.dts moves four regions and keeps their old names
    ("qcm6490-particle-tachyon.dts", "MM-006", "'adsp@86100000'"),
    ("qcm6490-particle-tachyon.dts", "MM-006", "'cdsp@88900000'"),
    ("qcm6490-particle-tachyon.dts", "MM-006", "'ipa-fw@8b300000'"),
    ("qcm6490-particle-tachyon.dts", "MM-006", "'ipa-gsi@8b310000'"),
    # sm8250-xiaomi-pipa.dts: xbl-aop@80700000 { reg = <0x0 0x80600000 ...>; }
    ("sm8250-xiaomi-pipa.dts", "MM-006", "'xbl-aop@80700000'"),
]
# pm7250b.dtsi: channel@2 { reg = <ADC5_CHG_TEMP>; } (6), on the boards that include it
PM7250B = ("MM-006", "'channel@2'")

BOARDS = [(soc, board.name) for soc in gen_soc_data.SOCS
          for board in gen_soc_data.board_files(ensure_tree(), soc)]


def expected(board, includes_pm7250b):
    rows = [(code, words) for pattern, code, words in GENUINE if fnmatch.fnmatch(board, pattern)]
    return rows + ([PM7250B] if includes_pm7250b else [])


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
        return "pm7250b-thermal" in text, check_source_and_dtb(tmp, name, text)


@pytest.fixture(scope="session")
def results():
    """Check every board once, in parallel."""
    tree = ensure_tree()
    dirs = [gen_soc_data.SOCS[soc].directory for soc, _ in BOARDS]
    names = [name for _, name in BOARDS]
    with ProcessPoolExecutor() as pool:
        return dict(zip(names, pool.map(survey, [tree] * len(names), dirs, names)))


# ── every mainline board ─────────────────────────────────────────────────────

def test_board_list():
    counts = {soc: sum(s == soc for s, _ in BOARDS) for soc in gen_soc_data.SOCS}
    assert counts == {soc: count for soc, (count, _) in EXPECTED_BOARDS.items()}


@pytest.mark.parametrize("soc,board", BOARDS)
def test_mainline_board(soc, board, results):
    includes_pm7250b, runs = results[board]
    for detected, errors in runs:  # source, then compiled
        assert detected in EXPECTED_BOARDS[soc][1]
        left = [(e["code"], e["message"]) for e in errors]
        for code, words in expected(board, includes_pm7250b):
            match = next((e for e in left if e[0] == code and words in e[1]), None)
            assert match, f"{code} {words} is no longer reported"
            left.remove(match)
        assert left == []


# ── injected errors: each is found, for its own reason and nothing else ──────

A64 = "sun50i-a64-pinebook.dts"
H616 = "sun50i-h616-orangepi-zero2.dts"
G12A = "meson-g12a-sei510.dts"
G12B = "meson-g12b-odroid-n2.dts"
IMX = "imx8mp-evk.dts"
SC7180 = "sc7180-idp.dts"
SM8250 = "sm8250-hdk.dts"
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
    (SC7180, "&rpmhpd { /delete-property/ #power-domain-cells; };", ["QC-003", "QC-003"], ["'cx'"]),
    (SC7180, OTHER % "gcc", ["QC-101"], ["No Qualcomm GCC"]),
    (SC7180, OTHER % "tlmm", ["QC-201"], ["No Qualcomm TLMM"]),
    (SC7180, "&uart8 { /delete-property/ pinctrl-0; };", ["PIN-301"], ["serial@a88000"]),
    (SC7180, '&gmu { power-domain-names = "cx"; };', ["PD-009"], ["gmu@506a000", "2 power-domains but 1"]),
    (SC7180, TRIP % ("cpu0-thermal", "cpu-crit", 'type = "hot";'), ["THM-002"], ["cpu0-thermal"]),
    (SM8250, TRIP % ("cpu0-thermal", "cpu-crit", "temperature = <125000>;"), ["THM-001"],
     ["cpu0-thermal", "125°C", "above 110°C"]),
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
    (IMX, "/ { can-grp { }; opp-table-qspi { compatible = \"operating-points-v2\"; }; };"),
]


@pytest.fixture(scope="session")
def sources():
    tree = ensure_tree()
    where = {name: gen_soc_data.SOCS[soc].directory for soc, name in BOARDS}
    names = {row[0] for row in INJECTED + VALID}
    return {name: preprocess(tree, tree / where[name] / name) for name in names}


@pytest.mark.parametrize("board,dts,codes,words", INJECTED)
def test_injected_error_is_reported(board, dts, codes, words, sources, results, tmp_path):
    assert [errors for _, errors in results[board][1]] == [[], []]  # clean without it
    for _, errors in check_source_and_dtb(tmp_path, board, f"{sources[board]}\n{dts}\n"):
        assert [e["code"] for e in errors] == codes
        for word in words:
            assert word in errors[0]["message"]


@pytest.mark.parametrize("board,dts", VALID)
def test_valid_change_is_not_reported(board, dts, sources, tmp_path):
    for _, errors in check_source_and_dtb(tmp_path, board, f"{sources[board]}\n{dts}\n"):
        assert errors == []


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
    ("amlogic-s7d-s905x5m-bm202.dts", "unknown"),
    ("s905x-board.dts", "meson-gxl"),
])
def test_soc_name_from_file_name(name, soc):
    from socc.commands._shared import auto_detect_soc
    assert auto_detect_soc(name) == soc


# ── data ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("soc", gen_soc_data.SOCS)
def test_generated_data_is_current(soc):
    text = gen_soc_data.data_file(soc).read_text(encoding="utf-8")
    assert gen_soc_data.splice(text, gen_soc_data.generate(ensure_tree(), soc)) == text


@pytest.mark.parametrize("soc,controller,base", [
    # read off the dtsi by hand, to check the address translation
    ("allwinner/a527", "r_pio", 0x07022000),
    ("amlogic/gxbb", "gpio", 0xC88344B0),  # periphs c8834000 + bank@4b0
    ("amlogic/g12a", "gpio", 0xFF634440),  # apb ff600000 + 34400 + bank@40
    ("nxp/imx8mp", "gpio5", 0x30240000),
    ("qualcomm/sm8250", "tlmm", 0x0F100000),
])
def test_pin_controller_address(soc, controller, base):
    data = yaml.safe_load(gen_soc_data.data_file(soc).read_text(encoding="utf-8"))
    assert {c["name"]: c["base"] for c in data["pin_controllers"]}[controller] == base


def test_files_without_mainline_source_say_so():
    covered = {*gen_soc_data.SOCS, *gen_soc_data.UNVERIFIED}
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
