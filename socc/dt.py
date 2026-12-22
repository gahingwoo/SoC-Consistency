"""Device-tree lookups shared by the sim, audit and generate commands.

``SoC.devices`` is a filtered view whose parent links skip buses and power
nodes, so everything here works on the full tree in ``SoC.nodes``.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple

from socc.model import SoC, IRNode


class Interrupt(NamedTuple):
    controller: IRNode
    cells: List[int]


def flatten(value: Any) -> List[Any]:
    """All cells / strings of a property value; [] if it is absent."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [cell for item in value for cell in flatten(item)]
    return [value]


def compatibles(node: IRNode) -> List[str]:
    return [str(c) for c in flatten(node.properties.get("compatible")) if c]


def tree_node(model: SoC, node: IRNode) -> IRNode:
    """The full-tree counterpart of a node from ``model.devices``."""
    return model.nodes.get(node.path, node)


def devices(model: SoC, enabled: bool = True) -> Iterator[Tuple[str, IRNode]]:
    """Yield ``(key, node)`` of ``model.devices``, by default the enabled ones."""
    for key, node in model.devices.items():
        node = tree_node(model, node)
        if not enabled or model.is_enabled(node):
            yield key, node


def is_disabled(node: IRNode) -> bool:
    """True if *node* or an ancestor is switched off.

    Unlike ``not SoC.is_enabled()`` this leaves out status = "reserved", which
    the DT specification (2.3.4) uses for a working device owned by other
    software: lpass_aon in qcm6490-idp.dts, the power domain of lpass_audiocc.
    """
    current: Optional[IRNode] = node
    while current is not None:
        status = flatten(current.properties.get("status", "okay"))
        if status and status[0] not in ("okay", "ok", "reserved"):
            return True
        current = current.parent
    return False


def _count(node: IRNode, prop: str, default: int) -> int:
    value = flatten(node.properties.get(prop, default))
    return value[0] if value and type(value[0]) is int else default


def _number(cells: List[int]) -> int:
    value = 0
    for cell in cells:
        value = value << 32 | cell & 0xFFFFFFFF
    return value


def _to_cpu(address: int, bus: IRNode) -> Optional[int]:
    """Translate *address* on *bus* through every ``ranges`` up to the root."""
    while bus.parent is not None:
        if "ranges" not in bus.properties:
            return None
        ranges = bus.properties["ranges"]
        if ranges is not True:  # an empty ranges maps 1:1
            cells = flatten(ranges)
            if not all(type(c) is int for c in cells):
                return None
            child = _count(bus, "#address-cells", 2)
            parent = _count(bus.parent, "#address-cells", 2)
            step = child + parent + _count(bus, "#size-cells", 1)
            for i in range(0, len(cells) - step + 1, step):
                start = _number(cells[i:i + child])
                if start <= address < start + _number(cells[i + child + parent:i + step]):
                    address += _number(cells[i + child:i + child + parent]) - start
                    break
            else:
                return None
        bus = bus.parent
    return address


def regions(node: IRNode) -> List[Tuple[int, int]]:
    """``(CPU address, size)`` of each reg entry that the CPU can address.

    Empty for numbers that are not memory addresses: I2C and SPI devices
    (``#size-cells = <0>``), PCI functions, and children of a syscon or other
    block without ``ranges``, whose reg is an offset for the driver.
    """
    parent = node.parent
    cells = flatten(node.properties.get("reg"))
    if parent is None or not cells or not all(type(c) is int for c in cells):
        return []
    n_addr, n_size = _count(parent, "#address-cells", 2), _count(parent, "#size-cells", 1)
    if n_addr not in (1, 2) or n_size not in (1, 2):
        return []
    result = []
    for i in range(0, len(cells) - n_addr - n_size + 1, n_addr + n_size):
        address = _to_cpu(_number(cells[i:i + n_addr]), parent)
        if address is not None:
            result.append((address, _number(cells[i + n_addr:i + n_addr + n_size])))
    return result


def bus_address(node: IRNode) -> Optional[int]:
    """First reg cell of a device on a bus without sizes (I2C, SPI, MDIO)."""
    cells = flatten(node.properties.get("reg"))
    if node.parent is None or _count(node.parent, "#size-cells", 1) != 0:
        return None
    return cells[0] if cells and type(cells[0]) is int else None


