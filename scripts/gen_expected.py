"""Regenerate tests/mainline_expected.json, what socc finds on the mainline boards.

Usage: python scripts/gen_expected.py [--check]

The tests compare with this file.  After a change of a rule or of the pinned commit,
regenerate it and read the diff: each new line is a finding on a board that a kernel
maintainer accepted, so by default the rule is wrong and not the board.  "unreviewed"
lists the findings without a reason in scripts/reviewed_findings.py.

Needs dtc, and clang or gcc.
"""

from __future__ import annotations

import fnmatch
import inspect
import json
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from click.testing import CliRunner  # noqa: E402

import gen_rockchip_data  # noqa: E402
import gen_soc_data  # noqa: E402
import reviewed_findings  # noqa: E402
from mainline_tree import DTS_DIR, MAINLINE_COMMIT, ensure_tree, preprocess  # noqa: E402
from socc.commands._shared import load_board  # noqa: E402
from socc.commands.core import check  # noqa: E402
from socc.irqcheck import check_irq  # noqa: E402
from socc.memmap import check_memory  # noqa: E402

OUTPUT = ROOT / "tests" / "mainline_expected.json"


def boards(tree: Path) -> Dict[str, List[Tuple[str, str]]]:
    """{data file or "rockchip": [(directory, board)]}"""
    found = {soc: [(gen_soc_data.ALL_SOCS[soc].directory, board.name)
                   for board in gen_soc_data.board_files(tree, soc)] for soc in gen_soc_data.ALL_SOCS}
    found["rockchip"] = [(DTS_DIR, board.name) for board in sorted((tree / DTS_DIR).glob("*.dts"))
                         if not gen_rockchip_data.lacks_arm_file(tree, board)]
    return found


def check_file(path: Path) -> Tuple[str, List[Dict[str, Any]]]:
    """Run the real command; return (detected SoC, errors and warnings)."""
    # click before 8.2 keeps stderr apart only on request
    split = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
    result = CliRunner(**split).invoke(check, [str(path), "--no-cache", "--format", "json"])
    if "raised an exception" in result.stderr or result.exit_code not in (0, 3):
        raise RuntimeError(f"{path.name}: {result.stderr or result.exception!r}")
    soc = re.search(r"\(SoC: (\S+)\)", result.stderr).group(1)
    return soc, [v for v in json.loads(result.stdout)["violations"] if v["severity"] != "info"]


def analyze_file(path: Path) -> List[str]:
    """Findings of analyze memory and irq as "code node node ..."."""
    model = load_board(str(path))
    memory = [(i.rule_id, [r.node_name for r in (i.node_a, i.node_b) if r])
              for i in check_memory(model).issues]
    return sorted(" ".join([code, *nodes]) for code, nodes in memory + [
        (i.rule_id, [name for name, _ in i.nodes]) for i in check_irq(model).issues])


def rows(violations: List[Dict[str, Any]]) -> List[str]:
    return sorted(f"{v['severity']} {v['code']} {v['location']}" for v in violations)


def compile_dts(dts: Path) -> Path:
    dtb = dts.with_suffix(".dtb")
    subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
    return dtb


def survey(tree: Path, directory: str, name: str) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        dts = Path(tmp) / name
        dts.write_text(preprocess(tree, tree / directory / name), encoding="utf-8")
        dtb = compile_dts(dts)
        (soc, source), (_, binary) = check_file(dts), check_file(dtb)
        return {"soc": soc, "check": rows(source), "check_dtb": rows(binary),
                "analyze": analyze_file(dts), "analyze_dtb": analyze_file(dtb)}


def is_reviewed(kind: str, board: str, row: str) -> bool:
    if kind == "analyze":
        return any(fnmatch.fnmatch(board, pattern) and row == " ".join([code, *nodes])
                   for pattern, code, nodes in reviewed_findings.ANALYZE)
    _, found, location = row.split(" ", 2)
    return any(fnmatch.fnmatch(board, pattern) and code == found
               and fnmatch.fnmatch(location.rsplit("/", 1)[-1], node)
               for pattern, code, node in reviewed_findings.CHECK)


def generate(tree: Path) -> Dict[str, Any]:
    listed = boards(tree)
    names = [row for group in listed.values() for row in group]
    with ProcessPoolExecutor(4) as pool:
        surveys = dict(zip((name for _, name in names),
                           pool.map(survey, [tree] * len(names), *zip(*names), chunksize=4)))
    result: Dict[str, Any] = {
        "_generated": "by scripts/gen_expected.py - do not edit",
        "commit": MAINLINE_COMMIT,
        "boards": {group: [name for _, name in rows] for group, rows in listed.items()},
    }
    unreviewed = []
    for kind in ("check", "analyze"):
        result[kind] = {name: found[kind] for name, found in sorted(surveys.items()) if found[kind]}
        # a compiled tree that gives another result than its source
        result[f"{kind}_dtb"] = {name: found[f"{kind}_dtb"] for name, found in sorted(surveys.items())
                                 if found[f"{kind}_dtb"] != found[kind]}
        unreviewed += [f"{name}: {row}" for name, found in sorted(surveys.items())
                       for row in dict.fromkeys(found[kind] + found[f"{kind}_dtb"])
                       if not is_reviewed(kind, name, row)]
    result["unreviewed"] = unreviewed
    return result


def main() -> int:
    text = json.dumps(generate(ensure_tree()), indent=1, ensure_ascii=False) + "\n"
    old = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
    if text == old:
        return 0
    if "--check" in sys.argv:
        print(f"{OUTPUT.name}: out of date")
        return 1
    OUTPUT.write_text(text, encoding="utf-8")
    print(f"{OUTPUT.name}: updated, {len(json.loads(text)['unreviewed'])} findings unreviewed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
