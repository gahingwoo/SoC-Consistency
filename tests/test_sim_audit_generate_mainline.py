"""``socc sim``, ``audit``, ``generate`` and ``viz`` on mainline boards.

Needs git (network on first use; see scripts/mainline_tree.py), dtc, bash and
clang or gcc.  A missing prerequisite is a failure, not a skip.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from html.parser import HTMLParser
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_soc_data  # noqa: E402
from mainline_tree import DTS_DIR, board_files, ensure_tree, preprocess  # noqa: E402
from socc import dt  # noqa: E402
from socc.cli import cli  # noqa: E402
from socc.parser import parse_dts_file  # noqa: E402

ROCK5B = "rk3588-rock-5b.dts"
ROCK4D = "rk3576-rock-4d.dts"
CC = shutil.which("clang") or shutil.which("gcc")


def _spread():
    """A board of every SoC family with a data file, and older Rockchip SoCs."""
    tree = ensure_tree()
    boards = [tree / DTS_DIR / name for name in (
        ROCK5B, ROCK4D, "rk3568-photonicat.dts", "rk3399-roc-pc.dts", "rk3328-a1.dts",
        "rk3326-gameforce-chi.dts", "rk3566-anbernic-rg-arc-d.dts")]
    for soc in gen_soc_data.SOCS:
        boards.append(gen_soc_data.board_files(tree, soc)[0])
    return boards


RK_BOARDS = board_files(ensure_tree())
SPREAD = _spread()


def run(*args):
    result = CliRunner().invoke(cli, [str(a) for a in args])
    assert result.exception is None or isinstance(result.exception, SystemExit), (args, result.exc_info)
    return result.exit_code, result.output


@pytest.fixture(scope="module")
def dts(tmp_path_factory):
    """Return a function that writes a preprocessed board plus extra DTS text."""
    directory = tmp_path_factory.mktemp("boards")
    tree = ensure_tree()
    texts = {}

    def write(name, extra="", replace=()):
        if name not in texts:
            texts[name] = preprocess(tree, tree / DTS_DIR / name)
        text = texts[name]
        for old, new in replace:
            assert old in text, old
            text = text.replace(old, new)
        path = directory / f"{len(list(directory.iterdir()))}" / name
        path.parent.mkdir()
        path.write_text(text + extra)
        return path

    return write


# ── No findings on mainline boards ───────────────────────────────────────────


def _clean(args):
    """Run the commands that report problems; return what they report."""
    source, directory = args
    path = Path(directory) / source.name
    path.write_text(preprocess(ensure_tree(), source))
    problems = []
    for command in (["sim", "smoke"], ["sim", "scenario"]):
        code, output = run(*command, path, "--no-color")
        if code or "warning[" in output or re.search(r"[1-9]\d* (FATAL|CRITICAL|WARNING|ADVISORY)", output):
            problems.append((source.name, command[1], output))
    return problems


def test_no_supply_or_sequence_finding_on_mainline(tmp_path):
    boards = sorted({*RK_BOARDS, *SPREAD})
    assert len(RK_BOARDS) == 64 and len(boards) > 80
    with ProcessPoolExecutor(4) as pool:
        found = [p for ps in pool.map(_clean, [(b, tmp_path) for b in boards], chunksize=4) for p in ps]
    assert not found, found[0]


# ── Every generator on a spread of boards ────────────────────────────────────


class _Page(HTMLParser):
    """Collects tags; fails on a tag that the generators do not write."""

    def __init__(self):
        super().__init__()
        self.tags = set()

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)


def _generate(args):
    source, directory = args
    out = Path(directory) / source.stem
    out.mkdir()
    path = out / source.name
    path.write_text(preprocess(ensure_tree(), source))
    model = parse_dts_file(str(path))

    assert run("generate", "headers", path, "-o", out / "soc.h")[0] == 0
    subprocess.run([CC, "-std=c99", "-Wall", "-Wextra", "-Werror", "-fsyntax-only", "-x", "c",
                    str(out / "soc.h")], check=True)
    header = (out / "soc.h").read_text()
    # The unit address of a node directly below the root or a 1:1 bus is its address
    for where, macros in re.findall(r"^/\* (/\S+) .*\*/\n((?:#define .*\n)+)", header, re.M):
        base = re.search(r"^#define \w+_BASE +0x([0-9A-F]+)U", macros, re.M)
        if base:
            assert int(base[1], 16) in [r[0] for r in dt.regions(model.nodes[where])]

    for kind, name in (("qemu", "launch.sh"), ("tests", "bringup.sh")):
        assert run("generate", kind, path, "-o", out / name)[0] == 0
        subprocess.run(["bash", "-n", str(out / name)], check=True)
    assert run("generate", "qemu", path, "--format", "machine-c", "-o", out / "m.c")[0] == 0
    assert run("generate", "saleae", path, "-o", out / "s.json")[0] == 0
    setup = json.loads((out / "s.json").read_text())
    assert setup["analyzers"] and len(setup["digital_channels"]) <= 16
    for kind, extra, name in (("docs", ["--format", "html"], "d.html"), ("report", [], "r.html")):
        assert run("generate", kind, path, *extra, "-o", out / name)[0] == 0
        page = _Page()
        page.feed((out / name).read_text(encoding="utf-8"))
        assert "table" in page.tags and "script" not in page.tags
    for fmt in ("mermaid", "plantuml", "dot"):
        code, diagram = run("generate", "diagram", path, "--format", fmt)
        # amlogic-a4-a113l2-ba400.dts enables little more than its console: 2 edges
        assert code == 0 and diagram.count("-->" if fmt != "dot" else " -> ") > 0
    code, output = run("viz", "power-seq", path, "--no-color")
    assert code == 0 and ("not in the device tree" in output or "No power regulators" in output)
    assert run("audit", "sku", path, path)[0] == 0
    assert run("audit", "cross-check", path, path)[0] == 0
    return source.name


def test_generators_on_a_spread_of_boards(tmp_path):
    with ProcessPoolExecutor(4) as pool:
        assert len(list(pool.map(_generate, [(b, tmp_path) for b in SPREAD]))) == len(SPREAD) > 20


# ── sim ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("extra, severity, words", [
    ('&vcc5v0_sys { status = "disabled"; };', "CRITICAL", "vin-supply 'vcc5v0_sys' is disabled"),
    ("&vdd_npu_s0 { regulator-max-microvolt = <1500000>; };", "FATAL", "may go up to 1.5 V"),
    ("&sdhci { vqmmc-supply = <&vcc_3v3_s3>; };", "FATAL", "never goes below 3.3 V"),
    ("&sdhci { vmmc-supply = <&nowhere>; };", "CRITICAL", "'nowhere' is missing"),
])
def test_smoke_reports_supply_errors(dts, extra, severity, words):
    code, output = run("sim", "smoke", dts(ROCK5B, extra), "--no-color")
    assert code == 1 and severity in output and words in output
    assert "incinerat" not in output.lower() and "safe" not in output.lower()


@pytest.mark.parametrize("extra, scenario, rule, words", [
    ('&vcc5v0_sys { status = "disabled"; };', "boot", "PS-003", "vdd_npu_s0"),
    ('&cru { status = "disabled"; };', "boot", "RS-001", "'cru' is disabled"),
    ("&pcie30phy { resets = <&nowhere 1>; };", "boot", "RS-001", "'nowhere' is missing"),
    ("&sdmmc { wakeup-source; };", "suspend", "PS-002", "mmc@fe2c0000"),
    ("&sdmmc { wakeup-source; };", "suspend", "CG-001", "cru:"),
])
def test_scenario_reports_sequence_errors(dts, extra, scenario, rule, words):
    # vccio_sd_s0 has regulator-off-in-suspend in rk3588-rock-5b-5bp-5t.dtsi
    path = dts(ROCK5B, extra)
    code, output = run("sim", "scenario", path, "--scenario", scenario, "--no-color")
    assert code == 1 and words in output and f"error[{rule}]" in output


def test_scenario_warns_about_missing_resets(dts):
    path = dts(ROCK5B, "&pcie3x4 { /delete-property/ resets; };")
    code, output = run("sim", "scenario", path, "--scenario", "boot", "--format", "json")
    assert code == 0
    assert [v["component"] for v in json.loads(output)["boot"]["violations"]] == ["pcie@fe150000"]


def test_scenario_uses_the_declared_delays_only(dts):
    """rk3588-rock-5b-5bp-5t.dtsi: startup-delay-us = <50000> is the longest delay."""
    _, output = run("sim", "scenario", dts(ROCK5B), "--scenario", "boot", "--format", "json")
    assert json.loads(output)["boot"]["duration_ms"] == 50.0


def test_failure_takes_the_pmic_with_its_input(dts):
    path = dts(ROCK5B)
    code, output = run("sim", "failure", "vcc5v0_sys", path, "--no-color")
    assert code == 1 and "cpu@0" in output and "vdd_cpu_lit_s0  →" in output
    code, output = run("sim", "failure", "vcc_1v1_nldo_s3", path, "--no-color")
    assert code == 0 and "vcc13-supply, vcc14-supply" in output and "Offline" not in output
    assert "host-port" not in run("sim", "failure", "vcc5v0_host", dts(
        ROCK5B, '&u2phy2_host { status = "disabled"; }; &u2phy3_host { status = "disabled"; };'))[1]


def test_failure_does_not_guess_a_name(dts):
    code, output = run("sim", "failure", "vcc3v3", dts(ROCK5B), "--no-color")
    assert code == 1 and "NOT FOUND" in output and "vcc3v3_pcie30" in output


def test_shell_commands(dts):
    from socc.simulator.shell import PowerSimulator
    shell = PowerSimulator(parse_dts_file(str(dts(ROCK5B))), "rk3588")
    printed = []
    shell._print = printed.append
    assert shell.do("turn_off vcc5v0_sys")
    assert not shell.rail_state["vdd_npu_s0"] and not shell.device_state["cpu@0"]
    shell.do("turn_on vdd_npu_s0")
    assert not shell.rail_state["vdd_npu_s0"] and "vcc5v0_sys" in printed[-1]
    assert not shell.do("quit")


SVD = """<device><peripherals><peripheral><name>UART2</name><baseAddress>0xfeb50000</baseAddress>
<registers><register><name>CTRL</name><addressOffset>0</addressOffset><resetValue>0</resetValue>
<fields><field><name>EN</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field></fields>
</register></registers></peripheral></peripherals></device>"""


def test_live_probe_never_shows_reset_values_as_readings(dts, tmp_path):
    svd = tmp_path / "x.svd"
    svd.write_text(SVD)
    path = dts(ROCK5B)
    code, output = run("sim", "live-probe", path, "--svd", svd, "--no-color")
    assert code == 0 and "UART2.CTRL.EN" in output and "no hardware was read" in output
    # Port 1 refuses the connection
    code, output = run("sim", "live-probe", path, "--svd", svd, "--no-simulate", "--jtag-port", "1")
    assert code == 1 and "OpenOCD" in output and "LIVE" not in output


def test_live_check_detects_the_soc_from_the_tree(dts, tmp_path, monkeypatch):
    """A fake ssh hands out a DTB with a voltage that a Rockchip rule rejects."""
    path = dts(ROCK5B, "&vdd_npu_s0 { regulator-max-microvolt = <1500000>; };")
    subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(tmp_path / "fdt"), str(path)], check=True)
    ssh = tmp_path / "ssh"
    ssh.write_text(f"#!/bin/sh\ncat '{tmp_path}/fdt'\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    code, output = run("sim", "live-check", "root@board.invalid", "--no-color")
    assert code == 1 and "SoC: rk3588" in output and "PD-011" in output


def test_migrate_compares_bus_devices(dts):
    old, new = dts("rk3399-roc-pc.dts"), dts(ROCK5B)
    code, output = run("sim", "migrate", "--from", old, "--to", new, "--no-color")
    assert code == 0
    assert "usb-typec@22 (fcs,fusb302) on I2C-7: the new tree has it as /i2c@feac0000" in output
    assert "aliases" not in output and "7 need review" not in output
    assert run("sim", "migrate", "--from", old)[0] == 2


# ── overlays ─────────────────────────────────────────────────────────────────


def _overlay_sets():
    """(board, overlays) of every ``*-dtbs`` rule in the Rockchip Makefile."""
    makefile = (ensure_tree() / DTS_DIR / "Makefile").read_text().replace("\\\n", " ")
    return [(base, overlays.split()) for base, overlays in
            re.findall(r"^\S+-dtbs := (\S+)\.dtb (.*)$", makefile, re.M)]


def _apply_overlays(args):
    (base, overlays), directory = args
    tree, out = ensure_tree(), Path(directory)
    out.mkdir()
    files = []
    for name, suffix in [(base, ".dts")] + [(o[:-len(".dtbo")], ".dtso") for o in overlays]:
        source = out / (name + suffix)
        source.write_text(preprocess(tree, tree / DTS_DIR / source.name))
        binary = source.with_suffix(suffix.replace("s", "b", 1) if suffix == ".dts" else ".dtbo")
        subprocess.run(["dtc", "-@", "-q", "-I", "dts", "-O", "dtb", "-o", str(binary), str(source)], check=True)
        files.append((source, binary))
    results = [run("audit", "overlay", *kind, "--no-color") for kind in zip(*files)]
    return [(base, overlays, output) for code, output in results
            if code or "No overlay conflicts" not in output]


def test_mainline_overlays_apply(tmp_path):
    sets = _overlay_sets()
    assert len(sets) > 20
    with ProcessPoolExecutor(4) as pool:
        jobs = [(s, tmp_path / str(i)) for i, s in enumerate(sets)]
        assert not [p for ps in pool.map(_apply_overlays, jobs) for p in ps]


def test_overlay_errors_and_trace(dts, tmp_path):
    base = dts(ROCK5B)
    for name, text in {
        "a.dtso": '&i2c1 { clock-frequency = <400000>; adc@48 { compatible = "x,a"; reg = <0x48>; }; };',
        "b.dtso": '&i2c1 { clock-frequency = <100000>; rtc@48 { compatible = "x,b"; reg = <0x48>; }; };'
                  '&nowhere { status = "okay"; };'
                  '&uart4 { pinctrl-0 = <&uart4m1_xfer>; status = "okay"; };'
                  '&uart8 { pinctrl-0 = <&uart4m1_pads>; status = "okay"; };'
                  "&pinctrl { x { uart4m1_pads: x { rockchip,pins = <3 24 5 &pcfg_pull_up>; }; }; };",
    }.items():
        (tmp_path / name).write_text("/dts-v1/;\n/plugin/;\n" + text)
    a, b = tmp_path / "a.dtso", tmp_path / "b.dtso"
    code, output = run("audit", "overlay", base, a, b, "--no-color")
    assert code == 1
    assert "two overlays set 'clock-frequency'" in output
    assert "'&nowhere', which does not exist" in output
    assert "2 enabled devices use address 0x48 on /i2c@fea90000" in output
    assert "Pin 'GPIO3_D0' gets more than one function" in output

    code, output = run("sim", "trace", "i2c1", base, a, "--no-color")
    assert code == 0 and re.search(r"2\. a\.dtso +: \[400000\] ← first set", output)
    assert run("sim", "trace", "/nope", base)[0] == 1


# ── audit ────────────────────────────────────────────────────────────────────

RTOS = """/dts-v1/; / { compatible = "rockchip,rk3588"; #address-cells = <2>; #size-cells = <2>;
interrupt-parent = <&gic>;
gic: interrupt-controller@fe600000 { compatible = "arm,gic-v3"; reg = <0 0xfe600000 0 0x10000>;
  interrupt-controller; #interrupt-cells = <4>; };
timer { compatible = "arm,armv8-timer"; interrupts = <1 13 4 0>, <1 14 4 0>; };
memory@50000000 { device_type = "memory"; reg = <0 0x50000000 0 0x1000000>; };
serial@%s { compatible = "snps,dw-apb-uart"; reg = <0 0x%s 0 0x100>; interrupts = <0 %d 4 0>; };
};"""


def test_amp(dts, tmp_path):
    linux = dts(ROCK5B)
    ram = '/ { memory@200000 { device_type = "memory"; reg = <0 0x200000 0 0x80000000>; }; };'
    reserved = ("/ { reserved-memory { rtos@50000000 { reg = <0 0x50000000 0 0x1000000>; no-map; }; }; };")
    rtos = tmp_path / "rtos.dts"
    rtos.write_text(RTOS % ("feb40000", "feb40000", 332))  # uart1, free on this board
    assert run("audit", "amp", linux, rtos)[0] == 0
    code, output = run("audit", "amp", dts(ROCK5B, ram), rtos, "--no-color")
    assert code == 1 and "0x50000000+0x1000000 is also Linux system memory" in output
    assert run("audit", "amp", dts(ROCK5B, ram + reserved), rtos)[0] == 0
    rtos.write_text(RTOS % ("feb50000", "feb50000", 333))  # uart2, the console
    code, output = run("audit", "amp", linux, rtos, "--no-color")
    assert code == 1 and "GIC SPI 333" in output and "0xfeb50000+0x100 is mapped" in output


def test_bom(dts, tmp_path):
    bom = tmp_path / "bom.csv"
    bom.write_text("RefDes,PartNumber,Interface,BusNumber,Address\n"
                   "U1,HYM8563TS,I2C,6,0x51\nU2,RK806-1,SPI,2,0\nU3,RK8602,I2C,,0x42\nU4,ES8316,I2C,7,0x11\n")
    code, output = run("audit", "bom", dts(ROCK5B), bom, "--no-color")
    assert code == 0 and "0 critical  ·  0 warnings  ·  0 info" in output
    bom.write_text("RefDes,PartNumber,Interface,Address\nU1,DS3231SN,I2C,0x51\nU2,INA219AIDR,I2C,0x40\n")
    code, output = run("audit", "bom", dts(ROCK5B), bom, "--no-color")
    assert code == 1 and "1 critical  ·  1 warnings" in output and "haoyu,hym8563" in output


def test_kernel_config(dts, tmp_path):
    data = (ROOT / "socc/data/kernel_configs.yaml").read_text()
    assert yaml.safe_load(data)["rockchip,rk3399-i2c"] == ["CONFIG_I2C_RK3X"]
    config = tmp_path / ".config"
    text = "".join(f"{s}=y\n" for s in sorted({"CONFIG_OF", *re.findall(r"CONFIG_\w+", data)}))
    config.write_text(text)
    code, output = run("audit", "kernel", dts(ROCK4D), "--config", config, "--no-color")
    assert code == 0 and "0 error(s), 0 warning(s)" in output
    config.write_text(text.replace("CONFIG_DWMAC_ROCKCHIP=y", "# CONFIG_DWMAC_ROCKCHIP is not set")
                      .replace("CONFIG_RTC_DRV_HYM8563=y", "CONFIG_RTC_DRV_HYM8563=m"))
    code, output = run("audit", "kernel", dts(ROCK4D), "--config", config, "--no-color")
    assert code == 1 and "1 error(s), 1 warning(s)" in output and "ethernet@2a220000" in output


def test_cross_check(dts):
    changed = dts(ROCK5B, '&uart2 { status = "disabled"; }; &sdhci { reg = <0 0xfe2f0000 0 0x1000>; };'
                          "&vdd_npu_s0 { regulator-max-microvolt = <900000>; };")
    code, output = run("audit", "cross-check", dts(ROCK5B), changed, "--no-color")
    assert code == 1 and "3 error(s), 0 warning(s)" in output


def test_sku_sees_regulators(dts):
    changed = dts(ROCK5B, "&vdd_npu_s0 { regulator-max-microvolt = <900000>; };")
    code, output = run("audit", "sku", dts(ROCK5B), changed, "--no-color")
    assert code == 1 and "regulator-max-microvolt" in output and "1 divergence" in output


def test_matrix(dts, tmp_path):
    for name in (ROCK5B, "rk3588-rock-5b-plus.dts", ROCK4D):
        shutil.copy(dts(name), tmp_path / name)
    code, output = run("audit", "matrix", tmp_path, "--no-color")
    assert code == 0 and "0 fatal, 0 critical, 0 warning(s)" in output
    code, output = run("audit", "matrix", tmp_path, "--change-type", "clock", "--change-name", "pll_x",
                       "--change-to", "9GHz", "--no-color")
    assert code == 0 and "No board describes" in output
    shutil.copy(dts(ROCK5B, "&vdd_npu_s0 { regulator-max-microvolt = <1500000>; };"), tmp_path / "bad.dts")
    code, output = run("audit", "matrix", tmp_path, "--no-color")
    assert code == 1 and "1 fatal" in output
    (tmp_path / "bad.dts").write_text("/ {")
    code, output = run("audit", "matrix", tmp_path, "--no-color")
    assert code == 1 and "SKIPPED" in output


def test_netlist(dts, tmp_path):
    net = tmp_path / "board.net"
    text = ('(export (nets\n (net (code "1") (name "{}")\n  (node (ref "U1") (pin "AF3") '
            '(pinfunction "GPIO0_B5/UART2_TX_M0"))\n  (node (ref "U1") (pin "AF4") (pinfunction "GPIO0_B50"))\n'
            '  (node (ref "U7") (pin "4") (pinfunction "RXD")))))\n')
    net.write_text(text.format("UART2_TX"))
    assert run("audit", "netlist", dts(ROCK5B), net)[0] == 0
    net.write_text(text.format("GND"))
    code, output = run("audit", "netlist", dts(ROCK5B), net, "--no-color")
    assert code == 1 and output.count("[PCB-002]") == 1 and "/serial@feb50000" in output
    net.write_text(text.format("GND").replace("GPIO0", "IO0"))
    assert "could not be compared" in run("audit", "netlist", dts(ROCK5B), net, "--no-color")[1]


# ── generate ─────────────────────────────────────────────────────────────────


def test_header_values(dts):
    _, header = run("generate", "headers", dts(ROCK4D), "--stdout")
    # rk3576.dtsi: uart0: serial@2ad40000, GIC_SPI 76
    assert re.search(r"#define UART0_BASE +0x2AD40000UL", header)
    assert re.search(r"#define UART0_IRQ +108\b", header)
    # The only interrupt of the PMIC goes to a GPIO, which has no GIC interrupt ID
    assert "/pmic@" not in header
    # vdd2_ddr_s3 has no voltage in rk3576-rock-4d.dts
    assert "VCC_3V3_S3_MAX_UV  3300000" in header and "VDD2_DDR_S3_MAX_UV" not in header


HOSTILE = "\"</script><script>alert(1)</script>|$(touch pwned)`touch pwned`';touch pwned;'*/\""


def test_strings_of_the_device_tree_are_escaped(dts, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    escaped = HOSTILE[1:-1].replace('"', '\\"')
    path = dts(ROCK5B, f'&uart2 {{ compatible = "{escaped}"; }};'
                       f'&i2c1 {{ evil@7f {{ compatible = "{escaped}"; reg = <0x7f>; }}; }};')
    for args in (["generate", "docs", "--format", "html"], ["generate", "docs"], ["generate", "report"],
                 ["viz", "topology", "--no-open", "--with-violations"]):
        assert run(*args, path, "-o", "out")[0] == 0
        assert "<script>alert" not in Path("out").read_text(encoding="utf-8"), args
    assert "<script>" not in run("generate", "diagram", path)[1]
    run("generate", "headers", path, "-o", "x.h")
    subprocess.run([CC, "-Werror", "-fsyntax-only", "-x", "c", "x.h"], check=True)
    for kind in ("tests", "qemu"):
        assert run("generate", kind, path, "-o", "x.sh")[0] == 0
        subprocess.run(["bash", "x.sh"], env={"PATH": "/usr/bin:/bin", "SYS": "/nonexistent",
                                             "KERNEL": "/nonexistent"},
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert not Path("pwned").exists()


def test_bringup_script_against_a_fake_sysfs(dts, tmp_path):
    script = tmp_path / "t.sh"
    run("generate", "tests", dts(ROCK5B), "-o", script)
    base, driver = tmp_path / "firmware/devicetree/base", tmp_path / "drivers/x"
    driver.mkdir(parents=True)
    for i, line in enumerate(re.findall(r"^check_(device|regulator) \S+ (/\S+)$", script.read_text(), re.M)):
        kind, node = line
        (base / node[1:]).mkdir(parents=True, exist_ok=True)
        if node == "/serial@feb50000":
            continue
        device = tmp_path / ("bus/x/devices" if kind == "device" else "class/regulator") / str(i)
        device.mkdir(parents=True)
        (device / "of_node").symlink_to(base / node[1:])
        if kind == "device" and node != "/i2c@fec80000/rtc@51":
            (device / "driver").symlink_to(driver)
    result = subprocess.run(["bash", str(script)], env={"PATH": os.environ["PATH"], "SYS": str(tmp_path)},
                            stdout=subprocess.PIPE, universal_newlines=True)
    failed = [line for line in result.stdout.splitlines() if "FAIL" in line]
    assert result.returncode == 1 and len(failed) == 2
    assert "/serial@feb50000: no device" in failed[1] and "rtc@51: device exists, but no driver" in failed[0] \
        or "/serial@feb50000: no device" in failed[0] and "rtc@51: device exists, but no driver" in failed[1]


def test_qemu(dts, tmp_path):
    run("generate", "qemu", dts(ROCK5B), "-o", tmp_path / "q.sh")
    script = (tmp_path / "q.sh").read_text()
    assert "-dtb" not in script and "feb50000" not in script and "console=ttyAMA0" in script
    run("generate", "qemu", dts(ROCK5B), "--format", "machine-c", "-o", tmp_path / "m.c")
    machine = (tmp_path / "m.c").read_text()
    # rk3588-base.dtsi: gic reg 0xfe600000 and 0xfe680000, uart2 GIC_SPI 333
    for words in ("RK3588_GIC_REDIST_BASE 0xfe680000ULL", "RK3588_UART0_IRQ       333",
                  "serial_mm_init", "NUM_SPIS        352"):
        assert words in machine
    run("generate", "qemu", dts("rk3328-a1.dts"), "--format", "machine-c", "-o", tmp_path / "m.c")
    assert "gic_class_name()" in (tmp_path / "m.c").read_text()  # arm,gic-400


def test_compliance_never_passes_an_unknown(dts):
    code, output = run("generate", "compliance", dts(ROCK5B), "--no-color")
    assert code == 1 and "NOT EVALUATED" in output
    code, output = run("generate", "compliance", dts(
        ROCK5B, '&hym8563 { socc,safety-asil = "B"; };'), "--no-color")
    assert code == 1 and "[?] Power Isolation" in output and "[✗] Interrupt Isolation" in output
    # Alone on its supplies, clock, interrupt controller and pads
    code, output = run("generate", "compliance", dts(ROCK5B, """/ {
        fixed: safe-clock { compatible = "fixed-clock"; #clock-cells = <0>; clock-frequency = <1>; };
        rail: safe-rail { compatible = "regulator-fixed"; regulator-name = "safe"; };
        braking { compatible = "x,y"; clocks = <&fixed>; vdd-supply = <&rail>;
                  pinctrl-0 = <&safe_pads>; pinctrl-names = "default"; }; };
        &pinctrl { safe { safe_pads: x { rockchip,pins = <5 0 0 &pcfg_pull_none>; }; }; };"""), "--no-color")
    assert code == 0 and "Result: PASS" in output


def test_ci_workflow(dts, tmp_path):
    out = tmp_path / "repo"
    assert run("generate", "ci", "--platform", "both", "--dts-glob", "boards/**/*.dts", "-o", out)[0] == 0
    github = yaml.safe_load((out / ".github/workflows/socc-check.yml").read_text())
    gitlab = yaml.safe_load((out / ".gitlab-ci.yml").read_text())
    script = github["jobs"]["socc-check"]["steps"][-1]["run"]
    assert script.strip() == gitlab["socc-check"]["script"][0].strip()
    assert run("generate", "ci", "--platform", "gitlab", "-o", out)[0] == 1  # keeps the file
    assert run("generate", "ci", "--dts-glob", "x; touch y", "-o", out)[0] == 2

    # macOS has bash 3.2 without globstar
    script = script.replace("globstar ", "").replace("**/", "")
    (tmp_path / "socc").write_text(f'#!/bin/sh\nexec "{sys.executable}" -m socc "$@"\n')
    (tmp_path / "socc").chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}", PYTHONPATH=str(ROOT))
    (out / "boards").mkdir()

    def job():
        return subprocess.run(["bash", "-e", "-c", script], cwd=out, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)

    assert job().returncode == 1  # no file matches
    shutil.copy(dts(ROCK5B), out / "boards" / ROCK5B)
    assert job().returncode == 0
    shutil.copy(dts(ROCK5B, "&vdd_npu_s0 { regulator-max-microvolt = <1500000>; };"), out / "boards" / ROCK5B)
    assert job().returncode == 1


# ── viz ──────────────────────────────────────────────────────────────────────


def test_topology_is_one_file_with_the_right_colours(dts, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert run("viz", "topology", dts(ROCK5B), "--no-open", "-o", "t.html")[0] == 0
    assert [p.name for p in tmp_path.iterdir()] == ["t.html"]
    page = Path("t.html").read_text(encoding="utf-8")
    assert not re.search(r'<(script|link)[^>]*(src|href)="https?:', page)
    nodes = {n["id"]: n for n in json.loads(re.search(r"nodes = new vis\.DataSet\((\[.*?\])\);", page)[1])}
    edges = json.loads(re.search(r"edges = new vis\.DataSet\((\[.*?\])\);", page)[1])
    assert nodes["dev::serial@feb50000"]["color"]["background"] == "#1e8449"
    assert "dev::i2c@feaa0000" not in nodes  # disabled
    assert ("cprov::cru", "dev::serial@feb50000") in {(e["from"], e["to"]) for e in edges}


def test_power_sequence_uses_declared_times(dts):
    _, output = run("viz", "power-seq", dts(ROCK5B), "--no-color")
    rows = {line.split()[0]: line for line in output.splitlines() if "█" in line}
    assert "+50000µs" in rows["vcc3v3_pcie2x1l0"] and "+" not in rows["vcc_3v3_s0"]
    assert "not stated" in rows["vdd2_ddr_s3"]


# ── input files ──────────────────────────────────────────────────────────────


def test_unpreprocessed_and_compiled_input(dts, tmp_path):
    raw = tmp_path / "board.dts"
    raw.write_text('#include "x.dtsi"\n/ { };\n')
    code, output = run("generate", "docs", raw, "-o", tmp_path / "x.md")
    assert code == 1 and "Preprocess it first" in output
    dtb = tmp_path / "board.dtb"  # no SoC in the file name
    subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts(ROCK5B))], check=True)
    code, output = run("sim", "scenario", dtb, "--no-color")
    assert code == 0 and output.startswith("Behavioral Simulation: rk3588 ")
