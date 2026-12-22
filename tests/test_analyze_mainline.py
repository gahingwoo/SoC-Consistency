"""``socc analyze memory`` and ``socc analyze irq`` against mainline boards.

Needs git (network on first use; see scripts/mainline_tree.py), dtc, and clang
or gcc.  A missing prerequisite is a failure, not a skip.
"""

import fnmatch
import json
import os
import subprocess
import sys
import tempfile
import traceback
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_soc_data  # noqa: E402
from mainline_tree import DTS_DIR, ensure_tree, preprocess  # noqa: E402
from socc.commands.analyze_cmds import analyze_irq, analyze_memory  # noqa: E402
from socc.commands._shared import load_board  # noqa: E402
from socc.irqcheck import check_irq  # noqa: E402
from socc.memmap import check_memory, cpu_regions  # noqa: E402
from socc.parser import parse_dts_file  # noqa: E402

# Mistakes in the mainline sources themselves: (boards, rule, nodes).
GENUINE = [
    # imx8mp.dtsi: gpt6 has GIC_SPI 51 like gpt5.  Every other GPT has its own
    # line, and NXP's MIMX8ML8_cm7.h says GPT6_IRQn = 46.
    ("imx8mp-*", "IRQ-C01", ["timer@306e0000", "timer@306f0000"]),
    # Chips with open-drain outputs on one pin, declared IRQ_TYPE_EDGE_FALLING:
    # the edge of the second is lost while the first holds the line low.
    ("imx8mp-beacon-kit.dts", "IRQ-C01", ["gpio@20", "hdmi@3d", "gpio@20", "gpio@21"]),
    ("imx8m[mn]-tqma8mq?l-mba8mx.dts", "IRQ-C01", ["gpio@23", "gpio@27"]),
    ("imx8mq-tqma8mq-mba8mx.dts", "IRQ-C01", ["gpio@23", "gpio@25"]),
    ("imx8mp-hummingboard-iiot.dts", "IRQ-C01", ["light-sensor@44", "accelerometer@53"]),
    # The modem region 0x86000000 + 0x8c00000 of sc7180-idp.dts covers the
    # ipa_fw_mem region of sc7180.dtsi.
    ("sc7180-idp.dts", "MM-002", ["memory@86000000", "memory@8b700000"]),
    # kodiak.dtsi: display-controller@ae01000 { reg = <0 0x0ae01000 0 0x8f030>; } reaches
    # 0x30 bytes into displayport-controller@ae90000; all other SoCs have 0x8f000.
    # These boards enable DisplayPort.
    *((board, "MM-003", ["display-controller@ae01000", "displayport-controller@ae90000"])
      for board in ("qcm6490-fairphone-fp5.dts", "qcm6490-particle-tachyon.dts",
                    "qcs6490-rb3gen2.dts", "qcs6490-thundercomm-*", "sc7280-herobrine-*")),
    # imx95-19x19-evk-sof.dts: the firmware window 0x80000000 + 0x6100000 is in RAM,
    # of which only the first 0x1000000 are reserved
    ("imx95-19x19-evk-sof.dts", "MM-002", ["memory@80000000", "cm7-cpu@80000000"]),
    ("imx95-19x19-evk-sof.dts", "MM-002", ["cm7-cpu@80000000", "memory@80000000"]),
    # msm8998-sony-xperia-yoshino.dtsi enlarges hyp_mem from 0x600000 to 0x3700000,
    # over three regions of msm8998.dtsi
    *(("msm8998-sony-xperia-yoshino-*", "MM-002", ["memory@85800000", region])
      for region in ("memory@85e00000", "smem-mem@86000000", "memory@86200000")),
]

ROCKCHIP = [(DTS_DIR, b.name) for p in ("rk", "px30")
            for b in sorted((ensure_tree() / DTS_DIR).glob(f"{p}*.dts"))
            # includes ../../../../arm/boot/dts/rockchip, which is not in the checkout
            if b.name != "rk3399pro-rock-pi-n10.dts"]
OTHERS = [(gen_soc_data.SOCS[soc].directory, board.name) for soc in gen_soc_data.SOCS
          for board in gen_soc_data.board_files(ensure_tree(), soc)]
