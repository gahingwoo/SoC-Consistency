"""Check a board although its source tree lacks something.

A board written for a patched kernel extends labels that this kernel's .dtsi
does not have, includes files that are not there, or uses macros that no header
defines.  dtc refuses it.  With
``skip_missing`` socc leaves those parts out, checks the rest, and says that
the check is incomplete.  Without a missing block or file the result is the same
as without the option.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from socc.cpp import IncludeFunc, Preprocessor
from socc.model import SoC, Violation
from socc.parser.dts_mapper import dts_to_soc
from socc.parser.dts_parser import DTSSyntaxError, parse_dts
from socc.places import original_lines

RULE_CODE = "SE-002"


class Place(NamedTuple):
    file: Optional[str]
    line: int


@dataclass
class Missing:
    """What the source tree lacks, in the order of first use."""

    blocks: Dict[str, Place] = field(default_factory=dict)  # label of a `&label { }` left out
    references: Dict[str, Place] = field(default_factory=dict)  # label used in a property only
    macros: Dict[str, Place] = field(default_factory=dict)
    includes: Dict[str, Place] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.blocks or self.references or self.macros or self.includes)

    @property
    def labels(self) -> List[str]:
        return [*self.blocks, *self.references]

    def places(self) -> List[Dict[str, Any]]:
        return [{"kind": kind, "name": name, "file": place.file, "line": place.line}
                for kind, entries in (("include", self.includes), ("block", self.blocks),
                                      ("reference", self.references), ("macro", self.macros))
                for name, place in entries.items()]

    def note(self) -> str:
        """Say what is missing and what follows from it; empty if nothing is."""
        if not self:
            return ""
        parts = []
        if self.includes:
            parts.append(f"{_count(self.includes, 'included file')} not found: "
                         f"{_some(self.includes)}")
        if self.blocks:
            parts.append(f"{_count(self.blocks, 'label')} that the board extends "
                         f"{'does' if len(self.blocks) == 1 else 'do'} not exist: "
                         + _some(f"&{name}" for name in self.blocks))
        if self.references:
            parts.append("also not defined, and used in properties: "
                         + _some(f"&{name}" for name in self.references))
        if self.macros:
            parts.append("macros that no included file defines: " + _some(self.macros))
        return "This check is incomplete. " + "; ".join(parts) + "."

    def advice(self) -> str:
        if self.includes:
            return ("Add the missing files, or the directory they are in, from the kernel "
                    "that this board is written for, and check again.")
        return ("Check the board with the .dtsi files of the kernel it is written for. "
                "If it is written for this one, look for a misspelled label.")

    def violation(self) -> Violation:
        """The note as a finding, so that no report looks complete without it."""
        return Violation(
            code=RULE_CODE, severity="warning", rule_name="Incomplete Check",
            message=self.note(),
            impact="Findings that depend on the missing parts are left out, so there "
                   "may be problems that are not listed here.",
            suggestion=self.advice(), location="/",
        )


def included_files(places: Dict[str, Tuple[str, int]]) -> Dict[str, Place]:
    return {name: Place(*place) for name, place in places.items()}


def _some(names: Iterable[str]) -> str:
    names = list(names)
    return ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")


def _count(entries: Dict[str, Place], noun: str) -> str:
    return f"{len(entries)} {noun}{'' if len(entries) == 1 else 's'}"


def parse_incomplete(text: str, origin: Sequence[Tuple[str, int]],
                     includes: Dict[str, Tuple[str, int]], soc_name: str = "unknown",
                     path: Optional[str] = None,
                     include_dirs: Sequence[str] = ()) -> Tuple[SoC, Missing]:
    """Parse preprocessed *text*; *origin* and *includes* are from socc.cpp."""
    refs: Dict[str, int] = {}
    try:
        tree = parse_dts(text, path, include_dirs, missing=refs)
    except DTSSyntaxError as exc:
        if includes:  # a macro of a missing header, most likely
            exc.msg = f"{exc.msg}; these included files were not found: {', '.join(includes)}"
            exc.args = (exc.msg, *exc.args[1:])
        raise

    def place(line: int) -> Place:
        return Place(*origin[min(line, len(origin)) - 1]) if origin else Place(None, line)

    def named(found: Dict[str, int]) -> Dict[str, Place]:
        return {ref.lstrip("&"): place(line)
                for ref, line in sorted(found.items(), key=lambda item: item[1])}

    words = {name: line for name, line in refs.items() if not name.startswith("&")}
    blocks = {ref: line for ref, line in refs.items() if ref not in words}
    missing = Missing(named(blocks), macros=named(words), includes=included_files(includes))
    if missing:
        # an overlay always refers to labels of its base tree
        dangling = {} if tree.get("plugin") else {
            ref: line for ref, line in tree["dangling"].items() if ref not in refs}
        missing.macros = named({**tree["macros"], **words})
        missing.references = named(dangling)
        tree["missing_refs"] = {*blocks, *dangling}
        tree["missing_includes"] = list(includes)
        tree["dangling"], tree["macros"] = {}, {}  # listed here, not by GEN-402
    return dts_to_soc(tree, soc_name), missing


def load_incomplete(path: str, source: str, include: IncludeFunc, soc_name: str = "unknown",
                    include_dirs: Sequence[str] = ()) -> Tuple[SoC, Missing]:
    """Preprocess *source*, the text of file *path*, and parse it."""
    includes: Dict[str, Tuple[str, int]] = {}
    expanded = Preprocessor(include, missing=includes).run(path, source)
    try:
        return parse_incomplete(expanded.text, expanded.origin, includes, soc_name, path,
                                include_dirs)
    except DTSSyntaxError as exc:
        raise DTSSyntaxError(original_lines(str(exc), expanded.origin)) from None
