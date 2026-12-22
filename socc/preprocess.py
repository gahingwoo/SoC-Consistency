"""DTS preprocess bridge.

Detects when a DTS file still contains CPP directives or has been left as a
compiled DTB, and optionally invokes an external preprocessor/decompiler so
that socc's parser receives clean, expanded DTS text.

Usage model
-----------
* Detection only (always-on):
    ``detect_unpreprocessed(content, path)`` returns a human-readable
    diagnostic string when CPP tokens or known macros are found.  Returns
    ``None`` for clean input.

* Auto-preprocess (``--preprocess`` flag / ``preprocess=True``):
    ``preprocess_file(path)`` chooses by file type:
    - DTB binary  →  ``socc.fdt``; dtc is not needed
    - DTS/DTSI    →  ``cpp -x assembler-with-cpp -P``, or ``socc.cpp`` where no
      C preprocessor is installed
"""

from __future__ import annotations

import functools
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional, Sequence


# ── Exception ─────────────────────────────────────────────────────────────────

class UnpreprocessedDTSError(ValueError):
    """Raised when a DTS file contains unprocessed CPP directives or macros,
    or when a binary DTB is passed without ``--preprocess``."""


# ── CPP detection patterns ────────────────────────────────────────────────────

# Patterns checked against comment-stripped content.
# Each entry is (compiled-regex, human-readable label).
_CPP_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^\s*#\s*include\b",  re.MULTILINE), "#include directive"),
    (re.compile(r"^\s*#\s*define\b",   re.MULTILINE), "#define directive"),
    (re.compile(r"^\s*#\s*ifdef\b",    re.MULTILINE), "#ifdef directive"),
    (re.compile(r"^\s*#\s*ifndef\b",   re.MULTILINE), "#ifndef directive"),
    (re.compile(r"^\s*#\s*if\b",       re.MULTILINE), "#if directive"),
    (re.compile(r"^\s*#\s*endif\b",    re.MULTILINE), "#endif directive"),
    (re.compile(r"^\s*#\s*undef\b",    re.MULTILINE), "#undef directive"),
    (re.compile(r"/include/\s*\"",     re.MULTILINE), "/include/ DTS directive"),
]

# Well-known dt-bindings macro names that must have been expanded by CPP.
# Seeing them in raw DTS means CPP was never run.
_MACRO_RE = re.compile(
    r"\b("
    r"IRQ_TYPE_(?:LEVEL|EDGE)_\w+"
    r"|GPIO_ACTIVE_(?:HIGH|LOW)"
    r"|REGULATOR_MODE_\w+"
    r"|CLK_(?:SET_RATE_PARENT|IGNORE_UNUSED|IS_CRITICAL)"
    r"|GIC_(?:SPI|PPI)"
    r"|DT_[A-Z_]{3,}"
    r")\b"
)


HOW_TO_PREPROCESS = (
    "Run with --preprocess to expand it. If the board is not inside a kernel source tree, "
    "also name one:\n  --preprocess --include <linux>")


def detect_unpreprocessed(content: str, path: str = "") -> Optional[str]:
    """Return a diagnostic message if *content* appears to contain CPP tokens.

    Strips ``/* */`` and ``//`` comments first so that examples inside
    comments never trigger a false positive.

    Returns ``None`` when the content looks like fully-preprocessed DTS.
    """
    # Strip block and line comments before scanning.  Block comments are
    # replaced by equal-length whitespace (newlines preserved) so match
    # offsets still map to the correct source line.
    cleaned = re.sub(
        r"/\*.*?\*/",
        lambda m: re.sub(r"[^\n]", " ", m.group(0)),
        content,
        flags=re.DOTALL,
    )
    cleaned = re.sub(r"//[^\n]*", "", cleaned)

    def _line_of(pos: int) -> int:
        return cleaned[:pos].count("\n") + 1

    for pattern, label in _CPP_PATTERNS:
        m = pattern.search(cleaned)
        if m:
            path_hint = f" in {path!r}" if path else ""
            return (
                f"This DTS appears unpreprocessed{path_hint} — "
                f"found {label} at line {_line_of(m.start())}.\n{HOW_TO_PREPROCESS}"
                "\nOr do it yourself:\n"
                "  cpp -P -nostdinc -undef -D__DTS__ -x assembler-with-cpp -I <linux>/include "
                f"{shlex.quote(path) if path else '<file>'} > preprocessed.dts"
            )

    m = _MACRO_RE.search(cleaned)
    if m:
        path_hint = f" in {path!r}" if path else ""
        return (
            f"This DTS appears unpreprocessed{path_hint} — "
            f"found unexpanded macro {m.group()!r} at line {_line_of(m.start())}.\n{HOW_TO_PREPROCESS}"
        )

    return None


