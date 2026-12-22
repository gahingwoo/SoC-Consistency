"""``socc analyze deps/bounds/gc``, ``fix``, ``autofix``, ``diff``, ``smart-diff``,
``explain``, ``bootstrap``, ``decompile`` and ``install-hook`` on mainline boards.

Needs git (network on first use; see scripts/mainline_tree.py), dtc, and clang
or gcc.  A missing prerequisite is a failure, not a skip.
"""

import inspect
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_soc_data  # noqa: E402
from mainline_tree import DTS_DIR, MAINLINE_COMMIT, board_files, ensure_tree, preprocess  # noqa: E402
from socc.bounds import check_bounds  # noqa: E402
from socc.cli import cli  # noqa: E402
from socc.commands._shared import load_board  # noqa: E402
from socc.depgraph import check_deps  # noqa: E402
from socc.gc import run_gc  # noqa: E402

TREE = ensure_tree()
RK = [b for b in board_files(TREE)]
OTHER_RK = [TREE / DTS_DIR / f"{name}.dts" for name in (
    "rk3399-rockpro64", "rk3399-gru-kevin", "rk3328-rock64", "rk3308-rock-pi-s",
    "rk3568-rock-3a", "rk3566-pinetab2-v2.0", "rk3528-radxa-e20c", "px30-evb",
    "rk3368-orion-r68-meta", "rk3562-evb2-v10")]
VENDORS = [b for soc in gen_soc_data.SOCS for b in gen_soc_data.board_files(TREE, soc)[:1]]
ROCK5B = TREE / DTS_DIR / "rk3588-rock-5b.dts"
IMX8MM = TREE / "arch/arm64/boot/dts/freescale/imx8mm-evk.dts"
SDM845 = TREE / "arch/arm64/boot/dts/qcom/sdm845-db845c.dts"


def run(*args, code=0):
    """Run socc and return stdout; stderr is part of it before click 8.2."""
    runner = (CliRunner(mix_stderr=False)
              if "mix_stderr" in inspect.signature(CliRunner).parameters else CliRunner())
    result = runner.invoke(cli, [str(a) for a in args])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == code, result.output + result.stderr
    return result.stdout if code == 0 else result.stdout + result.stderr


def write(path, source, extra=""):
    path.write_text(preprocess(TREE, source) + extra, encoding="utf-8")
    return path


def compile_dts(dts, dtb=None):
    dtb = dtb or dts.with_suffix(".dtb")
    subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
    return dtb


@pytest.fixture(scope="session")
def rock5b(tmp_path_factory):
    return write(tmp_path_factory.mktemp("rock5b") / ROCK5B.name, ROCK5B)


@pytest.fixture(scope="session")
def rock5b_dtb(rock5b):
    return compile_dts(rock5b)


# ── mainline boards: no finding, and something was checked ───────────────────

@pytest.mark.parametrize("board", RK + OTHER_RK + VENDORS, ids=lambda b: b.stem)
def test_mainline_board_is_clean(board, tmp_path):
    model = load_board(str(write(tmp_path / board.name, board)))
    deps, bounds, gc = check_deps(model), check_bounds(model), run_gc(model)
    assert [i.description for i in deps.issues] == []
    assert [f"{i.node_path}: {i.description}" for i in bounds.issues] == []
    assert {n.domain for n in deps.nodes} >= {"clock"}
    # A few evaluation boards (e.g. meson-a1-ad401) use no GPIO, DMA or PWM line.
    uses_lines = any(
        prop in ("dmas", "pwms") or prop.endswith(("gpio", "gpios"))
        for node in model.nodes.values() if model.is_enabled(node) for prop in node.properties)
    assert bool(bounds.checked_props or bounds.unchecked) == uses_lines
    for unused in gc.zombie_nodes:
        assert model.nodes[unused.path].properties["status"] == "disabled"


