"""``socc check`` against all mainline boards of the SoCs in gen_soc_data.CHECK_SOCS:
TI, MediaTek, NVIDIA, Broadcom, CIX, Layerscape and S32, and more i.MX, Qualcomm,
Amlogic and Allwinner SoCs.

Every board is checked from source and every third one compiled as well, in process to
save time; that the command gives the same is tested in
tests/test_mainline_other_vendors.py.  Needs git
(network on first use; see scripts/mainline_tree.py), dtc, and clang or gcc.  A
missing prerequisite is a failure, not a skip.
"""

import fnmatch
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_soc_data  # noqa: E402
from gen_soc_data import CHECK_SOCS  # noqa: E402
from mainline_tree import ensure_tree, preprocess  # noqa: E402
from socc.api import TESTED_SOCS  # noqa: E402
from socc.commands._shared import build_registry, detect_soc  # noqa: E402
from socc.engine import Checker  # noqa: E402
from socc.fdt import dtb_to_dts  # noqa: E402
from socc.model.soc import _flatten  # noqa: E402
from socc.parser import dts_to_soc, parse_dts  # noqa: E402
from socc.rules._mainline import _DATA_FILE  # noqa: E402
from socc.rules._scmi import PINCTRL, is_scmi_protocol  # noqa: E402
from socc.rules.base import iter_compatibles  # noqa: E402
from socc.rules.common.i2c_rules import is_i2c_bus  # noqa: E402
from socc.rules.common.iommu_rules import is_attached  # noqa: E402
from socc.rules.common.pad_rules import pad_claims  # noqa: E402
from socc.rules.common.pin_rules import bus_controllers  # noqa: E402
from socc.rules.common.thermal_rules import on_die_trips  # noqa: E402

# Number of boards
EXPECTED_BOARDS = {
    "allwinner/a100": 4,
    "amlogic/a9": 1, "amlogic/s6": 1, "amlogic/s7": 1, "amlogic/s7d": 1,
    "nxp/imx8qxp": 14, "nxp/imx8dxl": 2, "nxp/imx8qm": 14, "nxp/imx91": 12, "nxp/imx94": 1,
    "nxp/imx952": 2,
    "nxp/ls1012a": 7, "nxp/ls1028a": 11, "nxp/ls1043a": 3, "nxp/ls1046a": 4, "nxp/ls1088a": 4,
    "nxp/ls2080a": 3, "nxp/ls2088a": 3, "nxp/lx2160a": 11,
    "nxp/s32g2": 2, "nxp/s32g3": 1, "nxp/s32n79": 1, "nxp/s32v234": 1,
    "qualcomm/msm8916": 38, "qualcomm/msm8939": 9, "qualcomm/qcs404": 2, "qualcomm/sdm660": 7,
    "qualcomm/qcm2290": 2, "qualcomm/sm6115": 5, "qualcomm/sm6150": 2, "qualcomm/sm4450": 1,
    "qualcomm/sm8550": 14, "qualcomm/sm8650": 5, "qualcomm/qcs8300": 4, "qualcomm/x1e80100": 22,
    "qualcomm/x1p42100": 8, "qualcomm/glymur": 6, "qualcomm/eliza": 2, "qualcomm/nord": 2,
    "qualcomm/shikra": 3, "qualcomm/sar2130p": 1, "qualcomm/sdx75": 1, "qualcomm/qdu1000": 2,
    "qualcomm/ipq5018": 2, "qualcomm/ipq5210": 1, "qualcomm/ipq5332": 4, "qualcomm/ipq5424": 1,
    "qualcomm/ipq6018": 1, "qualcomm/ipq8074": 3, "qualcomm/ipq9574": 7, "qualcomm/ipq9650": 1,
    "broadcom/bcm2711": 3, "broadcom/bcm2712": 2, "broadcom/bcm2837": 6, "cix/sky1": 2,
    "mediatek/mt2712": 1, "mediatek/mt6755": 1, "mediatek/mt6779": 1, "mediatek/mt6795": 2,
    "mediatek/mt6797": 2, "mediatek/mt7622": 2, "mediatek/mt7981b": 3, "mediatek/mt7986a": 5,
    "mediatek/mt7988a": 4, "mediatek/mt8167": 1, "mediatek/mt8173": 4, "mediatek/mt8183": 29,
    "mediatek/mt8186": 20, "mediatek/mt8188": 15, "mediatek/mt8192": 3, "mediatek/mt8195": 10,
    "mediatek/mt8365": 1, "mediatek/mt8516": 1,
    "nvidia/tegra132": 1, "nvidia/tegra186": 2, "nvidia/tegra194": 4, "nvidia/tegra210": 7,
    "nvidia/tegra234": 6, "nvidia/tegra264": 2,
    "ti/am625": 20, "ti/am62a7": 2, "ti/am62d2": 1, "ti/am62l3": 2, "ti/am62p5": 14, "ti/am642": 7,
    "ti/am654": 7, "ti/j7200": 1, "ti/j721e": 3, "ti/j721s2": 3, "ti/j722s": 3, "ti/j742s2": 1,
    "ti/j784s4": 4,
}

