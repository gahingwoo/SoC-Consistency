"""Problems found in the review of 1.7.1: input and output of the commands."""

from __future__ import annotations

import gzip
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from mainline_tree import ensure_tree  # noqa: E402

from socc import boards, config  # noqa: E402
from socc.api import check_source  # noqa: E402
from socc.cli import cli  # noqa: E402
from socc.commands._shared import (  # noqa: E402
    auto_detect_soc, build_registry, detect_soc_from_model,
)
from socc.engine import Checker  # noqa: E402
from socc.live import connector  # noqa: E402
from socc.model import Violation  # noqa: E402

DTS = """/dts-v1/;
/ {
	compatible = "acme,board", "rockchip,rk3588";
	#address-cells = <1>;
	#size-cells = <1>;
	i2c0: i2c@1000 {
		compatible = "rockchip,rk3588-i2c";
		reg = <0x1000 0x100>;
		#address-cells = <1>;
		#size-cells = <0>;
		a@50 { compatible = "a,a"; reg = <0x50>; };
		b@50 { compatible = "b,b"; reg = <0x50>; };
	};
};
"""


def _dtb() -> bytes:
    """``/ { compatible = "acme,board", "rockchip,rk3588"; };`` as dtc compiles it."""
    value = b"acme,board\0rockchip,rk3588\0"
    tree = struct.pack(">IIIII", 1, 0, 3, len(value), 0) + value + b"\0" * (-len(value) % 4)
    tree += struct.pack(">II", 2, 9)
    names = b"compatible\0"
    size = 56 + len(tree) + len(names)
    return struct.pack(">10I", 0xD00DFEED, size, 56, 56 + len(tree), 40, 17, 16, 0,
                       len(names), len(tree)) + bytes(16) + tree + names


DTB = _dtb()


def run(*args, **kwargs):
    return CliRunner().invoke(cli, [str(a) for a in args], **kwargs)


@pytest.fixture
def board(tmp_path):
    path = tmp_path / "board.dts"
    path.write_text(DTS)
    return path


# ── documents ────────────────────────────────────────────────────────────────

def test_the_example_in_the_readme_is_real(tmp_path):
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    source, command, expected = re.search(
        r"```dts\n(.*?)```\n\n```text\n\$ socc ([^\n]*)\n(.*?)```", text, re.S).groups()
    (tmp_path / "linux").symlink_to(ensure_tree())
    (tmp_path / "board.dts").write_text(source)
    result = subprocess.run([sys.executable, "-m", "socc", *command.split()], cwd=str(tmp_path),
                            env={**os.environ, "PYTHONPATH": str(ROOT)}, stdout=subprocess.PIPE)
    assert result.stdout.decode("utf-8") == expected
    assert result.returncode == 3


def test_every_rule_is_in_the_reference_with_its_severity():
    text = (ROOT / "docs" / "rules.md").read_text(encoding="utf-8")
    rows = dict(re.findall(r"^\| ([A-Z]+-\d+) +\| ([EWI]) ", text, re.M))
    rules = {r.code: r.severity[0].upper() for r in build_registry().list_all_rules()}
    assert {code: rows.get(code) for code in rules} == rules


# ── reading input ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("command", [
    ["sim", "smoke"], ["socdef", "check", "--socdef", "x.socdef"], ["generate", "diagram"],
    ["viz", "pinmap", "--soc", "rk3588", "--format", "csv", "-o", "out.csv"]])
