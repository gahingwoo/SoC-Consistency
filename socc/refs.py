"""Find the node references inside property values.

In source DTS a reference is a label (``&cru``).  In a compiled DTB it is a
plain cell holding a phandle, so the property name has to say which cells are
references.  The names below are those that hold a reference in the mainline
boards of the supported SoCs (arch/arm64/boot/dts/{rockchip,allwinner,amlogic,
freescale,qcom}).
"""

from __future__ import annotations

import re
from typing import Iterator, List, NamedTuple, Optional, Tuple, Union

from socc.model import SoC, IRNode
from socc.model.soc import _flatten


class Ref(NamedTuple):
    """A reference; *path* is None if it points to no node."""

    path: Optional[str]
    text: str  # as written: "&label" or "0x1f"


Atom = Union[int, str, Ref]

# <&provider specifier...>: the provider's #*-cells gives the specifier size
_SPECIFIER = (
    (re.compile(r"(assigned-)?clocks|assigned-clock-parents"), "#clock-cells"),
    (re.compile(r"(.*-)?gpios?"), "#gpio-cells"),
    (re.compile(r"resets"), "#reset-cells"),
    (re.compile(r"power-domains"), "#power-domain-cells"),
    (re.compile(r"dmas"), "#dma-cells"),
    (re.compile(r"phys"), "#phy-cells"),
    (re.compile(r"pwms"), "#pwm-cells"),
    (re.compile(r"iommus|qcom,stream-id-range"), "#iommu-cells"),
    (re.compile(r"interrupts-extended"), "#interrupt-cells"),
    (re.compile(r"interconnects"), "#interconnect-cells"),
    (re.compile(r"io-channels"), "#io-channel-cells"),
    (re.compile(r"mboxes"), "#mbox-cells"),
    (re.compile(r"sound-dai"), "#sound-dai-cells"),
    (re.compile(r"thermal-sensors"), "#thermal-sensor-cells"),
    (re.compile(r"cooling-device"), "#cooling-cells"),
    (re.compile(r"hwlocks"), "#hwlock-cells"),
    (re.compile(r"nvmem-cells"), "#nvmem-cell-cells"),
    (re.compile(r"mux-controls"), "#mux-control-cells"),
    (re.compile(r"mux-states"), "#mux-state-cells"),
    (re.compile(r"access-controllers"), "#access-controller-cells"),
    (re.compile(r"qcom,freq-domain"), "#freq-domain-cells"),
    (re.compile(r"qcom,smem-states"), "#qcom,smem-state-cells"),
    (re.compile(r"trigger-sources"), "#gpio-cells"),  # rk3568-lincstation-e1.dts
)

# <&target N cells>: the size is part of the binding
_FIXED = {
    "allwinner,sram": 1, "fsl,blk-ctrl": 1, "fsl,mipi-phy-gpr": 1, "fsl,stop-mode": 2,
    "fsl,usbmisc": 1, "gpio-ranges": 3, "i2c-parent": 1, "intf_mode": 1,
    "qcom,4ln-config-sel": 2, "qcom,dload-mode": 1, "qcom,ext-regs": 2,
    "qcom,qaccept-regs": 3, "qcom,spare-regs": 1, "qcom,tcsr-reg": 1,
}

# <&target ...>
_PLAIN = re.compile(r"""
    .+-supply | pinctrl-\d+ | .*-?grf | .+-syscon | power-supplies | regulator-coupled-with
  | (simple-audio-card,)?(bitclock-master|frame-master|aux-devs) | audio-(asrc|aux-devs|codec|cpu)
  | affinity | allwinner,(codec-analog-controls|pipelines) | amlogic,(ao-secure|ao-sysctrl|canvas)
  | backlight | cpu | cpus | cpu-idle-states | dais | ddc-i2c-bus | devfreq-events
  | domain-idle-states | ethernet | extcon | fsl,ddrc | gpr | hdmi-phandle
  | i2c-bus | links | sfp | (spdif|ssi)-controller
  | interrupt-affinity | interrupt-parent | wakeup-parent | leds | lens-focus | mdio-parent-bus
  | memory-region | mmc-pwrseq | monitored-battery | next-level-cache | nvmem
  | operating-points-v2 | panel | peer-hub | phy | phy-handle | pm_qos | ports
  | qcom,(bcm-voters|gmu|ice|qmp|rpm-msg-ram|rproc|rx-device|saw-reg|tx-device) | regmap | remote-endpoint
  | required-opps | rockchip,(codec|cpu|pmu) | secure-monitor | shmem | slim-ifc-dev
  | snps,(axi-config|mtl-rx-config|mtl-tx-config) | sram | syscon | trip
""", re.VERBOSE)