@pytest.mark.parametrize("board", [ROCK5B, VENDORS[0], IMX8MM, SDM845], ids=lambda b: b.stem)
def test_dtb_gives_the_same_result_as_its_source(board, tmp_path):
    dts = write(tmp_path / board.name, board)
    source, binary = load_board(str(dts)), load_board(str(compile_dts(dts)))
    assert binary.name == source.name != "unknown"
    assert ({z.path for z in run_gc(source).zombie_nodes}
            == {z.path for z in run_gc(binary).zombie_nodes})
    assert check_bounds(source).checked_props == check_bounds(binary).checked_props
    assert len(check_deps(source).nodes) == len(check_deps(binary).nodes)
    assert "semantically identical" in run("smart-diff", dts, dts.with_suffix(".dtb"))
    assert "No regressions" in run("diff", dts, dts.with_suffix(".dtb"), "--ci")
    assert "No regressions" in run("diff", dts.with_suffix(".dtb"), dts, "--ci")


@pytest.mark.parametrize("command", ["deps", "bounds", "gc"])
def test_analyze_commands_exit_0_on_a_board(command, rock5b, rock5b_dtb):
    run("analyze", command, rock5b)
    run("analyze", command, rock5b_dtb)


def test_raw_kernel_source_needs_preprocess():
    assert "--preprocess" in run("analyze", "bounds", ROCK5B, code=1)
    report = json.loads(run("analyze", "bounds", ROCK5B, "--format", "json", "--preprocess",
                            "--include", TREE / "include"))
    assert report["issues"] == [] and report["checked_props"] > 10


# ── analyze: injected faults ─────────────────────────────────────────────────

BOUNDS = [
    (ROCK5B, "gpios = <&gpio1 35 0>;", "BND-001", "Pin index 35 is out of range for gpio1 (valid: 0–31)"),
    (ROCK5B, "pwms = <&pwm1 1 25000 0>;", "BND-003", "PWM channel 1"),
    (ROCK5B, "dmas = <&dmac0 32>;", "BND-002", "DMA channel 32"),
    ("allwinner/a64", "gpios = <&pio 1 10 0>;", "BND-001", "pio bank PB (valid: 0–9)"),
    ("allwinner/a64", "gpios = <&r_pio 0 13 0>;", "BND-001", "r_pio bank PL (valid: 0–12)"),
    ("allwinner/a64", "dmas = <&dma 28>;", "BND-002", "DMA channel 28"),
    ("allwinner/a64", "pwms = <&pwm 1 25000 0>;", "BND-003", "PWM channel 1"),
    ("amlogic/gxl", "gpios = <&gpio 100 0>;", "BND-001", "Pin index 100"),
    ("nxp/imx8mp", "gpios = <&gpio1 30 0>;", "BND-001", "Pin index 30"),
    ("qualcomm/sdm845", "gpios = <&tlmm 151 0>;", "BND-001", "Pin index 151"),
    ("qualcomm/qcs9100", "gpios = <&tlmm 150 0>;", "BND-001", "(valid: 0–149)"),  # 149: UFS reset
    ("allwinner/d1", "gpios = <&pio 1 13 0>;", "BND-001", "pio bank PB (valid: 0–12)"),
    ("qualcomm/sdm845", "gpios = <&pm8998_gpios 0 0>;", "BND-001", "(valid: 1–26)"),  # counted from 1
]


@pytest.mark.parametrize("board, prop, code, text", BOUNDS, ids=lambda v: str(v)[-28:])
def test_bounds_reports_an_index_the_controller_lacks(board, prop, code, text, tmp_path):
    board = board if isinstance(board, Path) else gen_soc_data.board_files(TREE, board)[0]
    dts = write(tmp_path / board.name, board, f"\n&{{/}} {{ bad {{ {prop} }}; }};\n")
    issues = json.loads(run("analyze", "bounds", dts, "--format", "json", code=1))["issues"]
    assert [(i["rule_id"], i["node_path"]) for i in issues] == [(code, "/bad")]
    assert text in issues[0]["description"]