def test_a_dtb_is_known_by_its_content(command, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("x.socdef").write_text("soc: rk3588\nvendor: rockchip\n")
    Path("fdt").write_bytes(DTB)
    result = run(*command, "fdt")
    assert result.exit_code == 0, result.output
    Path("cut").write_bytes(DTB[:60])
    result = run(*command, "cut")
    assert result.exit_code == 1 and "cut short" in result.output
    assert "Preprocess it" not in result.output


def test_pinmap_fails_if_it_cannot_read_the_board(tmp_path):
    source = tmp_path / "raw.dts"
    source.write_text('#include "rk3588.dtsi"\n')
    result = run("viz", "pinmap", source, "--soc", "rk3588", "-o", tmp_path / "o.html")
    assert result.exit_code == 1 and "Preprocess it first" in result.output
    assert not (tmp_path / "o.html").exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes")
def test_a_pipe_is_no_passed_check(tmp_path):
    pipe = tmp_path / "pipe.dts"
    os.mkfifo(str(pipe))
    writer = threading.Thread(target=lambda: pipe.write_text(DTS), daemon=True)
    writer.start()
    result = run("check", pipe)
    assert result.exit_code == 1 and "this is a pipe" in result.output


def test_live_check_needs_no_dtc(monkeypatch):
    def ssh(args, stdout, **kwargs):
        assert args[0] == "ssh"
        stdout.write(DTB)
        return SimpleNamespace(returncode=0, stderr=b"")
    monkeypatch.setattr(connector.subprocess, "run", ssh)
    model, path = connector.extract_live_dts("root@board")
    for name in (path, Path(path).with_suffix(".dtb")):
        Path(name).unlink()
    assert model.name == "rk3588"


def test_the_old_name_of_sim_failure_reads_a_dtb(tmp_path):
    (tmp_path / "b.dtb").write_bytes(DTB)
    result = run("simulate", "failure", "vcc", tmp_path / "b.dtb")
    assert "Simulated failure: 'vcc'" in result.output, result.output


def test_the_api_reads_no_file(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("opened a file or started a program")
    check_source(DTS.encode())  # load the data files of socc first
    monkeypatch.setattr(Path, "read_bytes", refuse)
    monkeypatch.setattr(Path, "read_text", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr("builtins.open", refuse)
    result = check_source(DTS.encode())
    assert [f["code"] for f in result["findings"]].count("BUS-404") == 1


# ── output ───────────────────────────────────────────────────────────────────

def test_a_path_that_cannot_be_written_is_no_traceback(board, tmp_path):
    for command in (["decompile"], ["generate", "headers"], ["analyze", "irq"], ["check"]):
        result = run(*command, board, "-o", tmp_path / "missing" / "out")
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit), command
        assert "No such file or directory" in result.output


@pytest.mark.skipif(sys.platform == "win32", reason="no pty")
def test_control_characters_do_not_reach_the_terminal(tmp_path):
    import pty
    source = tmp_path / "evil.dts"
    source.write_text(r'/dts-v1/; / { chosen { bootargs = "\x1b]0;title\x07\x1b[2J"; }; };')
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-m", "socc", "sim", "trace", "/chosen", str(source), "--color"],
        stdout=slave, stderr=slave, stdin=slave, env={**os.environ, "PYTHONPATH": str(ROOT)})
    os.close(slave)
    output = b""
    while True:
        try:
            block = os.read(master, 65536)
        except OSError:  # Linux, once the other end is closed
            break
        if not block:
            break
        output += block
    os.close(master)
    assert process.wait() == 0
    assert rb"\x1b]0;title\x07\x1b[2J" in output
    assert b"\x1b[" in output  # colours stay
    assert not re.search(rb"\x07|\x1b(?!\[[0-9;]*m)", output)


def test_sarif_names_the_file_and_the_node(board, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = run("check", board, "--format", "sarif", "-o", "out.sarif")
    assert result.exit_code == 3
    results = json.loads(Path("out.sarif").read_text())["runs"][0]["results"]
    [place] = next(r for r in results if r["ruleId"] == "BUS-404")["locations"]
    assert place["physicalLocation"] == {
        "artifactLocation": {"uri": "board.dts"}, "region": {"startLine": 12}}
    assert place["logicalLocations"] == [{"fullyQualifiedName": "/i2c@1000/b@50"}]


def test_annotations_are_escaped():
    violation = Violation(code="X-1", severity="error", message="50%\r::error::fake\nend",
                          impact="", suggestion="", location="/a", source_file="a,b:c.dts")
    text = Checker(build_registry()).generate_report([violation], "annotations")
    assert text == ("::error file=a%2Cb%3Ac.dts,title=[X-1] socc"
                    "::50%25%0D::error::fake%0Aend")


# ── settings and other files ─────────────────────────────────────────────────

@pytest.mark.parametrize("text, problem", [
    ("- a", "must be a mapping"), ("a: [", "cannot be read"), ("[" * 100000, "cannot be read"),
    ("ignore_rule: [X-1]", "unknown setting 'ignore_rule'"),
    ("ignore_rules: X-1", "must be a list"), ("min_severity: fatal", "must be one of"),
    ("format: [text]", "must be one of")])
def test_a_wrong_setting_is_reported(text, problem, tmp_path, capsys):
    (tmp_path / ".socc.yaml").write_text(text)
    assert config.load_config(str(tmp_path)) == config.DEFAULT_CONFIG
    assert problem in capsys.readouterr().err


def test_the_sample_config_is_accepted(tmp_path, capsys):
    (tmp_path / ".socc.yaml").write_text(config.SAMPLE_CONFIG)
    assert config.load_config(str(tmp_path)) == config.DEFAULT_CONFIG
    assert capsys.readouterr().err == ""


def test_an_unknown_default_soc_is_no_passed_check(board, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path(".socc.yaml").write_text("default_soc: rk3588s")
    result = run("check", board)
    assert result.exit_code == 1 and "Did you mean" in result.output
    Path(".socc.yaml").write_text("default_soc: RK3588")
    assert run("check", board).exit_code == 3


def test_a_bom_without_parts_is_no_passed_audit(board, tmp_path):
    table = tmp_path / "bom.csv"
    table.write_text("a;b\n1;2\n")
    result = run("audit", "bom", board, table)
    assert result.exit_code == 1 and "no row with a part number" in result.output
    header = re.search(r"e\.g\. (.*)", result.output).group(1)
    table.write_text(header + "\nU1,NOPART,I2C,0,0x51\n")
    assert run("audit", "bom", board, table).exit_code == 0


@pytest.mark.parametrize("content", [b"\xff\xfe", b"- [", b"- a", b"[" * 100000])
def test_files_that_are_no_yaml(content, board, tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(content)
    (tmp_path / "config").write_text("CONFIG_OF=y\n")
    for command in (["socdef", "validate", bad], ["socdef", "check", board, "--socdef", bad],
                    ["audit", "kernel", board, "--config", tmp_path / "config", "--compat-db", bad],
                    ["check", board, "--constraints", bad]):
        result = run(*command)
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit), command
        assert "bad.yaml" in result.output


@pytest.mark.parametrize("answer", [
    b"\x00\xff\n\n",
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nff\r\nabc",
    b"HTTP/1.1 200 OK\r\nX: " + b"a" * 70000 + b"\r\n\r\n",
    b"HTTP/1.1 302 Found\r\nLocation: http://[bad\r\n\r\n"])
def test_a_broken_answer_is_an_error_message(answer, tmp_path, monkeypatch):
    monkeypatch.setattr(boards, "cache_file", lambda: tmp_path / "boards.json")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        connection, _ = server.accept()
        connection.recv(65536)
        connection.sendall(answer)
        connection.close()
    threading.Thread(target=serve, daemon=True).start()
    with pytest.raises(boards.BoardDataError, match="cannot download"):
        boards.download(f"http://127.0.0.1:{server.getsockname()[1]}/")
    server.close()
    assert not (tmp_path / "boards.json").exists()


@pytest.mark.parametrize("content", [
    b"\x1f\x8b\x08garbage", gzip.compress(b"{}")[:-9]], ids=["garbage", "cut"])
def test_a_damaged_data_file_is_an_error_message(content, tmp_path):
    (tmp_path / "boards.json").write_bytes(content)
    result = run("board", "x", "--data", tmp_path / "boards.json")
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)


# ── SoC names ────────────────────────────────────────────────────────────────

def test_a_name_inside_a_word_is_no_soc():
    # arch/arm64/boot/dts/ti/k3-am642-tqma64xxl-mbax4xxl.dts
    root = SimpleNamespace(properties={"compatible": [
        "tq,am642-tqma6442l-mbax4xxl", "tq,am642-tqma6442l", "ti,am642"]})
    assert detect_soc_from_model(SimpleNamespace(nodes={"/": root})) == "unknown"
    names = {"k3-am642-tqma64xxl-mbax4xxl.dts": "unknown", "mt7986a-bananapi-bpi-r3.dts": "unknown",
             "sun50i-a64-pine64.dts": "sun50i-a64", "pine-a64.dts": "sun50i-a64",
             "h6-board.dts": "sun50i-h6", "board-h6.dts": "sun50i-h6",
             "sm1-board.dts": "meson-sm1"}
    assert {name: auto_detect_soc(name) for name in names} == names


# ── package ──────────────────────────────────────────────────────────────────

def test_dependencies_are_imported():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.findall(r'"([\w-]+)', re.search(r"\ndependencies = \[(.*?)\]", text, re.S).group(1))
    sources = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "socc").rglob("*.py"))
    modules = {"pyyaml": yaml.__name__}
    for name in declared:
        assert re.search(rf"^\s*import {modules.get(name, name)}\b", sources, re.M), name


