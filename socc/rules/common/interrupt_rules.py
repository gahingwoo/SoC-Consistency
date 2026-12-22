"""Common interrupt rules (IRQ, FIQ, etc.).

Constraint-metadata driven and SoC-agnostic; fires only when the caller
supplies ``interrupt_allocation`` / ``interrupt_priority`` keys.
"""

from typing import List, Dict, Set
from socc.model import SoC, IRNode
from socc.model.soc import _flatten
from socc.rules.base import BaseRule, Violation, CheckContext, iter_compatibles


class IRQ501DuplicateInterrupt(BaseRule):
    """IRQ-501: Duplicate Interrupt"""

    code = "IRQ-501"
    name = "Duplicate Interrupt"
    description = "An interrupt number must not be assigned to more than one device."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check for duplicate IRQ number assignments.

        Constraint format:
        {
            "interrupt_allocation": {
                "uart0": {"irq": 32, "type": "level"},
                "uart1": {"irq": 33, "type": "level"},
                "spi0": {"irq": 40, "type": "edge"}
            }
        }
        """
        violations: List[Violation] = []
        
        if model.is_built_on("rockchip"):
            violations.extend(self._check_tree(model))

        constraints = context.metadata.get("constraints", {})
        if "interrupt_allocation" not in constraints:
            return violations
        
        irq_alloc = constraints["interrupt_allocation"]
        
        # count devices per IRQ number
        irq_usage: Dict[int, List[str]] = {}
        
        for dev_name, config in irq_alloc.items():
            irq_num = config.get("irq", -1)
            if irq_num >= 0:
                if irq_num not in irq_usage:
                    irq_usage[irq_num] = []
                irq_usage[irq_num].append(dev_name)
        
        # find IRQs with multiple assignees
        for irq_num, devices in irq_usage.items():
            if len(devices) > 1:
                violations.append(
                    self._create_violation(
                        message=f"IRQ{irq_num} is assigned to multiple devices: {', '.join(devices)}.",
                        impact="Interrupt controller cannot distinguish sources; IRQs are lost or mishandled.",
                        suggestion=f"Assign a unique IRQ number to each device; do not reuse IRQ{irq_num}.",
                        location=f"/interrupt/{irq_num}",
                        affected_nodes=[f"IRQ{irq_num}"] + devices,
                    )
                )
        
        return violations


    def _check_tree(self, model: SoC) -> List[Violation]:
        """Report GIC SPIs requested by two unrelated enabled devices.

        Basis: on all mainline rk*.dts boards the only shared SPIs are an IOMMU
        with the device it serves (rk3588-base.dtsi, rga and its iommu) and a
        PCIe port with its legacy-interrupt-controller.
        """
        users: Dict[int, List] = {}
        for node in model.nodes.values():
            if "interrupts" not in node.properties or not model.is_enabled(node):
                continue
            gic = model.interrupt_parent(node)
            if gic is None or "arm,gic" not in " ".join(iter_compatibles(gic)):
                continue
            count = _flatten(gic.properties.get("#interrupt-cells", 0))[0]
            cells = _flatten(node.properties["interrupts"])
            if type(count) is not int or count < 3:
                continue
            for i in range(0, len(cells) - count + 1, count):
                if cells[i] == 0 and type(cells[i + 1]) is int:  # GIC_SPI
                    line = users.setdefault(cells[i + 1], [])
                    if node not in line:
                        line.append(node)
        violations: List[Violation] = []
        for number, nodes in users.items():
            strangers = [
                (a, b) for i, a in enumerate(nodes) for b in nodes[i + 1:]
                if not _share_by_design(model, a, b)
            ]
            if strangers:
                names = sorted({n.name for pair in strangers for n in pair})
                violations.append(self._create_violation(
                    message=f"GIC SPI {number} is requested by unrelated enabled devices: {', '.join(names)}.",
                    impact="One device gets the interrupts of the other, or its request fails.",
                    suggestion="Correct interrupts of the device that uses the wrong line.",
                    location=strangers[0][1].path,
                    affected_nodes=names,
                ))
        return violations


def _is_just_above(device: IRNode, iommu: IRNode) -> bool:
    """rga@fdb60000 / iommu@fdb60f00: an IOMMU sits in its device's block."""
    try:
        low, high = (int(n.name.partition("@")[2], 16) for n in (device, iommu))
    except ValueError:
        return False
    return device.parent is iommu.parent and 0 < high - low < 0x10000