def test_bounds_names_controllers_of_unknown_size(rock5b, tmp_path):
    dts = tmp_path / rock5b.name
    dts.write_text(rock5b.read_text() + """
&i2c6 { ex: gpio@20 { reg = <0x20>; gpio-controller; #gpio-cells = <2>; }; };
&{/} { x { gpios = <&ex 99 0>; }; };\n""")
    report = json.loads(run("analyze", "bounds", dts, "--format", "json"))
    assert report["unchecked"] == {"ex": 1}


DEPS = {
    "DG-CP01": ("&vcc5v0_sys { vin-supply = <&vcc_1v1_nldo_s3>; };",
                ["vcc5v0_sys", "vcc_1v1_nldo_s3", "schematic"]),
    "DG-CK01": ("&{/} { ca: a { #clock-cells = <0>; clocks = <&cb>; };"
                " cb: b { #clock-cells = <0>; clocks = <&ca>; }; };", ["ca", "cb"]),
    "DG-OP01": ("&uart2 { vcc-supply = <&nowhere>; };", ["vcc-supply", "&nowhere", "/serial@feb50000"]),
    "DG-OK01": ("&uart2 { clocks = <&nowhere 3>; };", ["clocks", "&nowhere", "/serial@feb50000"]),
}


@pytest.mark.parametrize("code", DEPS)
def test_deps_reports(code, rock5b, tmp_path):
    dts, parts = DEPS[code]
    path = tmp_path / rock5b.name
    path.write_text(f"{rock5b.read_text()}\n{dts}\n")
    findings = [line for line in run("analyze", "deps", path, "--no-color", code=1).splitlines()
                if "] DG-" in line]
    assert len(findings) == 1 and code in findings[0]
    out = run("analyze", "deps", path, "--no-color", code=1)
    for part in parts:
        assert part in out


def test_deps_finds_a_self_supply(rock5b, tmp_path):
    path = tmp_path / rock5b.name
    path.write_text(rock5b.read_text() + "\n&vcc5v0_sys { vin-supply = <&vcc5v0_sys>; };\n")
    assert "vcc5v0_sys → vcc5v0_sys" in run("analyze", "deps", path, code=1)


def test_deps_loop_through_a_clock_controller_is_not_a_cycle(tmp_path):
    """gcc takes clocks from pcie0_phy and pcie0_phy others from gcc."""
    dts = write(tmp_path / SDM845.name, SDM845)
    model = load_board(str(dts))
    gcc, phy = model.labels["gcc"], model.labels["pcie0_phy"]
    from socc.depgraph import build_clock_graph
    graph = build_clock_graph(model)
    assert phy in graph.successors(gcc) and gcc in graph.successors(phy)
    assert check_deps(model).issues == []


def test_deps_fan_out_only_on_request(rock5b):
    assert "DG-FP01" not in run("analyze", "deps", rock5b)
    assert "'vcc5v0_sys' (power) drives 11 consumers" in run(
        "analyze", "deps", rock5b, "--fan-out-limit", "10")


@pytest.mark.parametrize("board", [ROCK5B, VENDORS[0], SDM845], ids=lambda b: b.stem)
def test_gc_nodes_can_really_be_deleted(board, tmp_path):
    """dtc accepts the board without them, and the size estimate is about right."""
    dts = write(tmp_path / board.name, board)
    report = json.loads(run("analyze", "gc", dts, "--format", "json"))
    assert report["zombie_count"] > 5
    small = tmp_path / "small.dts"
    small.write_text(dts.read_text() + "".join(
        f"&{{{z['path'].rpartition('/')[0] or '/'}}} {{ /delete-node/ {z['name']}; }};\n"
        for z in report["zombies"]))
    saved = compile_dts(dts).stat().st_size - compile_dts(small).stat().st_size
    assert 0.7 * saved < report["est_saved_bytes"] < 1.05 * saved


