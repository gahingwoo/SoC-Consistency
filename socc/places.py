"""Find the source line that a finding is about."""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from socc.model import IRNode, SoC, Violation

Place = Tuple[str, int, str]  # file, line, text of the line

_OVERRIDE = re.compile(r"\s*(?:\w+\s*:\s*)*&(\w+)\s*\{")


class Places:
    """Places of findings in a preprocessed source.

    *lines* is the text that was parsed, *origin* the file and line each of
    them came from and *filename* the file that is being checked.
    """

    def __init__(self, model: SoC, lines: List[str], origin: List[Tuple[str, int]],
                 filename: str):
        self._model = model
        self._lines = lines
        self._origin = origin
        self._filename = filename
        # Tables, as a tree can have thousands of nodes and as many findings
        self._by_name: Dict[str, List[IRNode]] = {}
        for node in model.nodes.values():
            self._by_name.setdefault(node.name, []).append(node)
        self._labels: Dict[str, List[str]] = {}
        for label, path in model.labels.items():
            self._labels.setdefault(path, []).append(label)
        self._overrides: Dict[str, int] = {}  # label -> its last `&label {` in *filename*
        for number, ((path, _), text) in enumerate(zip(origin, lines), 1):
            match = _OVERRIDE.match(text) if path == filename else None
            if match:
                self._overrides[match.group(1)] = number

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
        number = max((self._overrides.get(label, 0) for label in self._labels.get(node.path, ())),
                     default=0) or node.source_line or 0
        if not 1 <= number <= len(self._origin):
            return None
        return (*self._origin[number - 1], self._lines[number - 1])