# Mistakes in the mainline sources: (boards, code, last part of the location, how many).
# A unit address must equal the first reg address (DT specification 2.2.1).
GENUINE = [
    # cpu@1 { reg = <0x100>; }, numbered instead of named after reg
    *(("bcm2712-*", "MM-006", f"cpu@{n}", 1) for n in (1, 2, 3)),
    *(("mt6779-*", "MM-006", f"cpu@{n}", 1) for n in range(1, 8)),
    *(("tegra186-*", "MM-006", f"cpu@{n}", 1) for n in (2, 3, 4, 5)),
    # imx8qxp-ss-vpu.dtsi gives &vpu_core0 and &vpu_core1 another reg (0x2d040000)
    ("imx8qxp-*", "MM-006", "vpu-core@2d0[89]0000", 2),
    ("imx8dx-*", "MM-006", "vpu-core@2d0[89]0000", 2),
    ("imx8dxp-*", "MM-006", "vpu-core@2d0[89]0000", 2),
    # partition@1 { reg = <0x800000 0x800000>; }
    ("imx91-11x11-frdm-s.dts", "MM-006", "partition@[1234]", 4),
    # frame@b120000 { reg = <0x0b121000 0x1000>, ... }
    *((f"ipq{n}-*", "MM-006", "frame@b120000", 1) for n in ("5018", "5332", "6018", "8074", "9574")),
    # ipq5332-rdp-common.dtsi enables &qpic_nand on GPIO 8 to 13, these boards also
    # the eMMC, which needs the same pads
    *((f"ipq5332-rdp{n}.dts", "PIN-203", "spi@79b0000", 6) for n in ("441", "468", "474")),
    # channel@131 { reg = <ADC5_AMUX_THM1_100K_PU>; } (0x83): decimal unit address
    ("ipq8074-hk01.dts", "MM-006", "channel@*", 5),
    ("qcs404-*", "MM-006", "channel@*", 4),
    # base2@208 { reg = <0x209 2>; }
    ("qcs404-*", "MM-006", "base2@208", 1),
    # serdes0_qsgmii_link: phy@1 { reg = <2>; }
    ("k3-j7200-common-proc-board.dts", "MM-006", "phy@1", 1),
    # icssg1_mem: memories@b100000 { reg = <0x0 0x2000>, ... }
    ("k3-j721e-*", "MM-006", "memories@b100000", 1),
    # ls1046mdio1: mdio@1 { reg = <0x20>; }
    ("fsl-ls1046a-qds.dts", "MM-006", "mdio@1", 1),
    # msm8916-modem-qdsp6.dtsi: dai@20 { reg = <TERTIARY_MI2S_TX>; } (21; 20 is RX)
    ("msm89[1-3]*", "MM-006", "dai@20", 1),
    ("msm8216-*", "MM-006", "dai@20", 1),
    # dai@20 { reg = <SECONDARY_MI2S_RX>; } (18)
    ("qrb4210-rb2.dts", "MM-006", "dai@20", 1),
    # msm8916-motorola-common.dtsi: rmi4-f11@11 { reg = <11>; }, 0x11 on other boards
    ("msm8916-motorola-*", "MM-006", "rmi4-f11@11", 1),
    # &blsp_uart2 { status = "okay"; } without pins, unlike the other MSM8916 boards
    ("msm8916-wiko-chuppito.dts", "PIN-301", "serial@78b0000", 1),
    # The same: &uart0, &spi0 and &epwm0
    ("mt6795-evb.dts", "PIN-301", "serial@11002000", 1),
    ("mt8183-evb.dts", "PIN-301", "serial@11002000", 1),
    ("mt8183-pumpkin.dts", "PIN-301", "serial@11002000", 1),
    ("mt8195-cherry-*", "PIN-301", "serial@11001100", 1),
    ("mt7986a-acelink-ew-7886cax.dts", "PIN-301", "spi@1100a000", 1),
    ("k3-am625-tqma62xx-mba62xx.dts", "PIN-301", "pwm@230[01]0000", 2),
    # touchscreen-pins and sdio-pins both have GPIO102
    ("mt6795-sony-xperia-m5.dts", "PIN-203", "mmc@11250000", 1),
    # sysirq: interrupt-controller@10200620 { reg = <0 0x10220620 0 0x20>, ... }
    ("mt6797-*", "MM-006", "interrupt-controller@10200620", 1),
    # switch@0 { reg = <31>; }
    ("mt7986[ab]-rfb.dts", "MM-006", "switch@0", 1),
    # mt8186-corsola-starmie.dtsi: `/delete-node/ pp3300_disp_x;` lacks the &, so the
    # regulator of mt8186-corsola.dtsi stays and claims GPIO153 as well
    ("mt8186-corsola-starmie-*", "PIN-203", "en-regulator-pp6000-mipi-disp", 1),
    # ipa-gsi@8a3a0000 { reg = <0x0 0x8a310000 ...>; }
    ("sar2130p-*", "MM-006", "ipa-gsi@8a3a0000", 1),
    # gpu-speed-bin@41a0 { reg = <0x41a2 0x2>; }, hstx-trim@240 { reg = <0x243 0x1>; }
    ("sd[am]6*", "MM-006", "gpu-speed-bin@41a0", 1),
    ("sd[am]6*", "MM-006", "hstx-trim@240", 1),
    # talos.dtsi: hstx-trim@1f8 { reg = <0x1fb 0x1>; }
    ("qcs615-*", "MM-006", "hstx-trim@1f8", 1),
    ("talos-*", "MM-006", "hstx-trim@1f8", 1),
    # framebuffer@9d400000 { reg = <0 0x5c000000 ...>; }
    ("sm4250-oneplus-billie2.dts", "MM-006", "framebuffer@9d400000", 1),
    # channel@503 { reg = <ADC5_GEN3_DIE_TEMP(PMK8550VE_SID)>; } (0x803)
    ("sm8650-hdk.dts", "MM-006", "channel@503", 1),
    ("sm8650-qrd.dts", "MM-006", "channel@503", 1),
    ("sm8650-valve-deckard.dts", "MM-006", "channel@503", 1),
    # hamoa-pmics.dtsi, pmk8550_gpios: gpio@8800 { reg = <0xb800>; }
    *((f"{name}-*", "MM-006", "gpio@8800", 1)
      for name in ("hamoa", "x1e*", "x1p*", "purwa")),
]

