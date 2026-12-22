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
from socc.commands._shared import auto_detect_soc, build_registry, detect_soc_from_model
from socc.cpp import IncludeFunc, Preprocessor, PreprocessError, Result
from socc.engine import Checker
from socc.fdt import FdtError, dtb_to_dts
from socc.model import IRNode, SoC, Violation
from socc.parser import dts_to_soc, parse_dts
from socc.rules.base import iter_compatibles
from socc.suppress import SuppressFilter

# SoCs whose mainline boards socc has been run on, each remaining error looked
# up in the kernel source.  On others a finding may just as well be a mistake
# of socc, and a program that shows findings to people should say so.
TESTED_SOCS = frozenset({
    "px30", "rk3308", "rk3326", "rk3328", "rk3368", "rk3399", "rk3528", "rk3562", "rk3566",
    "rk3568", "rk3576", "rk3588",
    "sun50i-a64", "sun50i-h6", "sun50i-h616", "sun55i-a523", "sun55i-a527", "sun8i-h2-plus",
    "sun8i-h3",
    "meson-g12a", "meson-g12b", "meson-gxbb", "meson-gxl", "meson-sm1",
    "imx8mp",
    "qcs6490", "sc7180", "sdm845", "sm8250",
})
# Vendor of the root compatible -> how the names of its SoCs start in socc
_VENDORS = {
    "rockchip": ("rk", "px30"), "allwinner": ("sun",), "amlogic": ("meson", "amlogic"),
    "fsl": ("imx",), "qcom": ("qc", "sc", "sdm", "sm", "msm"),
}

_DTB_MAGIC = b"\xd0\x0d\xfe\xed"
_LINE_NUMBER = re.compile(r"\bline (\d+)")
_TOKEN_TYPE = re.compile(r"TokenType\.(\w+)")
_TOKENS = {"NODE_START": "'{'", "NODE_END": "'}'", "EQUALS": "'='", "SEMICOLON": "';'",
           "NODE_NAME": "a name", "EOF": "the end of the file"}


Place = Tuple[str, int, str]  # file, line, text of the line


class SourceError(ValueError):
    """The device tree cannot be read; the message is meant for the user."""


@functools.lru_cache(maxsize=1)
def _registry():
    return build_registry()


def check_source(data: bytes, filename: str = "board.dts", soc: str = "auto",
                 include: Optional[IncludeFunc] = None) -> Dict[str, Any]:
    """Check *data*, the content of a ``.dts`` or ``.dtb`` file.

    *include* finds the files that ``#include`` names; without it a source
    that includes something is refused.  Raises :class:`SourceError` if the
    device tree cannot be read.
    """
    source, expanded = _read(data, filename, include)
    try:
        model = dts_to_soc(parse_dts(expanded.text), "unknown")
    except SyntaxError as exc:
        message = _TOKEN_TYPE.sub(lambda m: _TOKENS.get(m.group(1), m.group(1).lower()),
                                  _original_lines(str(exc), expanded.origin))
        raise SourceError(message if filename in message else f"{filename}: {message}") from None
    except RecursionError:
        raise SourceError(f"{filename}: the nodes or expressions are nested too deep") from None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise SourceError(f"{filename}: this is not a device tree socc can read ({exc})") from None
    if "/" not in model.nodes:
        raise SourceError(f"{filename}: there is no device tree in this file")

    if soc == "auto":
        soc = _detect(model, filename)
    model.name = soc

    registry = _registry()
    violations = Checker(registry).check(model, soc)
    failed = list(registry.failed_rules)
    places = {id(v): _place(v, model, expanded, filename) for v in violations}
    for violation in violations:
        place = places[id(violation)]
        # suppression comments count by the line of the file they stand in
        violation.line = place[1] if place and place[0] == filename else None
    violations = SuppressFilter.empty().apply(violations, source)

    common = len(registry.get_rules_for_soc("unknown"))
    findings = [_finding(v, places.get(id(v)), expanded) for v in violations]
    return {
        "socc": __version__,
        "file": filename,
        "soc": soc,
        "tested": soc in TESTED_SOCS,
        "compatible": iter_compatibles(model.nodes["/"]),
        "overlay": model.is_overlay,
        "nodes": len(model.nodes),
        "rules": {"common": common, "soc": len(registry.get_rules_for_soc(soc)) - common},
        "failed_rules": failed,
        "summary": {s: sum(f["severity"] == s for f in findings)
                    for s in ("error", "warning", "info")},
        "findings": findings,
    }


def _detect(model: SoC, filename: str) -> str:
    """The SoC by the root compatible; the file name is only a second choice.

    A name can mislead (k3-am642-tqma64xxl.dts is no Allwinner A64), so the SoC
    must also be one of the vendor that the root compatible names.
    """
    for soc in (detect_soc_from_model(model), auto_detect_soc(filename)):
        if any(model.is_built_on(vendor) and soc.startswith(names)
               for vendor, names in _VENDORS.items()):
            return soc
    # an overlay often names no SoC
    return "unknown" if iter_compatibles(model.nodes["/"]) else auto_detect_soc(filename)


def _read(data: bytes, filename: str, include: Optional[IncludeFunc]) -> Tuple[str, Result]:
    """Return the text as the user wrote it, and the preprocessed text."""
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
        return text, Preprocessor(include or (lambda *_: None)).run(filename, text)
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


def _place(violation: Violation, model: SoC, expanded: Result,
           filename: str) -> Optional[Place]:
    """Where to look for *violation*: in the checked file if any of its nodes
    is there, for that is the file its reader works on."""
    if not expanded.origin:  # a .dtb has no source lines
        return None
    nodes = [_node_at(n, model) for n in [violation.location or "", *violation.affected_nodes]]
    places = [p for p in (_line_of(n, model, expanded, filename) for n in nodes if n) if p]
    return next((p for p in places if p[0] == filename), places[0] if places else None)


def _line_of(node: IRNode, model: SoC, expanded: Result, filename: str) -> Optional[Place]:
    """File, line and text of *node*.

    A board file changes most nodes as ``&label { ... }``, so its last such
    block is preferred to the line of the SoC file that made the node.
    """
    lines = expanded.text.split("\n")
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


def _finding(violation: Violation, place: Optional[Place],
             expanded: Result) -> Dict[str, Any]:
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
