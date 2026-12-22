"""Regenerate socc/data/bindings.json, the data behind ``socc explain``.

Usage: python scripts/gen_binding_data.py [--check]

For every compatible string used by the mainline boards of the supported
vendors, records which binding schema of the pinned kernel describes it.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterator, Set

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import yaml  # noqa: E402

import mainline_tree  # noqa: E402

BINDINGS = "Documentation/devicetree/bindings"
OUTPUT = ROOT / "socc" / "data" / "bindings.json"
DTS_DIRS = ("arch/arm64/boot/dts/rockchip", "arch/arm64/boot/dts/allwinner",
            "arch/arm64/boot/dts/amlogic", "arch/arm/boot/dts/allwinner")
DTS_FILES = ("arch/arm64/boot/dts/freescale/imx8m*",
             "arch/arm64/boot/dts/qcom/s[cdm][0-9m]*", "arch/arm64/boot/dts/qcom/q*",
             "arch/arm64/boot/dts/qcom/pm*", "arch/arm64/boot/dts/qcom/kodiak*")


def bindings_tree() -> Path:
    """A second sparse checkout; the one of the tests does not have the bindings."""
    saved = mainline_tree.SPARSE_PATHS
    mainline_tree.SPARSE_PATHS = (f"/{BINDINGS}/",)
    try:
        return mainline_tree.ensure_tree()
    finally:
        mainline_tree.SPARSE_PATHS = saved


def used_compatibles(tree: Path) -> Set[str]:
    files = [f for d in DTS_DIRS for f in (tree / d).glob("*.dts*")]
    files += [f for pattern in DTS_FILES for f in tree.glob(pattern)]
    found: Set[str] = set()
    for path in files:
        for value in re.findall(r"\bcompatible\s*=\s*([^;]*);", path.read_text(encoding="utf-8")):
            found.update(re.findall(r'"([^"]+)"', value))
    return found


def strings(schema: Any) -> Iterator[str]:
    """All ``const`` and ``enum`` values below *schema*."""
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "const" and isinstance(value, str):
                yield value
            elif key == "enum":
                yield from (v for v in value if isinstance(v, str))
            else:
                yield from strings(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from strings(value)


def main() -> int:
    used = used_compatibles(mainline_tree.ensure_tree())
    tree = bindings_tree()
    found: Dict[str, Any] = {}
    for path in sorted((tree / BINDINGS).rglob("*.yaml")):
        schema = yaml.safe_load(path.read_text(encoding="utf-8"))
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(properties, dict):
            continue
        if (properties.get("$nodename") or {}).get("const") == "/":
            continue  # a list of boards, not of devices
        matched = used.intersection(strings(properties.get("compatible")))
        if matched:
            found[path.relative_to(tree / BINDINGS).as_posix()] = (
                " ".join(schema["title"].split()), matched)

    # "syscon" or "arm,primecell" is part of dozens of bindings and says
    # nothing about the device.
    uses = Counter(c for _, matched in found.values() for c in matched)
    lines = []
    for file, (title, matched) in found.items():
        own = sorted(c for c in matched if uses[c] <= 3)
        if own:
            lines.append(f"{json.dumps(file)}: "
                         f"{json.dumps({'title': title, 'compatible': own}, ensure_ascii=False)}")
    source = f"{BINDINGS} at mainline Linux commit {mainline_tree.MAINLINE_COMMIT}"
    text = (f'{{"_generated": "by scripts/gen_binding_data.py - do not edit",\n'
            f'"_source": {json.dumps(source)},\n' + ",\n".join(lines) + "}\n")
    json.loads(text)
    print(f"{len(lines)} bindings, {sum(n <= 3 for n in uses.values())} compatible strings")
    old = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
    if text == old:
        return 0
    if "--check" in sys.argv:
        print(f"{OUTPUT.name}: out of date")
        return 1
    OUTPUT.write_text(text, encoding="utf-8")
    print(f"{OUTPUT.name}: updated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