def interrupts(model: SoC, node: IRNode) -> List[Interrupt]:
    """Interrupts of *node* with the controller each one goes to."""
    if "interrupts-extended" in node.properties:
        return [Interrupt(target, args) for _, target, args in model.phandle_args(
            node.properties["interrupts-extended"], "#interrupt-cells") if target is not None]
    if "interrupts" not in node.properties:
        return []
    controller = model.interrupt_parent(node)
    size = _count(controller, "#interrupt-cells", 0) if controller is not None else 0
    cells = flatten(node.properties["interrupts"])
    if controller is None or size < 1:
        return []
    return [Interrupt(controller, cells[i:i + size]) for i in range(0, len(cells), size)]


def is_gic(node: IRNode) -> bool:
    return any(c.startswith("arm,") and "gic" in c for c in compatibles(node))


def gic_number(irq: Interrupt) -> Optional[int]:
    """GIC interrupt ID (INTID), or None if *irq* goes to another controller.

    include/dt-bindings/interrupt-controller/arm-gic.h: GIC_SPI 0, GIC_PPI 1.
    PPIs start at INTID 16 and SPIs at 32 (Arm GIC architecture, IHI 0069).
    """
    cells = irq.cells
    if not is_gic(irq.controller) or len(cells) < 2 or type(cells[1]) is not int:
        return None
    return {0: 32, 1: 16}[cells[0]] + cells[1] if cells[0] in (0, 1) else None


def aliases(model: SoC) -> Dict[str, str]:
    """``/aliases``: name -> node path."""
    node = model.nodes.get("/aliases")
    result = {}
    for name, value in (node.properties.items() if node else ()):
        value = flatten(value)[0] if flatten(value) else None
        target = None
        if isinstance(value, str):
            target = model.resolve(value) if value.startswith("&") else model.nodes.get(value)
        if target is not None:
            result[name] = target.path
    return result


def alias_index(model: SoC, node: IRNode, stem: str) -> Optional[int]:
    """N of the alias ``<stem>N`` that points to *node*."""
    for name, path in aliases(model).items():
        if path == node.path and name.startswith(stem) and name[len(stem):].isdigit():
            return int(name[len(stem):])
    return None


def console(model: SoC) -> Tuple[Optional[IRNode], Optional[int]]:
    """Node and baud rate of ``/chosen/stdout-path``."""
    chosen = model.nodes.get("/chosen")
    value = flatten(chosen.properties.get("stdout-path")) if chosen else []
    if not value:
        return None, None
    # "serial2:1500000n8", "/soc/serial@...:115200n8" or &uart2
    name, _, options = str(value[0]).partition(":")
    node = (model.resolve(name) if name.startswith("&")
            else model.nodes.get(aliases(model).get(name, name)))
    digits = ""
    for char in options:
        if not char.isdigit():
            break
        digits += char
    return node, int(digits) if digits else None


def bus_of(node: IRNode) -> Optional[str]:
    """"i2c", "spi" or "mdio" if *node* is a device on such a bus.

    Decided by the name of the parent, which the DT specification (2.2.2)
    makes generic, and by ``#size-cells = <0>``, which those buses require.
    """
    parent = node.parent
    if parent is None or _count(parent, "#size-cells", 1) != 0 or "reg" not in node.properties:
        return None
    base = parent.name.split("@")[0]
    for bus in ("i2c", "spi", "mdio"):
        if base == bus or base.startswith(bus + "-") or base.endswith("-" + bus):
            return bus
    if bus_of(parent) == "i2c" and base.startswith("i2c"):
        return "i2c"
    return None


def labels_of(model: SoC, node: IRNode) -> List[str]:
    return [label for label, path in model.labels.items() if path == node.path]


# ── Regulators ───────────────────────────────────────────────────────────────


def regulator_node(model: SoC, name: str) -> Optional[IRNode]:
    reg = model.power_tree.nodes.get(name)
    return model.nodes.get(reg.path) if reg is not None and reg.path else None


