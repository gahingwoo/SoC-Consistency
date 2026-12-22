"""Large device trees: time grows with the size of the file, not with its square."""

import time

import pytest
from click.testing import CliRunner

from socc.api import check_source
from socc.cli import cli
from socc.parser import dts_to_soc, parse_dts

HEAD = ('/dts-v1/; / { compatible = "radxa,rock-5b", "rockchip,rk3588";'
        " #address-cells = <1>; #size-cells = <0>;\n")


def siblings(count):
    return "".join(f'x{i}: n@{i:x} {{ compatible = "a,b"; reg = <{i}>; }};\n' for i in range(count))


@pytest.mark.parametrize("name,source", [
    ("siblings", lambda n: HEAD + siblings(n) + "};"),
    ("one name", lambda n: HEAD + "".join(
        f'a{i} {{ n@1 {{ compatible = "a,b"; reg = <2>; }}; }};\n' for i in range(n)) + "};"),
    ("overrides", lambda n: HEAD + siblings(n) + "};" + "".join(
        f"&x{i} {{ reg = <{i + 1}>; }};\n" for i in range(n))),
    ("deleted", lambda n: HEAD + siblings(n) + "};" + "".join(
        f"/delete-node/ &x{i};\n" for i in range(n))),
])
def test_time_grows_with_the_size(name, source):
    """Eight times the nodes took more than 40 times as long before."""
    def seconds(count):
        data = source(count).encode()
        start = time.process_time()
        assert check_source(data, "board.dts")["failed_rules"] == []
        return time.process_time() - start

    seconds(100)  # load the rules and their data
    small = min(seconds(1000) for _ in range(3))
    assert min(seconds(8000) for _ in range(2)) < 25 * small


def regulators(count, first_input=""):
    return HEAD + "".join(
        f'r{i}: r{i} {{ compatible = "regulator-fixed"; '
        + (f"vin-supply = <&r{i - 1}>; " if i else first_input) + "};\n" for i in range(count)) + "};"


def test_long_supply_chain():
    """PD-003 hit the recursion limit."""
    found = check_source(regulators(5000).encode(), "board.dts")
    assert found["failed_rules"] == []
    assert "PD-003" not in [f["code"] for f in found["findings"]]
    found = check_source(regulators(5000, "vin-supply = <&r4999>;").encode(), "board.dts")
    cycle, = [f for f in found["findings"] if f["code"] == "PD-003"]
    assert cycle["message"].count(" -> ") == 5000


def test_cycles_are_listed_in_the_order_of_the_tree():
    edges = {"a": "bc", "b": "ad", "c": "cd", "d": "b", "e": "f", "f": "ea"}
    tree = dts_to_soc(parse_dts("/dts-v1/; / { };")).power_tree
    from socc.model import Regulator
    for name in edges:
        tree.add_regulator(Regulator(name, "fixed", None, None))
    for name, children in edges.items():
        for child in children:
            tree.add_edge(name, child)
    assert tree.detect_cycles() == [
        list("aba"), list("bdb"), list("cc"), list("efe")]


def test_lookup_after_many_children_were_added_and_deleted():
    """The parser keeps a table of names from some number of children on."""
    text = HEAD + siblings(100) + "};" + """
        / { /delete-node/ n@5; n@6 { new = <1>; }; };
        &x7 { /delete-property/ reg; };
        / { n@5 { again = <1>; }; };
        &{/n@5} { more = <2>; };
        / { /delete-node/ n@8; n@8 { fresh = <1>; }; };
        """
    root, = parse_dts(text)["children"]
    nodes = {child["name"]: child["properties"] for child in root["children"]}
    assert len(root["children"]) == len(nodes) == 100
    assert nodes["n@5"] == {"again": [1], "more": [2]}
    assert nodes["n@6"] == {"compatible": "a,b", "reg": [6], "new": [1]}
    assert nodes["n@7"] == {"compatible": "a,b"}
    assert nodes["n@8"] == {"fresh": [1]}


@pytest.mark.parametrize("command", [
    ["sim", "scenario"], ["sim", "smoke"], ["viz", "power-seq"], ["analyze", "deps"]])
def test_commands_on_a_long_supply_chain(command, tmp_path):
    """The last regulator comes first, so that a walk up from it meets nothing known."""
    head, *lines = regulators(1500).split("\n")
    dts = tmp_path / "rk3588-x.dts"
    dts.write_text("\n".join([head, *reversed(lines[:-1]), lines[-1]]))
    result = CliRunner().invoke(cli, [*command, str(dts)])
    assert result.exit_code == 0 and result.exception is None, result.output[-500:]
