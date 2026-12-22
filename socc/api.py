"""Check a device tree held in memory.

``socc check`` works on files and prints; this is the same check for a program
that has the source as bytes and wants data back, such as the web page that
runs socc in the browser.  It starts no other program, reads no configuration
and writes no cache.
"""

from __future__ import annotations

import functools
import re
from typing import Any, Dict, List, Optional, Tuple

from socc import __version__
from socc.commands._shared import build_registry, detect_soc
from socc.cpp import IncludeFunc, Preprocessor, PreprocessError, Result
from socc.engine import Checker
from socc.fdt import FdtError, dtb_to_dts
from socc.missing import Missing, included_files, parse_incomplete
from socc.model import IRNode, SoC, Violation
from socc.parser import dts_to_soc, parse_dts
from socc.rules._mainline import _DATA_FILE
from socc.rules._vendor_tree import is_vendor_tree, unknown_blocks, vendor_note
from socc.rules.base import iter_compatibles
from socc.suppress import SuppressFilter

# SoCs whose mainline boards socc has been run on, each remaining error looked
# up in the kernel source.  On others a finding may just as well be a mistake
# of socc, and a program that shows findings to people should say so.
TESTED_SOCS = frozenset(_DATA_FILE) | {
    "px30", "rk3308", "rk3326", "rk3328", "rk3368", "rk3399", "rk3528", "rk3562", "rk3566",
    "rk3568", "rk3576", "rk3588"}
# The same for `analyze memory` and `analyze irq`.  Now these are all of TESTED_SOCS;
# tests/test_analyze_mainline.py fails if a SoC gets data without a survey of its boards.
# Take out a SoC here if the two cannot be relied on for its boards.
ANALYZE_TESTED_SOCS = TESTED_SOCS
_DTB_MAGIC = b"\xd0\x0d\xfe\xed"
_LINE_NUMBER = re.compile(r"\bline (\d+)")
# The parser speaks to users of the command line here
_MACRO_HINT = re.compile(r"; if it is a macro, run with .*")


Place = Tuple[str, int, str]  # file, line, text of the line


class SourceError(ValueError):
    """The device tree cannot be read; the message is meant for the user.

    *missing_labels*, *missing_includes* and *missing_macros* say what the source
    tree lacks.  If one of them is not empty, ``check_source(..., skip_missing=True)`` may still check
    the rest of the board.
    """

    def __init__(self, message: str, missing: Optional[Missing] = None):
        super().__init__(message)
        self.missing_labels: List[str] = missing.labels if missing else []
        self.missing_includes: List[str] = list(missing.includes) if missing else []
        self.missing_macros: List[str] = list(missing.macros) if missing else []


@functools.lru_cache(maxsize=1)
def _registry():
    return build_registry()


def check_source(data: bytes, filename: str = "board.dts", soc: str = "auto",
                 include: Optional[IncludeFunc] = None,
                 skip_missing: bool = False) -> Dict[str, Any]:
    """Check *data*, the content of a ``.dts`` or ``.dtb`` file.

    *include* finds the files that ``#include`` names; without it a source
    that includes something is refused.  Raises :class:`SourceError` if the
    device tree cannot be read.

    A board for a patched kernel may extend labels that this source tree does not
    have.  With *skip_missing* these blocks, and files that *include* does not
    find, are left out and the rest is checked.  ``incomplete`` is True then,
    ``missing_labels``, ``missing_includes``
    and ``missing_macros`` are the names, ``missing`` says where they are used, and
    the findings begin with a warning (SE-002) that repeats the note.

    ``note`` says what the check left out, for the user: the missing parts, and on a
    vendor kernel's tree the comparisons with mainline.  It is empty otherwise.
    """
    missing = Missing()
    includes: Optional[Dict[str, Tuple[str, int]]] = {} if skip_missing else None
    try:
        source, expanded = _read(data, filename, include, includes)
        if skip_missing:
            model, missing = parse_incomplete(expanded.text, expanded.origin, includes or {})
        else:
            model = dts_to_soc(parse_dts(expanded.text), "unknown")
    except SourceError as exc:
        raise SourceError(str(exc), _what_is_missing(data, filename, include, skip_missing)) from None
    except SyntaxError as exc:
        message = _MACRO_HINT.sub("; if it is a macro, the file that defines it is not included",
                                  _original_lines(str(exc), expanded.origin))
        raise SourceError(message if filename in message else f"{filename}: {message}",
                          _what_is_missing(data, filename, include, skip_missing)) from None
    except RecursionError:
        raise SourceError(f"{filename}: the nodes or expressions are nested too deep") from None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise SourceError(f"{filename}: this is not a device tree socc can read ({exc})") from None
    if "/" not in model.nodes:
        raise SourceError(f"{filename}: there is no device tree in this file")

    if soc == "auto":
        soc = detect_soc(model, filename)
    model.name = soc

    registry = _registry()
    violations = Checker(registry).check(model, soc)
    failed = list(registry.failed_rules)
    lines = expanded.text.split("\n")
    places = {id(v): _place(v, model, expanded, lines, filename) for v in violations}
    for violation in violations:
        place = places[id(violation)]
        # suppression comments count by the line of the file they stand in
        violation.line = place[1] if place and place[0] == filename else None
    violations = SuppressFilter.empty().apply(violations, source)
    if missing:
        violations.insert(0, missing.violation())

    common = len(registry.get_rules_for_soc("unknown"))
    findings = [_finding(v, places.get(id(v))) for v in violations]
    return {
        "socc": __version__,
        "file": filename,
        "soc": soc,
        "tested": soc in TESTED_SOCS,
        "compatible": iter_compatibles(model.nodes["/"]),
        "overlay": model.is_overlay,
        # written for a vendor kernel, or for a SoC without data: rules that compare with
        # mainline boards did not apply.  The strings are the SoC blocks unknown to mainline.
        "vendor_tree": is_vendor_tree(model),
        "vendor_blocks": list(unknown_blocks(model)) if is_vendor_tree(model) else [],
        "incomplete": bool(missing),
        "note": " ".join(filter(None, (missing.note(), vendor_note(model)))),
        "missing_labels": missing.labels,
        "missing_includes": list(missing.includes),
        "missing_macros": list(missing.macros),
        "missing": missing.places(),
        "nodes": len(model.nodes),
        "rules": {"common": common, "soc": len(registry.get_rules_for_soc(soc)) - common},
        "failed_rules": failed,
        "summary": {s: sum(f["severity"] == s for f in findings)
                    for s in ("error", "warning", "info")},
        "findings": findings,
    }


