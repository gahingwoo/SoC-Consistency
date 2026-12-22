"""``socc analyze memory`` and ``socc analyze irq`` against mainline boards.

Of the 468 boards of gen_soc_data.CHECK_SOCS every eighth is checked, but at least one
per SoC and all with a finding.  SOCC_ALL_BOARDS=1 checks all of them, from source and
compiled, and injects the faults into every SoC instead of one per family.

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
from socc.api import ANALYZE_TESTED_SOCS, TESTED_SOCS  # noqa: E402
from socc.commands.analyze_cmds import analyze_irq, analyze_memory  # noqa: E402
from socc.commands._shared import load_board  # noqa: E402
from socc.irqcheck import check_irq  # noqa: E402
from socc.memmap import MemRegion, check_memory, cpu_regions  # noqa: E402
from socc.model.soc import _flatten  # noqa: E402
from socc.parser import parse_dts_file  # noqa: E402
from socc.rules._mainline import _DATA_FILE  # noqa: E402
from socc.rules.base import iter_compatibles  # noqa: E402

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
    # sdm630-sony-xperia-nile.dtsi does the same with qhee_code of sdm630.dtsi
    *(("sdm630-sony-xperia-*", rule, ["qhee-code@85800000", region]) for rule, region in (
        ("MM-002", "memory@85e00000"), ("MM-002", "smem-mem@86000000"), ("MM-003", "memory@86200000"))),
    # The framebuffer has 2160 lines, the memory reserved for it still 1920;
    # sdm630-sony-xperia-ganges-kirin.dts changes both
    ("sdm630-sony-xperia-nile-voyager.dts", "MM-002", ["splash@9d400000", "framebuffer@9d400000"]),
    # rmtfs_mem 0xf8b00000 + 0x280000 is in oem_vm_mem 0xf8400000 + 0x4800000 of sm8550.dtsi
    ("sm8550-sony-xperia-yodo-pdx234.dts", "MM-002", ["oem-vm-region@f8400000", "memory@f8b00000"]),
    # dsp_reserved, 0x92400000 + 0x2000000 in imx8qxp.dtsi, covers what the board reserves
    # for the virtio of the DSP.  imx8qm-var-som.dtsi with the same regions has 0x1000000.
    *(("imx8qxp-mek.dts", "MM-002", ["dsp@92400000", region]) for region in (
        "vdev0vring0@942f0000", "vdev0vring1@942f8000", "vdev0buffer@94300000")),
    # rtc: interrupts = <0 150 4>, "IRQ10_B".  SPI 150 is a context interrupt of the SMMU;
    # extirq in fsl-ls1088a.dtsi has external interrupt 10 on SPI 10.
    ("fsl-ls1088a-qds.dts", "IRQ-C01", ["rtc@51", "iommu@5000000"]),
    # 1 GiB of RAM from 0, although the registers begin at 0x3f000000 (bcm2837.dtsi).
    # bcm2711-rpi.dtsi has size 0, "Will be filled by the bootloader".
    *((f"bcm2837-rpi-{board}*", "MM-002", ["memory@0", "timer@7e003000"]) for board in ("2-b", "3-b", "cm3")),
    # lvts has 0x1000 bytes; mt8183, mt8188, mt8192 and mt8195.dtsi have 0xc00, up to svs
    ("mt8186-*", "MM-002", ["thermal-sensor@1100b000", "svs@1100bc00"]),
    # no entry for main_esm in the ranges of k3-am65.dtsi; j7200, j721e, j721s2 and j784s4
    # have one for theirs ("ESM")
    ("k3-am65*", "MM-007", ["esm@700000"]),
    # Edge-triggered outputs on one pin again.  gpio-davinci.c has no level interrupts, so
    # the K3 boards cannot do better with this wiring.
    ("k3-am642-hummingboard-t-*", "IRQ-C01", ["humidity-sensor@41", "light-sensor@44"]),
    ("k3-am642-hummingboard-t.dts", "IRQ-C01", ["humidity-sensor@41", "light-sensor@44"]),
    ("k3-j7200-common-proc-board.dts", "IRQ-C01", ["pmic@48", "pmic@4c"]),
    ("k3-j721e-common-proc-board.dts", "IRQ-C01", ["pmic@48", "pmic@4c"]),
    ("k3-j721e-sk.dts", "IRQ-C01", ["pmic@48", "pmic@4c"]),
    ("k3-j721s2-common-proc-board.dts", "IRQ-C01", ["pmic@48", "pmic@4c", "pmic@58"]),
    ("k3-am68-phyboard-izar.dts", "IRQ-C01", ["gpio@20", "gpio@22"]),
]

ROCKCHIP = [(DTS_DIR, b.name) for p in ("rk", "px30")
            for b in sorted((ensure_tree() / DTS_DIR).glob(f"{p}*.dts"))
            # includes ../../../../arm/boot/dts/rockchip, which is not in the checkout
            if b.name != "rk3399pro-rock-pi-n10.dts"]
OTHERS = [(gen_soc_data.SOCS[soc].directory, board.name) for soc in gen_soc_data.SOCS
          for board in gen_soc_data.board_files(ensure_tree(), soc)]
# Boards that get errors injected below
RPI3 = "bcm2837-rpi-3-a-plus.dts"
RPI4 = "bcm2711-rpi-4-b.dts"
RPI5 = "bcm2712-rpi-5-b.dts"
GENIO = "mt8395-genio-1200-evk.dts"
JETSON = "tegra210-p2371-2180.dts"
AM625 = "k3-am625-sk.dts"
X1E = "x1e80100-crd.dts"
LS1043A = "fsl-ls1043a-rdb.dts"
CHECK_BOARDS = {soc: [board.name for board in gen_soc_data.board_files(ensure_tree(), soc)]
                for soc in gen_soc_data.CHECK_SOCS}
ALL = bool(os.environ.get("SOCC_ALL_BOARDS"))
SAMPLE = [(gen_soc_data.CHECK_SOCS[soc].directory, name) for soc, names in CHECK_BOARDS.items()
          for i, name in enumerate(names)
          if ALL or i % 8 == 0 or name in (RPI3, RPI4, RPI5, GENIO, JETSON, AM625, X1E, LS1043A) or any(fnmatch.fnmatch(name, row[0]) for row in GENUINE)]
BOARDS = dict((name, directory) for directory, name in ROCKCHIP + OTHERS + SAMPLE)
WORKERS = min(4, os.cpu_count() or 1)
# Checked as a DTB as well.  Only a sample of the other boards, to save time.
COMPILED = {n for n in BOARDS if n.startswith(("rk3588", "rk3576"))} | set(list(BOARDS)[::10])
COMPILED |= {names[0] for names in list(CHECK_BOARDS.values())[::3]}
if ALL:
    COMPILED = set(BOARDS)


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
    # mt6755-evb.dts has 5 interrupts, the fewest
    assert len(memory.regions) > 5 and irq.total_claims > 4 and not memory.undecoded
    assert model.name in ANALYZE_TESTED_SOCS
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
        return dict(zip(BOARDS, pool.map(survey, [tree] * len(BOARDS), BOARDS, chunksize=8)))


# ── every mainline board ─────────────────────────────────────────────────────

def test_board_list():
    assert sum(n.startswith(("rk3588", "rk3576")) for _, n in ROCKCHIP) == 64
    assert (len(ROCKCHIP), len(OTHERS)) == (226, 540)
    assert sum(map(len, CHECK_BOARDS.values())) == 468 and all(CHECK_BOARDS.values())


def test_tested_socs():
    """Every SoC that the API calls tested has boards in the survey above."""
    assert ANALYZE_TESTED_SOCS <= TESTED_SOCS
    assert {_DATA_FILE[soc] for soc in ANALYZE_TESTED_SOCS if soc in _DATA_FILE} <= set(gen_soc_data.ALL_SOCS)


def test_note_for_other_socs(tmp_path):
    path = tmp_path / "board.dts"
    for compatible, note in (("allwinner,sun55i-a733", "not tested on mainline boards with sun55i-a733"),
                             ("x,y", "the SoC is not known"), ("rockchip,rk3588", None)):
        path.write_text('/dts-v1/; / { compatible = "%s"; };' % compatible)
        for command in (analyze_memory, analyze_irq):
            result = CliRunner().invoke(command, [str(path)])
            assert result.exit_code == 0
            assert (note in result.output) if note else ("Note:" not in result.output)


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
     [("IRQ-C01", ["a@10", "b@11"])], "makes no edge"),
    (ROCK5B, I2C_CHIPS % ("gpio1", 8, "gpio1", 4),
     [("IRQ-C01", ["a@10", "b@11"])], "different trigger types"),
    (ROCK5B, I2C_CHIPS % ("gpio1", 4, "gpio1", 4),
     [("IRQ-C01", ["a@10", "b@11"])], "only active-low level"),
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
    # ── next to the criteria that the SoCs of CHECK_SOCS need
    # the SD controller of the Raspberry Pi with the interrupt of uart0, bank 2, number 25
    (RPI3, "&sdhci { interrupts = <2 25>; };",
     [("IRQ-C01", ["serial@7e201000", "mmc@7e300000"])], "IRQ 2/25 is claimed by 2"),
    # RAM over the registers is one finding
    (RPI3, "/ { memory@0 { reg = <0x0 0x40000000>; }; };",
     [("MM-002", ["memory@0", "timer@7e003000"])], " more windows: "),
    # "cec" of the second HDMI controller at the address of the first: the same reg-name,
    # as with "hd", which they share
    (RPI4, "&hdmi1 { reg = <0x7ef05700 0x300>, <0x7ef05300 0x200>, <0x7ef05f00 0x80>, <0x7ef05f80 0x80>,"
     " <0x7ef06b00 0x200>, <0x7ef06f00 0x400>, <0x7ef00280 0x80>, <0x7ef04300 0x100>, <0x7ef20000 0x100>; };",
     [("MM-001", ["hdmi@7ef00700", "hdmi@7ef05700"])], "FEF04300"),
    # not the address in the dma-ranges of the host bridge
    (RPI5, "&mip1 { reg = <0x10 0x00131000 0x00 0xc0>, <0xfe 0xfffff000 0x00 0x1000>; };",
     [("MM-007", ["msi-controller@1000131000"])], "covers 0xFEFFFFF000"),
    # the cfg window begins before the clock controller in it
    (GENIO, "&scp { reg = <0 0x10500000 0 0x100000>, <0 0x10710000 0 0xe0000>, <0 0x10700000 0 0x8000>; };",
     [("MM-002", ["scp@10500000", "clock-controller@10720000"])], "clock-controller@10720000"),
    # the third window of the DFLL as the second one
    (JETSON, "&dfll { reg = <0 0x70110000 0 0x100>, <0 0x70110100 0 0x100>, <0 0x70110100 0 0x100>,"
     " <0 0x70110200 0 0x100>; };",
     [("MM-001", ["clock@70110000", "clock@70110000"])], "70110100"),
    # the flash window, moved so that no decoder could have it, and a first window as large
    (AM625, "&ospi0 { reg = <0x0 0x0fc40000 0x0 0x100>, <0x5 0x1000 0x0 0x80000000>; };",
     [("MM-005", ["spi@fc40000"])], "0x80000000 bytes"),
    (AM625, "&ospi0 { reg = <0x5 0x0 0x1 0x0>; };",
     [("MM-005", ["spi@fc40000"])], "0x100000000 bytes"),
    # fman, qman and bman share SPI 45, fman and its timer SPI 44
    (LS1043A, "/ { x { compatible = \"a,b\"; interrupts = <0 44 4>; }; };",
     [("IRQ-C01", ["fman@1a00000", "ptp-timer@1afe000", "x"])], "GIC SPI IRQ 44"),
    # both have SPI 461 in hamoa.dtsi; 98 in glymur.dtsi
    (X1E, "&i2c22 { status = \"okay\"; }; &i2c6 { status = \"okay\"; };",
     [("IRQ-C01", ["i2c@898000", "i2c@b98000"])], "in the mainline .dtsi of the SoC"),
    (X1E, "&i2c22 { status = \"okay\"; }; &spi6 { status = \"okay\"; };",
     [("IRQ-C01", ["i2c@898000", "spi@b98000"])], "in the mainline .dtsi of the SoC"),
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
    # number 25 of another bank, and RAM up to the registers
    (RPI3, "&sdhci { interrupts = <1 6>; };"),
    (RPI3, "/ { memory@0 { reg = <0x0 0x3f000000>; }; };"),
    # another decoder window of the flash controller
    (AM625, "&ospi0 { reg = <0x0 0x0fc40000 0x0 0x100>, <0x5 0x80000000 0x0 0x80000000>; };"),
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


def test_two_files_with_a_common_part_are_one_witness():
    """purwa.dtsi repeats SPI 461 because it includes hamoa.dtsi; LS1088A confirms LS1028A."""
    tree = ensure_tree()
    qcom, nxp = tree / gen_soc_data.QCOM, tree / gen_soc_data.FREESCALE
    files = gen_soc_data.included_dtsi
    assert files(qcom / "purwa.dtsi") & files(qcom / "hamoa.dtsi")
    assert not files(nxp / "fsl-ls1088a.dtsi") & files(nxp / "fsl-ls1028a.dtsi")
    suspects = {soc: [row["line"].split()[-1] for row in yaml.safe_load(
        gen_soc_data.data_file(soc).read_text(encoding="utf-8"))["shared_interrupts"] if row.get("suspect")]
        for soc in ("qualcomm/x1e80100", "qualcomm/x1p42100", "nxp/ls1028a", "nxp/lx2160a")}
    assert suspects == {"qualcomm/x1e80100": ["461", "462"], "qualcomm/x1p42100": ["461", "462"],
                        "nxp/ls1028a": [], "nxp/lx2160a": []}
    for soc, entry in gen_soc_data.ALL_SOCS.items():  # what `post` says
        for board in gen_soc_data.board_files(tree, soc) if entry.post else []:
            assert entry.post in board.read_text(encoding="utf-8")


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
    failed = expected is None or expected[0][0] not in ("MM-004", "MM-005")  # warnings
    assert sorted(code for code, _ in outputs) == [0, int(failed)]


@pytest.mark.parametrize("board,dts", VALID)
def test_valid_change_is_not_reported(board, dts, modified):
    findings, outputs = modified[board, dts]
    assert findings == ([], [])
    assert [code for code, _ in outputs] == [0, 0]


# ── the same faults in every family ──────────────────────────────────────────

FAMILIES = ["allwinner/a100", "amlogic/s7", "broadcom/bcm2712", "cix/sky1", "mediatek/mt8188",
            "nvidia/tegra234", "nxp/imx8qm", "nxp/lx2160a", "nxp/s32g2", "qualcomm/ipq9574",
            "qualcomm/sm8650", "ti/j784s4"]
FAULTY = list(gen_soc_data.CHECK_SOCS) if ALL else FAMILIES


def cells(value, count):
    return " ".join(f"{value >> 32 * i & 0xFFFFFFFF:#x}" for i in reversed(range(count)))


def width(node, name, default):
    return _flatten(node.properties.get(name, default))[0]


def faults(model):
    """(DTS, [(rule, nodes)]) per fault, at different places so that all fit into one tree,
    and DTS that is valid."""
    memory, irq = check_memory(model), check_irq(model)
    root = model.nodes["/"]
    n_addr, n_size = width(root, "#address-cells", 2), width(root, "#size-cells", 1)

    def twin(name, base, size, extra=""):
        return (f"/ {{ {name}@{base:x} {{ compatible = \"a,b\"; {extra}"
                f" reg = <{cells(base, n_addr)} {cells(size, n_size)}>; }}; }};")

    # the reg of a bus is no claim, see _Overlaps.by_design()
    windows = [r for r in memory.regions + memory.disabled if "simple-bus" not in iter_compatibles(r.node)]

    def users(base, end):
        return sum(r.base < end and base < r.end for r in windows)

    # devices whose window nothing else overlaps, with as much free space behind it
    devices = [r for r in memory.regions if not r.index and 0x40 <= r.size <= 0x100000
               and r.node.properties.get("compatible") and not r.node.children
               and r.node.parent.path != "/reserved-memory"  # may contain a device
               and "syscon" not in iter_compatibles(r.node)
               and r.end >> 32 * n_addr == 0
               and users(r.base, r.end) == 1 and not users(r.end, r.end + r.size)]
    free = 0x10000 + (max(r.end for r in windows if r.end >> 32 * n_addr == 0) | 0xffff) + 1
    spare = []  # mt6755.dtsi and others have too few devices
    for base in range(free, free + 0x100000 * (5 - len(devices)), 0x100000):
        spare.append(twin("spare", base, 0x1000))
        devices.append(MemRegion(f"spare@{base:x}", "", base, 0x1000, base + 0x1000))
    same, part, inside, near, off = devices[:5]
    bad = [
        (twin("same", same.base, same.size), [("MM-001", {same.node_name, f"same@{same.base:x}"})]),
        (twin("part", part.base + part.size // 2, part.size),
         [("MM-003", {part.node_name, f"part@{part.base + part.size // 2:x}"})]),
        (twin("inside", inside.base + inside.size // 2, inside.size // 4),
         [("MM-002", {inside.node_name, f"inside@{inside.base + inside.size // 2:x}"})]),
        # one byte after the end of ranges
        ("/ { fault-bus { compatible = \"simple-bus\"; #address-cells = <1>; #size-cells = <1>;"
         f" ranges = <0x0 {cells(off.end, n_addr)} {off.size:#x}>;"
         f" out@{off.size:x} {{ compatible = \"a,b\"; reg = <{off.size:#x} 0x10>; }}; }}; }};",
         [("MM-007", {f"out@{off.size:x}"})]),
    ]
    good = spare + [
        twin("near", near.end, near.size),
        twin("twin", same.base, same.size, "status = \"disabled\";"),
        "/ { valid-bus { compatible = \"simple-bus\"; #address-cells = <1>; #size-cells = <1>;"
        f" ranges = <0x0 {cells(off.end, n_addr)} {off.size:#x}>;"
        f" last@{off.size - 0x10:x} {{ compatible = \"a,b\"; reg = <{off.size - 0x10:#x} 0x10>; }}; }}; }};",
    ]

    # devices that have a line of the root controller for themselves
    gic = model.interrupt_parent(root) or next(
        c for n in model.nodes.values() for c in [model.interrupt_parent(n)] if c is not None)
    size = width(gic, "#interrupt-cells", 0)
    names = {path for issue in irq.shared for _, path in issue.nodes}
    single = [n for n in model.nodes.values() if model.is_enabled(n) and n.path not in names
              and model.interrupt_parent(n) is gic and "interrupts-extended" not in n.properties
              and "interrupt-map" not in n.properties
              and size > 1 and len(_flatten(n.properties.get("interrupts", []))) == size
              and _flatten(n.properties["interrupts"])[0] == 0 and "reg" in n.properties]
    labels = {path: label for label, path in model.labels.items()}
    victim, *rest = [n for n in single if n.path in labels]
    short = rest[0].name if rest else "fault-short"  # s32n79.dtsi has a single one
    numbers = _flatten(victim.properties["interrupts"])
    line = " ".join(map(str, numbers))
    parent = "" if model.interrupt_parent(root) is gic else f"interrupt-parent = <&{labels[gic.path]}>;"
    bad += [
        (f"/ {{ fault-line {{ compatible = \"a,b\"; {parent} interrupts = <{line}>; }}; }};",
         [("IRQ-C01", {victim.name, "fault-line"})]),
        (f"&{labels[rest[0].path]} {{ interrupts = <{line} 0>; }};" if rest else
         f"/ {{ fault-short {{ compatible = \"a,b\"; {parent} interrupts = <{line} 0>; }}; }};",
         [("IRQ-C04", {short})]),
        ("/ { fault_ctl: fault-ctl { interrupt-controller; #interrupt-cells = <2>; status = \"disabled\"; };"
         " fault-user { compatible = \"a,b\"; interrupt-parent = <&fault_ctl>; interrupts = <1 4>; }; };",
         [("IRQ-C03", {"fault-user", "fault-ctl"})]),
    ]
    used = {claim for n in model.nodes.values() for claim in _flatten(n.properties.get("interrupts", []))}
    unused = next(n for n in range(900, 0, -1) if n not in used)
    good += [
        f"/ {{ valid-line {{ compatible = \"a,b\"; {parent}"
        f" interrupts = <{' '.join(map(str, [0, unused, *numbers[2:]]))}>; }}; }};",
        # the number of the victim in another domain
        "/ { valid_ctl: valid-ctl { interrupt-controller; #interrupt-cells = <2>; };"
        " valid-user { compatible = \"a,b\"; interrupt-parent = <&valid_ctl>;"
        f" interrupts = <{numbers[1]} 4>; }}; }};",
    ]
    return bad, good


def inject(tree, soc):
    """(expected, new findings) from source and compiled, and with the valid changes only."""
    entry = gen_soc_data.CHECK_SOCS[soc]
    board = max(gen_soc_data.board_files(tree, soc), key=lambda b: b.stat().st_size).name
    try:
        text = preprocess(tree, tree / entry.directory / board)
        with tempfile.TemporaryDirectory() as tmp:
            dts = Path(tmp) / board
            dts.write_text(text)
            before = findings(dts)
            bad, good = faults(load_board(str(dts)))
            dts.write_text("\n".join([text, *good]))
            quiet = [findings(path) for path in (dts, compile_dts(dts))]
            dts.write_text("\n".join([text, *good, *(change for change, _ in bad)]))
            found = [findings(path) for path in (dts, compile_dts(dts))]
        return [row for _, rows in bad for row in rows], before, quiet, found
    except Exception:
        return traceback.format_exc()


def findings(path):
    return sorted((rule, sorted(set(nodes))) for rule, nodes in analyze(path))


@pytest.fixture(scope="session")
def injected():
    with ProcessPoolExecutor(WORKERS) as pool:
        return dict(zip(FAULTY, pool.map(inject, [ensure_tree()] * len(FAULTY), FAULTY)))


@pytest.mark.parametrize("soc", FAULTY)
def test_faults_in_every_family(soc, injected):
    assert isinstance(injected[soc], tuple), injected[soc]
    expected, before, quiet, found = injected[soc]
    assert quiet == [before] * 2
    assert found == [sorted(before + [(rule, sorted(nodes)) for rule, nodes in expected])] * 2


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