BOARDS = dict((name, directory) for directory, name in ROCKCHIP + OTHERS)
WORKERS = min(4, os.cpu_count() or 1)
# Checked as a DTB as well.  Only a sample of the other boards, to save time.
COMPILED = {n for n in BOARDS if n.startswith(("rk3588", "rk3576"))} | set(list(BOARDS)[::10])


def compile_dts(dts):
    dtb = dts.with_suffix(".dtb")
    subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
    return dtb


def names(issue):
    nodes = issue.nodes if hasattr(issue, "nodes") else [
        (r.node_name, r.node_path) for r in (issue.node_a, issue.node_b) if r]
    return [name for name, _ in nodes]


def analyze(path):
    """[(rule, node names)] of both engines."""
    model = load_board(str(path))
    memory, irq = check_memory(model), check_irq(model)
    # amlogic-a4-a113l2-ba400.dts has 6 interrupts, the fewest
    assert len(memory.regions) > 5 and irq.total_claims > 5 and not memory.undecoded
    return [(issue.rule_id, names(issue)) for issue in memory.issues + irq.issues]


def survey(tree, name):
    """Findings, or the traceback: one bad board must not fail all the others."""
    try:
        return survey_board(tree, name)
    except Exception:
        return traceback.format_exc()


def survey_board(tree, name):
    text = preprocess(tree, tree / BOARDS[name] / name)
    with tempfile.TemporaryDirectory() as tmp:
        dts = Path(tmp) / name
        dts.write_text(text)
        return [analyze(path) for path in [dts] + [compile_dts(dts)] * (name in COMPILED)]


@pytest.fixture(scope="session")
def results():
    """Analyze every board once, in parallel."""
    tree = ensure_tree()
    with ProcessPoolExecutor(WORKERS) as pool:
        return dict(zip(BOARDS, pool.map(survey, [tree] * len(BOARDS), BOARDS, chunksize=4)))


# ── every mainline board ─────────────────────────────────────────────────────

def test_board_list():
    assert sum(n.startswith(("rk3588", "rk3576")) for _, n in ROCKCHIP) == 64
    assert (len(ROCKCHIP), len(OTHERS)) == (226, 540)


@pytest.mark.parametrize("board", BOARDS)
def test_mainline_board(board, results):
    expected = [(rule, nodes) for pattern, rule, nodes in GENUINE
                if fnmatch.fnmatch(board, pattern)]
    assert isinstance(results[board], list), results[board]
    for found in results[board]:  # source, then compiled
        assert sorted(found) == sorted(expected)


# ── injected errors: each is found, for its own reason and nothing else ──────

ROCK5B = "rk3588-rock-5b.dts"
ROCK4D = "rk3576-rock-4d.dts"
A64 = "sun50i-a64-pinebook.dts"
G12A = "meson-g12a-sei510.dts"
SDM845 = "sdm845-db845c.dts"
D1 = "sun20i-d1-nezha.dts"
AXG = "meson-axg-s400.dts"
IMX8MM = "imx8mm-evk.dts"
IMX8MQ = "imx8mq-evk.dts"
IMX93 = "imx93-11x11-evk.dts"
SM8450 = "sm8450-hdk.dts"
SC8280XP = "sc8280xp-crd.dts"
SC7280 = "sc7280-idp.dts"
SPI = "interrupts = <0 %d 4 0>;"
EXTRA = "/ { extra@%x { compatible = \"a,b\"; reg = <0x0 0x%x 0x0 0x%x>; }; };"
I2C_CHIPS = """&i2c1 { status = "okay";
    #address-cells = <1>; #size-cells = <0>;
    a@10 { compatible = "a,a"; reg = <0x10>; interrupt-parent = <&%s>; interrupts = <5 %d>; };
    b@11 { compatible = "a,b"; reg = <0x11>; interrupt-parent = <&%s>; interrupts = <5 %d>; }; };"""
# 0x100000 on the bus is 0xc0000000 for the CPU; inside it, a second bus adds 0x1000.
BUS = """/ { bus@c0000000 { compatible = "simple-bus"; #address-cells = <1>; #size-cells = <1>;
    ranges = <0x0 0x0 0xb0000000 0x1000>, <0x100000 0x0 0xc0000000 0x100000>;
    inner@100000 { compatible = "simple-bus"; #address-cells = <1>; #size-cells = <1>;
        ranges = <0x0 0x100000 0x10000>;
        dev@1000 { compatible = "a,b"; reg = <%s 0x1000>; }; }; }; };
""" + EXTRA % (0xC0001000, 0xC0001000, 0x1000)

