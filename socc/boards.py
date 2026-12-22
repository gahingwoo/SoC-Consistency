"""Which hardware mainline Linux describes on a board, from SBC Mainline.

https://sbc-mainline.gahingwoo.com/ publishes one JSON file about all arm64
boards in mainline.  :func:`download` fetches that whole file, and only when
the user asks for it; every lookup is local, so neither a device tree nor the
name of a board is ever sent.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

from socc.model import IRNode, SoC

SITE = "https://sbc-mainline.gahingwoo.com/"
SCHEMA = 1           # the "schema" of boards.json this version reads
MAX_AGE_DAYS = 7
TIMEOUT = 30         # seconds without an answer
MAX_DOWNLOAD = 16 * 1024 * 1024
MAX_SIZE = 64 * 1024 * 1024
LEVELS = {"described": "described", "partial": "partly described", "disabled": "not enabled",
          "absent": "not in the device tree"}
_ID = re.compile(r"[A-Za-z0-9_.+-]+")
_TAG = re.compile(r"v\d+\.\d+")


class BoardDataError(Exception):
    """The board data cannot be fetched, read or trusted."""


def cache_file() -> Path:
    return Path.home() / ".cache" / "socc" / "sbc-mainline-boards.json"


# ── download ──────────────────────────────────────────────────────────────────

class _SameHost(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        new, old = urllib.parse.urlsplit(newurl), urllib.parse.urlsplit(req.full_url)
        if (new.scheme, new.netloc) != (old.scheme, old.netloc):
            raise BoardDataError(f"{old.netloc} redirects to {new.scheme}://{new.netloc}; not followed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_limited(body: Any) -> bytes:
    """Read a response, unpack it if it is gzip, and refuse what is too big."""
    raw = body.read(MAX_DOWNLOAD + 1)
    if len(raw) > MAX_DOWNLOAD:
        raise BoardDataError("the board data is larger than expected; not used")
    if raw[:2] == b"\x1f\x8b":
        unpacker = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw = unpacker.decompress(raw, MAX_SIZE + 1)
        if len(raw) > MAX_SIZE:
            raise BoardDataError("the board data is larger than expected; not used")
        if not unpacker.eof:
            raise BoardDataError("the download was cut short; try again")
    return raw


def download(url: str = SITE + "data/boards.json") -> Dict[str, Any]:
    """Fetch the file about all boards, check it and keep it for later use."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "socc", "Accept-Encoding": "gzip"})
    try:
        with urllib.request.build_opener(_SameHost).open(request, timeout=TIMEOUT) as body:
            raw = _read_limited(body)
    except urllib.error.HTTPError as exc:
        raise BoardDataError(f"{url} answered {exc.code}") from None
    # URLError and timeouts are OSErrors, a broken answer is an HTTPException, a
    # redirect to a malformed address a ValueError
    except (OSError, ValueError, http.client.HTTPException, zlib.error) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise BoardDataError(f"cannot download {url}: {_text(str(reason))}") from None
    data = parse(raw)
    data["fetched"] = int(time.time())
    _store(data)
    return data


def _store(data: Dict[str, Any]) -> None:
    path = cache_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(data, out)
            os.replace(tmp, str(path))
        except BaseException:
            os.unlink(tmp)
            raise
    except OSError as exc:
        raise BoardDataError(f"cannot write {path}: {exc.strerror}") from None