def test_gc_keeps_what_is_referred_to(rock5b, tmp_path):
    def unused(dts):
        path = tmp_path / rock5b.name
        path.write_text(f"{rock5b.read_text()}\n{dts}\n")
        return {z["path"] for z in json.loads(run("analyze", "gc", path, "--format", "json"))["zombies"]}

    plain = 'a: a { status = "disabled"; b: b { }; };'
    assert "/a" in unused(f"&{{/}} {{ {plain} }};")
    assert "/a/b" not in unused(f"&{{/}} {{ {plain} }};")  # part of /a
    assert "/a" not in unused(f"&{{/}} {{ {plain} user {{ x = <&b>; }}; }};")
    # firmware uses a reserved node
    assert "/r" not in unused('&{/} { r { status = "reserved"; }; };')


def test_gc_threshold(rock5b):
    run("analyze", "gc", rock5b)
    run("analyze", "gc", rock5b, "--threshold", "10", code=1)
    run("analyze", "gc", rock5b, "--threshold", "1000")


# ── fix / autofix ────────────────────────────────────────────────────────────

def test_autofix_has_nothing_to_do_in_mainline():
    from socc.autofix import generate_fixes_from_dts
    files = [f for f in TREE.glob("arch/arm64/boot/dts/*/*.dts*") if f.is_file()]
    assert len(files) > 1500
    assert [f.name for f in files if generate_fixes_from_dts(str(f)).fixes] == []


FAULTY = (
    b'/dts-v1/;\r\n#include "rk3588.dtsi"\r\n'
    b'/* caf\xe9: status = "okau"; */\r\n'
    b'/ { compatible = "radxa,rock-5b", "rockchip,rk3588",\r\n\t"radxa,rock-5b"; };\r\n'
    b'&uart7 { status = "okau"; }; // status = "enabled";\r\n'
    b'&i2c1 { status = "ok"; my-status = "okau"; vcc-supply = <&vcc_3v3>; /* 1v8 */ };'
)
FIXED = (
    FAULTY.replace(b',\r\n\t"radxa,rock-5b";', b";").replace(b'&uart7 { status = "okau"',
                                                              b'&uart7 { status = "okay"'))


def test_autofix_patch_applies_and_changes_nothing_else(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "sub").mkdir()
    dts = tmp_path / "sub" / "rk3588-x.dts"
    dts.write_bytes(FAULTY)
    monkeypatch.chdir(dts.parent)
    out = run("autofix", dts.name, "-o", "../fix.patch", "--no-color")
    assert "AF-S001" in out and "AF-D001" in out
    assert dts.read_bytes() == FAULTY
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "apply", "fix.patch"], check=True)
    assert dts.read_bytes() == FIXED

    dts.write_bytes(FAULTY)
    run("autofix", dts, "--apply")
    assert dts.read_bytes() == FIXED
    assert "Found 0 fixable" in run("autofix", dts, "--no-color")
    assert "compiled DTB" in run("autofix", _dtb(tmp_path), code=1)


def _dtb(tmp_path):
    path = tmp_path / "x.dtb"
    subprocess.run(["dtc", "-q", "-O", "dtb", "-o", str(path), "-"], check=True,
                   input=b"/dts-v1/; / { };")
    return path


def test_fix_patch_enables_the_misspelled_node(rock5b, tmp_path, monkeypatch):
    dts = tmp_path / rock5b.name
    dts.write_text(rock5b.read_text() + '\n&uart7 { status = "okau"; };\n'
                   "&{/} { x { gpios = <&gpio1 35 0>; }; };\n")
    monkeypatch.chdir(tmp_path)

    def enabled():
        model = load_board(str(dts))
        return model.is_enabled(model.nodes[model.labels["uart7"]])

    assert not enabled()
    out = run("fix", dts, "-o", "fix.patch", "--no-color")
    assert "status typo: 'okau' → 'okay'" in out
    # a finding of socc check is advice, not part of the patch
    assert "Advice: Check the physical schematic: gpio1 only has 32 pins" in out
    subprocess.run(["git", "apply", "fix.patch"], check=True)
    assert enabled()


