"""The preprocessor and .dtb reader in Python, ``socc.api`` and ``socc board``.

Nothing here uses the network: downloads go to a server on this computer.
"""

import gzip
import json
import struct
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from click.testing import CliRunner

from socc import boards, preprocess
from socc.api import TESTED_SOCS, SourceError, check_source
from socc.cli import cli
from socc.commands._shared import ALL_SOC_CHOICES
from socc.cpp import PreprocessError, Preprocessor
from socc.fdt import FdtError, dtb_to_dts


def cpp(text, **files):
    names = {name.replace("__", "."): body for name, body in files.items()}
    include = lambda name, current, kind: (name, names[name]) if name in names else None  # noqa: E731
    return Preprocessor(include).run("board.dts", text)


# ── preprocessor ─────────────────────────────────────────────────────────────
# The expected text is what clang -E -P writes, but for blanks.

@pytest.mark.parametrize("source,expected", [
    ("#define A 1\n<A AB A_>;", "<1 AB A_>;"),
    ("#define A(x, y) ((x) << y)\n<A(1 + 2, (3, 4))>;", "<((1 + 2) << (3, 4))>;"),
    ("#define A(x) x\nA\nA(1)", "A\n1"),
    ("#define P(n) gpio##n\n#define S(x) #x\nP(3) S(a \"b\")", 'gpio3 "a \\"b\\""'),
    ("#define X 7\n#define P(n) b##n\n#define Q(n) P(n)\nP(X) Q(X)", "bX b7"),
    ("#define V(f, ...) f(__VA_ARGS__)\nV(g, 1, 2)", "g(1, 2)"),
    ("#define A B\n#define B A\nA B", "A B"),
    ("#define F(x) <x>\n#define G F\nG(2)", "<2>"),
    ("#define A 1\n\"A // no comment\" // A\n/* A */ A", '"A // no comment"\n1'),
    ("#define A(a, \\\n  b) a b\nA(1,\n  2)", "1 2"),
    ("#address-cells = <1>;\n#size-cells = <0>;", "#address-cells = <1>;\n#size-cells = <0>;"),
    ("#if defined(A) || __DTS__ == 1\nyes\n#else\nno\n#endif", "yes"),
    ("#ifdef A\na\n#elif (1 << 2) - 4\nb\n#elif 010 == 8 && !B\nc\n#else\nd\n#endif", "c"),
    ("#if 0\n#if 1\na\n#else\nb\n#endif\n#error not reached\n#endif\nc", "c"),
    ("#define A 1\n#undef A\nA", "A"),
])
def test_preprocessor(source, expected):
    lines = [" ".join(line.split()) for line in cpp(source).text.strip().split("\n")]
    assert "\n".join(lines) == expected


def test_lines_keep_their_origin():
    result = cpp('/* one\n two */\n#include "a.dtsi"\nlast;', a__dtsi="\nfirst;\n")
    assert result.text == "first;\nlast;\n"
    assert result.origin == [("a.dtsi", 2), ("board.dts", 4)]


@pytest.mark.parametrize("source,message", [
    ('a\n#include "x.dtsi"', "board.dts:2: x.dtsi: no such file"),
    ("#if 1\n", "#endif is missing"),
    ("#endif", "#endif without #if"),
    ("#if 1 +\n#endif", "cannot evaluate"),
    ("#error stop here", "stop here"),
    ("#define A(x) x\nA(1, 2)", "takes 1 arguments, 2 given"),
    ("#define A(x) x\nA(1", "unterminated"),
    ('#include "self.h"', "deep"),
    ("#define A0 x x x x x x x x x x\n" + "".join(
        "#define A%d %s\n" % (i, " ".join(["A%d" % (i - 1)] * 10)) for i in range(1, 12)) + "A11", "too much"),
])
def test_preprocessor_refuses(source, message):
    with pytest.raises(PreprocessError, match=message.replace("(", r"\(")):
        cpp(source, self__h='#include "self.h"')