# ── Binary DTB detection ──────────────────────────────────────────────────────

_DTB_MAGIC = b"\xd0\x0d\xfe\xed"


def is_dtb(path: str) -> bool:
    """Return True if *path* starts with the DTB magic bytes (``0xd00dfeed``)."""
    try:
        if Path(path).is_fifo():
            return False  # reading would wait for the writer and take its data
        with open(path, "rb") as fh:
            return fh.read(4) == _DTB_MAGIC
    except OSError:
        return False


# ── Tool discovery & install hints ───────────────────────────────────────────

# Minimal DTS used to smoke-test CPP candidates.
_SMOKE_DTS = b"/dts-v1/;\n/ { #address-cells = <1>; };\n"

# Preferred order: clang first because Apple's /usr/bin/cpp wrapper is unreliable
# with -x assembler-with-cpp on macOS.  cpp is tried last as a last resort.
_CPP_CANDIDATES = ("clang", "gcc", "cpp")

# As in the kernel's scripts/Makefile.dtbs.  Without -undef a Linux host defines
# `linux` as 1 and turns the property `linux,code` into `1,code`.
_KERNEL_CPP_FLAGS = ("-nostdinc", "-undef", "-D__DTS__")


@functools.lru_cache(maxsize=1)
def _find_cpp() -> Optional[str]:
    """Return the path to a working C preprocessor, or None.

    Each candidate is verified with a minimal DTS smoke test before being
    accepted.  This automatically skips binaries that are present on PATH
    but fail with the flags socc needs (e.g. Apple\'s cpp wrapper on macOS).
    Result is cached so the subprocess is only spawned once per process.
    """
    for candidate in _CPP_CANDIDATES:
        exe = shutil.which(candidate)
        if not exe:
            continue
        tmp: Optional[str] = None
        try:
            fd, tmp = tempfile.mkstemp(suffix=".dts")
            try:
                os.write(fd, _SMOKE_DTS)
            finally:
                os.close(fd)
            result = subprocess.run(
                [exe, "-E", "-x", "assembler-with-cpp", "-P", *_KERNEL_CPP_FLAGS, tmp],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0 and "/dts-v1/" in result.stdout:
                return exe
        except (OSError, subprocess.TimeoutExpired):
            continue
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    return None


# ── Preprocess dispatcher ────────────────────────────────────────────────────

def include_path(path: str, include_dirs: Optional[Sequence] = None) -> List[str]:
    """Directories to search for the files that *path* includes: its own, *include_dirs*,
    and the header directories of the kernel source trees that one of these is in.  Last come
    the directories of the chip makers there, for the ``#include "rk3588.dtsi"`` of a board
    that is not in the tree itself."""
    given = [str(Path(path).parent), *map(str, include_dirs or ())]
    found, makers = list(given), []
    for directory in given:
        start = Path(directory).resolve()
        for root in (start, *start.parents):
            if (root / "include" / "dt-bindings").is_dir() and (root / "arch").is_dir():
                found += [str(root / "include"), str(root / "scripts" / "dtc" / "include-prefixes")]
                makers += [str(d) for arch in ("arm64", "arm", "riscv")
                           for d in sorted((root / "arch" / arch / "boot" / "dts").glob("*/"))
                           if d.is_dir()]
                break
    return list(dict.fromkeys(found + makers))


def preprocess_file(path: str, include_dirs: Optional[list] = None) -> str:
    """Preprocess *path* and return the resulting DTS text.

    Dispatch rules:

    * **DTB binary** (magic ``0xd00dfeed`` or ``.dtb`` extension):
      decompiled by ``socc.fdt``.
    * **DTS / DTSI** (text): run through ``cpp -x assembler-with-cpp -P``.
      The source directory is added to the include search path so that
      relative ``#include`` references resolve correctly.  Any paths in
      *include_dirs* are prepended to the search list as well.

    Raises :class:`UnpreprocessedDTSError` if the file cannot be read or
    preprocessed.
    """
    if is_dtb(path) or path.lower().endswith(".dtb"):
        return _dtb_to_dts(path)
    return _cpp_preprocess(path, include_dirs=include_dirs)


def _dtb_to_dts(path: str) -> str:
    """Decompile with socc's own reader, whether dtc is installed or not.

    The text of dtc depends on its version and 1.7.0 (Ubuntu 24.04) loses data:
    it writes ``<0x40224000 0x3000>`` as ``"@\\"@\\0\\0\\00"``, where the last two
    bytes read as one octal escape.
    """
    from socc.fdt import FdtError, dtb_to_dts
    try:
        return dtb_to_dts(Path(path).read_bytes())
    except (FdtError, OSError) as exc:
        raise UnpreprocessedDTSError(f"Cannot decompile {path!r}: {exc}") from None


def _cpp_preprocess(path: str, include_dirs: Optional[list] = None) -> str:
    cpp_exe = _find_cpp()
    # A compiler takes "-x.dts" for an option, and options from the file "x.dts" if it is
    # given "@x.dts"; clang does so for "dir/@x.dts" too, as it passes on the last part
    if not cpp_exe or path[:1] in ("-", "@") or Path(path).name[:1] == "@":
        return _python_preprocess(path, include_dirs or [])
    include_flags = [f"-I{os.path.join('.', d) if d[:1] == '@' else d}"
                     for d in include_path(path, include_dirs)]
    # Always pass -E so that clang/gcc stop at the preprocessor stage.
    # For the standalone `cpp` binary -E is redundant but harmless.
    result = subprocess.run(
        [cpp_exe, "-E", "-x", "assembler-with-cpp", "-P", *_KERNEL_CPP_FLAGS,
         *include_flags, path],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if result.returncode != 0:
        raise UnpreprocessedDTSError(
            f"cpp preprocessing failed for {path!r}:\n{result.stderr.strip()}"
        )
    return result.stdout


def _finder(path: str, include_dirs: list):
    """Return the function by which socc.cpp finds the files *path* includes."""
    dirs = [Path(directory) for directory in include_path(path, include_dirs)]

    def include(name: str, current: str, kind: str):
        for directory in ([Path(current).parent] if kind == '"' else []) + dirs:
            candidate = directory / name
            if candidate.is_file():
                return str(candidate), candidate.read_text(encoding="utf-8", errors="replace")
        return None

    return include


def _python_preprocess(path: str, include_dirs: list) -> str:
    from socc.cpp import Preprocessor, PreprocessError

    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        return Preprocessor(_finder(path, include_dirs)).run(path, text).text
    except PreprocessError as exc:
        raise UnpreprocessedDTSError(f"preprocessing failed: {exc}") from None


def in_source_lines(error: SyntaxError, path: str, include_dirs: Optional[Sequence] = None) -> SyntaxError:
    """Return *error*, found in the preprocessed text of *path*, with the file and line
    that the user can look up.  ``cpp -P`` does not tell them, so parse once more what
    socc's own preprocessor returns, which does."""
    from socc.cpp import PreprocessError, Preprocessor
    from socc.parser.dts_parser import parse_dts
    from socc.places import original_lines

    dirs = list(include_dirs or ())
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        expanded = Preprocessor(_finder(path, dirs)).run(path, text)
    except (OSError, PreprocessError, RecursionError):
        return error
    try:
        parse_dts(expanded.text, path=path, include_dirs=dirs)
    except SyntaxError as exc:
        return type(error)(original_lines(str(exc), expanded.origin))
    return error


def parse_without_missing(path: str, include_dirs: Sequence[str] = (), preprocess: bool = True):
    """Parse a board whose source tree lacks labels or files, see :mod:`socc.missing`.

    Returns ``(model, what is missing)``.  Always uses socc's own preprocessor:
    the others stop at the first file they do not find.
    """
    from socc.cpp import PreprocessError
    from socc.missing import load_incomplete

    text = Path(path).read_text(encoding="utf-8", errors="replace")
    if not preprocess:
        message = detect_unpreprocessed(text, path)
        if message:
            raise UnpreprocessedDTSError(message)
    try:
        return load_incomplete(path, text, _finder(path, list(include_dirs)),
                               include_dirs=[str(Path(path).parent), *include_dirs])
    except PreprocessError as exc:
        raise UnpreprocessedDTSError(f"preprocessing failed: {exc}") from None
