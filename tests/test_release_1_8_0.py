"""Faults found in the review of release 1.8.0, all without network or kernel tree."""

import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from mainline_tree import ensure_tree  # noqa: E402
from socc import preprocess  # noqa: E402
from socc.api import check_source
from socc.cli import cli
from socc.commands._shared import build_registry
from socc.preprocess import _find_cpp, include_path

ROOT = Path(__file__).resolve().parent.parent
HEAD = '/dts-v1/;\n/ { #address-cells = <1>; #size-cells = <1>; compatible = "x,board", "rockchip,rk3588"; };\n'
README = (ROOT / "README.md").read_text(encoding="utf-8")


def run(*args):
    # click before 8.2 keeps stderr apart only on request
    split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
    return CliRunner(**split).invoke(cli, [str(a) for a in args])


@pytest.fixture(params=["installed", "own"])
def preprocessor(request, monkeypatch):
    if request.param == "own":
        monkeypatch.setattr("socc.preprocess._find_cpp", lambda: None)
    elif _find_cpp() is None:
        pytest.skip("no C preprocessor")


@pytest.fixture
def kernel(tmp_path):
    """A kernel source tree with one SoC and one board."""
    tree = tmp_path / "linux"
    dts = tree / "arch" / "arm64" / "boot" / "dts" / "rockchip"
    dts.mkdir(parents=True)
    (tree / "include" / "dt-bindings").mkdir(parents=True)
    (tree / "scripts" / "dtc" / "include-prefixes").mkdir(parents=True)
    (tree / "include" / "dt-bindings" / "irq.h").write_text("#define LEVEL 4\n" + "\n" * 50)
    (tree / "scripts" / "dtc" / "include-prefixes" / "shared.dtsi").write_text("/ { shared { }; };\n")
    (dts / "soc.dtsi").write_text(
        '#include <dt-bindings/irq.h>\n#include <shared.dtsi>\n' + HEAD.partition("\n")[2]
        + "/ { uart: serial@100 { reg = <0x100 LEVEL>; }; };\n")
    (dts / "board.dts").write_text('/dts-v1/;\n#include "soc.dtsi"\n&uart { status = "okay"; };\n')
    return tree


# ── a board and its kernel tree ──────────────────────────────────────────────

def test_headers_of_the_kernel_tree_of_a_board_are_found(kernel, preprocessor, monkeypatch):
    folder = kernel / "arch/arm64/boot/dts/rockchip"
    assert run("check", folder / "board.dts", "--preprocess").exit_code == 0
    monkeypatch.chdir(folder)
    assert run("check", "board.dts", "--preprocess").exit_code == 0


def test_a_kernel_tree_can_be_named_for_a_board_outside(kernel, preprocessor, tmp_path):
    folder = kernel / "arch/arm64/boot/dts/rockchip"
    board = shutil.copy(folder / "board.dts", tmp_path / "board.dts")
    refused = run("check", board, "--preprocess")
    assert refused.exit_code == 1 and "--include <linux>" in refused.stderr
    for given in (kernel, kernel / "include"):
        result = run("check", board, "--preprocess", "--include", given, "--include", folder)
        assert result.exit_code == 0, result.stderr


def test_a_given_directory_comes_before_the_kernel_tree(kernel, tmp_path):
    found = include_path(str(kernel / "arch/arm64/boot/dts/rockchip/board.dts"), [str(tmp_path)])
    assert found[1] == str(tmp_path) and found[2].endswith("include") and len(found) == 4
    assert include_path(str(tmp_path / "x.dts")) == [str(tmp_path)]


@pytest.mark.parametrize("command", [
    ["generate", "docs", "-o", "out.md"], ["audit", "bindings"], ["sim", "smoke"], ["viz", "power-seq"],
    ["audit-kernel", "--config", "config"], ["analyze", "irq"]])
def test_all_commands_take_kernel_source(command, kernel, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("config").write_text("CONFIG_OF=y\n")
    board = kernel / "arch/arm64/boot/dts/rockchip/board.dts"
    refused = run(*command, board)
    assert refused.exit_code == 1 and "--preprocess --include <linux>" in refused.stderr
    done = run(*command, board, "--preprocess")
    assert done.exit_code == 0, done.output


# ── messages ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("line,message", [
    ("&gone { };", "&gone not found (board.dts:5)"),
    ('&uart { status = "okay" };', "at board.dts:5, column"),
    ("&uart { UNKNOWN };", "at board.dts:5, column")])
