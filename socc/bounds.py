"""
Physical Hardware Bounds Auditor
=================================

Detects copy-paste "array out-of-bounds" errors in DTS files where a
property references a hardware resource with an index that the controller does
not have:
  - ``gpios = <&gpio1 35 0>``   the bank has 32 pins
  - ``dmas = <&dmac0 48>``      the controller has 32 request lines
  - ``pwms = <&pwm1 3 ...>``    the PWM node has one output

The number of lines comes from the controller node (``gpio-ranges``,
``ngpios``, ``dma-requests``) or from the sources named next to each table
below.  A controller whose size is not known is counted as "not checked".

Rule IDs
---------
  BND-001  GPIO pin index out of range
  BND-002  DMA request line out of range
  BND-003  PWM channel index out of range

CLI:
  socc analyze bounds board.dts
  socc analyze bounds board.dts --soc rk3588
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from socc.model import SoC, IRNode
from socc.model.soc import _flatten


# ── Number of lines per controller ────────────────────────────────────────────

# Every GPIO bank of rk3588-base.dtsi and rk3576.dtsi has
# ``gpio-ranges = <&pinctrl N 0 32>``.  PL330_MAX_PERI is 32 in
# drivers/dma/pl330.c.  Also the limits for hand-built models without a tree.
_BANK_PINS = 32
_PL330_LINES = 32
_PWM_CHANNELS = 16  # hand-built models only

# tegra186_gpio_of_xlate() in drivers/gpio/gpio-tegra186.c: a specifier is
# port * 8 + pin, while gpio-ranges counts the pins that exist
# (tegra194-p2888.dtsi, key-power: <&gpio_aon TEGRA194_AON_GPIO(EE, 4) ..>)
_TEGRA_GPIO = re.compile(r"nvidia,tegra(186|194|234|264)-gpio")

# .ngpios of the drivers that have a line or two more than gpio-ranges in the dtsi.
# The last one is the UFS reset, which boards use like a GPIO.
_GPIO_LINES = {
    "qcom,eliza-tlmm": 186,      # pinctrl-eliza.c, eliza.dtsi; two such lines
    "qcom,glymur-tlmm": 251,     # pinctrl-glymur.c, glymur.dtsi; two such lines
    "qcom,nord-tlmm": 182,       # pinctrl-nord.c, nord.dtsi
    "qcom,shikra-tlmm": 166,     # pinctrl-shikra.c, shikra.dtsi
    "qcom,sc7280-pinctrl": 176,  # drivers/pinctrl/qcom/pinctrl-sc7280.c, kodiak.dtsi
    "qcom,sa8775p-tlmm": 150,    # drivers/pinctrl/qcom/pinctrl-sa8775p.c, lemans.dtsi
}

# Number of PWM channels the mainline driver registers
_PWM_NODE_CHANNELS = {
    "fsl,imx27-pwm": 1,           # drivers/pwm/pwm-imx27.c: devm_pwmchip_alloc(.., 1, ..)
    "amlogic,meson-gxbb-pwm-v2": 2,  # drivers/pwm/pwm-meson.c: MESON_NUM_PWMS
    "amlogic,meson-g12-pwm-v2": 2,
    "allwinner,sun8i-h3-pwm": 1,  # drivers/pwm/pwm-sun4i.c: npwm
    "allwinner,sun50i-a64-pwm": 1,
    "allwinner,sun50i-h6-pwm": 2,
}


def _compatibles(node: IRNode) -> List[str]:
    return [str(c) for c in _flatten(node.properties.get("compatible", []))]


def _number(node: IRNode, prop: str) -> Optional[int]:
    cells = _flatten(node.properties.get(prop))
    return cells[0] if type(cells[0]) is int else None


def _gpio_line(soc: SoC, bank: IRNode, args: List[int]) -> Optional[Tuple[str, int, range]]:
    """Return ``(name suffix, pin, valid pins)``, or None if they are not known."""
    if len(args) == 3:
        if not any(c.startswith("allwinner,") for c in _compatibles(bank)):
            return None  # "gpio-delay" in imx8mm-tqma8mqml-mba8mx-lvds-*.dtso: <pin on off>
        return _allwinner_line(soc, bank, args[0], args[1])
    if not args:
        return None
    if any(_TEGRA_GPIO.match(c) for c in _compatibles(bank)):
        return None
    count = next((_GPIO_LINES[c] for c in _compatibles(bank) if c in _GPIO_LINES),
                 _number(bank, "ngpios"))
    if count is None:
        count = _number(bank, "ti,ngpio")  # k3-am62-main.dtsi, main_gpio0
    if count is None:
        # <&pinctrl first-gpio first-pin count>; count is 0 for a named group
        cells = _flatten(bank.properties.get("gpio-ranges", []))
        spans = [cells[i:i + 4] for i in range(0, len(cells), 4)]
        if spans and all(len(s) == 4 and type(s[3]) is int and s[3] for s in spans):
            count = max(s[1] + s[3] for s in spans)
        elif any(c.startswith("rockchip,") for c in _compatibles(bank)):
            count = _BANK_PINS  # rk3308.dtsi and rk3328.dtsi have no gpio-ranges
    if count is None:
        return None
    # drivers/pinctrl/qcom/pinctrl-spmi-gpio.c: PMIC_GPIO_PHYSICAL_OFFSET is 1
    first = 1 if "qcom,spmi-gpio" in _compatibles(bank) else 0
    return "", args[0], range(first, first + count)


def _allwinner_line(soc: SoC, controller: IRNode, bank: int, pin: int
                    ) -> Optional[Tuple[str, int, range]]:
    """Pads per bank, generated from drivers/pinctrl/sunxi/pinctrl-*.c."""
    from socc.rules._mainline import mainline_data

    # The first bank of the "R" controller is PL: pin_base = PL_BASE in
    # drivers/pinctrl/sunxi/pinctrl-sun50i-a64-r.c.
    first = "L" if any("-r-pinctrl" in c for c in _compatibles(controller)) else "A"
    letter = chr(ord(first) + bank)
    banks = [b for b in mainline_data(soc.name).get("gpio_banks") or []
             if (str(b["bank"]) >= "L") == (first == "L")]
    if not banks:
        return None
    pins = next((b["pins"] for b in banks if str(b["bank"]) == letter), 0)
    return f" bank P{letter}" if bank < 26 else f" bank {bank}", pin, range(pins)


def _dma_lines(controller: IRNode) -> Optional[range]:
    if "arm,pl330" in _compatibles(controller):
        return range(_PL330_LINES)
    lines = _number(controller, "dma-requests")
    if lines is None:
        return None
    # drivers/dma/sun6i-dma.c takes dma-requests as the highest line number
    allwinner = any(c.startswith("allwinner,") for c in _compatibles(controller))
    return range(lines + allwinner)


def _pwm_channels(controller: IRNode) -> Optional[range]:
    if _is_single_pwm(controller):
        return range(1)
    return next((range(_PWM_NODE_CHANNELS[c]) for c in _compatibles(controller)
                 if c in _PWM_NODE_CHANNELS), None)


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class BoundsIssue:
    severity:    str   # "FATAL" | "ERROR" | "WARNING"
    rule_id:     str   # "BND-001" …
    node_path:   str
    node_name:   str
    prop_name:   str
    prop_value:  str   # human-readable raw value
    resource:    str   # e.g. "gpio1", "dmac0"
    index_used:  int
    index_max:   int   # max VALID index (0-based)
    description: str
    suggestion:  str


@dataclass
class BoundsReport:
    issues:       List[BoundsIssue] = field(default_factory=list)
    checked_props: int = 0  # GPIO, DMA and PWM specifiers compared with a limit
    unchecked: Dict[str, int] = field(default_factory=dict)  # controller -> specifiers

    @property
    def pass_result(self) -> bool:
        return all(i.severity != "FATAL" for i in self.issues)

    @property
    def fatal_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "FATAL")


# ── Property parsers ──────────────────────────────────────────────────────────

def _iter_prop_entries(prop_val: Any, stride: Optional[int] = None) -> List[list]:
    """Split a phandle-style property into individual entries.

    Multi-entry properties (``<&a 1 0>, <&b 2 0>``) parse as list-of-lists:
    each sub-list is one entry.  Flat lists longer than *stride* are chunked
    by *stride* when every chunk looks like ``[&ctrl, idx, ...]``; otherwise
    the whole list is treated as a single entry (old behaviour).
    """
    if not isinstance(prop_val, list):
        return []
    if prop_val and all(isinstance(x, list) for x in prop_val):
        return list(prop_val)
    if stride and len(prop_val) > stride:
        chunks = [prop_val[i:i + stride] for i in range(0, len(prop_val), stride)]
        if all(len(c) >= 2 and isinstance(c[0], str) for c in chunks):
            return chunks
    return [prop_val]


def _gpio_interrupts(soc: SoC, node: IRNode) -> List[Tuple[str, str, int]]:
    """GPIO lines *node* uses as interrupts or hogs: (prop, bank, pin).

    Rockchip banks are interrupt controllers with <pin flags> specifiers
    (rk3588-base.dtsi, gpio0: ``#interrupt-cells = <2>``); a ``gpio-hog`` child
    names pins of its parent bank as <pin flags>.
    """
    found = []
    if "interrupts-extended" in node.properties:
        value = node.properties["interrupts-extended"]
        for ref, target, args in soc.phandle_args(value, "#interrupt-cells"):
            if (target is not None and args and type(args[0]) is int
                    and _is_rockchip_bank(target)):
                found.append(("interrupts-extended", soc.ref_name(ref, target), args[0]))
    elif "interrupts" in node.properties:
        bank = soc.interrupt_parent(node)
        if bank is not None and _is_rockchip_bank(bank):
            value = node.properties["interrupts"]
            found += [("interrupts", bank.name, pin)
                      for pin in _flatten(value)[0::2] if type(pin) is int]
    if "gpio-hog" in node.properties and node.parent is not None \
            and _is_rockchip_bank(node.parent):
        value = node.properties.get("gpios", [])
        found += [("gpios", node.parent.name, pin)
                  for pin in _flatten(value)[0::2] if type(pin) is int]
    return found


def _is_rockchip_bank(node: IRNode) -> bool:
    return "rockchip,gpio-bank" in _compatibles(node)


def _is_bus_client(node: IRNode) -> bool:
    """True for chips on an I2C or SPI bus.

    Expanders and fan controllers have their own channel counts, unrelated to
    the SoC limits used here (rk3568-radxa-cm3j-rpi-cm4.dts: ``emc2301``).
    """
    return node.parent is not None and node.parent.name.split("@")[0] in ("i2c", "spi")


def _is_single_pwm(node: IRNode) -> bool:
    """Rockchip describes every PWM output as its own node (rk3588-base.dtsi,
    rk3576.dtsi), so the only valid channel index is 0."""
    return any(c.startswith("rockchip,") and c.endswith("-pwm") for c in _compatibles(node))


def _parse_entry(entry: Any) -> Optional[Tuple[str, int]]:
    """Return (controller label, index) of ``[&label, index, ...]``, or None."""
    if not isinstance(entry, list) or len(entry) < 2:
        return None
    try:
        return str(entry[0]).lstrip("&"), int(entry[1])
    except (TypeError, ValueError):
        return None


# ── Node auditor ──────────────────────────────────────────────────────────────

_RULES = {
    "gpio": ("BND-001", "Pin index",
             "Check the physical schematic: {0} only has {1} pins (indices {2})"),
    "dma": ("BND-002", "DMA channel", "{0} provides {1} channels; use a channel index {2}"),
    "pwm": ("BND-003", "PWM channel", "PWM block {0} has {1} channels; valid indices are {2}"),
}


def _issue(kind: str, node: IRNode, prop: str, resource: str,
           index: int, lines: range) -> BoundsIssue:
    rule_id, what, advice = _RULES[kind]
    valid = f"{lines[0]}–{lines[-1]}" if lines else "none"
    return BoundsIssue(
        severity="FATAL",
        rule_id=rule_id,
        node_path=node.path,
        node_name=node.name,
        prop_name=prop,
        prop_value=str(node.properties[prop]),
        resource=resource,
        index_used=index,
        index_max=lines.stop - 1,
        description=f"{what} {index} is out of range for {resource} (valid: {valid})",
        suggestion=(advice.format(resource, len(lines), valid) if lines else
                    f"There is no {resource}; compare the specifier with the schematic"),
    )


def _is_gpio_prop(prop: str) -> bool:
    return prop in ("gpio", "gpios") or prop.endswith(("-gpio", "-gpios"))


def _audit_node(node: IRNode, soc: SoC, report: BoundsReport) -> None:
    def compare(kind: str, prop: str, resource: str, index: int, lines: Optional[range]) -> None:
        if lines is None:
            report.unchecked[resource] = report.unchecked.get(resource, 0) + 1
            return
        report.checked_props += 1
        if index not in lines:
            report.issues.append(_issue(kind, node, prop, resource, index, lines))

    for prop, value in node.properties.items():
        kind = "gpio" if _is_gpio_prop(prop) else {"dmas": "dma", "pwms": "pwm"}.get(prop)
        if kind is None:
            continue
        if not soc.nodes:  # hand-built model
            for entry in _iter_prop_entries(value, 3 if kind == "gpio" else None):
                parsed = _parse_entry(entry)
                if parsed:
                    compare(kind, prop, parsed[0], parsed[1],
                            range({"gpio": _BANK_PINS, "dma": _PL330_LINES,
                                   "pwm": _PWM_CHANNELS}[kind]))
            continue
        for ref, target, args in soc.phandle_args(value, f"#{kind}-cells"):
            if target is None or not args:
                continue
            resource, index = soc.ref_name(ref, target), args[0]
            if _is_bus_client(target):
                compare(kind, prop, resource, index, None)
            elif kind == "gpio":
                line = _gpio_line(soc, target, args)
                if line is None:
                    compare(kind, prop, resource, index, None)
                else:
                    compare(kind, prop, resource + line[0], line[1], line[2])
            else:
                compare(kind, prop, resource, index,
                        _dma_lines(target) if kind == "dma" else _pwm_channels(target))

    for prop, bank, pin in _gpio_interrupts(soc, node) if soc.nodes else []:
        compare("gpio", prop, bank, pin, range(_BANK_PINS))


# ── Main entry point ──────────────────────────────────────────────────────────

def check_bounds(soc: SoC) -> BoundsReport:
    """Run physical-bounds audit on the SoC model."""
    report = BoundsReport()
    for node in (soc.nodes or soc.devices).values():
        if soc.is_enabled(node):  # a disabled node requests nothing
            _audit_node(node, soc, report)
    return report


# ── Renderer ──────────────────────────────────────────────────────────────────

_COLOR = {
    "FATAL": "\033[1;31m", "ERROR": "\033[33m", "WARNING": "\033[33m",
    "OK":    "\033[1;32m", "BOLD":  "\033[1m",   "RESET":   "\033[0m",
    "DIM":   "\033[2m",    "CYAN":  "\033[1;36m",
}


def render_bounds_text(report: BoundsReport, use_color: bool = True) -> str:
    C = _COLOR if use_color else {k: "" for k in _COLOR}
    lines: List[str] = []
    banner = "SOCC PHYSICAL BOUNDS AUDITOR"
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    lines.append(f"{C['BOLD']}{banner}{C['RESET']}")
    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    lines.append(f"  GPIO/DMA/PWM lines checked : {report.checked_props}")
    if report.unchecked:
        lines.append(f"  Not checked, size of the controller unknown : "
                     f"{sum(report.unchecked.values())} "
                     f"({', '.join(sorted(report.unchecked))})")
    lines.append(f"  Violations found : "
                 f"{C['FATAL'] if report.fatal_count else C['OK']}"
                 f"{len(report.issues)}{C['RESET']}")
    lines.append("")

    if not report.issues:
        if report.checked_props:
            lines.append(f"{C['OK']}[✓] No bounds violations found.{C['RESET']}")
        else:
            lines.append("No GPIO, DMA or PWM line could be checked.")
    else:
        for issue in sorted(report.issues, key=lambda i: i.node_path):
            sc = C.get(issue.severity, C["BOLD"])
            lines.append(
                f"{sc}[{issue.severity}] {issue.rule_id}{C['RESET']}  "
                f"{C['DIM']}{issue.node_path}{C['RESET']}"
            )
            lines.append(f"    Property  : {issue.prop_name} = {issue.prop_value}")
            lines.append(f"    🔥 {issue.description}")
            lines.append(
                f"    {C['DIM']}💡 {issue.suggestion}{C['RESET']}"
            )
            lines.append("")

    lines.append(f"{C['BOLD']}{'─' * 60}{C['RESET']}")
    return "\n".join(lines)


def render_bounds_json(report: BoundsReport) -> str:
    return json.dumps({
        "checked_props": report.checked_props,
        "unchecked":     report.unchecked,
        "pass_result":   report.pass_result,
        "fatal_count":   report.fatal_count,
        "issues": [
            {
                "severity":   i.severity,
                "rule_id":    i.rule_id,
                "node_path":  i.node_path,
                "prop_name":  i.prop_name,
                "resource":   i.resource,
                "index_used": i.index_used,
                "index_max":  i.index_max,
                "description": i.description,
                "suggestion":  i.suggestion,
            }
            for i in report.issues
        ],
    }, indent=2)