def test_preprocess_works_without_a_compiler(tmp_path, monkeypatch):
    (tmp_path / "a.dtsi").write_text("#define ONE 1\n/ { b = <ONE>; };\n")
    (tmp_path / "inc").mkdir()
    (tmp_path / "inc" / "c.h").write_text("/* empty */\n")
    dts = tmp_path / "x.dts"
    dts.write_text('/dts-v1/;\n#include "a.dtsi"\n#include <c.h>\n')
    monkeypatch.setattr(preprocess, "_find_cpp", lambda: None)
    assert "b = <1>" in preprocess.preprocess_file(str(dts), [str(tmp_path / "inc")])
    with pytest.raises(preprocess.UnpreprocessedDTSError, match="c.h: no such file"):
        preprocess.preprocess_file(str(dts))


# ── .dtb ─────────────────────────────────────────────────────────────────────

def dtb(tree, reserve=()):
    """Build a blob from nested dicts; bytes are properties."""
    strings, body = bytearray(), bytearray()

    def pad(raw):
        return raw + b"\0" * (-len(raw) % 4)

    def node(name, content):
        body.extend(struct.pack(">I", 1) + pad(name.encode() + b"\0"))
        for key, value in content.items():
            if isinstance(value, bytes):
                body.extend(struct.pack(">3I", 3, len(value), len(strings)) + pad(value))
                strings.extend(key.encode() + b"\0")
        for key, value in content.items():
            if isinstance(value, dict):
                node(key, value)
        body.extend(struct.pack(">I", 2))

    node("", tree)
    body.extend(struct.pack(">I", 9))
    memory = b"".join(struct.pack(">QQ", *r) for r in reserve) + b"\0" * 16
    structs = 40 + len(memory)
    total = structs + len(body) + len(strings)
    return struct.pack(">10I", 0xD00DFEED, total, structs, structs + len(body), 40, 17, 16, 0,
                       len(strings), len(body)) + memory + bytes(body) + bytes(strings)


def cells(*values):
    return struct.pack(">%dI" % len(values), *values)


def test_dtb_is_written_as_dtc_writes_it():
    blob = dtb({
        "compatible": b"a,b\0c\0", "empty": b"", "cell": cells(1, 0xFEB50000), "bytes": b"\x01\x02\x03",
        "text": b'say "x"\\\n\0', "zero": cells(0),
        "uart@1": {"reg": cells(1)}, "__symbols__": {"s1": b"/uart@1\0", "s2": b"/uart@1\0"},
    }, reserve=[(0x1000, 0x20)])
    assert dtb_to_dts(blob) == '''/dts-v1/;

/memreserve/\t0x0000000000001000 0x0000000000000020;
/ {
\tcompatible = "a,b", "c";
\tempty;
\tcell = <0x01 0xfeb50000>;
\tbytes = [01 02 03];
\ttext = "say \\"x\\"\\\\\\n";
\tzero = <0x00>;

\ts2: s1: uart@1 {
\t\treg = <0x01>;
\t};

\t__symbols__ {
\t\ts1 = "/uart@1";
\t\ts2 = "/uart@1";
\t};
};
'''


def test_damaged_dtb_is_refused():
    blob = dtb({"a": b"x\0", "n": {"b": cells(1)}})
    assert "n {" in dtb_to_dts(blob)
    for size in range(len(blob)):
        with pytest.raises(FdtError):
            dtb_to_dts(blob[:size])
    for offset in range(0, len(blob), 4):  # any damaged word: an answer or FdtError, no crash
        for word in (0, 0xFFFFFFFF, 3):
            try:
                dtb_to_dts(blob[:offset] + struct.pack(">I", word) + blob[offset + 4:])
            except FdtError:
                pass


def test_dtb_needs_no_dtc(tmp_path, monkeypatch):
    path = tmp_path / "x.dtb"
    path.write_bytes(dtb({"a": b"x\0"}))
    monkeypatch.setenv("PATH", str(tmp_path))
    assert 'a = "x"' in preprocess.preprocess_file(str(path))
    path.write_bytes(b"\xd0\x0d\xfe\xed cut")
    with pytest.raises(preprocess.UnpreprocessedDTSError, match="cut short"):
        preprocess.preprocess_file(str(path))