# Warnings, all read in the sources: (code, node name) -> number of boards
WARNINGS = {
    # Core regulators without vin-supply on boards whose other regulators have one
    ("PD-007", "max77621@1b"): 1, ("PD-007", "regulator@1c"): 1,
    ("PD-007", "regulator-0v9"): 1, ("PD-007", "regulator-1-2"): 1, ("PD-007", "regulator-6"): 1,
    ("PD-007", "regulator-rtmr0-1p15"): 17, ("PD-007", "regulator-rtmr1-1p15"): 13,
    ("PD-007", "regulator-rtmr2-1p15"): 1, ("PD-007", "regulator-v0p9"): 1,
    ("PD-007", "regulator-vcc-1v2-hdmi"): 2, ("PD-007", "regulator-vdd-cdc-1v2-aud"): 1,
    ("PD-007", "regulator-vdd-cpu-fixed"): 1, ("PD-007", "regulator-vdd-gpu"): 1,
    ("PD-007", "regulator-vsys-io-1v2"): 5, ("PD-007", "regulator@40"): 7,
    ("PD-007", "regulator@43"): 6, ("PD-007", "regulator@60"): 1,
    # qcs8550-rb5gen2.dts: pcie_upd_3p3 has vin-supply = <&pcie_upd_1p05>
    ("PD-007", "regulator-pcie-upd-3p3"): 1,
    # Switchable rails of a peripheral that are regulator-always-on
    ("PWR-101", "dcdc1"): 1, ("PWR-101", "ldo5"): 1, ("PWR-101", "regulator-3"): 1,
    ("PWR-101", "regulator-4"): 1, ("PWR-101", "regulator-audio-pwr"): 1,
    ("PWR-101", "regulator-fec-phy"): 1, ("PWR-101", "regulator-modem-vbat"): 1,
    ("PWR-101", "regulator-sdcard-en"): 2, ("PWR-101", "regulator-usb-host-vbus"): 11,
    ("PWR-101", "regulator-usbh-vbus"): 8, ("PWR-101", "regulator-vdd-3v3"): 1,
    ("PWR-101", "regulator-vdd-3v3-lp0"): 1, ("PWR-101", "regulator-vdd-3v3-sys"): 3,
    ("PWR-101", "regulator-vdd-5v0-sys"): 1, ("PWR-101", "regulator-vselect"): 1,
    ("PWR-101", "regulator-wcn-3p3"): 2,
    # polling-delay-passive = <0> with sensors that have no interrupt:
    # mt8395-kontron-3-5-sbc-i1200.dts and nord-ride.dts
    ("THM-003", "cpu-thermal"): 1, ("THM-003", "pcb-bottom-thermal"): 1,
    ("THM-003", "pcb-top-thermal"): 1, ("THM-003", "sdram0-thermal"): 1,
    ("THM-003", "sdram1-thermal"): 1, ("THM-003", "ufs-thermal"): 1,
}