def test_fix_without_fixes_writes_no_patch(rock5b, tmp_path):
    run("fix", rock5b, "-o", tmp_path / "none.patch")
    assert not (tmp_path / "none.patch").exists()


# ── diff ─────────────────────────────────────────────────────────────────────

def test_diff_exit_codes(rock5b, tmp_path):
    def after(dts, name="after.dts"):  # the SoC is found in the root compatible
        path = tmp_path / name
        path.write_text(f"/* moved\n * down\n */\n{rock5b.read_text()}\n{dts}\n")
        return path

    before = tmp_path / "before.dts"
    shutil.copy(rock5b, before)
    assert json.loads(run("diff", before, after(""), "--ci", "--format", "json")) == []
    bad = after("&{/} { x { gpios = <&gpio1 35 0>; }; };")
    found = json.loads(run("diff", before, bad, "--format", "json", code=3).partition("\nError")[0])
    assert [v["code"] for v in found] == ["BND-001"]
    run("diff", bad, before, "--ci")  # an error that goes away
    (tmp_path / "broken.dts").write_text("/ {")
    run("diff", before, tmp_path / "broken.dts", code=1)


def test_diff_warnings_count_in_ci_mode_only(rock5b, tmp_path, monkeypatch):
    from socc.commands import core
    from socc.model import Violation
    warning = Violation("X-1", "warning", "text", "", "", "/a")
    found = {"before.dts": [warning], "after.dts": [warning, warning]}
    monkeypatch.setattr(core, "_check_board", lambda path, model, *_: found[Path(path).name])
    paths = [shutil.copy(rock5b, tmp_path / name) for name in found]
    assert "1 new violation" in run("diff", *paths)
    run("diff", *paths, "--ci", code=2)
    run("diff", *reversed(paths), "--ci")


def test_diff_respects_socc_ignore(rock5b, tmp_path):
    before, after = tmp_path / "before.dts", tmp_path / "after.dts"
    shutil.copy(rock5b, before)
    after.write_text(rock5b.read_text() + "\n&{/} { x { gpios = <&gpio1 35 0>; }; };\n")
    (tmp_path / ".socc_ignore").write_text("BND-001 x\n")
    run("diff", before, after, "--ci")


# ── smart-diff ───────────────────────────────────────────────────────────────

def test_smart_diff_reports_only_what_changed(rock5b, rock5b_dtb, tmp_path):
    after = tmp_path / "after.dts"
    after.write_text("""%s
&uart7 { status = "okay"; };
&{/} { extra: extra { compatible = "a,b"; sub { }; }; note { label = "x"; }; };
&fan { cooling-levels = <0 1>; };
""" % rock5b.read_text().replace("fan: pwm-fan", "fan: renamed: pwm-fan"))
    expected = {("CHANGED", "/serial@feba0000", "status"), ("ADDED", "/extra", None),
                ("ADDED", "/note", None), ("CHANGED", "/pwm-fan", "cooling-levels")}
    for source in (rock5b, rock5b_dtb):
        found = json.loads(run("smart-diff", source, after, "--format", "json",
                               code=1))["entries"]
        assert {(e["kind"], e["path"], e["prop"]) for e in found} == expected
    found = json.loads(run("smart-diff", rock5b, after, "--semantic", "--format", "json",
                           code=1))["entries"]
    assert {e["path"] for e in found} == {"/serial@feba0000", "/extra"}


def test_smart_diff_of_two_dtbs_ignores_phandle_numbers(rock5b, rock5b_dtb, tmp_path):
    """A new reference early in the tree renumbers every phandle after it."""
    dts = tmp_path / "after.dts"
    dts.write_text(rock5b.read_text().replace("/ {", "/ { first: a { b = <&first>; }; };\n/ {", 1))
    found = json.loads(run("smart-diff", rock5b_dtb, compile_dts(dts), "--format", "json",
                           code=1))["entries"]
    assert [(e["kind"], e["path"]) for e in found] == [("ADDED", "/a")]


