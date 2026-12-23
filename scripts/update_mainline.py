"""Move the pin to the newest mainline release and regenerate everything that depends on it.

Usage: python scripts/update_mainline.py [--to REF] [--summary FILE] [--no-tests]

Without --to the newest release tag (vX.Y, no -rc) is taken, if its commit is younger
than the pinned one; otherwise nothing is changed.  Then the generators run, the
expected findings are written, and the tests are run.  The summary (Markdown) says what
changed: boards, limits, findings, and the result of each step.  A generator or test
that fails is reported there and does not stop the rest, so that the reader sees it.

Only files are changed; .github/workflows/mainline.yml pushes them to main.
Exit code: 0 if all went well or there is nothing to do, 1 on an error before files were
changed, 2 if a person has to look at the result: a generator or test failed, or a finding
on a mainline board has no review.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import yaml  # noqa: E402

import mainline_tree  # noqa: E402

PIN = ROOT / "scripts" / "mainline_tree.py"
EXPECTED = ROOT / "tests" / "mainline_expected.json"
SOC_DATA = ROOT / "socc" / "data" / "soc"
# In this order: the findings depend on the data
GENERATORS = ("gen_rockchip_data.py", "gen_soc_data.py", "gen_binding_data.py",
              "gen_kernel_db.py", "gen_expected.py")
GENERATOR_TIMEOUT = 40 * 60
TEST_TIMEOUT = 80 * 60
TEST_PARTS = 4
MAX_ROWS = 150  # per list
MAX_TEXT = 60000  # GitHub takes 65,536 characters


# ── which commit ─────────────────────────────────────────────────────────────

def newest_release(ls_remote: str) -> Tuple[str, str]:
    """(tag, commit) of the highest vX.Y in the output of ``git ls-remote --tags``."""
    # The line with ^{} has the commit, the other one the tag object
    found = re.findall(r"^([0-9a-f]{40})\trefs/tags/v(\d+)\.(\d+)\^\{\}$", ls_remote, re.M)
    if not found:
        raise ValueError("no release tag found")
    commit, major, minor = max(found, key=lambda row: (int(row[1]), int(row[2])))
    return f"v{major}.{minor}", commit


def commit_time(*commits: str) -> List[int]:
    """Committer dates; fetches the commits without their files."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        mainline_tree._git(folder, "init", "-q", "--bare")
        mainline_tree._git(folder, "fetch", "-q", "--depth", "1", "--filter=tree:0",
                           mainline_tree.MAINLINE_URL, *commits)
        return [int(mainline_tree._git(folder, "log", "-1", "--no-show-signature", "--format=%ct", c))
                for c in commits]


def resolve(ref: Optional[str]) -> Optional[Tuple[str, str]]:
    """(name, commit) to move to, or None if the pin is as new as the newest release."""
    if ref and re.fullmatch(r"[0-9a-f]{40}", ref):
        return ref[:12], ref
    tags = mainline_tree._git(ROOT, "ls-remote", "--tags", mainline_tree.MAINLINE_URL, "v*")
    if ref:
        match = re.search(rf"^([0-9a-f]{{40}})\trefs/tags/{re.escape(ref)}\^\{{\}}$", tags, re.M)
        if not match:
            raise ValueError(f"there is no tag {ref}")
        return ref, match.group(1)
    tag, commit = newest_release(tags)
    if commit == mainline_tree.MAINLINE_COMMIT:
        return None
    new, old = commit_time(commit, mainline_tree.MAINLINE_COMMIT)
    return (tag, commit) if new > old else None


def move_pin(text: str, name: str, commit: str) -> str:
    new, count = re.subn(r'^MAINLINE_COMMIT = "[0-9a-f]{40}".*$',
                         f'MAINLINE_COMMIT = "{commit}"  # {name}', text, flags=re.M)
    if count != 1:
        raise ValueError("no MAINLINE_COMMIT in mainline_tree.py")
    return new


# ── what changed ─────────────────────────────────────────────────────────────