BOARDS = [(soc, board.name) for soc in CHECK_SOCS
          for board in gen_soc_data.board_files(ensure_tree(), soc)]
# The first board of every SoC and every third one
COMPILED = {name for i, (soc, name) in enumerate(BOARDS) if i % 3 == 0 or BOARDS[i - 1][0] != soc}


# ── running the check ────────────────────────────────────────────────────────

@lru_cache(maxsize=None)
def registry():
    return build_registry()


def load(text, name):
    model = dts_to_soc(parse_dts(text), "unknown")
    model.name = detect_soc(model, name)
    return model


def findings(model):
    """[(severity, code, location, message)] without infos."""
    violations = Checker(registry()).check(model, model.name)
    assert registry().failed_rules == []
    return [(v.severity, v.code, v.location, v.message) for v in violations if v.severity != "info"]


def compiled(text):
    with tempfile.TemporaryDirectory() as tmp:
        dts, dtb = Path(tmp) / "x.dts", Path(tmp) / "x.dtb"
        dts.write_text(text)
        subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
        return dtb_to_dts(dtb.read_bytes())


def check_board(tree, soc, name):
    """[(SoC, findings)] from source and, if the board is in COMPILED, from the .dtb."""
    text = preprocess(tree, tree / CHECK_SOCS[soc].directory / name)
    models = [load(text, "x.dts")] + [load(compiled(text), "x.dts")] * (name in COMPILED)
    return [(model.name, findings(model)) for model in models]


@pytest.fixture(scope="session")
def pool():
    with ProcessPoolExecutor() as executor:
        yield executor