def load(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Return the data kept by :func:`download`, or read *path* instead."""
    source = path or cache_file()
    try:
        raw = source.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BoardDataError(f"cannot read {source}: {exc.strerror}") from None
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = _read_limited(io.BytesIO(raw))
        except zlib.error as exc:
            raise BoardDataError(f"cannot read {source}: {exc}") from None
    data = parse(raw)
    if path is None:
        fetched = json.loads(raw).get("fetched")
        data["fetched"] = fetched if isinstance(fetched, int) else 0
    return data


def age_days(data: Dict[str, Any]) -> float:
    return (time.time() - data.get("fetched", 0)) / 86400


# ── validation ────────────────────────────────────────────────────────────────

def _text(value: Any) -> str:
    """A string that is safe to print: no control characters, not endless."""
    if not isinstance(value, str):
        raise TypeError
    return "".join(c for c in value if c.isprintable())[:300]


def _tag(value: Any) -> Optional[str]:
    if value is not None and not (isinstance(value, str) and _TAG.fullmatch(value)):
        raise TypeError
    return value


def parse(raw: bytes) -> Dict[str, Any]:
    """Check the downloaded JSON and keep the parts socc uses."""
    try:
        full = json.loads(raw)
    except (ValueError, RecursionError):
        raise BoardDataError("the board data is not valid JSON") from None
    schema = full.get("schema") if isinstance(full, dict) else None
    if schema != SCHEMA:
        raise BoardDataError(
            f"the board data has schema {repr(schema)[:20]}, this version of socc reads {SCHEMA}; "
            "a newer socc may read it")
    try:
        data: Dict[str, Any] = {
            "schema": SCHEMA,
            "generated": _text(full["generated"]),
            "sources": {"latest_tag": _tag(full["sources"]["latest_tag"]) or ""},
            "features": {
                _text(soc): [{"id": _text(f["id"]), "name": _text(f["name"])} for f in features]
                for soc, features in full["features"].items()},
            "boards": [_board(b) for b in full["boards"]],
        }
    except (KeyError, TypeError, AttributeError):
        raise BoardDataError("the board data does not have the expected form") from None
    if not data["boards"]:
        raise BoardDataError("the board data lists no boards")
    return data


def _board(b: Dict[str, Any]) -> Dict[str, Any]:
    if not _ID.fullmatch(b["id"]):
        raise TypeError
    features = {}
    for fid, state in b["features"].items():
        if state["level"] not in LEVELS:
            raise TypeError
        features[_text(fid)] = {"level": state["level"], "since": _tag(state["since"])}
    return {
        "id": b["id"], "model": _text(b["model"] or b["id"]), "dts": _text(b["dts"]),
        "soc_family": _text(b["soc_family"]), "compatible": [_text(c) for c in b["compatible"]],
        "first_tag": _tag(b.get("first_tag")), "features": features,
        "peripherals": [
            {"path": _text(p["path"]), "compatible": _text(p["compatible"]), "enabled": p["enabled"] is True}
            for p in b.get("peripherals", [])],
    }


# ── lookup ────────────────────────────────────────────────────────────────────

def _words(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def find(data: Dict[str, Any], query: str) -> List[Dict[str, Any]]:
    """Boards by file name, compatible string or model; an exact match wins."""
    boards = data["boards"]
    stem = re.sub(r"\.dtsi?$|\.dtb$", "", query.rsplit("/", 1)[-1])
    exact = [b for b in boards if stem == b["id"] or query == b["compatible"][:1] or
             query in b["compatible"][:1] or _words(query) == _words(b["model"])]
    wanted = _words(query)
    return exact or [b for b in boards if wanted and
                     (wanted in _words(b["model"]) or wanted in _words(b["id"]))]


def boards_of(data: Dict[str, Any], model: SoC) -> List[Dict[str, Any]]:
    """Mainline boards with the most specific root compatible *model* shares."""
    root = model.nodes.get("/")
    for compatible in _strings(root, "compatible") if root else []:
        found = [b for b in data["boards"] if b["compatible"][:1] == [compatible]]
        if found:
            return found
    return []


def url_of(board: Dict[str, Any]) -> str:
    return f"{SITE}board/{board['id']}/"


# ── comparison ────────────────────────────────────────────────────────────────

class Difference(NamedTuple):
    kind: str        # "missing", "disabled", "other" or "extra"
    path: str
    mainline: str    # compatible in mainline, "" for "extra"
    yours: str       # compatible in the checked tree, "" for "missing"


def _strings(node: IRNode, name: str) -> List[str]:
    value = node.properties.get(name, [])
    return [str(v) for v in (value if isinstance(value, list) else [value])]


def _enabled(node: IRNode) -> bool:
    return _strings(node, "status") in ([], ["okay"], ["ok"])


def _in_use(node: Optional[IRNode]) -> bool:
    """Enabled, and so is every node above it."""
    while node is not None:
        if not _enabled(node):
            return False
        node = node.parent
    return True


def _places(path: str) -> List[str]:
    """Names of a chip, the most exact one first.

    Trees differ in whether the buses are below ``/soc``, so the second one leaves out
    the nodes without an address, and the third one has only the bus and the chip.  The
    latter repeats: mt8390-grinn-genio-700-sbc.dts has ``usb@0/hub@1`` twice.
    """
    parts = path.split("/")[1:]
    return [path, "/".join(p for p in parts[:-1] if "@" in p and not p.startswith("soc@")) + "//" + parts[-1],
            "/".join(parts[-2:])]


def _by_address(place: str) -> str:
    head, _, chip = place.rpartition("/")
    return f"{head}/{chip.partition('@')[2]}"


class _Chips:
    """Finds the node of *model* that a chip of the mainline tree corresponds to."""

    def __init__(self, model: SoC, chips: List[Dict[str, Any]]):
        self._nodes: List[Dict[str, List[IRNode]]] = [{}, {}, {}, {}, {}, {}]
        self._wanted: List[Dict[str, int]] = [{}, {}, {}, {}, {}, {}]
        for path, node in model.nodes.items():
            if "@" in path:
                for table, key in zip(self._nodes, self._keys(path)):
                    table.setdefault(key, []).append(node)
        for chip in chips:
            for count, key in zip(self._wanted, self._keys(chip["path"])):
                count[key] = count.get(key, 0) + 1

    @staticmethod
    def _keys(path: str) -> List[str]:
        """By name, then by address: rtc@51 may be hym8563@51 in the other tree."""
        places = _places(path)
        return places + [_by_address(p) if "@" in path.rsplit("/", 1)[-1] else "" for p in places]

    def find(self, path: str) -> Optional[IRNode]:
        for table, count, key in zip(self._nodes, self._wanted, self._keys(path)):
            found = table.get(key, []) if key else []
            if len(found) == 1 and count[key] == 1:
                return found[0]
        return None


def compare(board: Dict[str, Any], model: SoC) -> List[Difference]:
    """Compare the chips on the buses of *model* with those of mainline's tree."""
    chips = _Chips(model, board["peripherals"])
    result, known = [], set()
    for chip in board["peripherals"]:
        node = chips.find(chip["path"])
        if node is None:
            if chip["enabled"]:
                result.append(Difference("missing", chip["path"], chip["compatible"], ""))
            continue
        known.add(node.path)
        yours = _strings(node, "compatible")
        if chip["compatible"] not in yours:
            result.append(Difference("other", node.path, chip["compatible"], yours[0] if yours else "none"))
        elif chip["enabled"] and not _enabled(node):  # the site looks at the chip's own status too
            result.append(Difference("disabled", node.path, chip["compatible"], yours[0]))
    for path, node in model.nodes.items():
        parent = path.rsplit("/", 2)[-2] if path.count("/") > 1 else ""
        if (re.match(r"(i2c|spi)@", parent) and path not in known and "@" in node.name
                and _strings(node, "compatible") and _in_use(node)):
            result.append(Difference("extra", path, "", _strings(node, "compatible")[0]))
    return result