@pytest.mark.parametrize("command", [["check"], ["analyze", "irq"]])
def test_error_after_the_preprocessor_names_the_line_of_the_file(
        line, message, command, kernel, preprocessor, monkeypatch):
    folder = kernel / "arch/arm64/boot/dts/rockchip"
    monkeypatch.chdir(folder)
    Path("board.dts").write_text('/dts-v1/;\n#include "soc.dtsi"\n\n/* text */\n' + line + "\n")
    result = run(*command, "board.dts", "--preprocess")
    assert result.exit_code == 1 and message in result.stderr
    assert "run with --preprocess" not in result.stderr
    if command == ["check"] and "gone" not in line:
        assert message in run("check", "board.dts", "--preprocess", "--skip-missing").stderr


def test_error_in_an_included_file_names_that_file(kernel, monkeypatch):
    folder = kernel / "arch/arm64/boot/dts/rockchip"
    with (folder / "soc.dtsi").open("a") as handle:
        handle.write("/ { x = <1 };\n")
    assert re.search(r"soc\.dtsi:5\b", run("check", folder / "board.dts", "--preprocess").stderr)


def test_suggested_command_works_as_it_is(kernel, preprocessor, tmp_path):
    board = tmp_path / "my board.dts"
    board.write_text('/dts-v1/;\n#include "soc.dtsi"\n&uart { };\n&gone { };\n')
    options = ["--include", kernel / "arch/arm64/boot/dts/rockchip"]
    refused = run("check", board, "--preprocess", *options)
    command = refused.stderr.strip().splitlines()[-1].split("socc check ", 1)[1]
    import shlex
    assert "--skip-missing" in command
    result = run("check", *shlex.split(command))
    assert result.exit_code == 0 and "SE-002" in result.stdout
    # the report says it, so not twice on a terminal
    assert "incomplete" not in result.stderr
    assert "incomplete" in run("check", *shlex.split(command), "--format", "json").stderr


# ── hostile input ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["@args.dts", "-x.dts", "dir/@args.dts", "@args/x.dts"])
def test_a_file_name_is_no_option_of_the_preprocessor(name, tmp_path, monkeypatch):
    if _find_cpp() is None:
        pytest.skip("no C preprocessor")
    monkeypatch.chdir(tmp_path)
    Path(name).parent.mkdir(exist_ok=True)
    Path(name).write_text(HEAD)
    for path in ("args.dts", "args", "dir/args.dts"):
        if Path(path).parent.is_dir():
            Path(path).write_text("-E -o written.txt -x c other.c\n")
    Path("other.c").write_text("text\n")
    result = run("check", "--no-cache", "--preprocess", "--", name)
    assert not Path("written.txt").exists()
    assert result.exit_code == 0, result.stderr


def test_report_on_a_tree_in_one_line_is_not_huge(tmp_path):
    board = tmp_path / "board.dts"
    board.write_text(HEAD + "/ { " + " ".join(
        f'u@{i:x} {{ compatible = "x,y"; reg = <{i + 1} 1>; }};' for i in range(300)) + " };\n")
    result = run("check", board, "--no-cache")
    assert result.stdout.count("MM-006") == 300 and len(result.stdout) < 500_000


def test_many_undefined_labels_take_no_quadratic_time():
    text = HEAD + "/ { n { " + "".join(f"a{i} = <&q{i}>; " for i in range(12000)) + "}; };"
    start = time.time()
    assert check_source(text.encode())["summary"]["warning"] == 12000
    assert time.time() - start < 12  # 1 s; more than 2 s for this rule alone before


def test_amp_audit_gives_the_same_report_each_time(tmp_path):
    board = tmp_path / "board.dts"
    board.write_text(HEAD + "/ { pd: pd { #power-domain-cells = <1>; }; " + "".join(
        f'd{i} {{ compatible = "x,y"; power-domains = <&pd {i}>{extra}; }}; ' for i, extra in
        [(i, "") for i in range(8)] + [(8, "".join(f", <&pd {i}>" for i in range(8)))]) + "};\n")
    reports = set()
    for seed in range(4):
        reports.add(subprocess.run(
            [sys.executable, "-m", "socc", "audit", "amp", str(board), str(board)], cwd=str(ROOT),
            env={**os.environ, "PYTHONHASHSEED": str(seed)}, stdout=subprocess.PIPE).stdout)
    assert len(reports) == 1 and b"AMP-003" in reports.pop()


