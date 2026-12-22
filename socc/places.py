"""Find the source line that a finding is about."""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from socc.cpp import _strip_comments
from socc.model import IRNode, SoC, Violation

Place = Tuple[str, int, str]  # file, line, text of the line

_OVERRIDE = re.compile(r"\s*(?:\w+\s*:\s*)*&(?:(\w+)|\{([^{}]*)\})\s*\{")


_NODE = re.compile(r"\s*(?:\w+\s*:\s*)*([\w,.+@-]+)\s*\{")
_LINE_NUMBER = re.compile(r"\bline (\d+)")
_MACRO_HINT = re.compile(r"; if it is a macro, run with --preprocess and --include <linux>/include")


def original_lines(message: str, origin: List[Tuple[str, int]]) -> str:
    """Rewrite a message of the parser about preprocessed text for the user: its line
    numbers, and its advice to preprocess.  *origin* is that of socc.cpp."""
    def replace(m: "re.Match[str]") -> str:
        if not origin:  # a .dtb
            return m.group(0)
        number = min(int(m.group(1)), len(origin))  # the end counts as one more line
        return "{}:{}".format(*origin[max(number, 1) - 1])
    return _MACRO_HINT.sub("; if it is a macro, the file that defines it is not included",
                           _LINE_NUMBER.sub(replace, message))


class Places:
    """Places of findings in a preprocessed source.

    *lines* is the text that was parsed, *origin* the file and line each of
    them came from and *filename* the file that is being checked.
    """

    def __init__(self, model: SoC, lines: List[str], origin: List[Tuple[str, int]],
                 filename: str, only_overrides: bool = False):
        self._model = model
        self._lines = lines
        self._origin = origin
        self._filename = filename
        self._only_overrides = only_overrides
        # Tables, as a tree can have thousands of nodes and as many findings
        self._by_name: Dict[str, List[IRNode]] = {}
        for node in model.nodes.values():
            self._by_name.setdefault(node.name, []).append(node)
        self._labels: Dict[str, List[str]] = {}
        for label, path in model.labels.items():
            self._labels.setdefault(path, []).append(label)
        # label, or path of `&{/path} {` -> its last block in *filename*
        self._overrides: Dict[str, int] = {}
        # name of a node -> the lines that begin it, where source_line is of no use
        self._begins: Dict[str, List[int]] = {}
        for number, ((path, _), text) in enumerate(zip(origin, lines), 1):
            if only_overrides:
                begin = _NODE.match(text)
                if begin:
                    self._begins.setdefault(begin.group(1), []).append(number)
            match = _OVERRIDE.match(text) if path == filename else None
            if match:
                self._overrides[match.group(1) or match.group(2)] = number

    def place(self, violation: Violation) -> Optional[Place]:
        """Where to look for *violation*: in the checked file if any of its nodes
        is there, for that is the file its reader works on."""
        nodes = [self._node_at(n) for n in [violation.location or "", *violation.affected_nodes]]
        places = [p for p in (self._place_of(n) for n in nodes if n) if p]
        return next((p for p in places if p[0] == self._filename), places[0] if places else None)

    def _node_at(self, location: str) -> Optional[IRNode]:
        model = self._model
        if location in model.nodes:
            return model.nodes[location]
        name = location.rstrip("/").rsplit("/", 1)[-1].lstrip("&")
        if name in model.labels:
            return model.nodes.get(model.labels[name])
        same = self._by_name.get(name, [])
        return same[0] if name and len(same) == 1 else None

    def _place_of(self, node: IRNode) -> Optional[Place]:
        """File, line and text of *node*.

        A board file changes most nodes as ``&label { ... }``, so its last such
        block is preferred to the line of the SoC file that made the node.
        """
        names = [node.path, *self._labels.get(node.path, ())]
        number = max(self._overrides.get(name, 0) for name in names)
        if not number and self._only_overrides:
            begins = self._begins.get(node.name, [])
            number = begins[0] if len(begins) == 1 and len(self._by_name[node.name]) == 1 else 0
        elif not number:
            number = node.source_line or 0
        if not 1 <= number <= len(self._origin):
            return None
        return (*self._origin[number - 1], self._lines[number - 1])


def set_lines(violations: List[Violation], model: SoC, source: str, filename: str,
              preprocessed: bool) -> None:
    """Set ``line`` of the findings that are about a node in the file *filename*.

    *source* is its text.  If the C preprocessor ran first, the lines of the parsed
    text are not those of the file, so the ``&label { ... }`` blocks count, which the
    preprocessor leaves alone, and nodes whose name stands there once.  Others are looked
    up by name in socc.suppress.
    """
    lines = _strip_comments(source).split("\n")
    finder = Places(model, lines, [(filename, number) for number in range(1, len(lines) + 1)],
                    filename, only_overrides=preprocessed)
    for violation in violations:
        place = finder.place(violation)
        if place is not None:
            violation.line = place[1]
