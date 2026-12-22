"""SoC top-level model."""

from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple, Union

from .base import IRNode
from .clock import ClockTree
from .power import PowerTree
from .thermal import ThermalZone


def _flatten(value: Any) -> List[Any]:
    """Flatten a property value (scalar, list or list of lists)."""
    if not isinstance(value, (list, tuple)):
        return [value]
    cells: List[Any] = []
    for item in value:
        if isinstance(item, (list, tuple)):
            cells.extend(_flatten(item))
        else:
            cells.append(item)
    return cells


@dataclass
class SoC:
    """SoC abstract model combining power, clock, and device subsystems."""

    name: str  # SoC name (e.g., "rk3588")
    power_tree: PowerTree = field(default_factory=PowerTree)
    clock_tree: ClockTree = field(default_factory=ClockTree)
    devices: Dict[str, IRNode] = field(default_factory=dict)  # device name -> IRNode
    device_supplies: Dict[str, List[str]] = field(default_factory=dict)  # device -> supply list
    device_power_domains: Dict[str, List[str]] = field(default_factory=dict)  # device -> "controller:domain" list
    device_clocks: Dict[str, List[str]] = field(default_factory=dict)  # device -> clock list
    pinmux_config: Dict[str, str] = field(default_factory=dict)  # pin_name -> function (from DTS pinctrl)
    thermal_zones: Dict[str, ThermalZone] = field(default_factory=dict)  # zone name -> ThermalZone
    nodes: Dict[str, IRNode] = field(default_factory=dict)  # full path -> IRNode, every node in the tree
    labels: Dict[str, str] = field(default_factory=dict)  # DTS label -> full path
    is_overlay: bool = False  # /plugin/ source: labels of the base tree are unresolved here
    omitted_labels: List[str] = field(default_factory=list)  # of /omit-if-no-ref/ nodes nothing refers to
    phandles: Dict[int, str] = field(default_factory=dict)  # numeric phandle -> full path (decompiled DTB)
    # Set only if the check was told to go on without them, see socc.missing
    missing_refs: FrozenSet[str] = frozenset()  # "&label" that the source tree does not have
    missing_includes: Tuple[str, ...] = ()
    # Labels ("&vcc") and macros that properties use and nothing defines; dtc refuses them.
    # Empty for an overlay or a fragment, which may leave them to another file.
    undefined: Tuple[str, ...] = ()
    # A PCI host at the root whose only binding is "pci-host-ecam-generic" is made by a
    # hypervisor; its guest does not see the clocks, pads and rails of the board
    # (imx8mm-evk-inmate.dts for Jailhouse in NXP's kernel).
    is_guest: bool = False
    unknown_blocks: Optional[Tuple[str, ...]] = None  # see socc.rules._vendor_tree

    @property
    def is_partial(self) -> bool:
        """True if nodes may exist that are not in this tree: an overlay, a guest, or a
        board without one of its .dtsi files.  A missing header holds macros only."""
        return self.is_overlay or self.is_guest or any(not name.endswith(".h") for name in self.missing_includes)

    def may_be_elsewhere(self, ref: Union[str, int]) -> bool:
        """True if *ref*, which leads nowhere here, may lead to a node of the full tree."""
        return self.is_partial or ref in self.missing_refs

    def is_below_missing(self, node: IRNode) -> bool:
        """True if *node* is in the block of a label that the source tree lacks, so that
        properties of the nodes around it may be missing."""
        top = node
        while top.parent is not None:
            top = top.parent
        return f"&{top.name}" in self.missing_refs

    def resolve(self, ref: Union[str, int]) -> Optional[IRNode]:
        """Return the node a phandle cell points to, or None if it dangles.

        *ref* is a cell as parsed: ``"&label"``, ``"&{/path}"`` or, in a
        decompiled DTB, the numeric phandle.
        """
        if isinstance(ref, int):
            path = self.phandles.get(ref)
        elif ref.startswith("&{"):
            path = ref[2:-1]
        else:
            path = self.labels.get(ref.lstrip("&"))
        return self.nodes.get(path) if path else None

    def interrupt_parent(self, node: IRNode) -> Optional[IRNode]:
        """Find the interrupt controller of *node* as the DT specification does."""
        current: Optional[IRNode] = node
        while current is not None:
            if "interrupt-parent" in current.properties:
                return next((target for _, target, _ in self.phandle_args(
                    current.properties["interrupt-parent"], None)), None)
            current = current.parent
            if current is not None and "#interrupt-cells" in current.properties:
                return current
        return None

    def referenced_paths(self) -> Set[str]:
        """Paths of all nodes that some property refers to by label or path."""
        paths = set()
        for node in self.nodes.values():
            for value in node.properties.values():
                if value is True:
                    continue
                for cell in _flatten(value):
                    if isinstance(cell, str) and cell[:1] == "&":
                        target = self.resolve(cell)
                        if target is not None:
                            paths.add(target.path)
        return paths

    def is_built_on(self, vendor: str) -> bool:
        """True if the root ``compatible`` names a SoC of *vendor*."""
        root = self.nodes.get("/")
        compatible = _flatten(root.properties.get("compatible", [])) if root else []
        return any(str(c).startswith(f"{vendor},") for c in compatible)

    @staticmethod
    def ref_name(ref: Union[str, int], target: Optional[IRNode]) -> str:
        """Readable name of a reference: its label, else the target's node name."""
        if isinstance(ref, str) and not ref.startswith("&{"):
            return ref.lstrip("&")
        return target.name if target is not None else str(ref)

    def phandle_args(
        self, value: Any, cells_prop: Optional[str]
    ) -> Iterator[Tuple[Union[str, int], Optional[IRNode], List[int]]]:
        """Split a phandle list into ``(ref, target node, specifier cells)``.

        *cells_prop* names the target property holding the specifier size
        (e.g. ``#gpio-cells``); None means plain phandles.  When a reference
        dangles its specifier size is unknown, so cells up to the next
        symbolic reference are skipped (numeric phandles: parsing stops).
        """
        cells = _flatten(value)
        i = 0
        while i < len(cells):
            ref = cells[i]
            i += 1
            if ref == 0 or ref is True:
                # <0> is an empty entry; so is a property without a value, such as
                # sensor0_avdd-supply in Allwinner's sun55iw3p1.dtsi
                continue
            if isinstance(ref, int) and not self.phandles:
                continue  # source DTS: references are labels, this is a stray cell
            if not isinstance(ref, int) and not str(ref).startswith("&"):
                continue
            target = self.resolve(ref)
            if target is None:
                yield ref, None, []
                if isinstance(ref, int):
                    return
                while i < len(cells) and isinstance(cells[i], int):
                    i += 1
                continue
            count = 0
            if cells_prop is not None:
                raw = _flatten(target.properties.get(cells_prop, 0))
                count = raw[0] if raw and isinstance(raw[0], int) else 0
            yield ref, target, cells[i:i + count]
            i += count

    @staticmethod
    def is_enabled(node: IRNode) -> bool:
        """True if *node* and all its ancestors are enabled.

        An absent ``status`` means enabled; anything but "okay"/"ok" (also
        "fail-needs-probe") keeps the node and its children from probing.
        """
        current: Optional[IRNode] = node
        while current is not None:
            status = _flatten(current.properties.get("status", "okay"))
            if status and status[0] not in ("okay", "ok"):
                return False
            current = current.parent
        return True

    @classmethod
    def from_ir(cls, ir_root: IRNode, soc_name: str) -> "SoC":
        """Build a SoC model from an IR tree (framework method)."""
        soc = cls(name=soc_name)
        # traverse IR tree — Schema-driven implementation goes here
        return soc

    def validate(self) -> List[str]:
        """Validate basic model consistency and return a list of error strings."""
        errors = []

        # check power tree cycles
        cycles = self.power_tree.detect_cycles()
        if cycles:
            errors.append(f"Cycle detected in power tree: {cycles}")

        # check clock tree cycles
        clock_cycles = self.clock_tree.detect_cycles()
        if clock_cycles:
            errors.append(f"Cycle detected in clock tree: {clock_cycles}")

        # check that required resources exist
        for device_name, supplies in self.device_supplies.items():
            for supply in supplies:
                if supply not in self.power_tree.nodes:
                    errors.append(f"Device {device_name} requires power supply {supply!r} which does not exist")

        for device_name, clocks in self.device_clocks.items():
            for clock in clocks:
                if clock not in self.clock_tree.clocks:
                    errors.append(f"Device {device_name} requires clock {clock!r} which does not exist")

        return errors
