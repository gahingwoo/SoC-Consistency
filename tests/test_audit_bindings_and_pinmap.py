"""``audit bindings``, ``viz pinmap`` and ``generate saleae`` say what they know."""

import csv
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_soc_data  # noqa: E402
from mainline_tree import DTS_DIR, ensure_tree, preprocess  # noqa: E402
from socc.cli import cli  # noqa: E402
from socc.dt import compatibles  # noqa: E402
from socc.explain import mainline_compatibles  # noqa: E402

VENDOR_TREE = """/dts-v1/; / { compatible = "x,y", "rockchip,rk3588";
    vop@1 { compatible = "rockchip,rk3588-vop-core"; reg = <0 1 0 1>; };
    clock-controller@2 { compatible = "rockchip,rk3568-pmu-cru"; reg = <0 2 0 1>; };
    mpp { compatible = "rockchip,mpp-service"; };
    off { compatible = "rockchip,rkvtunnel"; status = "disabled"; };
    uart@3 { compatible = "x,uart", "snps,dw-apb-uart"; reg = <0 3 0 1>; }; };"""


def run(*args):
    result = CliRunner().invoke(cli, [str(a) for a in args])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    return result.exit_code, result.output


def test_audit_bindings_reports_renamed_and_unknown_names(tmp_path):
    dts = tmp_path / "rk3588-x.dts"
    dts.write_text(VENDOR_TREE)
    code, output = run("audit", "bindings", dts, "--format", "json")
    found = json.loads(output)
    assert code == 1
    # the clock controller was never looked at
    assert [f["location"] for f in found["findings"]] == ["/vop@1", "/clock-controller@2"]
    assert found["unknown"] == [{"location": "/mpp", "compatible": ["rockchip,mpp-service"]}]


def test_audit_bindings_does_not_call_an_unknown_board_clean(tmp_path):
    dts = tmp_path / "rk3588-x.dts"
    dts.write_text('/dts-v1/; / { compatible = "rockchip,rk3588"; mpp { compatible = "rockchip,mpp-service"; }; };')
    code, output = run("audit", "bindings", dts)
    assert code == 0 and "/mpp: rockchip,mpp-service" in output and "no mainline board" in output


def unknown_names(tree, directory, name):
    model = gen_soc_data.load(tree, tree / directory / name, "unknown")
    return [node.path for node in model.nodes.values()
            if compatibles(node) and not mainline_compatibles().intersection(compatibles(node))]


def test_every_name_on_mainline_boards_is_known():
    tree = ensure_tree()
    rows = [(entry.directory, board.name) for soc, entry in gen_soc_data.SOCS.items()
            for board in gen_soc_data.board_files(tree, soc)[::4]]
    rows += [(DTS_DIR, board.name) for board in sorted((tree / DTS_DIR).glob("rk35*.dts"))[::4]]
    with ProcessPoolExecutor() as pool:
        assert [x for x in pool.map(unknown_names, [tree] * len(rows), *zip(*rows)) if x] == []


def board(tmp_path, directory, name):
    path = tmp_path / name
    path.write_text(preprocess(ensure_tree(), ensure_tree() / directory / name))
    return path


@pytest.mark.parametrize("directory,name,soc,pad,function,user", [
    (gen_soc_data.ALLWINNER, "sun50i-a64-pinebook.dts", "sun50i-a64", "PB8", "uart0", "/soc/serial@1c28000"),
    (gen_soc_data.QCOM, "sm8250-hdk.dts", "sm8250", "gpio34", "qup12", "/soc@0/geniqup@ac0000/serial@a90000"),
])
def test_pinmap_table_of_other_vendors(tmp_path, directory, name, soc, pad, function, user):
    out = tmp_path / "pins.csv"
    assert run("viz", "pinmap", board(tmp_path, directory, name), "--soc", soc, "--format", "csv", "-o", out)[0] == 0
    row, = [r for r in csv.DictReader(out.open()) if r["Pin Name"] == pad]
    assert (row["Alt Function"], row["Net / Peripheral"]) == (function, user)


def test_pinmap_of_imx(tmp_path):
    """The data of i.MX 8M Plus was looked for in a folder "imx8mp"."""
    page = tmp_path / "pins.html"
    dts = board(tmp_path, gen_soc_data.FREESCALE, "imx8mp-evk.dts")
    code, output = run("viz", "pinmap", dts, "--soc", "imx8mp", "-o", page)
    assert code == 0 and "names no pads" in output and "not been checked" in output
    assert page.read_text(encoding="utf-8").count('class="cell"') == 13 * 20


def test_pinmap_without_ball_data_says_what_exists(tmp_path):
    code, output = run("viz", "pinmap", "--soc", "sm8250", "-o", tmp_path / "x.html")
    assert code == 1 and "imx8mp, rk3568, rk3588" in output


def test_saleae_list_says_that_it_is_no_saleae_file(tmp_path):
    out = tmp_path / "s.json"
    dts = board(tmp_path, gen_soc_data.ALLWINNER, "sun50i-a64-pinebook.dts")
    code, output = run("generate", "saleae", dts, "-o", out)
    assert code == 0 and "never loaded in Logic 2" in output
    data = json.loads(out.read_text(encoding="utf-8"))
    assert "never loaded in Logic 2" in data["notes"][0]
    uart = next(a for a in data["analyzers"] if a["label"].startswith("UART0"))
    assert uart["settings"]["Bit Rate (Bits/s)"] == 115200
