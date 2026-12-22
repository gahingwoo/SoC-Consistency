"""``socc check`` against all mainline boards of the SoCs in gen_soc_data.CHECK_SOCS:
TI, MediaTek, NVIDIA, Broadcom, CIX, Layerscape and S32, and more i.MX, Qualcomm,
Amlogic and Allwinner SoCs.

Every board is checked from source and every third one compiled as well, in process to
save time; that the command gives the same is tested in
tests/test_mainline_other_vendors.py.  Needs git
(network on first use; see scripts/mainline_tree.py), dtc, and clang or gcc.  A
missing prerequisite is a failure, not a skip.
"""

import json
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

# Every finding on every board, from scripts/gen_expected.py.  The reasons are in
# scripts/reviewed_findings.py.
EXPECTED = json.loads((ROOT / "tests" / "mainline_expected.json").read_text(encoding="utf-8"))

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
    assert {soc: [name for s, name in BOARDS if s == soc] for soc in CHECK_SOCS} == {
        soc: EXPECTED["boards"][soc] for soc in CHECK_SOCS}
    assert all(EXPECTED["boards"].values())


@pytest.mark.parametrize("soc,board", BOARDS)
def test_mainline_board(soc, board, results):
    for detected, found in results[board]:  # source, then compiled
        assert _DATA_FILE[detected] == soc and detected in TESTED_SOCS
        rows = [f"{severity} {code} {location}" for severity, code, location, _ in found]
        assert sorted(rows) == EXPECTED["check"].get(board, [])


def test_warnings_make_no_promise(results):
    for runs in results.values():
        for severity, code, _, message in runs[0][1]:
            assert severity != "warning" or not re.search(r"\b(safe|burn|damage)", message), message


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
        # SEC-201 repeats DMA-001 on boards with an OP-TEE region; REF-102 names the devices
        # that lose their clocks with the disabled controller of IMX-101
        follows = {"SEC-201"} | ({"REF-102"} if "IMX-101" in {code for code, _ in expected} else set())
        assert [f for f in left if f[0] not in follows] == []


# ── data ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("soc", [
    "allwinner/a100", "amlogic/s7", "broadcom/bcm2711", "cix/sky1", "mediatek/mt7986a", "mediatek/mt8195",
    "nvidia/tegra234", "nxp/ls1046a", "nxp/s32g2", "ti/am642", "ti/j721e"])
def test_generated_data_is_current(soc, pool):
    """A sample; `python scripts/gen_soc_data.py --check` compares all of them."""
    text = gen_soc_data.data_file(soc).read_text(encoding="utf-8")
    assert gen_soc_data.splice(text, gen_soc_data.generate(ensure_tree(), soc, pool)) == text
