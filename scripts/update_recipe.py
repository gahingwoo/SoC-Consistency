"""Point the recipe of meta-socc to the newest release on PyPI.

Usage: python scripts/update_recipe.py

Renames meta-socc/recipes-core/socc/socc_<version>.bb and sets the checksum of the
source archive.  Can only run after a release, as the checksum comes from PyPI.
"""

from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path
from typing import Tuple

URL = "https://pypi.org/pypi/soc-consistency/json"
RECIPES = Path(__file__).resolve().parent.parent / "meta-socc" / "recipes-core" / "socc"


def newest_release() -> Tuple[str, str]:
    """(version, sha256 of the source archive)"""
    with urllib.request.urlopen(URL, timeout=60) as response:
        data = json.load(response)
    version = data["info"]["version"]
    archive, = [f for f in data["urls"] if f["packagetype"] == "sdist"]
    if archive["filename"] != f"soc_consistency-{version}.tar.gz":
        raise ValueError(f"the recipe does not expect the file name {archive['filename']}")
    return version, archive["digests"]["sha256"]


def update(folder: Path, version: str, sha256: str) -> bool:
    """Rewrite the recipe in *folder*; return whether it changed."""
    if not re.fullmatch(r"\d+(\.\d+)+", version) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError(f"unexpected release {version!r} with checksum {sha256!r}")
    recipe, = folder.glob("socc_*.bb")
    old = recipe.read_text(encoding="utf-8")
    new, count = re.subn(r'(SRC_URI\[sha256sum\] = )"[^"]*"', rf'\1"{sha256}"', old)
    if count != 1:
        raise ValueError(f"no checksum in {recipe}")
    target = folder / f"socc_{version}.bb"
    if target == recipe and new == old:
        return False
    recipe.unlink()
    target.write_text(new, encoding="utf-8")
    return True


if __name__ == "__main__":
    release = newest_release()
    print(f"socc_{release[0]}.bb: {'updated' if update(RECIPES, *release) else 'current'}")