def test_check_reads_a_dtb_without_an_option(tmp_path):
    dts = tmp_path / "board.dts"
    dts.write_text('/dts-v1/; / { compatible = "a,b", "rockchip,rk3588"; };')
    dtb = tmp_path / "board.dtb"
    subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
    result = subprocess.run([sys.executable, "-m", "socc", "check", str(dtb), "--format", "json"],
                            capture_output=True, universal_newlines=True, cwd=str(ROOT))
    assert "violations" in json.loads(result.stdout) and "SoC: rk3588" in result.stderr
    assert "Note:" not in result.stderr


@pytest.mark.parametrize("compatible, words", [
    ("mediatek,mt8195", "only the common rules ran"), ("allwinner,sun55i-a733", "was not tested")])
def test_check_says_when_the_soc_is_not_covered(tmp_path, compatible, words):
    dts = tmp_path / "board.dts"
    dts.write_text(f'/dts-v1/; / {{ compatible = "a,b", "{compatible}"; }};')
    result = subprocess.run([sys.executable, "-m", "socc", "check", str(dts), "--format", "json"],
                            capture_output=True, universal_newlines=True, cwd=str(ROOT))
    assert words in result.stderr and "violations" in json.loads(result.stdout)


@pytest.mark.parametrize("command", [["check", "--format", "json"], ["analyze", "bounds"]])
def test_the_soc_comes_from_the_compatible_not_from_the_file_name(tmp_path, command):
    dts = tmp_path / "nas-h6-v2.dts"
    dts.write_text('/dts-v1/; / { compatible = "radxa,rock-5b", "rockchip,rk3588"; '
                   'g: gpio@fd8a0000 { compatible = "rockchip,gpio-bank"; gpio-controller; #gpio-cells = <2>; };'
                   ' led { gpios = <&g 40 0>; }; };')
    result = CliRunner().invoke(cli, [*command, str(dts)])
    assert "BND-001" in result.output and "AW-" not in result.output