def voltage_range(model: SoC, name: str) -> Tuple[Optional[float], Optional[float]]:
    """(min, max) in volts; None for a limit the tree does not state.

    The mapper fills ``Regulator.voltage_*`` with 3.3 V when a property is
    missing, e.g. for vdd2_ddr_s3 in rk3588-rock-5b.dts.
    """
    reg = model.power_tree.nodes[name]
    node = regulator_node(model, name)
    if node is None:  # model built by hand
        return reg.voltage_min, reg.voltage_max
    return (reg.voltage_min if "regulator-min-microvolt" in node.properties else None,
            reg.voltage_max if "regulator-max-microvolt" in node.properties else None)


def voltage_text(model: SoC, name: str, digits: int = 3) -> str:
    low, high = voltage_range(model, name)
    if low is None and high is None:
        return "not stated"
    if low is None or high is None:
        return f"max {high:.{digits}f} V" if low is None else f"min {low:.{digits}f} V"
    return f"{high:.{digits}f} V" if low == high else f"{low:.{digits}f}–{high:.{digits}f} V"


def enable_delay_us(model: SoC, name: str) -> int:
    """Time the kernel waits after enabling the regulator; 0 if none is stated.

    regulator.yaml: regulator-enable-ramp-delay is a time in us, whereas
    regulator-ramp-delay is a slope in uV/us for later voltage changes.
    fixed-regulator.yaml: startup-delay-us.
    """
    node = regulator_node(model, name)
    if node is None:
        return model.power_tree.nodes[name].startup_delay_us
    return sum(_count(node, prop, 0)
               for prop in ("regulator-enable-ramp-delay", "startup-delay-us"))


def off_in_suspend(model: SoC, name: str) -> bool:
    """True if the tree turns the regulator off in suspend-to-RAM."""
    node = regulator_node(model, name)
    return node is not None and any(
        child.name == "regulator-state-mem"
        and "regulator-off-in-suspend" in child.properties for child in node.children)


def failed_rails(model: SoC, start: List[str]) -> Tuple[List[str], Dict[str, List[str]]]:
    """Rails that go down with *start*, and PMICs that lose only some inputs.

    A rail follows its vin-supply.  The outputs of a PMIC follow the
    ``*-supply`` properties of the PMIC node (rk806 in rk3588-rock-5b-5bp-5t.dtsi:
    vcc1-supply ... vcca-supply); which input feeds which output is not in the
    tree, so the outputs count as failed only when every input is gone.  The
    second result maps the path of the other PMICs to the inputs they lose.
    """
    rails = model.power_tree.nodes
    children: Dict[str, List[str]] = {}
    pmics: Dict[str, List[str]] = {}  # path of the PMIC -> its outputs
    for name, reg in rails.items():
        if reg.parent:
            children.setdefault(reg.parent, []).append(name)
        node = regulator_node(model, name)
        node = node.parent if node is not None and "vin-supply" not in node.properties else None
        while node is not None and not any(p.endswith("-supply") for p in node.properties):
            node = node.parent
        if node is not None:
            pmics.setdefault(node.path, []).append(name)
    for parent, names in model.power_tree.edges.items():
        children.setdefault(parent, []).extend(names)

    inputs: Dict[str, Dict[str, str]] = {}  # path of the PMIC -> input -> rail
    for path in pmics:
        for prop, value in model.nodes[path].properties.items():
            if not prop.endswith("-supply"):
                continue
            for _, target, _ in model.phandle_args(value, None):
                rail = next((n for n, r in rails.items()
                             if target is not None and r.path == target.path), None)
                if rail is not None and rail not in pmics[path]:
                    inputs.setdefault(path, {})[prop] = rail

    failed: List[str] = []
    queue = list(start)
    while queue:
        rail = queue.pop(0)
        if rail in failed or rail not in rails:
            continue
        failed.append(rail)
        queue.extend(children.get(rail, []))
        for path, feeds in inputs.items():
            if feeds and all(r in failed for r in feeds.values()):
                queue.extend(pmics[path])
    partial = {path: lost for path, feeds in inputs.items()
               for lost in [[p for p, r in feeds.items() if r in failed]]
               if lost and len(lost) < len(feeds)}
    return failed, partial