@pytest.fixture(scope="session")
def results(pool):
    socs, names = zip(*BOARDS)
    return dict(zip(names, pool.map(check_board, [ensure_tree()] * len(BOARDS), socs, names, chunksize=4)))


def last(location):
    return location.rsplit("/", 1)[-1]


# ── every mainline board ─────────────────────────────────────────────────────

def test_board_list():
    counts = {soc: sum(s == soc for s, _ in BOARDS) for soc in CHECK_SOCS}
    assert counts == EXPECTED_BOARDS


@pytest.mark.parametrize("soc,board", BOARDS)
def test_mainline_board(soc, board, results):
    expected = [row[1:] for row in GENUINE if fnmatch.fnmatch(board, row[0])]
    kinds = [sorted((severity, code, last(location)) for severity, code, location, _ in found)
             for _, found in results[board]]
    assert kinds[0] == kinds[-1]
    for detected, found in results[board]:  # source, then compiled
        assert _DATA_FILE[detected] == soc and detected in TESTED_SOCS
        errors = [(code, last(location)) for severity, code, location, _ in found if severity == "error"]
        for code, node, count in expected:
            same = [e for e in errors if e[0] == code and fnmatch.fnmatchcase(e[1], node)]
            if not same and node in ("dai@20", "vpu-core@2d0[89]0000"):
                continue  # not every board enables the modem DSP or the VPU
            assert len(same) == count, (code, node)
            errors = [e for e in errors if e not in same]
        assert errors == []


def test_warnings(results):
    found = {}
    for runs in results.values():
        for severity, code, location, message in runs[0][1]:
            if severity == "warning":
                key = code, last(location)
                found[key] = found.get(key, 0) + 1
                assert not re.search(r"\b(safe|burn|damage)", message), message
    assert found == WARNINGS


# ── injected faults ──────────────────────────────────────────────────────────

def reference(model, node):
    labels = [label for label, path in model.labels.items() if path == node.path]
    return f"&{labels[0]}" if labels else f"&{{{node.path}}}"


def faults(model):
    """Yield (DTS text, code, node that is reported), one of each kind the board allows.

    The faults are at different places, so that all go into one tree.
    """
    data = yaml.safe_load(gen_soc_data.data_file(_DATA_FILE[model.name]).read_text(encoding="utf-8"))
    device = '/ { %s { compatible = "a,b"; %s }; };'

    controllers = [node for node, _, has_pins in bus_controllers(model)
                   if has_pins and model.is_enabled(node)]
    needs_none = not controllers or model.is_built_on("nvidia") or model.name.startswith(("ls", "lx"))
    if not needs_none:
        node = controllers[0]
        yield f"{reference(model, node)} {{ /delete-property/ pinctrl-0; }};", "PIN-301", last(node.path)
    muxed = [(node, group) for node in controllers[1:]
             if "default" in _flatten(node.properties.get("pinctrl-names", []))[:1]
             for _, group, _ in model.phandle_args(node.properties["pinctrl-0"], None)
             # equal settings are fine behind SCMI, and so are shared GPIOs on some
             if any(not claim.is_gpio and not is_scmi_protocol(controller, PINCTRL)
                    for controller, claim in pad_claims(group))]
    if muxed:  # a second device on the pads of a controller
        yield (device % ("fault-pads", 'pinctrl-names = "default"; '
                         f"pinctrl-0 = <{reference(model, muxed[-1][1])}>;"), "PIN-203", None)

    bus = next((n for n in model.nodes.values() if is_i2c_bus(n) and model.is_enabled(n)
                and "reg" in n.properties and "#address-cells" in n.properties), None)
    if bus is not None:
        chips = " ".join('%s@73 { compatible = "a,b"; reg = <0x73>; };' % n for n in ("fault-a", "fault-b"))
        yield f"{reference(model, bus)} {{ {chips} }};", "BUS-404", "fault-b@73"

    cpu = next(n for n in model.nodes.values() if n.properties.get("device_type") == "cpu")
    yield (device % ("fault-supply", f"vdd-supply = <{reference(model, cpu)}>;"),
           "PD-001" if not model.is_built_on("allwinner") else "AW-001", "fault-supply")
    yield (device % ("fault-domain", f"power-domains = <{reference(model, cpu)}>;"),
           "PD-010", "fault-domain")
    yield ('/ { fault-volts { compatible = "regulator-fixed"; regulator-name = "ao"; '
           "regulator-min-microvolt = <3300000>; regulator-max-microvolt = <1800000>; }; };",
           "PD-012", "fault-volts")
    # the unit address of the first UART, or whatever has registers, moved by 1 MiB
    yield ("/ { fault-bus { compatible = \"simple-bus\"; #address-cells = <1>; #size-cells = <1>; "
           "ranges; fault@1000000 { compatible = \"a,b\"; reg = <0x1100000 0x1000>; }; }; };",
           "MM-006", "fault@1000000")

    if "max_trip" in data:
        limits = {k: data[k] for k in ("scmi_soc_sensors",) if k in data}
        zone, trip = next(iter(on_die_trips(model, limits)))
        path = f"/thermal-zones/{zone.name}/trips/{trip.name}"
        yield (f"&{{{path}}} {{ temperature = <{data['max_trip']['millicelsius'] + 1000}>; }};",
               "THM-001", trip.name)
    masters = [n for n in model.nodes.values() if model.is_enabled(n) and is_attached(n)
               and iter_compatibles(n)[:1] and iter_compatibles(n)[0] in data.get("iommu_masters", ())]
    if masters:
        yield ("%s { /delete-property/ iommus; /delete-property/ iommu-map; };" % reference(model, masters[0]),
               "DMA-001", last(masters[0].path))
    if model.name.startswith(("imx8q", "imx8d")):
        yield '&clk { status = "disabled"; };', "IMX-101", "soc"
    elif model.is_built_on("qcom") and "clock_providers" in data:
        yield '&gcc { compatible = "a,b"; };', "QC-101", "soc"