INJECTED = [
    # board, DTS, [(rule, nodes)], words of the first message
    # ── memory
    (ROCK5B, EXTRA % (0xFEB50000, 0xFEB50000, 0x100),
     [("MM-001", ["serial@feb50000", "extra@feb50000"])], "FEB50000"),
    (ROCK5B, EXTRA % (0xFEB50080, 0xFEB50080, 0x100),
     [("MM-003", ["serial@feb50000", "extra@feb50080"])], "0x80 bytes"),
    (ROCK5B, EXTRA % (0xFE2C0800, 0xFE2C0800, 0x200),
     [("MM-002", ["mmc@fe2c0000", "extra@fe2c0800"])], "sits entirely inside"),
    # a peripheral moved into the middle of a syscon, and onto its base
    (ROCK5B, EXTRA % (0xFD5AC100, 0xFD5AC100, 0x100),
     [("MM-002", ["syscon@fd5ac000", "extra@fd5ac100"])], "syscon@fd5ac000"),
    # a device in RAM that nothing reserves
    (ROCK5B, "/ { memory@0 { device_type = \"memory\"; reg = <0x0 0x0 0x0 0x80000000>; }; };"
     + EXTRA % (0x40000000, 0x40000000, 0x1000),
     [("MM-002", ["memory@0", "extra@40000000"])], "memory@0"),
    (ROCK5B, "/ { reserved-memory { x@110000 { reg = <0x0 0x10f080 0x0 0x1000>; }; }; };",
     [("MM-003", ["shmem@10f000", "x@110000"])], "0x80 bytes"),
    (ROCK5B, BUS % "0x1000", [("MM-001", ["dev@1000", "extra@c0001000"])], "0xC0001000"),
    # ranges of the inner bus end at 0x10000
    (ROCK5B, BUS % "0x20000", [("MM-007", ["dev@1000"])], "covers 0x00020000"),
    (ROCK4D, "&uart0 { reg = <0x0 0x2ad40000 0x0 0x0>; };",
     [("MM-004", ["serial@2ad40000"])], "Zero-size"),
    # serial@3000 is in bus@ff800000, whose ranges add 0xff800000
    (G12A, "/ { soc { extra@ff803000 { compatible = \"a,b\"; reg = <0x0 0xff803000 0x0 0x18>; }; }; };",
     [("MM-001", ["serial@3000", "extra@ff803000"])], "FF803000"),
    # ── interrupts: serial@feb50000 (uart2) has SPI 333
    (ROCK5B, "&uart7 { status = \"okay\"; " + SPI % 333 + " };",
     [("IRQ-C01", ["serial@feb50000", "serial@feba0000"])], "GIC SPI IRQ 333"),
    (ROCK5B, "&uart7 { status = \"okay\"; /delete-property/ interrupts;"
     " interrupts-extended = <&gic 0 333 4 0>; };",
     [("IRQ-C01", ["serial@feb50000", "serial@feba0000"])], "GIC SPI IRQ 333"),
    (ROCK5B, I2C_CHIPS % ("gpio1", 2, "gpio1", 2),
     [("IRQ-C01", ["a@10", "b@11"])], "active-low"),
    (ROCK5B, I2C_CHIPS % ("gpio1", 8, "gpio1", 4),
     [("IRQ-C01", ["a@10", "b@11"])], "active-low"),
    (ROCK5B, "/ { x { compatible = \"a,b\"; interrupts = <1 13 4 0>; }; };",
     [("IRQ-C01", ["timer", "x"]), ("IRQ-C02", ["x"])], "GIC PPI IRQ 13"),
    # both PMUs on the CPUs of partition 1
    (ROCK5B, "/ { pmu-a55 { interrupts = <1 7 4 &ppi_partition1>; }; pmu-a76 { "
     "compatible = \"arm,cortex-a55-pmu\"; }; };",
     [("IRQ-C01", ["pmu-a55", "pmu-a76"])], "GIC PPI IRQ 7"),
    (ROCK5B, "&uart7 { status = \"okay\"; interrupts = <0 338 4>; };",
     [("IRQ-C04", ["serial@feba0000"])], "has 3 cells"),
    (ROCK5B, "&uart7 { status = \"okay\"; interrupt-parent = <&gpio1>; interrupts = <3 8>; };"
     "&gpio1 { status = \"disabled\"; };",
     None, "disabled interrupt controller 'gpio@fec20000'"),
    # GIC with 3 cells
    (A64, "&uart1 { status = \"okay\"; interrupts = <0 0 4>; };",
     [("IRQ-C01", ["serial@1c28000", "serial@1c28400"])], "GIC SPI IRQ 0"),
    # PCI INTA goes through interrupt-map to SPI 149
    (SDM845, "/ { x { compatible = \"a,b\"; interrupts = <0 149 4>; }; };",
     [("IRQ-C01", ["pcie@1c00000", "x"])], "GIC SPI IRQ 149"),
    # ── one per added family
    (D1, "&uart2 { status = \"okay\"; interrupts = <18 4>; };",
     [("IRQ-C01", ["serial@2500000", "serial@2500800"])], "IRQ 18 is claimed by 2"),
    (AXG, "&uart_AO_B { status = \"okay\"; interrupts = <0 193 1>; };",
     [("IRQ-C01", ["serial@3000", "serial@4000"])], "GIC SPI IRQ 193"),
    (IMX8MM, "&uart4 { status = \"okay\"; interrupts = <0 27 4>; };",
     [("IRQ-C01", ["serial@30890000", "serial@30a60000"])], "GIC SPI IRQ 27"),
    (IMX93, "&lpuart2 { status = \"okay\"; interrupts = <0 19 4>; };",
     [("IRQ-C01", ["serial@44380000", "serial@44390000"])], "GIC SPI IRQ 19"),
    # a third device on a line that two share in the dtsi
    (IMX8MQ, "/ { x { compatible = \"a,b\"; interrupts = <0 49 4>; }; };",
     [("IRQ-C01", ["tmu@30260000", "clock-controller@30360000", "x"])], "IRQ 0/49"),
    (SC8280XP, "/ { x { compatible = \"a,b\"; interrupts = <0 689 4>; }; };",
     [("IRQ-C01", ["iommu@3da0000", "iommu@15000000", "x"])], "GIC SPI IRQ 689"),
    (SM8450, EXTRA % (0x8804800, 0x8804800, 0x100),
     [("MM-002", ["mmc@8804000", "extra@8804800"])], "mmc@8804000"),
    # one digit away from the MSI address of the GIC
    (SC7280, "&wifi { reg = <0x0 0x17a10400 0x0 0x0>; };",
     [("MM-004", ["wifi@17a10040"])], "Zero-size"),
]

