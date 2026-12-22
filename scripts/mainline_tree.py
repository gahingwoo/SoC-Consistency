"""Provide the pinned mainline Linux tree used by tests and data generation.

Only the directories needed to preprocess the boards of the supported SoCs are
checked out.  The checkout lives in ``~/.cache/socc-mainline/<commit>-<paths>``,
where ``<paths>`` is a hash of SPARSE_PATHS: a changed list gets a directory of
its own, so an older checkout is neither reused with files missing nor modified
under a process that reads it.
Set ``SOCC_LINUX_TREE`` to use an existing kernel tree instead; it must be at
the pinned commit and contain all of SPARSE_PATHS.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List

MAINLINE_COMMIT = "c912c0c963de8cfd561de2f7711a06eb3a623f6c"
MAINLINE_URL = "https://github.com/torvalds/linux.git"
SPARSE_PATHS = (
    "/arch/arm/boot/dts/*.dtsi",  # cros-ec-*.dtsi, included by sc7180 boards
    "/arch/arm/boot/dts/allwinner/",
    "/arch/arm/boot/dts/broadcom/",  # included by arm64/broadcom/bcm2711-*, bcm2837-*
    "/arch/arm64/boot/dts/allwinner/",
    "/arch/arm64/boot/dts/amlogic/",
    "/arch/arm64/boot/dts/broadcom/",
    "/arch/arm64/boot/dts/cix/",
    "/arch/arm64/boot/dts/freescale/",
    "/arch/arm64/boot/dts/mediatek/",
    "/arch/arm64/boot/dts/nvidia/",
    "/arch/arm64/boot/dts/qcom/",
    "/arch/arm64/boot/dts/rockchip/",
    "/arch/arm64/boot/dts/ti/",
    "/arch/riscv/boot/dts/allwinner/",  # D1; sun8i-t113s boards include its dtsi
    "/drivers/pinctrl/sunxi/",  # pads per bank; the dtsi does not have them
    "/drivers/regulator/axp20x-regulator.c",  # output ranges of the AXP PMICs
    "/include/dt-bindings/",
    "/include/uapi/linux/",
    "/scripts/dtc/include-prefixes/",
)
DTS_DIR = "arch/arm64/boot/dts/rockchip"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def cache_dir() -> Path:
    """Where the checkout for this commit and this list of paths lives."""
    paths = hashlib.sha256("\n".join(SPARSE_PATHS).encode()).hexdigest()[:12]
    return Path.home() / ".cache" / "socc-mainline" / f"{MAINLINE_COMMIT}-{paths}"


def ensure_tree() -> Path:
    """Return a tree at MAINLINE_COMMIT, fetching it on first use."""
    override = os.environ.get("SOCC_LINUX_TREE")
    if override:
        tree = Path(override)
        head = _git(tree, "rev-parse", "HEAD")
        if head != MAINLINE_COMMIT:
            raise RuntimeError(
                f"SOCC_LINUX_TREE is at {head}, expected {MAINLINE_COMMIT}"
            )
        missing = [p for p in SPARSE_PATHS if not list(tree.glob(p.strip("/")))]
        if missing:
            raise RuntimeError(f"SOCC_LINUX_TREE lacks {', '.join(missing)}")
        return tree

    tree = cache_dir()
    cache = tree.parent
    if tree.is_dir():
        return tree
    cache.mkdir(parents=True, exist_ok=True)
    # Build in a temporary sibling so an interrupted fetch is never reused.
    tmp = Path(tempfile.mkdtemp(prefix="fetch-", dir=cache))
    try:
        _git(tmp, "init", "-q")
        _git(tmp, "remote", "add", "origin", MAINLINE_URL)
        _git(tmp, "config", "remote.origin.promisor", "true")
        _git(tmp, "config", "remote.origin.partialclonefilter", "blob:none")
        _git(tmp, "sparse-checkout", "set", "--no-cone", *SPARSE_PATHS)
        _git(tmp, "fetch", "-q", "--depth", "1", "--filter=blob:none",
             "origin", MAINLINE_COMMIT)
        _git(tmp, "checkout", "-q", MAINLINE_COMMIT)
        try:
            tmp.rename(tree)
        except OSError:
            if not tree.is_dir():
                raise
            # Another process finished the same checkout first; use that one.
            shutil.rmtree(tmp, ignore_errors=True)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return tree


def tree_with(*paths: str) -> Path:
    """Another checkout of the same commit with *paths* only."""
    global SPARSE_PATHS
    saved, override = SPARSE_PATHS, os.environ.pop("SOCC_LINUX_TREE", None)
    SPARSE_PATHS = paths
    try:
        return ensure_tree()
    finally:
        SPARSE_PATHS = saved
        if override is not None:
            os.environ["SOCC_LINUX_TREE"] = override


def board_files(tree: Path) -> List[Path]:
    """All RK3588 / RK3588S / RK3576 board files."""
    d = tree / DTS_DIR
    return sorted([*d.glob("rk3588*.dts"), *d.glob("rk3576*.dts")])


def preprocess(tree: Path, source: Path) -> str:
    """Run the C preprocessor the way the kernel build does."""
    cpp = shutil.which("clang") or shutil.which("gcc")
    if cpp is None:
        raise RuntimeError("clang or gcc is required to preprocess DTS files")
    return subprocess.run(
        [cpp, "-E", "-x", "assembler-with-cpp", "-P", "-nostdinc", "-undef",
         "-D__DTS__", "-I", str(tree / "include"),
         "-I", str(tree / "scripts/dtc/include-prefixes"), str(source)],
        check=True, capture_output=True, text=True,
    ).stdout


if __name__ == "__main__":
    print(ensure_tree())