def inject(tree, soc):
    """(expected, new findings from source, new findings from the compiled tree)."""
    # the board with the most to break
    name = max(gen_soc_data.board_files(tree, soc), key=lambda b: b.stat().st_size).name
    text = preprocess(tree, tree / CHECK_SOCS[soc].directory / name)
    base = load(text, "x.dts")
    rows = list(faults(base))
    changed = "\n".join([text, *(dts for dts, _, _ in rows)])
    before = {(code, last(location)) for _, code, location, _ in findings(base)}
    return ([(code, node) for _, code, node in rows],
            *(sorted({(code, last(location)) for _, code, location, _ in findings(load(t, "x.dts"))} - before)
              for t in (changed, compiled(changed))))


@pytest.fixture(scope="session")
def injected(pool):
    return dict(zip(CHECK_SOCS, pool.map(inject, [ensure_tree()] * len(CHECK_SOCS), CHECK_SOCS)))


@pytest.mark.parametrize("soc", CHECK_SOCS)
def test_injected_faults_are_found(soc, injected):
    """Each is found, for its own reason and nothing else."""
    expected, *runs = injected[soc]
    assert len(expected) >= 4
    for found in runs:
        left = list(found)
        for code, node in expected:
            match = next((f for f in left if f[0] == code and node in (None, f[1])), None)
            assert match, f"{code} at {node} is not found: {found}"
            left = [f for f in left if f != match]
        # SEC-201 repeats DMA-001 on boards with an OP-TEE region
        assert [f for f in left if f[0] != "SEC-201"] == []


# ── data ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("soc", [
    "allwinner/a100", "amlogic/s7", "broadcom/bcm2711", "cix/sky1", "mediatek/mt7986a", "mediatek/mt8195",
    "nvidia/tegra234", "nxp/ls1046a", "nxp/s32g2", "ti/am642", "ti/j721e"])
def test_generated_data_is_current(soc, pool):
    """A sample; `python scripts/gen_soc_data.py --check` compares all of them."""
    text = gen_soc_data.data_file(soc).read_text(encoding="utf-8")
    assert gen_soc_data.splice(text, gen_soc_data.generate(ensure_tree(), soc, pool)) == text