def test_smart_diff_of_values(tmp_path):
    def entries(before, after):
        a, b = tmp_path / "a.dts", tmp_path / "b.dts"
        a.write_text(f"/dts-v1/; / {{ {before} }};")
        b.write_text(f"/dts-v1/; / {{ {after} }};")
        same = "semantically identical"
        assert same in run("smart-diff", a, compile_dts(a))
        assert same in run("smart-diff", b, compile_dts(b))
        code = 0 if a.read_text() == b.read_text() else 1
        return json.loads(run("smart-diff", a, b, "--format", "json", code=code))["entries"]

    for before, after in (("p = <1>;", "p;"), ("p = /bits/ 16 <1>;", "p = /bits/ 16 <2>;"),
                          ("p = <(-1)>;", "p = <1>;"), ('p = "a", "b";', 'p = "a";'),
                          ("p = [00 ff];", "p = [00 fe];")):
        assert [(e["kind"], e["prop"]) for e in entries(before, after)] == [("CHANGED", "p")]


# ── explain ──────────────────────────────────────────────────────────────────

def test_explain_node(rock5b, rock5b_dtb):
    out = run("explain", "uart2", rock5b)
    for part in ("/serial@feb50000", "0xfeb50000, size 0x100", "GIC SPI 333, level high",
                 "baudclk: cru (/clock-controller@fd7c0000), index 175",
                 "serial/snps-dw-apb-uart.yaml", "/aliases: serial2"):
        assert part in out
    assert "GIC SPI 333" in run("explain", "/serial@feb50000", rock5b_dtb)
    # Rockchip I2C is not a DesignWare block
    assert "Rockchip RK3xxx I2C controller" in run("explain", "&i2c1", rock5b)
    assert "/spi@feb20000/pmic@0: vcc1-supply" in run("explain", "vcc5v0_sys", rock5b)
    assert "matches 5 nodes" in run("explain", "gpio", rock5b, code=1)
    assert "No node matching" in run("explain", "xyzzy", rock5b, code=1)


def test_explain_codes_and_compatibles():
    assert "socc check" in run("explain", "pd-001")
    assert "socc analyze deps" in run("explain", "DG-CP01")
    assert "there is no rule 'PD-999'" in run("explain", "PD-999", code=1)
    assert "i2c/i2c-rk3x.yaml" in run("explain", "rockchip,rk3588-i2c")
    assert "rockchip,rk3588-i2c" in run("explain", "--list")
    for compatible in ("fsl,imx93-lpi2c", "qcom,sa8775p-tlmm", "allwinner,sun20i-d1-ccu"):
        assert "Documentation/devicetree/bindings/" in run("explain", compatible)
    run("explain", code=2)
    data = json.loads((ROOT / "socc/data/bindings.json").read_text(encoding="utf-8"))
    assert MAINLINE_COMMIT in data["_source"]


def test_every_code_socc_prints_can_be_explained():
    import re
    from socc.commands._shared import build_registry
    from socc.explain import ANALYZER_CODES
    rules = {r.code for r in build_registry().list_all_rules()}
    listed = {re.sub(r".*\[(\S+-\S+)\].*", r"\1", line) for line in run("rules").splitlines()
              if re.match(r"\[.\] \[", line)}
    assert listed == rules and not rules & set(ANALYZER_CODES)
    for name in ("depgraph", "irqcheck", "memmap", "autofix", "suppress"):
        source = (ROOT / "socc" / f"{name}.py").read_text(encoding="utf-8")
        codes = set(re.findall(r'"((?:MM|IRQ|AF|SE)-C?[SD]?\d+)"', source))
        assert codes <= rules | set(ANALYZER_CODES)


# ── bootstrap / decompile ────────────────────────────────────────────────────

