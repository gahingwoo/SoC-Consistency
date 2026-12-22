"""Common interrupt rules (IRQ, FIQ, etc.).

Constraint-metadata driven and SoC-agnostic; fires only when the caller
supplies ``interrupt_allocation`` / ``interrupt_priority`` keys.
"""

from typing import List, Dict, Optional, Set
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

        Rockchip's own kernel describes one block by several nodes, which share its
        line: pwm@fe6e0000, @fe6e0010 and @fe6e0030 are channels of one controller
        (rk3568.dtsi), iep@27960000 and vdpp@27961000 parts of one (rk3576.dtsi).  Blocks
        are at least 64 KiB apart, so nodes in the same 64 KiB are taken as one.
        """
        users: Dict[int, List] = {}
        for node in model.nodes.values():
            if not model.is_enabled(node):
                continue
            for cells in _gic_interrupts(model, node):
                if len(cells) >= 2 and cells[0] == 0 and type(cells[1]) is int:  # GIC_SPI
                    line = users.setdefault(cells[1], [])
                    if not any(user is node for user in line):
                        line.append(node)
        violations: List[Violation] = []
        for number, nodes in users.items():
            strangers = [
                (a, b) for i, a in enumerate(nodes) for b in nodes[i + 1:]
                if not (_share_by_design(model, a, b) or _are_one_block(a, b))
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


def _gic_interrupts(model: SoC, node: IRNode) -> List[list]:
    """Interrupt specifiers of *node* that go to the GIC."""
    def is_gic(target) -> bool:
        return target is not None and "arm,gic" in " ".join(iter_compatibles(target))

    if "interrupts-extended" in node.properties:
        return [args for _, target, args in model.phandle_args(
            node.properties["interrupts-extended"], "#interrupt-cells") if is_gic(target)]
    if "interrupts" not in node.properties:
        return []
    gic = model.interrupt_parent(node)
    if not is_gic(gic):
        return []
    size = _flatten(gic.properties.get("#interrupt-cells"))
    if not size or type(size[0]) is not int or size[0] < 1:
        return []
    cells = _flatten(node.properties["interrupts"])
    return [cells[i:i + size[0]] for i in range(0, len(cells), size[0])]


def _are_one_block(a: IRNode, b: IRNode) -> bool:
    return a.parent is b.parent and _unit_address(a) >> 16 == _unit_address(b) >> 16 >= 0


def _unit_address(node: IRNode) -> int:
    try:
        return int(node.name.partition("@")[2], 16)
    except ValueError:
        return -1


def _node_below(iommu: IRNode) -> Optional[IRNode]:
    """The device an IOMMU sits on: rga@fdb60000 for iommu@fdb60f00."""
    address = _unit_address
    top = address(iommu)
    siblings = [n for n in (iommu.parent.children if iommu.parent else [])
                if "#iommu-cells" not in n.properties and top - 0x10000 < address(n) < top
                and address(n) >= 0]
    return max(siblings, key=address, default=None)


def _share_by_design(model: SoC, a: IRNode, b: IRNode) -> bool:
    if a.parent is b or b.parent is a:
        return True
    for device, iommu in ((a, b), (b, a)):
        if ("#iommu-cells" in iommu.properties and "#iommu-cells" not in device.properties
                and _node_below(iommu) is device):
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