VALID = [
    # disabled, itself or through its parent
    (ROCK5B, (EXTRA % (0xFEB50000, 0xFEB50000, 0x100)).replace("reg", "status = \"disabled\"; reg")),
    (ROCK5B, "/ { off { status = \"disabled\"; #address-cells = <2>; #size-cells = <2>; ranges;"
     " x@feb50000 { reg = <0x0 0xfeb50000 0x0 0x100>; interrupts = <0 333 4 0>; }; }; };"),
    # not in the CPU map: no ranges
    (ROCK5B, "/ { b { #address-cells = <2>; #size-cells = <2>;"
     " x@feb50000 { reg = <0x0 0xfeb50000 0x0 0x100>; }; }; };"),
    # one half of the register block each
    (ROCK5B, EXTRA % (0xFEB50100, 0xFEB50100, 0x100)),
    # a framebuffer in memory that is reserved for it
    (ROCK5B, "/ { memory@0 { device_type = \"memory\"; reg = <0x0 0x0 0x0 0xf0000000>; };"
     " reserved-memory { fb@ed000000 { reg = <0x0 0xed000000 0x0 0x1000000>; no-map; }; };"
     " chosen { #address-cells = <2>; #size-cells = <2>; ranges; framebuffer@ed000000 {"
     " compatible = \"simple-framebuffer\"; reg = <0x0 0xed000000 0x0 0x800000>; }; }; };"),
    # the same number in other domains, and wired-or chips
    (ROCK5B, I2C_CHIPS % ("gpio1", 2, "gpio2", 2)),
    (ROCK5B, I2C_CHIPS % ("gpio1", 8, "gpio1", 8)),
    # SAI5 and SAI6 share SPI 90 on the i.MX 8M
    (IMX8MM, "&sai5 { status = \"okay\"; }; &sai6 { status = \"okay\"; };"),
]