# ── socc.api ─────────────────────────────────────────────────────────────────

PINS = """/ { compatible = "a,b", "rockchip,rk3588"; pinctrl { compatible = "rockchip,rk3588-pinctrl";
 g1: g1 { rockchip,pins = <1 2 1 &p>; }; g2: g2 { rockchip,pins = <1 2 3 &p>; }; p: p { }; };
"""
BOARD = PINS + """ one: one@1 { reg = <1>; compatible = "a,one"; status = "disabled"; };
 two: two@2 { reg = <2>; compatible = "a,two"; status = "disabled"; }; };
"""


def test_findings_point_at_the_board_file():
    include = lambda name, current, kind: (name, BOARD) if name == "soc.dtsi" else None  # noqa: E731
    board = (b'/dts-v1/;\n#include "soc.dtsi"\n\n&one { status = "okay"; pinctrl-0 = <&g1>; };\n'
             b'&two {\n\tstatus = "okay"; pinctrl-0 = <&g2>; };\n')
    result = check_source(board, "x.dts", include=include)
    assert (result["soc"], result["tested"], result["failed_rules"]) == ("rk3588", True, [])
    pads = [f for f in result["findings"] if f["code"] == "PIN-203"]
    assert len(pads) == 1 and pads[0]["severity"] == "error"
    assert pads[0]["file"] == "x.dts" and pads[0]["line"] in (4, 5)
    assert result["summary"]["error"] == sum(f["severity"] == "error" for f in result["findings"])
    json.dumps(result)

    ignored = board.replace(b"&one", b"/* socc-ignore: PIN-203 */ &one").replace(b"&two", b"/* socc-ignore: PIN-203 */ &two")
    assert not [f for f in check_source(ignored, "x.dts", include=include)["findings"] if f["code"] == "PIN-203"]


def test_the_checked_file_is_preferred_to_an_included_one():
    used = BOARD.replace("two: two@2 { ", "two: two@2 { pinctrl-0 = <&g2>; ").replace(
        'compatible = "a,two"; status = "disabled"', 'compatible = "a,two"')
    result = check_source(b'#include "soc.dtsi"\n&one { status = "okay"; pinctrl-0 = <&g1>; };\n',
                          "x.dts", include=lambda *_: ("soc.dtsi", used))
    (pad,) = [f for f in result["findings"] if f["code"] == "PIN-203"]
    assert (pad["file"], pad["line"]) == ("x.dts", 2)


@pytest.mark.parametrize("compatible,name,soc", [
    ('"tq,x", "ti,am642"', "k3-am642-tqma64xxl.dts", "am642"),
    ('"bananapi,bpi-r3", "mediatek,mt7986a"', "mt7986a-bananapi-bpi-r3.dts", "mt7986a"),
    ('"renesas,x", "renesas,r8a779g0"', "sun50i-h6-x.dts", "unknown"),
    ('"toradex,apalis-imx8qp", "fsl,imx8qp"', "x.dts", "imx8qm"),
    ('"raspberrypi,5-model-b", "brcm,bcm2712"', "imx8mp-x.dts", "bcm2712"),
    ('"radxa,rock-5b", "rockchip,rk3588"', "board.dts", "rk3588"),
    ('"khadas,vim4", "amlogic,a311d2", "amlogic,t7"', "x.dts", "amlogic-t7"),
])
def test_soc_is_of_the_vendor_the_tree_names(compatible, name, soc):
    source = "/ { compatible = %s; };" % compatible
    result = check_source(source.encode(), name)
    assert result["soc"] == soc and result["tested"] == (soc in TESTED_SOCS)


def test_tested_socs_are_socs():
    assert TESTED_SOCS <= set(ALL_SOC_CHOICES)