def _leaves(value: Any, where: str = "") -> Iterator[Tuple[str, Any]]:
    """Flatten YAML; list entries go by their name instead of their position."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, f"{where}.{key}".lstrip("."))
    elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
        for item in value:
            keys = [k for k in ("name", "block", "property", "type", "bank", "line") if k in item]
            name = " ".join(str(item[k]) for k in keys[:2])
            yield from _leaves({k: v for k, v in item.items() if k not in keys[:2]}, f"{where}[{name}]")
    elif isinstance(value, list):
        yield from ((f"{where}: {item}", "listed") for item in value)
    else:
        yield where, value


def snapshot() -> Dict[str, Any]:
    data = {path.relative_to(SOC_DATA).with_suffix("").as_posix():
            dict(_leaves(yaml.safe_load(path.read_text(encoding="utf-8"))))
            for path in sorted(SOC_DATA.glob("*/*.yaml"))}
    return {"data": data, "expected": json.loads(EXPECTED.read_text(encoding="utf-8"))}


def data_changes(old: Dict[str, Dict[str, Any]], new: Dict[str, Dict[str, Any]]) -> List[str]:
    """Changed values; the number of boards behind a value is left out."""
    rows = []
    for soc in sorted({*old, *new}):
        before, after = old.get(soc, {}), new.get(soc, {})
        for key in [*before, *(k for k in after if k not in before)]:
            a, b = before.get(key), after.get(key)
            if a != b and not key.endswith("boards"):
                rows.append(f"{soc}: {key}" + (
                    " added" if a is None and b == "listed" else " removed" if b is None and a == "listed"
                    else f": {'-' if a is None else a} -> {'-' if b is None else b}"))
    return rows


def _rows(expected: Dict[str, Any]) -> List[str]:
    return [f"{board}: {row}" for kind in ("check", "analyze") for board, found in expected[kind].items()
            for row in found]


def _without(rows: List[str], others: List[str]) -> List[str]:
    known = set(others)
    return [row for row in rows if row not in known]


def _section(title: str, rows: List[str], none: str = "None.") -> List[str]:
    if not rows:
        return [f"### {title}", "", none, ""]
    # In a code block node names such as serial@feb50000 do not notify a GitHub user
    left = [f"... and {len(rows) - MAX_ROWS} more, see the diff"] if len(rows) > MAX_ROWS else []
    return [f"### {title} ({len(rows)})", "", "```text",
            *(row.replace("```", "'''") for row in rows[:MAX_ROWS] + left), "```", ""]


def summary(name: str, commit: str, previous: str, old: Dict[str, Any], new: Dict[str, Any],
            problems: List[str], tests: str) -> str:
    before, after = old["expected"], new["expected"]
    boards = [{f"{soc}: {b}" for soc, group in x["boards"].items() for b in group} for x in (before, after)]
    findings_before, findings_after = _rows(before), _rows(after)
    lines = [
        f"Moves the pinned mainline Linux commit from `{previous[:12]}` to {name} (`{commit[:12]}`) and "
        "regenerates the data.", "",
        f"**Tests:** {tests}", ""]
    if problems:
        lines += _section("Steps that failed", problems)
    lines += _section("Findings without a review", after["unreviewed"],
                      "None: each finding on a mainline board has a reason in "
                      "`scripts/reviewed_findings.py`.")
    if after["unreviewed"]:
        lines += ["By default the rule is wrong, not the board. Look each one up in the kernel source, "
                  "then correct the rule, or add the reason to `scripts/reviewed_findings.py` and run "
                  "`scripts/gen_expected.py`.", ""]
    lines += _section("New findings", _without(findings_after, findings_before))
    lines += _section("Findings that are gone", _without(findings_before, findings_after))
    lines += _section("New boards", sorted(boards[1] - boards[0]))
    lines += _section("Removed boards", sorted(boards[0] - boards[1]))
    lines += _section("Changed limits and addresses", data_changes(old["data"], new["data"]))
    lines += ["Values are what the mainline boards use, not datasheet limits. SoCs without a data file "
              "are not covered; see `SOCS` and `CHECK_SOCS` in `scripts/gen_soc_data.py`.", ""]
    text = "\n".join(lines)
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT].rsplit("\n", 1)[0] + "\n```\n\nCut short; the rest is in the diff.\n"
    return text


# ── steps ────────────────────────────────────────────────────────────────────

def _environment() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "SOCC_LINUX_TREE"}
    env["PYTHONPATH"] = str(ROOT)
    return env


def run_generators() -> List[str]:
    """Run them all; return what went wrong."""
    problems = []
    for script in GENERATORS:
        print(f"== {script}", flush=True)
        try:
            result = subprocess.run([sys.executable, str(ROOT / "scripts" / script)], cwd=str(ROOT),
                                    env=_environment(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    universal_newlines=True, timeout=GENERATOR_TIMEOUT)
        except subprocess.TimeoutExpired:
            problems.append(f"{script}: no result after {GENERATOR_TIMEOUT // 60} minutes")
            continue
        print(result.stdout, flush=True)
        if result.returncode:
            last = [line for line in result.stdout.splitlines() if line.strip()][-1:]
            problems.append(f"{script}: {last[0][:300] if last else f'exit code {result.returncode}'}")
    return problems


def run_tests() -> Tuple[str, List[str]]:
    """Run the test files in parallel parts; return (verdict, failed tests)."""
    files = sorted(str(path) for path in (ROOT / "tests").glob("test_*.py"))
    parts = [files[i::TEST_PARTS] for i in range(TEST_PARTS)]
    with tempfile.TemporaryDirectory() as tmp:
        logs = [Path(tmp) / f"{i}.log" for i in range(TEST_PARTS)]
        processes = []
        for part, log in zip(parts, logs):
            with log.open("w") as handle:
                processes.append(subprocess.Popen(
                    [sys.executable, "-m", "pytest", "-q", "-rfE", "--tb=short", *part], cwd=str(ROOT),
                    env=_environment(), stdout=handle, stderr=subprocess.STDOUT))
        codes: List[Optional[int]] = []
        for process in processes:
            try:
                codes.append(process.wait(timeout=TEST_TIMEOUT))
            except subprocess.TimeoutExpired:
                process.kill()
                codes.append(None)
        text = "\n".join(log.read_text(errors="replace") for log in logs)
    print(text, flush=True)
    passed = sum(map(int, re.findall(r"\b(\d+) passed", text)))
    failed = [line[:300] for line in re.findall(r"^(?:FAILED|ERROR) (.*)$", text, re.M)]
    if all(code == 0 for code in codes):
        return f"all {passed} pass.", []
    if None in codes:
        failed.append(f"a part had no result after {TEST_TIMEOUT // 60} minutes")
    return f"**{len(failed)} failed**, {passed} pass. Do not use this before it is understood.", failed


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--to", metavar="REF", help="a tag or a full commit hash; may be older than the pin")
    parser.add_argument("--summary", type=Path, help="write the Markdown text there")
    parser.add_argument("--no-tests", action="store_true")
    args = parser.parse_args(argv)

    target = resolve(args.to)
    if target is None:
        print("The pinned commit is as new as the newest release.")
        return 0
    name, commit = target
    previous = mainline_tree.MAINLINE_COMMIT
    print(f"Moving from {previous} to {name} ({commit})", flush=True)
    old = snapshot()
    PIN.write_text(move_pin(PIN.read_text(encoding="utf-8"), name, commit), encoding="utf-8")
    problems = run_generators()
    verdict, failed = ("not run.", []) if args.no_tests else run_tests()
    new = snapshot()
    text = summary(name, commit, previous, old, new, problems + failed, verdict)
    if args.summary:
        args.summary.write_text(text, encoding="utf-8")
    else:
        print(text)
    return 2 if problems or failed or new["expected"]["unreviewed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