def test_data_files_are_part_of_the_cache_key(monkeypatch, tmp_path):
    from socc import cache
    package = tmp_path / "socc"
    package.mkdir()
    (package / "cache.py").write_text("")
    monkeypatch.setattr(cache, "__file__", str(package / "cache.py"))
    keys = set()
    for text in ("{}", "[]"):
        (package / "bindings.json").write_text(text)
        cache._code_fingerprint.cache_clear()
        keys.add(cache._code_fingerprint())
    cache._code_fingerprint.cache_clear()
    assert len(keys) == 2


# ── documentation ────────────────────────────────────────────────────────────

def test_readme_describes_the_result_of_check_source():
    section = README.split("## Use from Python")[1].split("\n## ")[0]
    result = check_source((HEAD + '/ { u@1 { compatible = "x,y"; reg = <2 1>; }; };').encode())
    rows = " ".join(line.split("|")[1] for line in section.splitlines() if line.startswith("| `"))
    names = set(re.findall(r"`(\w+)`", rows))
    parameters = set(inspect.signature(check_source).parameters)
    assert names == set(result) | parameters
    for key in [*result["findings"][0], *result["rules"]]:
        assert f"`{key}`" in section, key


def test_rule_of_the_development_guide_works(tmp_path):
    """The guide used names that BaseRule does not have."""
    text = (ROOT / "docs" / "development.md").read_text(encoding="utf-8")
    code = re.search(r"### 2\. Implement BaseRule\n\n```python\n(.*?)```", text, re.S).group(1)
    (tmp_path / "rule.py").write_text(
        code + "\n\ndef register(registry):\n    registry.register(PD099RailWithoutVoltage())\n")
    assert "PD-099" not in {rule.code for rule in build_registry().list_all_rules()}
    board = tmp_path / "board.dts"
    board.write_text(HEAD + '/ { r { compatible = "regulator-fixed"; regulator-name = "r"; }; };\n')
    result = run("check", board, "--rules-dir", tmp_path, "--no-cache")
    assert "PD-099" in result.stdout, result.output


@pytest.mark.parametrize("name", ["README.md", "docs/rules.md", "docs/design.md", "docs/development.md"])
def test_rows_of_a_table_follow_its_head(name):
    """After an empty line GitHub shows the rows as text."""
    lines = re.sub(r"```.*?```", "", (ROOT / name).read_text(encoding="utf-8"), flags=re.S).splitlines()
    loose = [line for before, line, after in zip(lines, lines[1:], lines[2:])
             if line.startswith("|") and not before.startswith("|") and not re.match(r"\|[\s:|-]+$", after)]
    assert loose == []


# ── the monthly update ───────────────────────────────────────────────────────

def _update(tmp_path, meanwhile):
    """Run open_update_pr.sh in a clone; *meanwhile* changes the origin before it."""
    env = {**os.environ, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "BRANCH": "mainline-update"}

    def git(folder, *args):
        return subprocess.run(["git", "-c", "user.name=Owner", "-c", "user.email=x@example.org", *args],
                              cwd=str(tmp_path / folder), env=env, check=True, stdout=subprocess.PIPE,
                              universal_newlines=True).stdout

    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "gh").write_text("#!/bin/sh\n")
    (tmp_path / "bin" / "gh").chmod(0o755)
    env["PATH"] = f"{tmp_path / 'bin'}{os.pathsep}{env['PATH']}"
    (tmp_path / "origin").mkdir()
    git("origin", "init", "-q")
    git("origin", "checkout", "-q", "-b", "main")
    data = tmp_path / "origin" / "data"
    data.write_text("".join(f"{i}\n" for i in range(30)))
    (tmp_path / "origin" / "scripts").mkdir()
    (tmp_path / "origin" / "scripts" / "mainline_tree.py").write_text("")
    git("origin", "add", "-A")
    git("origin", "commit", "-q", "-m", "start")
    data.write_text(data.read_text().replace("20\n", "twenty\n"))
    (tmp_path / "patch").write_text(git("origin", "diff", "--binary"))
    git("origin", "checkout", "-q", "data")
    meanwhile(data, lambda *args: git("origin", *args))
    subprocess.run(["git", "clone", "-q", "origin", "work"], cwd=str(tmp_path), env=env, check=True)
    result = subprocess.run(["sh", str(ROOT / "scripts" / "open_update_pr.sh"), "../patch", "../patch"],
                            cwd=str(tmp_path / "work"), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, universal_newlines=True)
    return result, git