def test_mistake_of_the_dtsi_is_named_as_such(tmp_path):
    """gpt5 and gpt6 are on one line in imx8mp.dtsi, not because of the board."""
    path = tmp_path / "imx8mp-evk.dts"
    path.write_text(preprocess(ensure_tree(), ensure_tree() / gen_soc_data.FREESCALE / path.name))
    code, output = run(analyze_irq, path)
    assert code == 1 and "in the mainline .dtsi of the SoC" in output
    marked = [(soc, row["nodes"]) for soc in gen_soc_data.SOCS
              for row in (yaml.safe_load(gen_soc_data.data_file(soc).read_text(encoding="utf-8"))
                          .get("shared_interrupts", [])) if row.get("suspect")]
    assert marked == [("nxp/imx8mp", [["/soc@0/bus@30400000/timer@306e0000",
                                       "/soc@0/bus@30400000/timer@306f0000"]])]


@pytest.fixture(scope="session")
def sources():
    tree = ensure_tree()
    return {name: preprocess(tree, tree / BOARDS[name] / name)
            for name in {row[0] for row in INJECTED + VALID}}


@pytest.fixture(scope="session")
def modified(sources):
    """Analyze every modified board once, in parallel."""
    rows = [(row[0], row[1]) for row in INJECTED + VALID]
    with ProcessPoolExecutor(WORKERS) as pool:
        return dict(zip(rows, pool.map(
            modify, [board for board, _ in rows], [f"{sources[b]}\n{dts}\n" for b, dts in rows])))


def modify(board, text):
    """Findings in source and DTB, and what the commands do with the DTB."""
    with tempfile.TemporaryDirectory() as tmp:
        dts = Path(tmp) / board
        dts.write_text(text)
        dtb = compile_dts(dts)
        return (analyze(dts), analyze(dtb)), [run(analyze_memory, dtb), run(analyze_irq, dtb)]


def run(command, path, *options):
    result = CliRunner().invoke(command, [str(path), "--no-color", *options])
    assert result.exception is None or isinstance(result.exception, SystemExit)
    return result.exit_code, result.output


@pytest.mark.parametrize("board,dts,expected,words", INJECTED)
def test_injected_error_is_reported(board, dts, expected, words, modified, results):
    assert not any(results[board])  # clean without it
    findings, outputs = modified[board, dts]
    if expected is not None:
        assert findings == (expected, expected)
    assert words in "".join(output for _, output in outputs)
    failed = expected is None or expected[0][0] != "MM-004"  # a warning
    assert sorted(code for code, _ in outputs) == [0, int(failed)]


@pytest.mark.parametrize("board,dts", VALID)
def test_valid_change_is_not_reported(board, dts, modified):
    findings, outputs = modified[board, dts]
    assert findings == ([], [])
    assert [code for code, _ in outputs] == [0, 0]


def test_shared_lines_are_listed_with_the_reason(sources, tmp_path):
    path = tmp_path / ROCK5B
    path.write_text(sources[ROCK5B] + I2C_CHIPS % ("gpio1", 8, "gpio1", 8))
    code, output = run(analyze_irq, path, "--format", "json")
    report = json.loads(output)
    assert (code, report["pass_result"], report["issues"]) == (0, True, [])
    shared = {line["irq_key"]: (line["reason"], [n["name"] for n in line["nodes"]])
              for line in report["shared_lines"]}
    assert shared["gpio1 IRQ 5"] == (
        "active-low outputs of external chips, which can be wired together", ["a@10", "b@11"])
    assert shared["GIC SPI IRQ 156"] == ("a device and its IOMMU", ["vop@fdd90000", "iommu@fdd97e00"])


def test_json_of_a_collision(sources, tmp_path):
    path = tmp_path / ROCK5B
    path.write_text(sources[ROCK5B] + INJECTED[10][1])
    code, output = run(analyze_irq, compile_dts(path), "--format", "json")
    report = json.loads(output)
    assert (code, report["pass_result"], report["critical_count"]) == (1, False, 1)
    assert [n["path"] for n in report["issues"][0]["nodes"]] == [
        "/serial@feb50000", "/serial@feba0000"]