def _share_by_design(model: SoC, a: IRNode, b: IRNode) -> bool:
    if a.parent is b or b.parent is a:
        return True
    for device, iommu in ((a, b), (b, a)):
        if "#iommu-cells" in iommu.properties and _is_just_above(device, iommu):
            return True  # its own IOMMU, even if `iommus` is missing (DMA-001)
        for _, target, _ in model.phandle_args(
            device.properties.get("iommus", []), "#iommu-cells"
        ):
            if target is iommu:
                return True
    return False


class IRQ502InterruptPriorityConflict(BaseRule):
    """IRQ-502: Interrupt Priority Conflict"""

    code = "IRQ-502"
    name = "Priority Conflict"
    description = "Interrupt priorities must be correctly assigned."
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check interrupt priority assignments.

        Constraint format:
        {
            "interrupt_priority": {
                "timer": {"irq": 27, "priority": 0},      # highest priority
                "uart0": {"irq": 32, "priority": 4},
                "spi0": {"irq": 40, "priority": 8},
                "gpio": {"irq": 48, "priority": 15}       # lowest priority
            },
            "priority_constraints": {
                "min_priority": 0,
                "max_priority": 15,
                "critical_priority": 2
            }
        }
        """
        violations: List[Violation] = []
        
        constraints = context.metadata.get("constraints", {})
        irq_priority = constraints.get("interrupt_priority", {})
        priority_spec = constraints.get("priority_constraints", {})
        
        if not irq_priority:
            return violations
        
        min_p = priority_spec.get("min_priority", 0)
        max_p = priority_spec.get("max_priority", 15)
        critical_p = priority_spec.get("critical_priority", 2)
        
        # map priority -> device names
        priority_dist: Dict[int, List[str]] = {}
        
        for dev_name, config in irq_priority.items():
            priority = config.get("priority", -1)
            
            # check priority bounds
            if priority < min_p or priority > max_p:
                violations.append(
                    self._create_violation(
                        message=f"Device {dev_name!r} interrupt priority {priority} is outside [{min_p}, {max_p}].",
                        impact="Invalid priority; interrupt controller may not handle it correctly.",
                        suggestion=f"Set priority to a value in [{min_p}, {max_p}].",
                        location=f"/interrupt/{dev_name}",
                        affected_nodes=[dev_name],
                    )
                )
            else:
                if priority not in priority_dist:
                    priority_dist[priority] = []
                priority_dist[priority].append(dev_name)
        
        # critical devices must get high priority
        critical_devices = ["timer", "watchdog"]
        
        for dev_name, config in irq_priority.items():
            priority = config.get("priority", max_p)
            is_critical = any(crit in dev_name.lower() for crit in critical_devices)
            
            if is_critical and priority > critical_p:
                violations.append(
                    self._create_violation(
                        message=f"Critical device {dev_name!r} has priority {priority}; "
                                f"it should be <= {critical_p} (lower = higher priority).",
                        impact="Delayed critical interrupt may cause system failure (e.g. watchdog timeout).",
                        suggestion=f"Raise {dev_name!r} priority to {critical_p} or lower.",
                        location=f"/interrupt/{dev_name}",
                        affected_nodes=[dev_name],
                    )
                )
        
        return violations


def register_common_interrupt_rules(registry, soc_name: str = "common") -> None:
    """Register common interrupt rules."""
    registry.register(IRQ501DuplicateInterrupt(), soc_name)
    registry.register(IRQ502InterruptPriorityConflict(), soc_name)