def _what_is_missing(data: bytes, filename: str, include: Optional[IncludeFunc],
                     skipped: bool) -> Optional[Missing]:
    """All labels and files that a refused source lacks; None if that is not why."""
    if skipped:
        return None
    includes: Dict[str, Tuple[str, int]] = {}
    try:
        expanded = _read(data, filename, include, includes)[1]
        return parse_incomplete(expanded.text, expanded.origin, includes)[1]
    except (ValueError, SyntaxError, RecursionError, LookupError, TypeError, AttributeError):
        # still not readable, but the names of the files help
        return Missing(includes=included_files(includes)) if includes else None


def _read(data: bytes, filename: str, include: Optional[IncludeFunc],
          missing: Optional[Dict[str, Tuple[str, int]]] = None) -> Tuple[str, Result]:
    """Return the text as the user wrote it, and the preprocessed text.

    Files that *include* does not find are put in *missing*, or an error."""
    if data[:4] == _DTB_MAGIC:
        try:
            text = dtb_to_dts(data)
        except FdtError as exc:
            raise SourceError(f"{filename}: {exc}") from None
        return text, Result(text, [])
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SourceError(f"{filename}: this is neither text in UTF-8 nor a compiled "
                          "device tree (.dtb)") from None
    if "\0" in text or not text.strip():
        raise SourceError(f"{filename}: there is no device tree in this file")
    try:
        return text, Preprocessor(include or (lambda *_: None), missing=missing).run(filename, text)
    except PreprocessError as exc:
        raise SourceError(str(exc)) from None
    except RecursionError:
        raise SourceError(f"{filename}: the macros are nested too deep") from None


def _original_lines(message: str, origin: List[Tuple[str, int]]) -> str:
    def replace(m: "re.Match[str]") -> str:
        if not origin:  # a .dtb
            return m.group(0)
        number = min(int(m.group(1)), len(origin))  # the end counts as one more line
        return "{}:{}".format(*origin[max(number, 1) - 1])
    return _LINE_NUMBER.sub(replace, message)


def _node_at(location: str, model: SoC) -> Optional[IRNode]:
    if location in model.nodes:
        return model.nodes[location]
    name = location.rstrip("/").rsplit("/", 1)[-1].lstrip("&")
    if name in model.labels:
        return model.nodes.get(model.labels[name])
    same = [n for n in model.nodes.values() if n.name == name]
    return same[0] if name and len(same) == 1 else None


def _place(violation: Violation, model: SoC, expanded: Result, lines: List[str],
           filename: str) -> Optional[Place]:
    """Where to look for *violation*: in the checked file if any of its nodes
    is there, for that is the file its reader works on."""
    if not expanded.origin:  # a .dtb has no source lines
        return None
    nodes = [_node_at(n, model) for n in [violation.location or "", *violation.affected_nodes]]
    places = [p for p in (_line_of(n, model, expanded, lines, filename) for n in nodes if n) if p]
    return next((p for p in places if p[0] == filename), places[0] if places else None)


def _line_of(node: IRNode, model: SoC, expanded: Result, lines: List[str],
             filename: str) -> Optional[Place]:
    """File, line and text of *node*.

    A board file changes most nodes as ``&label { ... }``, so its last such
    block is preferred to the line of the SoC file that made the node.
    """
    labels = [label for label, path in model.labels.items() if path == node.path]
    if labels:
        block = re.compile(r"\s*(?:\w+\s*:\s*)*&(?:%s)\s*\{" % "|".join(map(re.escape, labels)))
        for number in range(len(expanded.origin), 0, -1):
            path, line = expanded.origin[number - 1]
            if path == filename and block.match(lines[number - 1]):
                return path, line, lines[number - 1]
    number = node.source_line or 0
    if not 1 <= number <= len(expanded.origin):
        return None
    path, line = expanded.origin[number - 1]
    return path, line, lines[number - 1]


def _finding(violation: Violation, place: Optional[Place]) -> Dict[str, Any]:
    return {
        "code": violation.code,
        "severity": violation.severity,
        "rule": violation.rule_name,
        "message": violation.message,
        "impact": violation.impact,
        "suggestion": violation.suggestion,
        "location": violation.location,
        "file": place[0] if place else None,
        "line": place[1] if place else None,
        "source": place[2].strip()[:200] if place else None,
    }