@pytest.mark.parametrize("soc", ["rockchip/rk3588", "allwinner/a64", "amlogic/gxbb", "nxp/imx8mp"])
def test_bootstrap_agrees_with_the_data_file(soc, tmp_path):
    entry = gen_soc_data.SOCS.get(soc)
    directory, name = ((TREE / entry.directory, Path(entry.dtsi).stem) if entry
                       else (TREE / DTS_DIR, "rk3588"))
    run("bootstrap", "--from-mainline", directory, "--soc", name, "-o", tmp_path)
    stub = yaml.safe_load((tmp_path / f"{name}.yaml").read_text(encoding="utf-8"))
    data = yaml.safe_load((ROOT / f"socc/data/soc/{soc}.yaml").read_text(encoding="utf-8"))
    bases = {c["name"]: c["base"] for c in stub["clock_providers"]}
    assert {c["name"]: bases.get(c["name"]) for c in data["clock_providers"]} == {
        c["name"]: c["base"] for c in data["clock_providers"]}
    assert {b["base"] for b in stub["gpio_banks"]} == {b["base"] for b in data["gpio_banks"]}


def test_bootstrap_asks_for_the_chip(tmp_path):
    assert "--soc" in run("bootstrap", "--from-mainline", TREE / DTS_DIR, "-o", tmp_path, code=1)
    assert "There is no rk3589.dtsi" in run(
        "bootstrap", "--from-mainline", TREE / DTS_DIR, "--soc", "rk3589", "-o", tmp_path, code=1)
    assert list(tmp_path.iterdir()) == []


def test_decompile_finds_the_soc_and_format_in_the_content(rock5b_dtb, tmp_path):
    blob = tmp_path / "fdt"  # no .dtb, no SoC in the name
    shutil.copy(rock5b_dtb, blob)
    out = run("decompile", blob)
    assert "for rk3588" in out and "GPIO0" in out


# ── install-hook ─────────────────────────────────────────────────────────────

def test_hooks_block_a_faulty_board(rock5b, tmp_path, monkeypatch):
    """Real commits and pushes, with a board in a directory with a space."""
    bin_dir, repo, remote = tmp_path / "bin", tmp_path / "repo", tmp_path / "remote"
    bin_dir.mkdir()
    (bin_dir / "socc").write_text(f'#!/bin/sh\nexec "{sys.executable}" -m socc "$@"\n')
    (bin_dir / "socc").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "PYTHONPATH": str(ROOT), "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    for name in ("AUTHOR", "COMMITTER"):
        env.update({f"GIT_{name}_NAME": "t", f"GIT_{name}_EMAIL": "t@example.com"})

    def git(*args):
        return subprocess.run(["git", *map(str, args)], cwd=repo, env=env,
                              capture_output=True, text=True)

    repo.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git("init", "-q")
    git("remote", "add", "origin", remote)
    monkeypatch.chdir(repo)
    run("install-hook")
    board = repo / "a b" / rock5b.name
    board.parent.mkdir()
    shutil.copy(rock5b, board)
    git("add", "-A")
    good = git("commit", "-m", "good")
    assert good.returncode == 0 and "Checking a b/rk3588-rock-5b.dts" in good.stdout + good.stderr

    board.write_text(board.read_text() + "\n&{/} { x { gpios = <&gpio1 35 0>; }; };\n")
    git("add", "-A")
    bad = git("commit", "-m", "bad")
    assert bad.returncode != 0 and "BND-001" in bad.stdout + bad.stderr

    run("install-hook", "--hook", "pre-push")
    assert git("push", "origin", "HEAD:refs/heads/main").returncode != 0  # working tree is checked
    git("commit", "--no-verify", "-m", "bad")
    pushed = git("push", "origin", "HEAD:refs/heads/main")
    assert pushed.returncode != 0 and "Push blocked" in pushed.stdout + pushed.stderr
    git("reset", "--hard", "HEAD~1")
    assert git("push", "origin", "HEAD:refs/heads/main").returncode == 0

    hooks = repo / ".git" / "hooks"
    run("install-hook", "--uninstall")
    assert not (hooks / "pre-commit").exists()
    (hooks / "pre-commit").write_text("#!/bin/sh\n")
    assert "not installed by socc" in run("install-hook", "--uninstall", code=1)
    assert (hooks / "pre-commit").exists()
