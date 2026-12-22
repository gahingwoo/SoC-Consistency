"""analyze memory and analyze irq on the device tree of a vendor kernel."""

import json

import pytest

from socc.irqcheck import check_irq, render_irq_json, render_irq_text
from socc.memmap import check_memory, render_memmap_report
from socc.parser import parse_dts_file

# As in rk3588s.dtsi of Rockchip's 6.1 kernel: the IOMMU is inside the window of the NPU
VENDOR = "".join(f'{name}@{base:x} {{ compatible = "rockchip,bsp-{name}"; reg = <{base:#x} 0x10000>; }};\n'
                 for name, base in (("a", 0xfd000000), ("b", 0xfd010000), ("c", 0xfd020000)))
NPU = """npu@fdab0000 { compatible = "rockchip,bsp-npu"; reg = <0xfdab0000 0x10000>; };
iommu@fdab9000 { compatible = "rockchip,rk3568-iommu"; reg = <0xfdab9000 0x100>; };
iomap { compatible = "rockchip,bsp-iomap"; #address-cells = <1>; #size-cells = <1>; ranges;
  base@fe000000 { reg = <0xfe000000 0x1000000>; }; };
"""
UARTS = """serial@feb40000 { compatible = "snps,dw-apb-uart"; reg = <0xfeb40000 0x100>; };
serial@feb50000 { compatible = "snps,dw-apb-uart"; reg = <%s 0x100>; };
"""


def load(tmp_path, body):
    path = tmp_path / "board.dts"
    path.write_text('/dts-v1/;\n/ { compatible = "x,board", "rockchip,rk3588"; #address-cells = <1>;'
                    f' #size-cells = <1>;\n{body}\n}};')
    return parse_dts_file(str(path), "rk3588")


def report(tmp_path, body):
    return check_memory(load(tmp_path, body))


def test_blocks_that_mainline_does_not_have_are_counted_not_judged(tmp_path):
    result = report(tmp_path, VENDOR + NPU + UARTS % "0xfeb50000")
    assert result.issues == [] and result.unknown == 3 and result.pass_result
    assert "Left out        : 3 " in render_memmap_report(result, use_color=False)


@pytest.mark.parametrize("body, rule, paths", [
    (UARTS % "0xfeb40000", "MM-001", {"/serial@feb40000", "/serial@feb50000"}),
    ('memory@fcff0000 { device_type = "memory"; reg = <0xfcff0000 0x20000>; };',
     "MM-002", {"/memory@fcff0000", "/a@fd000000"}),
])
def test_what_is_wrong_whatever_the_driver(tmp_path, body, rule, paths):
    issues = report(tmp_path, VENDOR + NPU + body).issues
    assert [(i.rule_id, {i.node_a.node_path, i.node_b.node_path}) for i in issues] == [(rule, paths)]


def test_a_tree_for_mainline_is_judged_in_full(tmp_path):
    result = report(tmp_path, NPU)
    assert result.unknown == 0 and len(result.issues) == 1


# iep@27960000 and vdpp@27961000 share a line in rk3576.dtsi of Rockchip's 6.1 kernel
IRQS = """interrupt-parent = <&gic>;
gic: interrupt-controller@fe600000 { compatible = "arm,gic-v3"; reg = <0xfe600000 0x10000>;
  interrupt-controller; #interrupt-cells = <3>; };
iep@27960000 { compatible = "%s"; reg = <0x27960000 0x100>; interrupts = <0 333 4>; };
serial@27961000 { compatible = "snps,dw-apb-uart"; reg = <0x27961000 0x100>; interrupts = <0 333 4>; };
"""


def test_shared_line_of_a_block_that_mainline_does_not_have(tmp_path):
    result = check_irq(load(tmp_path, IRQS % "rockchip,bsp-iep" + VENDOR))
    assert result.issues == [] and result.pass_result
    text = render_irq_text(result, use_color=False)
    assert "Shared by design  : 0" in text and "Shared, not judged: 1" in text and "iep@27960000" in text
    assert [line["judged"] for line in json.loads(render_irq_json(result))["shared_lines"]] == [False]


@pytest.mark.parametrize("body", [
    IRQS % "rockchip,bsp-iep",  # not a vendor tree
    IRQS % "snps,dw-apb-uart" + VENDOR
    + 'd@fd030000 { compatible = "rockchip,bsp-d"; reg = <0xfd030000 0x10000>; };',
])
def test_shared_line_that_is_judged(tmp_path, body):
    assert [i.rule_id for i in check_irq(load(tmp_path, body)).issues] == ["IRQ-C01"]


@pytest.mark.parametrize("flags, severity", [((2, 2), "WARNING"), ((4, 4), "CRITICAL"), ((8, 4), "CRITICAL")])
def test_only_chips_on_an_edge_triggered_pin_are_a_warning(tmp_path, flags, severity):
    chips = "".join(f'c@{i} {{ compatible = "x,c{i}"; reg = <{i}>; interrupt-parent = <&gpio>; '
                    f'interrupts = <7 {flag}>; }};' for i, flag in enumerate(flags, 1))
    result = check_irq(load(tmp_path, """gpio: gpio@1000 { reg = <0x1000 0x100>; gpio-controller;
        #gpio-cells = <2>; interrupt-controller; #interrupt-cells = <2>; };
        i2c@2000 { reg = <0x2000 0x100>; #address-cells = <1>; #size-cells = <0>; %s };""" % chips))
    assert [(i.rule_id, i.severity) for i in result.issues] == [("IRQ-C01", severity)]
    assert result.pass_result == (severity == "WARNING")
