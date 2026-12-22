"""Read a compiled device tree (.dtb) without dtc.

:func:`dtb_to_dts` writes what ``dtc -I dtb -O dts`` writes, and guesses the
type of each property by the same rules, so the rest of socc sees the same
text whichever of the two read the file.
"""

from __future__ import annotations

import re
import struct
from typing import Callable, Dict, List, Tuple

MAGIC = 0xD00DFEED
_BEGIN, _END, _PROP, _NOP, _FINISH = 1, 2, 3, 4, 9
MAX_DEPTH = 64  # as deep as libfdt goes

_ESCAPES = {7: "\\a", 8: "\\b", 9: "\\t", 10: "\\n", 11: "\\v", 12: "\\f", 13: "\\r",
            34: '\\"', 92: "\\\\"}
_STRING_BYTES = frozenset(range(32, 127)) | {0, 7, 8, 9, 10, 11, 12, 13}


class FdtError(ValueError):
    """The data is not a valid flattened device tree."""


def _value(raw: bytes) -> str:
    """Write a property's value as dtc guesses it: strings, cells or bytes."""
    zeros = raw.count(0)
    if raw[-1] == 0 and zeros <= len(raw) - zeros and all(b in _STRING_BYTES for b in raw):
        return ", ".join(
            '"' + "".join(_ESCAPES.get(b) or chr(b) for b in part) + '"'
            for part in raw[:-1].split(b"\0"))
    if len(raw) % 4 == 0:
        return "<" + " ".join(f"0x{c:02x}" for c in struct.unpack(f">{len(raw) // 4}I", raw)) + ">"
    return "[" + " ".join(f"{b:02x}" for b in raw) + "]"


def walk(blob: bytes, begin: Callable[[str], None], prop: Callable[[str, bytes], None],
         end: Callable[[], None]) -> List[Tuple[int, int]]:
    """Call back for every node and property; return the memory reservations."""
    try:
        return _walk(blob, begin, prop, end)
    except (struct.error, IndexError, ValueError) as exc:
        if isinstance(exc, FdtError):
            raise
        raise FdtError("the device tree blob is cut short or damaged") from None


def _name(blob: bytes, start: int, limit: int) -> str:
    stop = blob.index(b"\0", start, limit)
    name = blob[start:stop]
    if any(not 32 < b < 127 for b in name):
        raise FdtError("the device tree blob has a name with invalid characters")
    return name.decode("ascii")


def _walk(blob: bytes, begin: Callable[[str], None], prop: Callable[[str, bytes], None],
          end: Callable[[], None]) -> List[Tuple[int, int]]:
    magic, total, structs, strings, reserve = struct.unpack_from(">5I", blob, 0)
    if magic != MAGIC:
        raise FdtError("not a device tree blob")
    if not 28 <= total <= len(blob) or max(structs, strings, reserve) >= total:
        raise FdtError("the device tree blob is cut short or damaged")
    blob = blob[:total]

    reserved = []
    while True:
        address, size = struct.unpack_from(">QQ", blob, reserve)
        if not address and not size:
            break
        reserved.append((address, size))
        reserve += 16

    offset, depth, seen = structs, 0, 0
    while True:
        (token,) = struct.unpack_from(">I", blob, offset)
        offset += 4
        if token == _BEGIN:
            if depth == 0 and seen:
                raise FdtError("the device tree blob has more than one root node")
            seen, depth = 1, depth + 1
            if depth > MAX_DEPTH:
                raise FdtError(f"the device tree blob has nodes more than {MAX_DEPTH} deep")
            name = _name(blob, offset, total)
            offset = (offset + len(name) + 4) & ~3
            begin(name)
        elif token == _END:
            depth -= 1
            if depth < 0:
                raise FdtError("the device tree blob ends a node that never began")
            end()
        elif token == _PROP:
            length, name_offset = struct.unpack_from(">II", blob, offset)
            offset += 8
            if depth == 0 or offset + length > total:
                raise FdtError("the device tree blob is cut short or damaged")
            prop(_name(blob, strings + name_offset, total), blob[offset:offset + length])
            offset = (offset + length + 3) & ~3
        elif token == _FINISH:
            if depth or not seen:
                raise FdtError("the device tree blob is cut short or damaged")
            return reserved
        elif token != _NOP:
            raise FdtError("the device tree blob is damaged")


def _labels(blob: bytes) -> Dict[str, List[str]]:
    """Node path -> its labels, from ``/__symbols__`` (made by ``dtc -@``)."""
    found: Dict[str, List[str]] = {}
    path: List[str] = []

    def prop(name: str, raw: bytes) -> None:
        if path == ["", "__symbols__"] and re.fullmatch(r"[A-Za-z_]\w*", name):
            target = raw.rstrip(b"\0").decode("ascii", "replace")
            found.setdefault(target, []).insert(0, name)  # the order dtc has

    walk(blob, path.append, prop, lambda: path.pop())
    return found


def dtb_to_dts(blob: bytes) -> str:
    """Return *blob* as device tree source."""
    labels = _labels(blob)
    lines: List[str] = []
    path: List[str] = []
    depth = 0

    def begin(name: str) -> None:
        nonlocal depth
        path.append(name)
        if lines:
            lines.append("")
        own = "".join(f"{label}: " for label in labels.get("/".join(path) or "/", []))
        lines.append("\t" * depth + own + (name if depth else "/") + " {")
        depth += 1

    def prop(name: str, raw: bytes) -> None:
        lines.append("\t" * depth + name + (" = " + _value(raw) if raw else "") + ";")

    def end() -> None:
        nonlocal depth
        depth -= 1
        path.pop()
        lines.append("\t" * depth + "};")

    reserved = walk(blob, begin, prop, end)
    head = ["/dts-v1/;", ""]
    head += [f"/memreserve/\t0x{a:016x} 0x{s:016x};" for a, s in reserved]
    return "\n".join(head + lines) + "\n"