def test_update_works_if_main_moved_and_stops_on_a_conflict(tmp_path):
    def other_line(data, git):
        data.write_text("new\n" * 5 + data.read_text())
        git("commit", "-q", "-am", "moved")

    def same_line(data, git):
        data.write_text(data.read_text().replace("20\n", "XX\n"))
        git("commit", "-q", "-am", "moved")

    for folder, change in (("a", other_line), ("b", same_line)):
        (tmp_path / folder).mkdir()
        result, git = _update(tmp_path / folder, change)
        pushed = "mainline-update" in git("origin", "branch", "--list")
        if folder == "a":
            assert result.returncode == 0 and pushed, result.stdout
            text = git("origin", "show", "mainline-update:data")
            assert "twenty" in text and text.startswith("new")
        else:
            assert result.returncode == 1 and not pushed and "run the workflow again" in result.stdout


def test_update_does_not_overwrite_a_push_during_its_run(tmp_path):
    """The branch is looked at first and written last; a person may push between."""
    script = (ROOT / "scripts" / "open_update_pr.sh").read_text()
    race = tmp_path / "race.sh"
    race.write_text(script.replace(
        "git push -q", "(cd ../origin && git branch mainline-update main)\ngit push -q", 1))
    result, git = _update(tmp_path, lambda data, git: None)
    assert result.returncode == 0, result.stdout
    git("origin", "branch", "-D", "mainline-update")
    main = git("origin", "rev-parse", "main")
    git("work", "checkout", "-q", "main")
    result = subprocess.run(["sh", str(race), "../patch", "../patch"], cwd=str(tmp_path / "work"),
                            env={**os.environ, "BRANCH": "mainline-update"}, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, universal_newlines=True)
    assert result.returncode != 0
    assert git("origin", "rev-parse", "mainline-update") == main


@pytest.mark.parametrize("with_cpp", [True, False])
def test_board_outside_the_kernel_tree_finds_the_dtsi_of_its_soc(tmp_path, monkeypatch, with_cpp):
    board = tmp_path / "my-board.dts"
    board.write_text('/dts-v1/;\n#include <dt-bindings/gpio/gpio.h>\n#include "rk3588.dtsi"\n'
                     '/ { compatible = "me,board", "rockchip,rk3588"; };\n')
    if not with_cpp:
        monkeypatch.setattr(preprocess, "_find_cpp", lambda: None)
    text = preprocess.preprocess_file(str(board), [str(ensure_tree())])
    assert "serial@feb50000" in text


def test_line_of_a_new_node_of_the_board_after_preprocessing(tmp_path):
    """As in Armbian's rk3588-cyber-aib.dts, where the line of &i2c2 was given for the regulator."""
    board = tmp_path / "my-board.dts"
    board.write_text('/dts-v1/;\n#include "rk3588.dtsi"\n/ {\n\tcompatible = "me,board", "rockchip,rk3588";\n'
                     '\tmy_switch: my-switch-regulator {\n\t\tcompatible = "regulator-fixed";\n'
                     '\t\tregulator-name = "x";\n\t\tpinctrl-0 = <&my_en>;\n\t};\n};\n'
                     '&pinctrl { my { my_en: my-en { rockchip,pins = <0 15 0 &pcfg_pull_none>; }; }; };\n'
                     '&i2c2 {\n\tpinctrl-0 = <&i2c2m0_xfer>;\n\tstatus = "okay";\n};\n')
    result = CliRunner().invoke(cli, ["check", str(board), "--preprocess", "--include", str(ensure_tree()),
                                      "--format", "json"])
    found = [v for v in json.loads(result.output[result.output.index("{"):])["violations"] if v["code"] == "PIN-203"]
    assert [(v["location"], v["line"]) for v in found] == [("/my-switch-regulator", 5)]
