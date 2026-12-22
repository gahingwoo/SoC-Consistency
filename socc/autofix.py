"""
Auto-Fix Patch Generator

Corrects mistakes in a DTS source file whose fix follows from the text alone:

  AF-S001    status value that is not one of the values of the Devicetree
             Specification ("okay", "disabled", "reserved", "fail"), when it is
             a misspelling of one of them.  Linux treats every value other than
             "okay" and "ok" (__of_device_is_status in drivers/of/base.c) as
             disabled, so `status = "okau"` silently turns the device off.
  AF-D001    the same string twice in one compatible property

Everything else `socc check` finds needs a decision by a person.  In
particular no voltage, supply or clock rate is ever changed: the right value is
in the schematic, not in the DTS.

The file is edited as text, not regenerated, so formatting, comments,
#include lines, line endings and encoding stay as they are.

CLI entry:
  socc autofix board.dts --apply
  socc autofix board.dts --generate-patch -o 0001-socc-autofix.patch
  socc fix board.dts -o 0001-socc-autofix.patch
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple


# ─────────────────────────────────────────────────────────────────────────────
# Data model
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class AutoFix:
    rule_id: str
    severity: str
    description: str
    line_number: int        # 1-based
    old_text: str           # text being replaced
    new_text: str           # replacement
    start: int              # offset of old_text in the file
    rationale: str = ""


@dataclass
class PatchSet:
    dts_path: str
    fixes: List[AutoFix] = field(default_factory=list)

    def as_unified_patch(self) -> str:
        """Return a patch for ``git apply`` / ``patch -p1``, or "" without fixes."""
        original = _read(self.dts_path)
        modified = _apply(original, self.fixes)
        if modified == original:
            return ""
        name = _patch_name(self.dts_path)
        out = [
            f"Subject: [PATCH] {Path(name).name}: fix {len(self.fixes)} mistake(s) "
            f"found by socc\n\n",
            *(f"line {f.line_number}: {f.description}\n" for f in self.fixes),
            "---\n",
        ]
        for line in difflib.unified_diff(
                _LINE.findall(original), _LINE.findall(modified),
                fromfile=f"a/{name}", tofile=f"b/{name}"):
            out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
        return "".join(out)


# ─────────────────────────────────────────────────────────────────────────────
# Text manipulation helpers
# ─────────────────────────────────────────────────────────────────────────────

_LINE = re.compile(r"[^\n]*\n|[^\n]+")  # splitlines() also splits at \f, \x85, ...


def _read(path: str) -> str:
    """Read *path* so that :func:`write_text` restores every byte."""
    from socc.preprocess import is_dtb
    if is_dtb(path) or path.lower().endswith(".dtb"):
        raise ValueError(f"{path} is a compiled DTB; fixes apply to DTS source")
    return Path(path).read_bytes().decode("utf-8", "surrogateescape")


def write_text(path: str, text: str) -> None:
    Path(path).write_bytes(text.encode("utf-8", "surrogateescape"))


def _patch_name(path: str) -> str:
    """Path as ``git apply`` expects it: relative to the repository, else to
    the current directory."""
    full = Path(path).resolve()
    for base in [d for d in full.parents if (d / ".git").exists()][:1] + [Path.cwd()]:
        if base in full.parents:
            return full.relative_to(base).as_posix()
    return full.name


def _apply(text: str, fixes: List[AutoFix]) -> str:
    for fix in sorted(fixes, key=lambda f: f.start, reverse=True):
        end = fix.start + len(fix.old_text)
        assert text[fix.start:end] == fix.old_text
        text = text[:fix.start] + fix.new_text + text[end:]
    return text


_COMMENT_OR_STRING = re.compile(r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"', re.DOTALL)


def _blank_comments(text: str) -> str:
    """Replace comments by spaces, keeping all offsets."""
    return _COMMENT_OR_STRING.sub(
        lambda m: m.group() if m.group().startswith('"') else re.sub(r"[^\n]", " ", m.group()),
        text)


# ─────────────────────────────────────────────────────────────────────────────
# Fix rules
# ─────────────────────────────────────────────────────────────────────────────

_STATUS_RE = re.compile(r'(?<![\w,.+?#-])status\s*=\s*"([^"\n]*)"\s*;')
_COMPATIBLE_RE = re.compile(
    r'(?<![\w,.+?#-])compatible\s*=\s*("[^"\n]*"(?:\s*,\s*"[^"\n]*")+)\s*;')
_STATUS_WORDS = {"enabled": "okay", "enable": "okay", "on": "okay", "true": "okay", "yes": "okay",
                 "disable": "disabled", "off": "disabled", "no": "disabled", "false": "disabled"}


def status_meant(value: str) -> Optional[str]:
    """Return the status that *value* misspells, or None."""
    if value in ("okay", "ok", "disabled", "reserved", "fail") or value.startswith("fail-"):
        return None
    word = value.strip().lower()
    if word in ("okay", "ok", "disabled", "reserved"):
        return word
    if word in _STATUS_WORDS:
        return _STATUS_WORDS[word]
    close = difflib.get_close_matches(word, ["okay", "disabled", "reserved"], 1, 0.7)
    return close[0] if close else None


def _without_repeats(strings: str) -> Tuple[str, List[str]]:
    """Drop repeated entries of a string list; also return the dropped ones."""
    seen, repeated, out = set(), [], ""
    for separator, entry in re.findall(r'(\s*,\s*|^)("[^"\n]*")', strings):
        if entry in seen:
            repeated.append(entry)
            continue
        seen.add(entry)
        out += separator + entry
    return out, repeated


def generate_fixes_from_dts(dts_path: str) -> PatchSet:
    """Scan a DTS source file, preprocessed or not, for fixable mistakes.

    Raises OSError if the file cannot be read and ValueError for a DTB.
    """
    text = _read(dts_path)
    clean = _blank_comments(text)
    fixes: List[AutoFix] = []

    def add(rule_id: str, match: "re.Match[str]", new: str, description: str, why: str) -> None:
        start = match.start(1)
        fixes.append(AutoFix(
            rule_id=rule_id, severity="WARNING", description=description,
            line_number=text.count("\n", 0, start) + 1,
            old_text=match.group(1), new_text=new, start=start, rationale=why))

    for match in _STATUS_RE.finditer(clean):
        meant = status_meant(match.group(1))
        if meant:
            add("AF-S001", match, meant, f"status typo: '{match.group(1)}' → '{meant}'",
                "Linux treats an unknown status as disabled.")
    for match in _COMPATIBLE_RE.finditer(clean):
        new, repeated = _without_repeats(match.group(1))
        # a comment between the entries would be lost
        if repeated and text[match.start(1):match.end(1)] == match.group(1):
            add("AF-D001", match, new,
                f"Duplicate compatible string: {', '.join(repeated)}",
                "The second entry has no effect.")
    fixes.sort(key=lambda f: f.start)
    return PatchSet(dts_path=dts_path, fixes=fixes)


# ─────────────────────────────────────────────────────────────────────────────
# Apply fixes in-place
# ─────────────────────────────────────────────────────────────────────────────

def apply_fixes_to_file(dts_path: str, fixes: List[AutoFix]) -> int:
    """Write the fixed DTS file in-place.  Returns the number of fixes applied."""
    if fixes:
        write_text(dts_path, _apply(_read(dts_path), fixes))
    return len(fixes)


# ─────────────────────────────────────────────────────────────────────────────
# Renderer
# ─────────────────────────────────────────────────────────────────────────────

def render_patch_summary(patch_set: PatchSet, use_color: bool = True) -> str:
    warn, reset = ("\033[1;33m", "\033[0m") if use_color else ("", "")
    lines = [
        f"[INFO] Auto-fix scan: {patch_set.dts_path}",
        f"[INFO] Found {len(patch_set.fixes)} fixable issue(s).",
    ]
    for fix in patch_set.fixes:
        lines.append(f"  {warn}[{fix.rule_id}]{reset} line {fix.line_number}: {fix.description}")
        lines.append(f"    Before: {fix.old_text}")
        lines.append(f"    After : {fix.new_text}")
        lines.append(f"    Why   : {fix.rationale}")
    return "\n".join(lines)
