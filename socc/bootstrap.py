"""socc bootstrap — write a SoC data stub from a mainline .dtsi file.

Preprocesses ``<soc>.dtsi`` of a kernel tree, parses it like any board and
records the clock controllers, GPIO banks and interrupt controllers of the chip
with their addresses.  Nothing is guessed: what the .dtsi does not state is
left out.

Usage (CLI wired in socc/commands/core.py):
    socc bootstrap --from-mainline ./linux/arch/arm64/boot/dts/rockchip/ --soc rk3588 -o ./out
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import yaml

from socc.model import IRNode, SoC
from socc.model.soc import _flatten
from socc.parser import parse_dts_file


def _kernel_includes(directory: Path) -> List[str]:
    """Header directories of the kernel tree that *directory* is part of."""
    for parent in directory.resolve().parents:
        if (parent / "include" / "dt-bindings").is_dir():
            return [str(parent / "include"), str(parent / "scripts" / "dtc" / "include-prefixes")]
    return []


def _find_dtsi(directory: Path, soc_name: str) -> Path:
    """Return the .dtsi of *soc_name*; rk3588s and sun50i-a64 style names work."""
    by_stem = {path.stem: path for path in sorted(directory.glob("*.dtsi"))}
    if soc_name in by_stem:
        return by_stem[soc_name]
    near = [name for name in by_stem if soc_name in name]
    raise ValueError(
        f"There is no {soc_name}.dtsi in {directory}."
        + (f" Did you mean: {', '.join(near[:8])}?" if near else ""))


def _cpu_address(node: IRNode) -> Optional[int]:
    """Address of the first reg entry as the CPU sees it, None if not memory."""
    def cells(owner: IRNode, prop: str, default: int) -> int:
        return _flatten(owner.properties.get(prop, default))[0]

    def number(part: List[int]) -> int:
        value = 0
        for cell in part:
            value = value << 32 | cell
        return value

    if ("reg" not in node.properties and node.parent is not None and
            "syscon" in _flatten(node.parent.properties.get("compatible", []))):
        node = node.parent  # clkc in meson-gxbb.dtsi is part of the sysctrl block
    bus = node.parent
    if "reg" not in node.properties or bus is None or not cells(bus, "#size-cells", 1):
        return None
    width = cells(bus, "#address-cells", 2)
    address = number(_flatten(node.properties["reg"])[:width])
    while bus.parent is not None:
        if "ranges" not in bus.properties:
            return None
        ranges = bus.properties["ranges"]
        if ranges is not True:  # an empty ranges maps 1:1
            flat, up = _flatten(ranges), cells(bus.parent, "#address-cells", 2)
            size = cells(bus, "#size-cells", 1)
            step = width + up + size
            for i in range(0, len(flat), step):
                start = number(flat[i:i + width])
                if start <= address < start + number(flat[i + width + up:i + step]):
                    address += number(flat[i + width:i + width + up]) - start
                    break
            else:
                return None
        bus = bus.parent
        width = cells(bus, "#address-cells", 2)
    return address


def _controllers(model: SoC, prop: str) -> List[Dict[str, Any]]:
    """Nodes with *prop* that have an address."""
    labels: Dict[str, str] = {}
    for label, path in model.labels.items():
        labels.setdefault(path, label)
    found = []
    for path, node in model.nodes.items():
        base = _cpu_address(node) if prop in node.properties else None
        if base is None:
            continue
        entry: Dict[str, Any] = {"name": labels.get(path, node.name), "base": base}
        compatible = _flatten(node.properties.get("compatible", []))
        if compatible:
            entry["compatible"] = str(compatible[0])
        ranges = _flatten(node.properties.get("gpio-ranges", []))
        if prop == "gpio-controller" and len(ranges) == 4 and ranges[3]:
            entry["pins"] = ranges[3]
        found.append(entry)
    return sorted(found, key=lambda e: e["base"])


def bootstrap_from_directory(
    directory: Union[str, Path],
    soc_name: Optional[str],
    output_dir: Optional[Union[str, Path]] = None,
    *,
    verbose: bool = False,
) -> Path:
    """Read ``<soc_name>.dtsi`` in *directory* and write a SoC YAML stub.

    Returns the path to the written YAML file.
    Raises :exc:`ValueError` if no useful data is found.
    """
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError(f"Not a directory: {directory}")
    if not soc_name:
        names = sorted(p.stem for p in directory.glob("*.dtsi"))
        if len(names) != 1:
            raise ValueError(f"Name the chip with --soc; {directory} has {len(names)} .dtsi files.")
        soc_name = names[0]
    source = _find_dtsi(directory, soc_name)
    if verbose:
        print(f"[bootstrap] Reading {source}")
    model = parse_dts_file(str(source), soc_name, preprocess=True,
                           include_dirs=_kernel_includes(directory))

    sections = {
        "clock_providers": _controllers(model, "#clock-cells"),
        "gpio_banks": _controllers(model, "gpio-controller"),
        "interrupt_controllers": [c for c in _controllers(model, "interrupt-controller")
                                  if c["name"] not in {b["name"] for b in _controllers(
                                      model, "gpio-controller")}],
    }
    if not sections["clock_providers"] and not sections["gpio_banks"]:
        raise ValueError(f"{source} describes no clock or GPIO controller with an address.")

    lines = [
        "# Generated by 'socc bootstrap'",
        f"# Source: {source.name}",
        "",
        "soc:",
        f"  name: {soc_name}",
        "",
    ]
    for title, entries in sections.items():
        lines.append(f"{title}:" if entries else f"{title}: []")
        for entry in entries:
            lines.append(f"  - name: {entry['name']}")
            lines.append(f"    base: 0x{entry['base']:08x}")
            if "pins" in entry:
                lines.append(f"    pins: {entry['pins']}")
            if "compatible" in entry:
                lines.append(f"    compatible: \"{entry['compatible']}\"")
        lines.append("")
    yaml_text = "\n".join(lines).rstrip() + "\n"
    yaml.safe_load(yaml_text)

    vendor = directory.resolve().name
    if output_dir is None:
        # Prefer the package data directory, but fall back to ./data/soc/<vendor>
        # when it is not writable (read-only site-packages).
        out_root = Path(__file__).parent / "data" / "soc" / vendor
        if not os.access(out_root if out_root.exists() else out_root.parent, os.W_OK):
            out_root = Path.cwd() / "data" / "soc" / vendor
    else:
        out_root = Path(output_dir)
    out_path = out_root / f"{soc_name}.yaml"
    if output_dir is None and out_path.exists():
        raise ValueError(
            f"{out_path} already exists; a stub would replace the data socc uses. "
            f"Use --output-dir to write it elsewhere."
        )
    out_root.mkdir(parents=True, exist_ok=True)
    out_path.write_text(yaml_text, encoding="utf-8")
    if verbose:
        print("[bootstrap] Found: " + ", ".join(
            f"{len(entries)} {title.replace('_', ' ')}" for title, entries in sections.items()))
    return out_path
