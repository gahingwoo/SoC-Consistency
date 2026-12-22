"""The Yocto layer, as far as it can be tested without BitBake."""

import hashlib
import re
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LAYER = ROOT / "meta-socc"
sys.path.insert(0, str(ROOT / "scripts"))

import update_recipe  # noqa: E402

RECIPE, = (LAYER / "recipes-core" / "socc").glob("socc_*.bb")
GOOD = '/dts-v1/;\n#include "soc.dtsi"\n/ { model = NAME; };\n'
INVERTED = GOOD + ("/ { r { regulator-min-microvolt = <950000>; "
                   "regulator-max-microvolt = <900000>; }; };\n")


class Fatal(Exception):
    pass


class FakeBB:
    def __init__(self):
        self.log = []

    def note(self, text):
        self.log.append(text)

    def warn(self, text):
        self.log.append("WARNING " + text)

    def fatal(self, text):
        raise Fatal(text)


class FakeData(dict):
    getVar = dict.get


def run_task(**variables):
    """Execute the body of do_socc_check with the defaults of the class."""
    text = (LAYER / "classes" / "socc.bbclass").read_text(encoding="utf-8")
    body = re.search(r"^python do_socc_check\(\) \{\n(.*?)^\}", text, re.S | re.M).group(1)
    data = FakeData(re.findall(r'^(SOCC_\w+)\s*\?\?= "([^"]*)"', text, re.M))
    data.update(variables)
    bb = FakeBB()
    code = "def task(d, bb):\n" + textwrap.indent(textwrap.dedent(body), "    ")
    scope = {}
    exec(compile(code, "socc.bbclass", "exec"), scope)  # noqa: S102
    scope["task"](data, bb)
    return bb.log


@pytest.fixture
def dts(tmp_path):
    include = tmp_path / "include"
    include.mkdir()
    (include / "soc.dtsi").write_text('#define NAME "x"\n/ { compatible = "rockchip,rk3588"; };\n')

    program = tmp_path / "socc"  # the native recipe installs one
    program.write_text(f'#!/bin/sh\nPYTHONPATH="{ROOT}" exec "{sys.executable}" -m socc "$@"\n')
    program.chmod(0o755)

    def write(text, **variables):
        path = tmp_path / "board.dts"
        path.write_text(text)
        return {"SOCC_BIN": str(program), "SOCC_DTS_FILE": str(path),
                "SOCC_INCLUDE_DIRS": f"{include} /no/such/dir", **variables}
    return write


def test_raw_source_is_preprocessed(dts):
    assert "PASSED" in " ".join(run_task(**dts(GOOD)))
    with pytest.raises(Fatal, match="(?s)could not be checked.*unpreprocessed"):
        run_task(**dts(GOOD, SOCC_PREPROCESS="0"))


def test_error_stops_the_build(dts):
    with pytest.raises(Fatal, match=r"(?s)HARDWARE CONSTRAINT FAILED.*PD-012"):
        run_task(**dts(INVERTED))
    assert "SOCC_SKIP" in run_task(**dts(INVERTED, SOCC_SKIP="1"))[0]


def test_warning_stops_the_build_only_on_request(dts):
    warning = GOOD + '/ { h { compatible = "rockchip,rk3568-hdmi"; }; };\n'
    run_task(**dts(warning))
    with pytest.raises(Fatal, match="COMP-101"):
        run_task(**dts(warning, SOCC_SEVERITY="warning"))
    with pytest.raises(Fatal, match='must be "warning" or "error"'):
        run_task(**dts(warning, SOCC_SEVERITY="fatal"))


def test_what_cannot_be_checked_is_no_pass(dts):
    with pytest.raises(Fatal, match="not found"):
        run_task(SOCC_DTS_FILE="/no/such/file.dts")
    with pytest.raises(Fatal, match="could not be checked"):
        run_task(**dts("/dts-v1/; / { oops"))
    with pytest.raises(Fatal, match="not found"):
        run_task(**dts(GOOD, SOCC_BIN="/no/such/socc"))


def test_recipe():
    text = RECIPE.read_text(encoding="utf-8")
    checksum = hashlib.md5((ROOT / "LICENSE").read_bytes()).hexdigest()  # noqa: S324
    assert f"md5={checksum}" in text
    assert re.search(r'SRC_URI\[sha256sum\] = "[0-9a-f]{64}"', text)
    for path in LAYER.rglob("*.*"):
        assert "github.com/woo/" not in path.read_text(encoding="utf-8")


def test_layer_finds_its_recipe():
    """layer.conf had no BBFILES, so BitBake saw neither recipe nor class."""
    text = (LAYER / "conf" / "layer.conf").read_text(encoding="utf-8")
    pattern = re.search(r'BBFILES \+= "\$\{LAYERDIR\}/(\S+)', text).group(1)
    assert RECIPE in LAYER.glob(pattern)
    assert 'BBPATH .= ":${LAYERDIR}"' in text


def test_update_recipe(tmp_path):
    shutil.copy(RECIPE, tmp_path / "socc_1.0.0.bb")
    assert update_recipe.update(tmp_path, "9.9.9", "a" * 64)
    assert not update_recipe.update(tmp_path, "9.9.9", "a" * 64)
    recipe, = tmp_path.iterdir()
    assert recipe.name == "socc_9.9.9.bb" and "a" * 64 in recipe.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        update_recipe.update(tmp_path, "../x", "a" * 64)
