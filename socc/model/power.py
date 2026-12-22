"""Power tree model."""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple


@dataclass
class Regulator:
    """A voltage regulator node."""

    name: str  # regulator name (e.g., "vdd_cpu")
    type: str  # "fixed", "dcdc", "ldo", or "switch"
    voltage_min: Optional[float]  # minimum voltage in V; None if the DTS does not say
    voltage_max: Optional[float]  # maximum voltage in V; None if the DTS does not say
    consumers: List[str] = field(default_factory=list)  # consumer phandle list
    parent: Optional[str] = None  # parent regulator name
    always_on: bool = False  # regulator-always-on from DTS
    boot_on: bool = False  # regulator-boot-on from DTS
    startup_delay_us: int = 0  # time from enabling to the target voltage (µs)
    ramp_delay_us: int = 0  # extra ramp time (µs); not from DTS, see the mapper
    max_current_ma: int = 0  # max output current from YAML spec (mA); 0 = unspecified
    sequence_order: int = 999  # lower = powered on earlier (derived from tree depth)
    path: str = ""  # device tree path; empty for hand-built models

    @property
    def voltage_mid(self) -> Optional[float]:
        """Middle of the voltage range in V, None if a limit is unknown."""
        if self.voltage_min is None or self.voltage_max is None:
            return None
        return (self.voltage_min + self.voltage_max) / 2

    def voltage_text(self, digits: int = 1) -> str:
        """The voltage range for display, e.g. ``3.3V``, ``0.8–0.9V`` or ``?V``."""
        low, high = ("?" if v is None else f"{v:.{digits}f}"
                     for v in (self.voltage_min, self.voltage_max))
        return f"{low}V" if low == high else f"{low}–{high}V"


class PowerTree:
    """Power tree (directed graph)."""

    def __init__(self):
        self.nodes: Dict[str, Regulator] = {}
        self.edges: Dict[str, List[str]] = {}  # parent -> children
        self.reverse_edges: Dict[str, List[str]] = {}  # child -> parents
        self.root_nodes: List[str] = []  # regulators with no parent
        # Regulators that name themselves as input.  Not in `edges`, so that
        # code which walks the tree always comes to an end.
        self.self_supplied: List[str] = []

    def add_regulator(self, regulator: Regulator) -> None:
        """Add a regulator node."""
        if regulator.name in self.nodes:
            raise ValueError(f"Regulator {regulator.name} already exists")
        self.nodes[regulator.name] = regulator
        self.edges[regulator.name] = []
        self.reverse_edges[regulator.name] = []

    def add_edge(self, parent: str, child: str) -> None:
        """Add a supply edge: parent powers child."""
        if parent not in self.nodes or child not in self.nodes:
            raise ValueError(f"Node not found: {parent} or {child}")
        # A regulator has few inputs, but one input can feed thousands
        if parent not in self.reverse_edges[child]:
            self.edges[parent].append(child)
            self.reverse_edges[child].append(parent)

    def find_supply_chain(self, device_name: str) -> List[str]:
        """Return the full supply chain from device up to the root regulator."""
        if device_name not in self.nodes:
            return [device_name]  # node not in tree

        chain = [device_name]
        seen = {device_name}
        current = device_name

        while True:
            parents = self.reverse_edges.get(current, [])
            if not parents:
                break  # reached root
            # take first parent (DAG may have multiple)
            current = parents[0]
            if current in seen:
                # cycle detected, abort
                chain.append(f"<cycle: {current}>")
                break
            seen.add(current)
            chain.append(current)

        return chain

    def detect_cycles(self) -> List[List[str]]:
        """Detect cycles in the power tree and return all cycle paths."""
        cycles: List[List[str]] = [[name, name] for name in self.self_supplied]
        visited: Set[str] = set()
        for start in self.nodes:
            if start in visited:
                continue
            visited.add(start)
            path = [start]
            position = {start: 0}  # name -> index in path
            pending = [iter(self.edges.get(start, []))]
            while pending:  # a loop, as a chain can be longer than the call stack
                child = next(pending[-1], None)
                if child is None:
                    pending.pop()
                    del position[path.pop()]
                elif child in position:
                    cycles.append(path[position[child]:] + [child])
                elif child not in visited:
                    visited.add(child)
                    position[child] = len(path)
                    path.append(child)
                    pending.append(iter(self.edges.get(child, [])))

        return cycles

    def has_voltage_conflict(self, node1: str, node2: str) -> bool:
        """Return True if the voltage ranges of two regulators overlap."""
        if node1 not in self.nodes or node2 not in self.nodes:
            return False

        reg1 = self.nodes[node1]
        reg2 = self.nodes[node2]

        if None in (reg1.voltage_mid, reg2.voltage_mid):
            return False

        # check if voltage ranges overlap
        voltage_overlap = not (reg1.voltage_max < reg2.voltage_min or 
                              reg2.voltage_max < reg1.voltage_min)
        return voltage_overlap

    def is_orphaned(self, node_name: str) -> bool:
        """Return True if the regulator has no consumers and no children."""
        if node_name not in self.nodes:
            return False
        reg = self.nodes[node_name]
        # orphaned: no consumers and no children
        has_consumers = len(reg.consumers) > 0
        has_children = len(self.edges.get(node_name, [])) > 0
        return not (has_consumers or has_children)

    def get_all_orphaned(self) -> List[str]:
        """Return names of all orphaned regulators."""
        return [name for name in self.nodes if self.is_orphaned(name)]
