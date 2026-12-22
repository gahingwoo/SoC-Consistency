"""The DTS parser against dtc.

dtc compiles each input; the binary is read here without dtc's decompiler,
whose output differs between versions.  Every node and every property of our
tree must have the same bytes, both from the source and from the decompiled
binary.  Needs git (network on first use; see scripts/mainline_tree.py), dtc,
and clang or gcc.  A missing prerequisite is a failure, not a skip.

SOCC_ALL_BOARDS=1 compares all boards and overlays instead of a sample.
"""

import os
import random
import re
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from mainline_tree import ensure_tree, preprocess  # noqa: E402
from socc.cli import cli  # noqa: E402
from socc.parser import parse_dts_file  # noqa: E402
from socc.parser.dts_mapper import dts_to_soc  # noqa: E402
from socc.parser.dts_parser import DTSSyntaxError, decode_source, parse_dts  # noqa: E402
from socc.preprocess import preprocess_file  # noqa: E402

# ── reference: the compiled tree ─────────────────────────────────────────────


def dtc(source, dtb, *flags):
    return subprocess.run(["dtc", "-q", *flags, "-I", "dts", "-O", "dtb", "-o", str(dtb), str(source)],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def read_fdt(blob):
    """Return {node path: {property: bytes}} of a flattened device tree."""
    _, _, struct_offset, strings_offset = struct.unpack_from(">4I", blob)
    position, path, nodes = struct_offset, [], {}
    while True:
        tag, = struct.unpack_from(">I", blob, position)
        position += 4
        if tag == 1:  # FDT_BEGIN_NODE
            end = blob.index(b"\0", position)
            path.append(blob[position:end].decode())
            position = (end + 4) & ~3
            assert "/".join(path) not in nodes
            nodes["/".join(path)] = {}
        elif tag == 2:  # FDT_END_NODE
            path.pop()
        elif tag == 3:  # FDT_PROP
            size, name = struct.unpack_from(">2I", blob, position)
            name = blob[strings_offset + name:].split(b"\0", 1)[0].decode()
            nodes["/".join(path)][name] = blob[position + 8:position + 8 + size]
            position = (position + 8 + size + 3) & ~3
        elif tag == 9:  # FDT_END
            return nodes


# ── our tree in the same form ────────────────────────────────────────────────


class OurTree:
    """The parsed tree as {path: {property: bytes}}.

    A reference becomes the phandle that dtc gave to the node it designates, so
    a wrong target shows up as different bytes.
    """

    def __init__(self, tree, reference):
        self.reference = reference
        self.nodes, self.labels, self.fixups = {}, {}, {}
        (root,) = [c for c in tree["children"] if c["name"] == "/"] or [None]
        if root is not None:
            self.collect(root, "")
        else:
            self.nodes[""] = {}
        # What dtc makes of `&label { }` when the target is not in the overlay.
        overrides = [c for c in tree["children"] if c.get("override")]
        for number, node in enumerate(overrides):
            path, name = f"/fragment@{number}", node["name"]
            self.nodes[path] = ({"target-path": name.strip("{}")} if name.startswith("{")
                                else {"target": ["&" + name]})
            self.collect(node, path + "/__overlay__")
        self.bytes = {path: {name: self.encode(value, path, name) for name, value in props.items()}
                      for path, props in self.nodes.items()}

    def collect(self, node, path):
        assert path not in self.nodes
        self.nodes[path] = node["properties"]
        self.labels.update(dict.fromkeys(node["labels"], path))
        for child in node["children"]:
            self.collect(child, f"{path}/{child['name']}")

    def target(self, ref):
        if not ref.startswith("&{"):
            return self.labels.get(ref[1:])
        start, _, rest = ref[2:-1].partition("/")
        path = (self.labels[start] if start else "") + ("/" + rest if rest else "")
        return path if path in self.nodes else None

    def encode(self, value, path, name):
        """Encode a property value.

        `<&a &b>` and `&a, &b` both parse to a list of references; only the
        first is used by the inputs of this file.
        """
        if value is True:
            return b""
        if isinstance(value, str):
            if not value.startswith("&"):
                return value.encode() + b"\0"
            return (self.target(value) or "/").encode() + b"\0"
        if not isinstance(value, list):
            value = [value]
        elif not any(isinstance(item, list) or isinstance(item, str) and not item.startswith("&")
                     for item in value):
            value = [value]
        data = b""
        for item in value:
            if isinstance(item, str):
                data += self.encode(item, path, name)
                continue
            size = getattr(item, "bits", 32) // 8
            for cell in item:
                if isinstance(cell, str):
                    target = self.target(cell)
                    if target is None:
                        self.fixups.setdefault(cell[1:], []).append(f"{path or '/'}:{name}:{len(data)}")
                        cell = 0xFFFFFFFF
                    else:
                        cell = int.from_bytes(self.reference[target].get("phandle", b""), "big")
                data += cell.to_bytes(size, "big")
        return data


def differences(tree, reference):
    """Compare a parsed tree with the output of read_fdt()."""
    ours = OurTree(tree, reference)
    found = [f"{path or '/'}: only {'here' if path in ours.nodes else 'in dtc'}"
             for path in sorted(set(ours.nodes) ^ set(reference))
             if not re.match(r"/__(symbols|fixups|local_fixups)__", path)]
    for path in set(ours.nodes) & set(reference):
        mine, theirs = ours.bytes[path], dict(reference[path])
        if "phandle" not in mine:
            theirs.pop("phandle", None)  # added by dtc
        if mine.get("name") == path.rsplit("/", 1)[-1].split("@")[0].encode() + b"\0":
            del mine["name"]  # redundant, removed by dtc
        for name in sorted(set(mine) | set(theirs)):
            if mine.get(name) != theirs.get(name):
                found.append(f"{path or '/'}:{name}: {mine.get(name)} here, {theirs.get(name)} in dtc")
    if "/__fixups__" in reference and "/__fixups__" not in ours.nodes:
        theirs = {name: sorted(value.decode().split("\0")[:-1])
                  for name, value in reference["/__fixups__"].items()}
        mine = {name: sorted(value) for name, value in ours.fixups.items()}
        if mine != theirs:
            found.append(f"unresolved references: {mine} here, {theirs} in dtc")
    return found


# ── mainline boards and overlays ─────────────────────────────────────────────

DIRECTORIES = ["arch/arm64/boot/dts/" + vendor for vendor in
               ("allwinner", "amlogic", "freescale", "qcom", "rockchip")]
DIRECTORIES.append("arch/arm/boot/dts/allwinner")
# They include files of directories that are not checked out.
MISSING_INCLUDES = r"rk3399pro-rock-pi-n10|sun8i-t113s-"


def mainline_sources():
    """One board and one overlay per SoC, or all of them."""
    chosen = {}
    for directory in DIRECTORIES:
        for source in sorted((ensure_tree() / directory).glob("*.dts*")):
            if source.suffix == ".dtsi" or re.match(MISSING_INCLUDES, source.name):
                continue
            words = 2 if re.match("sun|meson|fsl", source.name) else 1
            soc = "-".join(re.split("[-.]", source.name)[:words])
            key = source if os.environ.get("SOCC_ALL_BOARDS") else (soc, source.suffix)
            chosen.setdefault(key, str(source.relative_to(ensure_tree())))
    return sorted(chosen.values())


def survey(tree, source):
    """Differences of the source and of the binary, as `socc check` reads them."""
    text = preprocess(tree, tree / source)
    with tempfile.TemporaryDirectory() as tmp:
        dts, dtb = Path(tmp, "board.dts"), Path(tmp, "board.dtb")
        dts.write_text(text)
        assert dtc(dts, dtb).returncode == 0
        reference = read_fdt(dtb.read_bytes())
        return (differences(parse_dts(text), reference),
                differences(parse_dts(preprocess_file(str(dtb))), reference))


@pytest.fixture(scope="session")
def surveys():
    """Compare every source once, in parallel."""
    sources = mainline_sources()
    with ProcessPoolExecutor() as pool:
        return dict(zip(sources, pool.map(survey, [ensure_tree()] * len(sources), sources)))


@pytest.mark.parametrize("source", mainline_sources())
def test_mainline(source, surveys):
    assert surveys[source] == ([], [])


# ── hand-made input ──────────────────────────────────────────────────────────

FILES = {
    "blob.bin": bytes(range(250, 256)) + b"\0",
    "node.dtsi": b"/ { included; };",
    "body.inc": b"from-body = <1>;\n",
    "cells.inc": b"1 2 (3 + 4)",
    "loop.dtsi": b'/include/ "loop.dtsi"',
    "sub/outer.dtsi": b'/include/ "inner.dtsi" / { near = /incbin/("near.bin"); };',
    "sub/inner.dtsi": b"/ { inner; };",
    "sub/near.bin": b"xyz",
}


@pytest.fixture
def compare(tmp_path):
    """compare(text) -> (dtc's error or None, our error or None, differences)."""
    for name, data in FILES.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(data)

    def run(text):
        dts, dtb = tmp_path / "input.dts", tmp_path / "input.dtb"
        dts.write_bytes(text if isinstance(text, bytes) else text.encode())
        result = dtc(dts, dtb)
        error = result.stderr.decode() if result.returncode else None
        try:
            tree = parse_dts(decode_source(dts.read_bytes()), path=dts)
        except DTSSyntaxError as exc:
            return error, str(exc), None
        return error, None, None if error else differences(tree, read_fdt(dtb.read_bytes()))
    return run


# Inside `/ { x: x { }; p = <...>; };`
GOOD_CELLS = """
(1 && 0)
(0 || 0 && 1)
(1 || 1 && 0)
(2 > 1)
(2 >= 3)
(3 > 2 > 1)
(1 == 1 == 1)
(4 | 1 == 1)
(6 & 3 == 3)
(1 | 2 ^ 3 & 6)
(1 << 2 + 1)
(1 + 2 * 3)
(1 ? 2 : 3)
(0 ? 2 : 0 ? 4 : 5)
(1 ? 0 ? 7 : 8 : 9)
(0 - 1 > 0)
(-1)
(~0)
(!5)
(!!5)
(- - 5)
(2 -!1)
(-1 >> 32)
(-4 / 2)
(7 % 4)
(1 << 64)
(1 >> 64)
(0xffffffffffffffff + 2)
(0xffffffff * 0xffffffff >> 32)
((((3))))
(1<<2>>1)
(1 &2)
'a' '\\n' '\\x41' '\\101' '\\'' '"' ('a' + 1)
1U 1L 1UL 1LL 1ULL 010 0 0X1f
18446744073709551615 0x100000000
&x 1 &{/x} 2
1 /* c */ (3 /* e */ + 4)
""".strip().split("\n")

GOOD = {
    "bits": "/ { a = /bits/ 8 <1 'a' (-1) 0x100>, /bits/ 16 <1 0xffff (-2)>;"
            " b = /bits/ 32 <1>; c = /bits/ 64 <1 0xffffffffffffffff (-1)>, <2>; d = /bits/8<1>; };",
    "empty": '/ { a = <>; b = []; c = ""; d; e = <>, <1>; };',
    "mixed": '/ { a = "x", <1 2>, [00 ff], &{/x}, &{/}; x { }; };',
    "labels in values": '/ { l0: a = l1: <l2: 1 l3: 2 l4:> l5:, l6: "x" l7:, [l8: 00 l9: 11 l10:]; };',
    "bytestring": "/ { a = [0011 22 3344]; b = [ 00 /* c */ 11 // d\n 22]; };",
    "escapes": r'/ { a = "\n\t\\\"\x41\101\0b\x7\q\e\303\251", "é"; b = "a\0b", "c"; c = "\0"; };',
    "strings": '/ { a = "/* x */ // y", "two\nlines", "/ { };"; };',
    "comments": "/* a */ / /* b */ { // c\n a /**/ = /***/ < /* * / */ 1 > /* /* */ ; };",
    "crlf": "/ {\r\n\ta = <1>; // x\r\n\tb = \"x\";\r\n};\r\n",
    "no space after /delete-property/": "/ { a; b; }; / { /delete-property/a; /delete-node/x; };",
    "delete and define again": "/ { x { a; }; }; / { /delete-node/ x; x { b; }; };",
    "delete by label": "/ { l: x { y { }; }; }; /delete-node/ &l; / { l: x { b; }; }; &l { c; };",
    "delete by path": "/ { x { y { }; z { }; }; }; /delete-node/ &{/x/y};",
    "delete by label and child": "/ { l: x { y { }; z { }; }; }; /delete-node/ &{l/y};",
    "delete numeric names": "/ { 1; 2 { }; }; / { /delete-property/ 1; /delete-node/ 2; };",
    "move a label": "/ { l: x { }; }; / { l: z { }; /delete-node/ x; }; &l { c; };",
    "define twice in an override": "/ { x { }; }; / { a = <1>; a = <2>; x { b; }; x { c; }; };",
    "omit-if-no-ref": "/ { a = <&n>; s = &p; /omit-if-no-ref/ l: x { b = <&m>; }; /omit-if-no-ref/ m: y { };"
                      " n: /omit-if-no-ref/ z { }; k: w { }; p: v { }; };"
                      " /omit-if-no-ref/ &k; /omit-if-no-ref/ &p;",
    "memreserve": "/memreserve/ 0x1000 0x2000; l: /memreserve/ (1 << 4) 0x10; / { };",
    "path references": "/ { l: a { b { }; }; }; &{/a/b} { x; }; &{l/b} { y; }; m: &l { z; };"
                       " &m { q = <&{/a/b} &{l/b}>; r = &{/a/b}; };",
    "names": "/ { 4g-lte; 0x10; 123 = <1>; a,b.c+d?e#f_g = <2>; #a = <3>; \\bits; 5 { }; \\x@0,1 { }; };",
    "line markers": '# 1 "a.dts"\n/ {\n# 2 "b\\"c.dtsi" 1 3\n a;\n#line 7 "x"\n};\n',
    "overlay": "/plugin/; / { }; &x { a = <&y>; z: q { }; }; &{/a/b} { c; }; &z { d = <&x 1 &y>; };",
    "overlay without root": "/plugin/; &x { a; }; &x { b; };",
    "overlay on its own path": "/plugin/; / { a { }; }; &{/a} { b; };",
    "overlay before the label": "/plugin/; &x { a; }; / { x: b { }; };",
    "include": '/include/ "node.dtsi"\n/include/"sub/outer.dtsi" / { /include/ "body.inc"'
               ' a = </include/ "cells.inc">; };',
    "incbin": '/ { a = /incbin/("blob.bin"); b = /incbin/("blob.bin", 1, 2);'
              ' c = "x", /incbin/("blob.bin", 1, 100), <1>; d = /incbin/("blob.bin", 100, 1); };',
}

BAD_CELLS = """
(1/0)
(0 && 1%0)
(1 ? 2)
(1 +)
()
-1
1 + 2
1, 2
'ab'
''
"a"
08
0x
12ab
1u
18446744073709551616
[00]
<1>
1 2; };
(1 + 2
""".strip().split("\n")

BAD = {
    "nothing": "", "junk": "hello world", "only a semicolon": ";", "junk after": "/ { }; hello",
    "top-level node": "/ { }; x { };", "top-level property": "/ { }; a = <1>;",
    "truncated in a node": "/ { a = <1>;", "truncated in a string": '/ { a = "x; };',
    "truncated in a comment": "/ { a; /* };", "truncated in bytes": "/ { a = [00",
    "no final semicolon": "/ { a = <1>; }", "extra brace": "/ { }; };", "extra semicolon": "/ { a;; };",
    "missing brace": "/ { x { }; ", "missing semicolon": "/ { a = <1> b = <2>; };",
    "missing semicolon after node": "/ { x { } };", "missing comma": '/ { a = "x" "y"; };',
    "trailing comma": "/ { a = <1>,; };", "no value": "/ { a = ; };", "bare word": "/ { a = okay; };",
    "bare number": "/ { a = 5; };", "bits 12": "/ { a = /bits/ 12 <1>; };",
    "64-bit reference": "/ { a = /bits/ 64 <&{/}>; };", "half a byte": "/ { a = [0 0]; };",
    "not a byte": "/ { a = [zz]; };", "empty hex escape": r'/ { a = "\xzz"; };',
    "unknown directive": "/ { /foo/ a; };", "label on nothing": "/ { l: };",
    "property twice": "/ { a; a; };", "node twice": "/ { x { }; x { }; };",
    "label twice": "/ { l: x { }; l: y { }; };", "property after node": "/ { x { }; a; };",
    "unknown label": "/ { }; &l { x; };", "unknown path": "/ { }; &{/a} { x; };",
    "label defined later": "&l { x; }; / { l: a { }; };", "delete unknown": "/ { }; /delete-node/ &l;",
    "delete unknown in overlay": "/plugin/; / { }; /delete-node/ &l;",
    "omit unknown": "/ { }; /omit-if-no-ref/ &l;", "memreserve": "/memreserve/ 1; / { };",
    "late memreserve": "/ { }; /memreserve/ 1 2;", "include missing": '/include/ "none" / { };',
    "include loop": '/include/ "loop.dtsi" / { };', "incbin missing": '/ { a = /incbin/("none"); };',
    "incbin syntax": '/ { a = /incbin/ "blob.bin"; };', "binary": "\x01\x02\x7f",
}


@pytest.mark.parametrize("cells", GOOD_CELLS)
def test_cells(compare, cells):
    text = f"/dts-v1/; / {{ p = <{cells}>; q = /bits/ 64 <{cells}>; x: x {{ }}; }};"
    if "&x" in cells:
        text = f"/dts-v1/; / {{ p = <{cells}>; x: x {{ }}; }};"  # needs 32-bit cells
    assert compare(text) == (None, None, [])


@pytest.mark.parametrize("case", GOOD)
def test_syntax(compare, case):
    assert compare("/dts-v1/;\n" + GOOD[case]) == (None, None, [])


@pytest.mark.parametrize("cells", BAD_CELLS)
def test_bad_cells(compare, cells):
    theirs, ours, _ = compare(f"/dts-v1/; / {{ p = <{cells}>; }};")
    assert theirs and ours and "line 1" in ours


@pytest.mark.parametrize("case", BAD)
def test_bad_syntax(compare, case):
    theirs, ours, _ = compare("/dts-v1/;\n" + BAD[case])
    assert theirs and ours


def test_random_expressions(compare):
    """One property per expression; Python only makes them up, dtc has the answer."""
    choice = random.Random(0)
    literals = ["0", "1", "3", "63", "64", "0xffffffff", "0x8000000000000000", "0xffffffffffffffff"]
    operators = "+ - * << >> < > <= >= == != & ^ | && ||".split()

    def expression(depth):
        kind = choice.random()
        if depth == 0 or kind < 0.2:
            return choice.choice(literals)
        if kind < 0.4:
            return choice.choice("-~!") + f" ({expression(depth - 1)})"
        if kind < 0.55:
            return " ".join((expression(depth - 1), "?", expression(depth - 1), ":", expression(depth - 1)))
        operator = choice.choice(operators)
        return f"{expression(depth - 1)} {operator} {expression(depth - 1)}"

    lines = [f"p{i} = /bits/ 64 <({expression(5)}) ({expression(2)} / 7) ({expression(2)} % 7)>;"
             for i in range(1000)]
    assert compare("/dts-v1/; / {\n" + "\n".join(lines) + "\n};") == (None, None, [])


# ── deliberate differences ───────────────────────────────────────────────────

def test_fragment_without_version():
    """A .dtsi or a snippet has no /dts-v1/ and may refer to nodes it lacks."""
    tree = parse_dts("&later { a; }; &outside { b; }; / { later: x { }; }; // no newline at the end")
    root, override = sorted(tree["children"], key=lambda node: node["name"])
    assert root["children"][0]["properties"] == {"a": True}
    assert (override["name"], override["override"]) == ("outside", True)
    with pytest.raises(DTSSyntaxError):
        parse_dts("/ { a = <1; };")


def test_unexpanded_macros_are_kept_in_cells():
    """They must not hide other errors; dtc stops at the first one."""
    tree = parse_dts("/dts-v1/; / { a = <1 FOO (FOO << 1) (2 + 1)>; };")
    assert tree["children"][0]["properties"]["a"] == [1, "FOO", "( FOO << 1 )", 3]
    reg = dts_to_soc(parse_dts("/dts-v1/; / { reg = <BASE SIZE>; };")).nodes["/"].properties["reg"]
    assert reg == ["BASE", "SIZE"]  # not text that dtc made of numbers
    for broken in ("<(FOO + 1>", "<FOO", "FOO"):
        with pytest.raises(DTSSyntaxError):
            parse_dts("/dts-v1/; / { a = %s; };" % broken)


def test_byte_order_mark_and_other_encodings(tmp_path):
    dts = tmp_path / "board.dts"
    dts.write_bytes(b'\xef\xbb\xbf/dts-v1/; / { model = "\xc3\xa9"; };')
    assert parse_dts_file(str(dts)).nodes["/"].properties["model"] == "é"
    dts.write_bytes(b'/dts-v1/; /* Andr\xe9 */ / { model = "x"; };')  # latin-1
    assert parse_dts_file(str(dts)).nodes["/"].properties["model"] == "x"
    assert parse_dts_file(str(dts), preprocess=True).nodes["/"].properties["model"] == "x"


def test_numbers_that_dtc_decompiles_as_text(tmp_path):
    """800000 is 00 0c 35 00, which dtc prints as `"", "\\f5"`."""
    dts, dtb = tmp_path / "board.dts", tmp_path / "board.dtb"
    dts.write_text('''/dts-v1/; / {
        #address-cells = <1>; #size-cells = <1>; reg = <0x40224022 0x3000>;
        regulator-min-microvolt = <800000>; opp-microvolt = <800000 800000 800000>;
        spi-max-frequency = <4000000>; standby-freq-hz = <928000000>; other = <800000>;
        gpio-line-names = "", "", "PWR"; label = "abc"; model = "a", "b";
    };''')
    assert dtc(dts, dtb).returncode == 0
    source = parse_dts_file(str(dts)).nodes["/"].properties
    assert source["reg"] == [0x40224022, 0x3000] and source["label"] == "abc"
    assert parse_dts_file(str(dtb), preprocess=True).nodes["/"].properties == source


# ── commands ─────────────────────────────────────────────────────────────────

BROKEN = {
    "truncated.dts": b"/dts-v1/; / { a = <1 2; };",
    "word.dts": b"/dts-v1/; / { status = okay; };",
    "empty.dts": b"",
    "random.dts": bytes(range(256)) * 8,
    "nodes.dts": b"/dts-v1/; / " + b"{ a " * 5000,
    "parentheses.dts": b"/dts-v1/; / { a = <" + b"(" * 50000 + b"1" + b")" * 50000 + b">; };",
    "ternary.dts": b"/dts-v1/; / { a = <(" + b"1 ? " * 50000 + b"1>; };",
    "label.dts": b"/dts-v1/; / { x { }; }; &l { a { }; a { l: b { c { }; }; }; };",
    "magic.dtb": b"\xd0\x0d\xfe\xed",
    "text.dtb": b"hello",
}


@pytest.mark.parametrize("name", BROKEN)
@pytest.mark.parametrize("command", [["check", "--preprocess"], ["check", "--no-cache"],
                                     ["analyze", "memory"]])
def test_broken_input_is_an_error(tmp_path, command, name):
    path = tmp_path / name
    path.write_bytes(BROKEN[name])
    started = time.time()
    result = CliRunner().invoke(cli, [*command, str(path)])
    assert isinstance(result.exception, SystemExit), result.exception  # no traceback
    assert result.exit_code == 1
    assert result.output.strip()
    assert time.time() - started < 20


def test_truncated_board(tmp_path):
    """No prefix of a board may pass, hang or crash."""
    text = preprocess(ensure_tree(), ensure_tree() / "arch/arm64/boot/dts/rockchip/rk3576-rock-4d.dts")
    text = text.rstrip()
    dtb = tmp_path / "board.dtb"
    dts = tmp_path / "board.dts"
    dts.write_text(text)
    assert dtc(dts, dtb).returncode == 0
    for number in range(1, 16):
        with pytest.raises(DTSSyntaxError):
            cut = text[:len(text) * number // 16]
            parse_dts(cut + "\n/ { x = <" if cut.rstrip().endswith("};") else cut)
    half = tmp_path / "half.dtb"
    half.write_bytes(dtb.read_bytes()[:dtb.stat().st_size // 2])
    result = CliRunner().invoke(cli, ["check", "--preprocess", str(half)])
    assert isinstance(result.exception, SystemExit) and result.exit_code == 1


def test_include_and_incbin_with_check(tmp_path):
    (tmp_path / "inc").mkdir()
    (tmp_path / "inc" / "soc.dtsi").write_text('/ { compatible = "rockchip,rk3588"; };')
    dts = tmp_path / "board.dts"
    dts.write_text('/dts-v1/;\n/include/ "soc.dtsi"\n')
    result = CliRunner().invoke(cli, ["check", "--preprocess", "--include", str(tmp_path / "inc"), str(dts)])
    assert result.exit_code == 0 and "SoC: rk3588" in result.output
    result = CliRunner().invoke(cli, ["check", "--preprocess", str(dts)])
    assert result.exit_code == 1 and "soc.dtsi" in result.output


def test_preprocessor_defines_nothing_of_its_own(tmp_path):
    """gcc and clang define `linux` as 1 on Linux, which made it `1,code`.

    __GNUC__ is predefined by both on every host, __DTS__ only by the kernel build.
    """
    (tmp_path / "include").mkdir()
    (tmp_path / "include" / "codes.h").write_text("#define KEY_POWER 116\n")
    dts = tmp_path / "board.dts"
    dts.write_text("/dts-v1/;\n#include <codes.h>\n#if defined(__GNUC__) || !defined(__DTS__)\n"
                   "#error\n#endif\n/ { linux,code = <KEY_POWER>; unix; };\n")
    soc = parse_dts_file(str(dts), preprocess=True, include_dirs=[str(tmp_path / "include")])
    assert soc.nodes["/"].properties == {"linux,code": [116], "unix": True}


@pytest.mark.parametrize("source, line", [
    ("qcom/qcm6490-fairphone-fp5.dts", r"/delete-property/[a-z]"),
    ("freescale/imx8mp-skov-basic.dts", r"/delete-node/ &\{\w+/"),
])
def test_boards_with_rare_deletions(source, line):
    source = "arch/arm64/boot/dts/" + source
    assert re.search(line, preprocess(ensure_tree(), ensure_tree() / source))
    assert survey(ensure_tree(), source) == ([], [])


# ── power tree ───────────────────────────────────────────────────────────────

REGULATORS = """/dts-v1/; / {
    vcc: regulator-vcc { compatible = "regulator-fixed"; regulator-name = "vcc";
        regulator-min-microvolt = <3300000>; regulator-max-microvolt = <3300000>;
        startup-delay-us = <70000>; };
    sw: regulator-sw { compatible = "regulator-fixed"; vin-supply = <&vcc>; };
    pmic@1 { regulators { cpu: DCDC_REG1 { regulator-min-microvolt = <550000>;
        regulator-max-microvolt = <950000>; regulator-ramp-delay = <12500>;
        regulator-enable-ramp-delay = <400>; vin-supply = <&vcc>; }; }; };
    pmic@2 { regulators { gpu: DCDC_REG1 { regulator-max-microvolt = <1800000>;
        vin-supply = <&cpu>; }; }; };
    a { vdd-supply = <&cpu>; }; b { vdd-supply = <&gpu>; };
};"""


def power_tree(soc):
    """{regulator path: (limits, delays, parent path, consumers)}, without the names."""
    regulators = soc.power_tree.nodes
    return {reg.path: (reg.voltage_min, reg.voltage_max, reg.startup_delay_us, reg.ramp_delay_us,
                       reg.parent and regulators[reg.parent].path,
                       sorted(soc.devices[name].path for name in reg.consumers))
            for reg in regulators.values()}


def test_regulators_of_source_and_binary(tmp_path):
    dts, dtb = tmp_path / "board.dts", tmp_path / "board.dtb"
    dts.write_text(REGULATORS)
    assert dtc(dts, dtb).returncode == 0
    first, second = "/pmic@1/regulators/DCDC_REG1", "/pmic@2/regulators/DCDC_REG1"
    source = parse_dts_file(str(dts))
    assert power_tree(source) == {
        # vcc also supplies a device: `sw` and the DCDC are regulators, not consumers
        "/regulator-vcc": (3.3, 3.3, 70000, 0, None, power_tree(source)["/regulator-vcc"][5]),
        "/regulator-sw": (None, None, 0, 0, "/regulator-vcc", []),
        # regulator-ramp-delay is a rate in uV/us, not a time
        first: (0.55, 0.95, 400, 0, "/regulator-vcc", ["/a", second]),
        second: (None, 1.8, 0, 0, first, ["/b"]),
    }
    binary = parse_dts_file(str(dtb), preprocess=True)
    assert power_tree(binary) == power_tree(source)
    assert set(binary.power_tree.nodes) == {"regulator-vcc", "regulator-sw", "DCDC_REG1", second}


@pytest.mark.parametrize("command", [
    ["check", "--no-cache"], ["viz", "power-seq"], ["generate", "headers"], ["generate", "report"],
    ["generate", "diagram"], ["generate", "compliance"], ["sim", "smoke"], ["audit", "matrix"],
])
def test_commands_do_not_invent_a_voltage(tmp_path, monkeypatch, command):
    """regulator-sw declares none, which used to be read as 3.3 V."""
    monkeypatch.chdir(tmp_path)
    dts = tmp_path / "rk3588-board.dts"
    dts.write_text(REGULATORS.replace("3300000", "5000000"))
    target = str(tmp_path) if command[-1] == "matrix" else str(dts)
    result = CliRunner().invoke(cli, [*command, target])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    written = [path.read_text() for path in tmp_path.iterdir() if path != dts and path.is_file()]
    text = result.output + "".join(written)
    assert "Usage:" not in text
    assert not re.search(r"\b3\.30*\s?V|3300000", text)