@pytest.mark.parametrize("data,message", [
    (b"", "no device tree"), (b"\0\0", "no device tree"), (b"\xff\xfe\x01", "neither text"),
    (b"\xd0\x0d\xfe\xed", "cut short"), (b"hello world", "got 'hello' at x.dts:1, .*not included"),
    (b'\n#include "a.dtsi"\n', "x.dts:2: a.dtsi: no such file"),
    (b"/* a\n b */\n/ {\n  a = <1;\n};", "got ';' at x.dts:4"),
    (b"/* a\n b */\n/ {\n  a = \"b;\n};", "Unclosed string literal at x.dts:4"),
    (b"/ { " + b"a { " * 5000, "x.dts"),
    (b"<script>alert(1)</script>", "x.dts"),
])
def test_unreadable_source(data, message):
    with pytest.raises(SourceError, match=message):
        check_source(data, "x.dts")


# ── socc board ───────────────────────────────────────────────────────────────

def board_data():
    return {
        "schema": 1, "generated": "2026-01-02T03:04:05+00:00", "sources": {"latest_tag": "v9.9"},
        "features": {"rk3588": [{"id": "hdmi", "name": "HDMI output"}, {"id": "sata", "name": "SATA"},
                                {"id": "npu", "name": "NPU"}]},
        "boards": [
            {"id": "rk3588-one", "model": "Acme One", "dts": "arch/arm64/boot/dts/rockchip/rk3588-one.dts",
             "soc_family": "rk3588", "compatible": ["acme,one", "rockchip,rk3588"], "first_tag": "v6.3",
             "features": {"hdmi": {"level": "described", "since": "v6.13", "problems": []},
                          "sata": {"level": "disabled", "since": None}, "npu": {"level": "absent", "since": None}},
             "peripherals": [
                 {"path": "/i2c@1000/rtc@51", "compatible": "a,rtc", "enabled": True},
                 {"path": "/i2c@1000/pmic@20", "compatible": "a,pmic", "enabled": True},
                 {"path": "/i2c@1000/codec@11", "compatible": "a,codec", "enabled": True},
                 {"path": "/i2c@1000/hub@2c", "compatible": "a,hub", "enabled": True},
                 {"path": "/i2c@1000/spare@30", "compatible": "a,spare", "enabled": False}]},
            {"id": "rk3588-two", "model": "Acme Two\x1b[31m", "dts": "d", "soc_family": "rk3588",
             "compatible": ["acme,two", "rockchip,rk3588"], "first_tag": None, "features": {}},
        ],
    }


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home directory without data, and no way to the network."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    def refuse(*args, **kwargs):
        raise AssertionError("network used")
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    return tmp_path


def run(*args):
    return CliRunner().invoke(cli, ["board", *args])


def with_data(home, data=None):
    path = home / "boards.json"
    path.write_text(json.dumps(data or board_data()))
    return ["--data", str(path)]


def test_without_data_nothing_is_fetched(home):
    result = run("acme,one")
    assert result.exit_code == 1 and "socc board --update" in result.output


@pytest.mark.parametrize("name", ["acme,one", "rk3588-one", "Acme One", "one", "somewhere/rk3588-one.dts"])
def test_board_by_name(home, name):
    result = run(name, *with_data(home))
    assert result.exit_code == 0, result.output
    assert "HDMI output  described since v6.13" in result.output
    assert "SATA         not enabled" in result.output and "NPU" not in result.output
    assert "describes 1 of the 2 features" in result.output
    assert "https://sbc-mainline.gahingwoo.com/board/rk3588-one/" in result.output


def test_unknown_and_ambiguous_names(home):
    data = with_data(home)
    assert "no arm64 board in Linux v9.9" in run("nothing", *data).output
    result = run("acme", *data)
    assert result.exit_code == 1 and "rk3588-one" in result.output and "rk3588-two" in result.output
    assert "\x1b" not in result.output


