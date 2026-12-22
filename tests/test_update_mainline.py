"""The monthly update of the pinned kernel commit, without network."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import mainline_tree  # noqa: E402
import update_mainline  # noqa: E402

A, B, C = "a" * 40, "b" * 40, "c" * 40
TAGS = f"""{C}\trefs/tags/v7.9
{A}\trefs/tags/v7.9^{{}}
{C}\trefs/tags/v7.10
{B}\trefs/tags/v7.10^{{}}
{C}\trefs/tags/v7.11-rc1^{{}}
{C}\trefs/tags/v2.6.39.1^{{}}
"""


def test_newest_release_is_no_candidate_and_no_tag_object():
    assert update_mainline.newest_release(TAGS) == ("v7.10", B)
    with pytest.raises(ValueError):
        update_mainline.newest_release("")


@pytest.mark.parametrize("times,expected", [([2, 1], ("v7.10", B)), ([1, 2], None)])
def test_the_pin_never_goes_back(times, expected, monkeypatch):
    """The pin may be a commit after the newest release."""
    monkeypatch.setattr(mainline_tree, "_git", lambda *args: TAGS)
    monkeypatch.setattr(update_mainline, "commit_time", lambda *commits: times)
    assert update_mainline.resolve(None) == expected
    assert update_mainline.resolve("v7.9") == ("v7.9", A)
    with pytest.raises(ValueError):
        update_mainline.resolve("v8.0")


def test_move_pin():
    text = (ROOT / "scripts" / "mainline_tree.py").read_text(encoding="utf-8")
    once = update_mainline.move_pin(text, "v7.9", A)
    twice = update_mainline.move_pin(once, "v7.10", B)
    assert f'MAINLINE_COMMIT = "{B}"  # v7.10\n' in twice and A not in twice
    scope = {}
    exec(compile(twice, "mainline_tree.py", "exec"), {**scope, "__name__": "x"})  # noqa: S102


def test_summary_names_what_changed():
    expected = {"boards": {"nxp/x": ["a.dts"], "rockchip": ["r.dts"]},
                "check": {"a.dts": ["error MM-006 /x@1"]}, "analyze": {}, "unreviewed": []}
    data = {"rockchip/rk1": {"supply_ranges": [
        {"block": "npu", "property": "npu-supply", "min_uv": 1, "max_uv": 950000, "boards": 3}],
        "list": ["one"]}}
    old = {"data": {k: dict(update_mainline._leaves(v)) for k, v in data.items()}, "expected": expected}
    data["rockchip/rk1"]["supply_ranges"][0].update(max_uv=1000000, boards=4)
    data["rockchip/rk1"]["list"] = ["two"]
    new = {"data": {k: dict(update_mainline._leaves(v)) for k, v in data.items()},
           "expected": {"boards": {"nxp/x": ["a.dts"], "rockchip": ["r.dts", "n.dts"]},
                        "check": {"n.dts": ["error PIN-203 /serial@1"]}, "analyze": {},
                        "unreviewed": ["n.dts: error PIN-203 /serial@1"]}}
    text = update_mainline.summary("v9", B, A, old, new, ["gen_x.py: boom"], "all 5 pass.")
    for part in ("### Steps that failed (1)", "gen_x.py: boom", "### New boards (1)", "rockchip: n.dts",
                 "### Findings without a review (1)", "### New findings (1)", "### Findings that are gone (1)",
                 "rockchip/rk1: supply_ranges[npu npu-supply].max_uv: 950000 -> 1000000",
                 "rockchip/rk1: list: two added", "rockchip/rk1: list: one removed"):
        assert part in text, part
    assert "boards: 3" not in text
    # outside a code block, serial@1 could notify a user of GitHub
    assert "@" not in "".join(text.split("```")[::2])


def test_summary_fits_into_a_pull_request():
    expected = {"boards": {}, "check": {}, "analyze": {}, "unreviewed": ["x" * 900] * 500}
    side = {"data": {}, "expected": expected}
    text = update_mainline.summary("v9", B, A, side, side, [], "")
    assert len(text) < 65536 and text.count("```") % 2 == 0


def test_workflow_can_only_write_its_branch():
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "mainline.yml").read_text(encoding="utf-8"))
    assert workflow["permissions"] == {}
    jobs = workflow["jobs"]
    assert jobs["update"]["permissions"] == {"contents": "read"}
    assert jobs["pull-request"]["permissions"] == {"contents": "write", "pull-requests": "write"}
    assert all(job["timeout-minutes"] for job in jobs.values())


# ── the pull request ─────────────────────────────────────────────────────────

GH = """#!/bin/sh
echo "$@" >> "$GH_LOG"
case "$1 $2" in "pr list") cat "$GH_OPEN" 2>/dev/null || true;; "pr create") echo 7 > "$GH_OPEN";; esac
"""


@pytest.fixture
def repository(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "BRANCH": "mainline-update",
           "GH_LOG": str(tmp_path / "gh.log"), "GH_OPEN": str(tmp_path / "open"),
           "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}"}
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "gh").write_text(GH)
    (tmp_path / "bin" / "gh").chmod(0o755)
    work = tmp_path / "work"

    def git(*args, author="Owner"):
        return subprocess.run(["git", "-c", f"user.name={author}", "-c", "user.email=x@example.org", *args],
                              cwd=str(work), env=env, check=True, stdout=subprocess.PIPE,
                              universal_newlines=True).stdout

    work.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "origin.git")], check=True, env=env)
    git("init", "-q")
    git("checkout", "-q", "-b", "main")
    (work / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "mainline_tree.py", work / "scripts")
    git("add", "-A")
    git("commit", "-q", "-m", "start")
    git("remote", "add", "origin", str(tmp_path / "origin.git"))
    git("push", "-q", "origin", "main")

    def update(tag, commit):
        git("checkout", "-q", "main")
        pin = work / "scripts" / "mainline_tree.py"
        pin.write_text(update_mainline.move_pin(pin.read_text(encoding="utf-8"), tag, commit), encoding="utf-8")
        (tmp_path / "patch").write_text(git("diff", "--binary"))
        git("checkout", "-q", "--", ".")
        (tmp_path / "body").write_text(tag)
        return subprocess.run(["sh", str(ROOT / "scripts" / "open_update_pr.sh"), str(tmp_path / "patch"),
                               str(tmp_path / "body")], cwd=str(work), env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, universal_newlines=True)
    return git, update, tmp_path


def test_one_pull_request_is_opened_and_then_updated(repository):
    git, update, folder = repository
    main = git("rev-parse", "origin/main")
    for tag, commit in (("v7.9", A), ("v7.10", B)):
        result = update(tag, commit)
        assert result.returncode == 0, result.stdout
        git("fetch", "-q", "origin")
        assert f'"{commit}"  # {tag}' in git("show", "origin/mainline-update:scripts/mainline_tree.py")
        assert git("rev-list", "--count", "origin/main..origin/mainline-update").strip() == "1"
    log = (folder / "gh.log").read_text()
    assert log.count("pr create") == 1 and "pr edit 7 --title Update the mainline data to Linux v7.10" in log
    assert git("rev-parse", "origin/main") == main and git("ls-remote", "--tags", "origin") == ""


def test_commits_of_a_person_are_not_overwritten(repository):
    git, update, _ = repository
    assert update("v7.9", A).returncode == 0
    git("commit", "-q", "--allow-empty", "-m", "my fix")
    git("push", "-q", "origin", "mainline-update")
    result = update("v7.10", B)
    assert result.returncode == 1 and "has commits of Owner" in result.stdout
