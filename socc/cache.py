"""DTS parse-result cache: keyed on (abs_path, mtime_ns, size, soc_name).

Cache directory: ``~/.cache/socc/``

An entry for a changed file is no longer found; the entries used longest ago are
deleted when there are more than ``_MAX_ENTRIES``.
Serialisation uses ``pickle`` (internal use only; never untrusted input).
Write failures are silently ignored so the cache is always a pure optimisation
and never a hard dependency.
"""

from __future__ import annotations

import functools
import hashlib
import os
import pickle
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from socc import __version__

if TYPE_CHECKING:
    from socc.model import SoC

_CACHE_DIR = Path.home() / ".cache" / "socc"
_MAX_ENTRIES = 256  # a parsed board takes up to 0.4 MB


def _read(key: str):
    """Return the entry *key*, or None, and mark it as used."""
    path = _CACHE_DIR / f"{key}.pkl"
    if not path.exists():
        return None
    entry = pickle.loads(path.read_bytes())  # noqa: S301
    os.utime(path)
    return entry


def _write(key: str, entry) -> None:
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (_CACHE_DIR / f"{key}.pkl").write_bytes(pickle.dumps(entry))
    paths = list(_CACHE_DIR.glob("*.pkl"))
    if len(paths) <= _MAX_ENTRIES:
        return
    used = []
    for path in paths:
        try:
            used.append((path.stat().st_mtime_ns, path))
        except OSError:
            pass  # another socc deleted it
    for _, path in sorted(used)[:-_MAX_ENTRIES]:
        try:
            path.unlink()
        except OSError:
            pass


@functools.lru_cache(maxsize=1)
def _code_fingerprint() -> str:
    """Hash of socc's own sources and SoC data.

    The version alone does not change when a rule, the parser or a data file
    is edited, and a stale entry would hide exactly that change.
    """
    package = Path(__file__).resolve().parent
    digest = hashlib.sha1(__version__.encode())  # noqa: S324
    for path in sorted([*package.rglob("*.py"), *package.rglob("*.yaml"), *package.rglob("*.json")]):
        digest.update(str(path.relative_to(package)).encode() + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _entry_key(file_path: str, soc_name: str) -> str:
    """Compute a cache-entry identifier for *file_path* + *soc_name*."""
    abs_path = os.path.abspath(file_path)
    st       = os.stat(abs_path)
    # sha1 is used here purely as a fast hash for file-system keys;
    # there is no security relevance.  The code fingerprint invalidates every
    # entry when socc itself changes.
    raw = (f"{abs_path}\x00{st.st_mtime_ns}\x00{st.st_size}\x00{soc_name}"
           f"\x00{_code_fingerprint()}")
    return hashlib.sha1(raw.encode()).hexdigest()  # noqa: S324


def get_cached_model(file_path: str, soc_name: str) -> "Optional[SoC]":
    """Return a cached :class:`~socc.model.SoC` model, or *None* on miss/stale."""
    try:
        return _read(_entry_key(file_path, soc_name))
    except Exception:  # noqa: BLE001
        pass
    return None


def set_cached_model(file_path: str, soc_name: str, model: "SoC") -> None:
    """Persist *model* into the cache.  Write failures are silently ignored."""
    try:
        _write(_entry_key(file_path, soc_name), model)
    except Exception:  # noqa: BLE001
        pass


def clear_cache() -> int:
    """Delete all cached entries.  Returns the number of files removed."""
    count = 0
    if _CACHE_DIR.exists():
        for p in _CACHE_DIR.glob("*.pkl"):
            try:
                p.unlink()
                count += 1
            except OSError:
                pass
    return count


def cache_stats() -> dict:
    """Return a dict with cache directory path and entry count."""
    count = 0
    total_bytes = 0
    if _CACHE_DIR.exists():
        for p in _CACHE_DIR.glob("*.pkl"):
            count += 1
            try:
                total_bytes += p.stat().st_size
            except OSError:
                pass
    return {
        "directory": str(_CACHE_DIR),
        "entries":   count,
        "size_kb":   total_bytes // 1024,
    }


# ── Violation-result cache (keyed on file content hash + soc + rule hash) ─────

def _result_key(file_path: str, soc_name: str, rules_hash: str) -> str:
    """Key for the full violation-result cache."""
    abs_path = os.path.abspath(file_path)
    try:
        content  = Path(abs_path).read_bytes()
        # sha1 is used here purely as a fast hash key; no security relevance.
        file_hash = hashlib.sha1(content).hexdigest()  # noqa: S324
    except OSError:
        file_hash = "err"
    # Results are invalidated whenever socc itself changes.
    raw = (f"violations\x00{abs_path}\x00{file_hash}\x00{soc_name}"
           f"\x00{rules_hash}\x00{_code_fingerprint()}")
    return "v_" + hashlib.sha1(raw.encode()).hexdigest()  # noqa: S324


def get_cached_violations(
    file_path: str,
    soc_name: str,
    rules_hash: str,
):
    """Return cached violations list or *None* on miss.

    ``rules_hash`` should be a short digest of the active rule set so that
    violations are invalidated whenever rules are added or removed.
    """
    try:
        return _read(_result_key(file_path, soc_name, rules_hash))
    except Exception:  # noqa: BLE001
        pass
    return None


def set_cached_violations(
    file_path: str,
    soc_name: str,
    rules_hash: str,
    violations,
) -> None:
    """Persist violation list into the result cache."""
    try:
        _write(_result_key(file_path, soc_name, rules_hash), violations)
    except Exception:  # noqa: BLE001
        pass