def test_phandle_in_interrupts_is_reported(sources, tmp_path):
    """As in msm8992-msft-lumia-octagon-talkman.dts, <&tlmm 96 IRQ_TYPE_EDGE_FALLING>."""
    path = tmp_path / A64
    path.write_text(sources[A64] + "&uart0 { interrupts = <&pio 3 2>; };")
    for file in (path, compile_dts(path)):
        code, output = run(analyze_irq, file)
        assert code == 1 and "IRQ-C04" in output and "Use interrupts-extended" in output


def test_unknown_controller_is_reported(sources, tmp_path):
    """dtc rejects an undefined label, so only the source can be checked."""
    path = tmp_path / ROCK5B
    path.write_text(sources[ROCK5B] + "&uart7 { status = \"okay\"; interrupt-parent = <&nope>; };")
    code, output = run(analyze_irq, path)
    assert code == 1 and "IRQ-C03" in output and "'&nope'" in output


@pytest.mark.parametrize("command", [analyze_memory, analyze_irq])
@pytest.mark.parametrize("content", [b"\xd0\x0d\xfe\xed broken", b"/ { a = <1>;", b"#include <a.h>\n"])
def test_unreadable_file_is_an_error_message(command, content, tmp_path):
    path = tmp_path / "board.dts"
    path.write_bytes(content)
    code, output = run(command, path)
    assert code == 1 and "failed to parse" in output


# ── address translation ──────────────────────────────────────────────────────

PCI = """/ { #address-cells = <2>; #size-cells = <2>;
    pcie@9,0 { device_type = "pci"; reg = <0x9 0x0 0x0 0x1000>;
        #address-cells = <3>; #size-cells = <2>;
        ranges = <0x81000000 0x0 0x0 0x9 0x10000000 0x0 0x10000>,
                 <0x82000000 0x0 0xe0000000 0x9 0x20000000 0x0 0x1000000>,
                 <0xc3000000 0x8 0x0 0x8 0x0 0x1 0x0>;
        io@0 { reg = <0x81000000 0x0 0x100 0x0 0x10>; };
        mem@0 { reg = <0x82000000 0x0 0xe0001000 0x0 0x100>; };
        mem64@0 { reg = <0xc3000000 0x8 0x40000000 0x0 0x100>; };
        config@0 { reg = <0x10000 0x0 0x0 0x0 0x0>; };
    };
};"""


def test_pci_addresses(tmp_path):
    path = tmp_path / "pci.dts"
    path.write_text(PCI)
    nodes = parse_dts_file(str(path)).nodes
    assert {p.rpartition("/")[2]: cpu_regions(n) for p, n in nodes.items() if p != "/"} == {
        "pcie@9,0": [(0x9_0000_0000, 0x1000)],
        "io@0": [(0x9_1000_0100, 0x10)],
        "mem@0": [(0x9_2000_1000, 0x100)],
        "mem64@0": [(0x8_4000_0000, 0x100)],
        "config@0": [],
    }


def test_reg_that_dtc_prints_as_text(tmp_path):
    """<0x40224000 0x3000>, as in freescale/s32g2.dtsi, looks like a string to dtc."""
    path = tmp_path / "text.dts"
    path.write_text("/dts-v1/; / { #address-cells = <1>; #size-cells = <1>;"
                    " timer@40224000 { reg = <0x40224000 0x3000>; }; };")
    model = parse_dts_file(str(compile_dts(path)), preprocess=True)
    assert cpu_regions(model.nodes["/timer@40224000"]) == [(0x40224000, 0x3000)]


def test_reg_that_does_not_fit_the_cells_is_no_pass(tmp_path):
    dts = tmp_path / "board.dts"
    dts.write_text("""/dts-v1/; / { #address-cells = <2>; #size-cells = <2>;
        uart@1000 { compatible = "a,b"; reg = <0 0x1000 0x100>; }; };""")
    report = check_memory(parse_dts_file(str(dts), "rk3576"))
    assert report.undecoded == ["/uart@1000"] and not report.pass_result


@pytest.mark.parametrize("command", [analyze_memory, analyze_irq])
def test_raw_source_needs_preprocess(command):
    tree = ensure_tree()
    raw = str(tree / DTS_DIR / "rk3576-rock-4d.dts")
    assert CliRunner().invoke(command, [raw]).exit_code == 1
    result = CliRunner().invoke(command, [
        raw, "--preprocess", "--include", str(tree / "include"),
        "--include", str(tree / "scripts/dtc/include-prefixes")])
    assert result.exit_code == 0, result.output