def test_comparison_with_mainline(home):
    dts = home / "mine.dts"
    dts.write_text("""/dts-v1/;
/ { compatible = "acme,one-v2", "acme,one", "rockchip,rk3588";
  soc { i2c@1000 {
    clock@51 { compatible = "a,rtc"; };
    pmic@20 { compatible = "b,pmic"; };
    codec@11 { compatible = "a,codec"; status = "disabled"; };
    spare@30 { compatible = "a,spare"; };
    fan@40 { compatible = "b,fan"; };
    off@41 { compatible = "b,off"; status = "disabled"; };
  }; }; };
""")
    result = run(str(dts), "--format", "json", *with_data(home))
    assert result.exit_code == 0, result.output
    found = json.loads(result.output)
    assert found["id"] == "rk3588-one"
    assert {(d["kind"], d["path"].rsplit("/", 1)[1]) for d in found["differences"]} == {
        ("missing", "hub@2c"), ("other", "pmic@20"), ("disabled", "codec@11"), ("extra", "fan@40")}
    text = run(str(dts), *with_data(home)).output
    assert "/soc/i2c@1000/pmic@20  a,pmic in mainline, b,pmic here" in text


@pytest.mark.parametrize("change,message", [
    (lambda d: d.update(schema=2), "schema 2"),
    (lambda d: d.pop("features"), "expected form"),
    (lambda d: d.update(boards=[]), "no boards"),
    (lambda d: d["boards"][0].update(id="../x"), "expected form"),
    (lambda d: d["boards"][0].update(compatible=[1]), "expected form"),
    (lambda d: d["boards"][0]["features"]["hdmi"].update(level="x"), "expected form"),
    (lambda d: d["boards"][0]["features"]["hdmi"].update(since="\x1b[2J"), "expected form"),
])
def test_unexpected_data_is_refused(change, message):
    data = board_data()
    change(data)
    with pytest.raises(boards.BoardDataError, match=message):
        boards.parse(json.dumps(data).encode())
    with pytest.raises(boards.BoardDataError):
        boards.parse(b"[]")
    with pytest.raises(boards.BoardDataError):
        boards.parse(b"<html>")


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("no_proxy", "*")
    answers, requests = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.command, self.path, dict(self.headers)))
            status, headers, body = answers["/"]
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:  # the client had enough
                pass

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d/boards.json" % httpd.server_port, answers, requests
    httpd.shutdown()
    httpd.server_close()


def test_download(server):
    url, answers, requests = server
    answers["/"] = (200, {"Content-Encoding": "gzip"}, gzip.compress(json.dumps(board_data()).encode()))
    assert len(boards.download(url)["boards"]) == 2
    kept = boards.load()
    assert boards.age_days(kept) < 1 and boards.find(kept, "acme,one")
    ((method, path, headers),) = requests
    assert (method, path, headers["User-Agent"]) == ("GET", "/boards.json", "socc")
    kept["fetched"] -= 30 * 86400
    boards.cache_file().write_text(json.dumps(kept))
    result = run("acme,one")
    assert result.exit_code == 0 and "30 days old" in result.output and len(requests) == 1


@pytest.mark.parametrize("answer,message", [
    ((404, {}, b""), "answered 404"),
    ((200, {}, b"<html>"), "not valid JSON"),
    ((302, {"Location": "https://example.com/boards.json"}, b""), "not followed"),
    ((200, {}, gzip.compress(b"{}" * 100)[:20]), "cut short"),
    ((200, {}, gzip.compress(b" " * (2 << 20))), "larger than expected"),
    ((200, {}, b" " * (2 << 20)), "larger than expected"),
])
def test_bad_download_keeps_what_there_is(server, monkeypatch, answer, message):
    url, answers, _ = server
    boards.cache_file().parent.mkdir(parents=True)
    boards.cache_file().write_text("before")
    monkeypatch.setattr(boards, "MAX_DOWNLOAD", 1 << 20)
    monkeypatch.setattr(boards, "MAX_SIZE", 1 << 20)
    answers["/"] = answer
    with pytest.raises(boards.BoardDataError, match=message):
        boards.download(url)
    assert boards.cache_file().read_text() == "before"


def test_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("no_proxy", "*")
    with pytest.raises(boards.BoardDataError, match="cannot download"):
        boards.download("http://127.0.0.1:1/boards.json")


@pytest.mark.parametrize("text", ['/include/ "/etc/hosts"', '/ { a = /incbin/("/etc/hosts"); };'])
def test_source_in_memory_reads_no_file(text):
    with pytest.raises(SourceError, match="cannot find"):
        check_source(("/dts-v1/; " + text).encode())
