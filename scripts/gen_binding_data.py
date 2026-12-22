"""Regenerate socc/data/bindings.json, the data behind ``socc explain``.

Usage: python scripts/gen_binding_data.py [--check]

For every compatible string used by the mainline boards of the supported
vendors, records which binding schema of the pinned kernel describes it.  Those that
no schema describes are in "_undescribed", for socc/rules/_vendor_tree.py.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Set

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import yaml  # noqa: E402

import mainline_tree  # noqa: E402

BINDINGS = "Documentation/devicetree/bindings"
OUTPUT = ROOT / "socc" / "data" / "bindings.json"
DTS_DIRS = ("arch/arm64/boot/dts/rockchip", "arch/arm64/boot/dts/allwinner",
            "arch/arm64/boot/dts/amlogic", "arch/arm64/boot/dts/qcom",
            "arch/arm64/boot/dts/broadcom", "arch/arm64/boot/dts/cix",
            "arch/arm64/boot/dts/freescale", "arch/arm64/boot/dts/mediatek",
            "arch/arm64/boot/dts/nvidia", "arch/arm64/boot/dts/ti",
            "arch/arm/boot/dts/broadcom",
            "arch/arm/boot/dts/allwinner", "arch/riscv/boot/dts/allwinner")
# 32-bit boards of the same vendors, not checked by the rules but no vendor trees either:
# rk3288.dtsi has "rockchip,rk3288-dw-mshc".  In a checkout of its own.
DTS_DIRS_32 = tuple(f"arch/arm/boot/dts/{vendor}" for vendor in (
    "amlogic", "mediatek", "nvidia", "nxp", "qcom", "rockchip", "ti"))
DTS_FILES = (
    "arch/arm/boot/dts/cros-*.dtsi",  # included by Chromebooks
)


def used_compatibles(tree: Path, tree_32: Path) -> Set[str]:
    # broadcom/northstar2/ns2.dtsi, nxp/imx/imx6q.dtsi: some vendors have directories below
    files = [f for root, dirs in ((tree, DTS_DIRS), (tree_32, DTS_DIRS_32))
             for d in dirs for f in (root / d).rglob("*.dts*")]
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


def child_compatibles(schema: Any) -> Iterator[str]:
    """Compatible strings the schema gives for child nodes."""
    for group in ("properties", "patternProperties"):
        for node in (schema.get(group) or {}).values():
            if isinstance(node, dict) and isinstance(node.get("properties"), dict):
                yield from strings(node["properties"].get("compatible"))
                yield from child_compatibles(node)


def main() -> int:
    used = used_compatibles(mainline_tree.ensure_tree(),
                            mainline_tree.tree_with(*(f"/{d}/" for d in DTS_DIRS_32)))
    tree = mainline_tree.tree_with(f"/{BINDINGS}/")
    titles: Dict[str, str] = {}
    top: Dict[str, Set[str]] = {}  # compatible string -> bindings of such a device
    child: Dict[str, Set[str]] = {}  # ... -> bindings that describe it as a child node
    for path in sorted((tree / BINDINGS).rglob("*.yaml")):
        schema = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(schema, dict) or not isinstance(schema.get("properties", {}), dict):
            continue
        properties = schema.get("properties", {})
        if (properties.get("$nodename") or {}).get("const") == "/":
            continue  # a list of boards, not of devices
        file = path.relative_to(tree / BINDINGS).as_posix()
        titles[file] = " ".join(schema["title"].split())
        for compatible in used.intersection(strings(properties.get("compatible"))):
            top.setdefault(compatible, set()).add(file)
        for compatible in used.intersection(child_compatibles(schema)):
            child.setdefault(compatible, set()).add(file)

    # A string in several bindings ("syscon", "snps,dwc3") names the device only
    # in the one called after it.
    chosen: Dict[str, List[str]] = {}
    for compatible in used:
        files = top.get(compatible) or child.get(compatible) or set()
        if len(files) > 1:
            files = {f for f in files if Path(f).stem == compatible}
        if len(files) == 1:
            chosen.setdefault(files.pop(), []).append(compatible)
    lines = [f"{json.dumps(file)}: " + json.dumps(
                 {"title": titles[file], "compatible": sorted(names)}, ensure_ascii=False)
             for file, names in sorted(chosen.items())]
    source = f"{BINDINGS} at mainline Linux commit {mainline_tree.MAINLINE_COMMIT}"
    undescribed = sorted(used - {name for names in chosen.values() for name in names})
    text = (f'{{"_generated": "by scripts/gen_binding_data.py - do not edit",\n'
            f'"_source": {json.dumps(source)},\n'
            f'"_undescribed": {json.dumps(undescribed)},\n' + ",\n".join(lines) + "}\n")
    json.loads(text)
    print(f"{len(lines)} bindings, {sum(map(len, chosen.values()))} of {len(used)} compatible strings")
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