def _size(node: IRNode, prop: str) -> int:
    value = _flatten(node.properties.get(prop, 0))
    return value[0] if value and type(value[0]) is int else 0


def specifier_cells(prop: str) -> Optional[str]:
    """The provider's property that gives the size of an entry of *prop*, e.g. "#clock-cells"."""
    return next((cells for pattern, cells in _SPECIFIER if pattern.fullmatch(prop)), None)


def _layout(soc: SoC, node: IRNode, prop: str) -> Optional[Tuple[int, Tuple[str, ...], int]]:
    """Return ``(cells before the phandle, target #cells properties, cells after)``."""
    if prop == "interrupt-map":
        return (_size(node, "#address-cells") + _size(node, "#interrupt-cells"),
                ("#address-cells", "#interrupt-cells"), 0)
    if prop == "iommu-map":  # <rid &iommu specifier length>
        return 1, ("#iommu-cells",), 1
    if prop == "msi-map":  # <rid &controller specifier length>
        return 1, ("#msi-cells",), 1
    if prop == "rockchip,pins":  # <bank pin function &config>
        return 3, (), 0
    if prop == "interrupts":  # GICv3 PPI partitions: <type number flags &partition>
        parent = soc.interrupt_parent(node)
        partitioned = parent is not None and any(
            child.name == "ppi-partitions" for child in parent.children)
        return (3, (), 0) if partitioned else None
    if prop == "qcom,halt-regs":  # one target, then 1, 3 or 4 offsets into it
        return 0, (), len(_flatten(node.properties[prop])) - 1
    if prop in _FIXED:
        return 0, (), _FIXED[prop]
    # a hog names pins of its parent bank: <pin flags>
    if prop == "gpios" and "gpio-hog" in node.properties:
        return None
    for pattern, cells in _SPECIFIER:
        if pattern.fullmatch(prop):
            return 0, (cells,), 0
    return (0, (), 0) if _PLAIN.fullmatch(prop) else None


def atoms(soc: SoC, node: IRNode, prop: str) -> List[Atom]:
    """Return the value of *prop* as a flat list with every reference resolved.

    A string that is the path of a node counts as a reference as well: dtc
    writes ``serial2 = &uart2`` in ``/aliases`` as a path.
    """
    cells = _flatten(node.properties[prop])
    out: List[Atom] = []
    symbolic = False
    for cell in cells:
        if isinstance(cell, str) and cell.startswith("&"):
            symbolic = True
            target = soc.resolve(cell)
            out.append(Ref(target.path if target else None, cell))
        elif isinstance(cell, str) and cell.startswith("/") and cell.split(":")[0] in soc.nodes:
            path, _, options = cell.partition(":")
            out.append(Ref(path, cell))
            if options:
                out.append(options)
        else:
            out.append(cell)
    if symbolic or not soc.phandles or not all(type(c) is int for c in cells):
        return out

    layout = _layout(soc, node, prop)
    if layout is None:
        return out
    before, target_cells, after = layout
    i = 0
    while i + before < len(cells):
        i += before
        phandle = cells[i]
        i += 1
        if phandle == 0:
            continue  # <0> is an empty entry
        target = soc.resolve(phandle)
        out[i - 1] = Ref(target.path if target else None, hex(phandle))
        if target is None:
            break  # specifier size unknown
        i += sum(_size(target, c) for c in target_cells) + after
    return out


def references(soc: SoC, node: IRNode) -> Iterator[Tuple[str, Ref]]:
    """Yield ``(property, reference)`` for every reference in *node*."""
    for prop in node.properties:
        for atom in atoms(soc, node, prop):
            if isinstance(atom, Ref):
                yield prop, atom
