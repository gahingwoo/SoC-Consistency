"""Common rules applicable to all SoC targets."""

import re
from typing import List

from socc.autofix import status_meant
from socc.model import SoC, Violation
from socc.model.soc import _flatten

from .._vendor_tree import is_vendor_tree
from ..base import BaseRule, CheckContext, iter_compatibles
from .netlist_rules import register_netlist_rules
from .power_rules import register_common_power_rules
from .thermal_rules import register_thermal_rules
from .pin_rules import register_pin_rules
from .compat_rules import register_compat_rules
from .power_audit_rules import register_power_audit_rules
from .sec_rules import register_sec_rules
from .bw_rules import register_bw_rules
from .reg_rules import register_reg_rules
from .iommu_rules import register_iommu_rules
from .bus_rules import register_common_bus_rules
from .interrupt_rules import register_common_interrupt_rules
from .memory_rules import register_common_memory_rules
from .i2c_rules import register_i2c_rules
from .pad_rules import register_pad_rules
from .reference_rules import register_reference_rules
# These started as Rockchip rules, but nothing in them is specific to Rockchip
from ..rockchip.gpio_rules import (
    BND001GpioOutOfRange, BND002DmaOutOfRange, BND003PwmOutOfRange, PIN201DuplicateDefinition)
from ..rockchip.power_rules import PD010PowerDomainNotFound, PD012InvertedVoltageRange


def _is_connected(node, referenced, phandles) -> bool:
    """True if *node* or a node below it refers to others or is referred to.

    *phandles* are the numeric phandles of a decompiled DTB.  A plain number
    may equal one by chance, which only hides an informational finding.
    """
    return (
        node.path in referenced or "phandle" in node.properties
        or any(
            cell in phandles if type(cell) is int
            else isinstance(cell, str) and cell.startswith("&")
            for value in node.properties.values() for cell in _flatten(value))
        or any(_is_connected(child, referenced, phandles) for child in node.children)
    )


class GEN401OrphanedNode(BaseRule):
    """GEN-401: Unconnected Node

    A device of its own, i.e. with a compatible and at the top level, whose node refers
    to nothing and is referred to by nothing.  It has no registers, supply, clock or
    GPIO either, so its driver learns nothing from the tree.  That is the point of the
    virtual devices of a vendor kernel ("rockchip,system-monitor"), so such trees are
    left out.
    """

    code = "GEN-401"
    name = "Unconnected Node"
    description = "A device node has no registers, refers to nothing and is referred to by nothing."
    severity = "info"

    # Well-known structural / topology node names that are not peripheral
    # devices and should never be flagged as orphaned.
    _STRUCTURAL_EXACT: frozenset = frozenset({
        "aliases", "chosen", "cpus", "cpu-map", "memory", "reserved-memory",
        "firmware", "psci", "timer", "idle-states", "cpu-sleep",
        "thermal-zones", "clocks", "regulators", "pmu", "ports",
        "port", "endpoint", "trips", "cooling-maps",
        # SCMI / display / audio containers
        "scmi", "display-subsystem",
        # Misc infrastructure nodes that don't need supply/clock connections
        "iommu", "qos", "dfi", "msi-controller", "ppi-partitions",
    })
    _STRUCTURAL_PREFIX: tuple = (
        "l2-cache", "l3-cache", "cluster", "core", "opp-table", "opp-",
        "pmu-", "map",
    )

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check for orphaned device nodes.
        """
        violations: List[Violation] = []
        if is_vendor_tree(model):
            return violations

        referenced = model.referenced_paths()
        clock_consumers = {
            consumer for clock in model.clock_tree.clocks.values() for consumer in clock.consumers}

        # simple check: devices with no supplies, clocks, or power-tree entry
        for device_name in list(model.devices.keys()):
            device = model.devices[device_name]

            # Nodes that have a numeric ``phandle`` property are referenced by
            # other nodes (e.g. clock controllers, reset controllers, syscon).
            # Flagging them as orphaned would be a false positive.
            if device.properties.get("phandle") is not None:
                continue

            # Only flag nodes that look like real peripheral device drivers.
            # Nodes without a ``compatible`` property are structural containers,
            # sub-nodes (pin groups, OPP entries, etc.) or pure config groups —
            # they are never standalone devices and don't need supply/clock refs.
            if device.properties.get("compatible") is None:
                continue

            # A node with registers or a bus address is a device of its own, and
            # a node that points at others (sound cards, hdmi-con) uses them.
            node = model.nodes.get(device.path)
            if node is not None and (
                node.parent is None or node.parent.path != "/"  # part of its parent
                or "reg" in node.properties or node.name == "soc" or _is_connected(node, referenced, model.phandles)
            ):
                continue

            # An interrupt is a connection, and a bus only holds its children.
            # Oscillators and rails that nobody uses are normal, see PD-006.
            if node is not None and ("interrupts" in node.properties or any(
                    re.fullmatch(r"simple-bus|fixed-clock|regulator-.*|operating-points-v2.*", c)
                    for c in iter_compatibles(node))):
                continue

            # Skip well-known structural / CPU-topology nodes.
            base = device_name.split("@")[0]
            if base in self._STRUCTURAL_EXACT or any(
                base.startswith(p) for p in self._STRUCTURAL_PREFIX
            ):
                continue

            has_supplies = device_name in model.device_supplies
            has_power_domains = device_name in model.device_power_domains
            has_clocks = device_name in model.device_clocks
            # check power-tree membership and clock consumers
            in_power_tree = device_name in model.power_tree.nodes
            in_clock_consumers = device_name in clock_consumers

            if not (has_supplies or has_power_domains or has_clocks or in_power_tree or in_clock_consumers):
                violations.append(
                    self._create_violation(
                        message=(
                            f"Device {device_name!r} ({iter_compatibles(device)[0]}) has no registers, "
                            f"supply, clock or GPIO, and no other node refers to it."
                        ),
                        impact="None if its driver needs no such data.  Otherwise it cannot find its hardware.",
                        suggestion="Compare the node with the binding of its compatible string.",
                        location=f"/{device_name}",
                        affected_nodes=[device_name],
                    )
                )

        return violations


class GEN402UndefinedName(BaseRule):
    """GEN-402: A property uses a label or a macro that nothing defines

    socc keeps such a name so that it does not hide other findings, but dtc refuses the
    source: pwm_d_a_pins in meson-g12b-a311d-cainiao-cniot-core.dts and SCLK_I2SOUT_SRC in
    rk3399-orangepi-4.dts, both of Armbian.  No mainline board has one.
    """

    code = "GEN-402"
    name = "Undefined Label or Macro"
    description = "Every label and macro that a property uses must be defined, or dtc refuses the source."
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        if model.is_partial:
            return []
        undefined = set(model.undefined)
        users = {name: node for node in model.nodes.values()
                 for value in node.properties.values()
                 for name in _flatten(value) if name in undefined}
        return [self._create_violation(
            message=f"{'Label' if name.startswith('&') else 'Macro'} {name} is not defined"
                    + (f" (used in {users[name].path})." if name in users else "."),
            impact="dtc refuses the source; no device tree is built from it.",
            suggestion="Correct the name, or include the file of the kernel that defines it.",
            location=users[name].path if name in users else "/",
            affected_nodes=[name],
        ) for name in model.undefined]


class GEN403UnknownStatus(BaseRule):
    """GEN-403: status with a value that Linux does not know

    __of_device_is_available() in drivers/of/base.c compares with "okay" and "ok"; with any
    other string the node is off.  The DT specification (2.3.4) has "disabled", "reserved",
    "fail" and "fail-sss" besides.  No mainline board has another value.  Vendor kernels
    often write "disable" (rk3308-evb-dmic-pdm-v10.dts), which does what is meant.
    """

    code = "GEN-403"
    name = "Unknown Status"
    description = "status must be \"okay\", \"disabled\", \"reserved\" or \"fail\"; anything else means disabled."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        for node in model.nodes.values():
            value = (_flatten(node.properties.get("status", "okay")) or ["okay"])[0]
            if not isinstance(value, str) or value in _STATUS or value.startswith("fail-"):
                continue
            meant = status_meant(value)
            violations.append(self._create_violation(
                message=f"{node.path} has status = \"{value}\", which is no valid status.",
                impact=("Linux takes the node as disabled, although it seems meant to be on."
                        if meant == "okay" else "Linux takes the node as disabled."),
                suggestion=(f"Write status = \"{meant}\"." if meant else
                            "Write \"okay\" if the device is to be used, else \"disabled\"."),
                location=node.path,
                affected_nodes=[node.path],
                severity={"okay": "error", None: "warning"}.get(meant, "info"),
            ))
        return violations


_STATUS = ("okay", "ok", "disabled", "reserved", "fail")


def register_common_rules(registry, soc_name: str = "common") -> None:
    """Register common rules into *registry*."""
    registry.register(GEN401OrphanedNode(), soc_name)
    registry.register(GEN402UndefinedName(), soc_name)
    registry.register(GEN403UnknownStatus(), soc_name)
    register_iommu_rules(registry, soc_name)
    register_netlist_rules(registry, soc_name)
    register_common_power_rules(registry, soc_name)
    register_thermal_rules(registry, soc_name)
    register_pin_rules(registry, soc_name)
    register_compat_rules(registry, soc_name)
    register_power_audit_rules(registry, soc_name)
    register_sec_rules(registry, soc_name)
    register_bw_rules(registry, soc_name)
    register_reg_rules(registry, soc_name)
    register_common_bus_rules(registry, soc_name)
    register_common_interrupt_rules(registry, soc_name)
    register_common_memory_rules(registry, soc_name)
    register_i2c_rules(registry, soc_name)
    register_pad_rules(registry, soc_name)
    register_reference_rules(registry, soc_name)
    for rule in (PD010PowerDomainNotFound, PD012InvertedVoltageRange,
                 BND001GpioOutOfRange, BND002DmaOutOfRange, BND003PwmOutOfRange,
                 PIN201DuplicateDefinition):
        registry.register(rule(), soc_name)


__all__ = [
    "register_common_rules",
    "GEN401OrphanedNode",
    "GEN402UndefinedName",
    "GEN403UnknownStatus",
    "register_netlist_rules",
    "register_common_power_rules",
    "register_pin_rules",
    "register_compat_rules",
    "register_power_audit_rules",
    "register_common_bus_rules",
    "register_common_interrupt_rules",
    "register_common_memory_rules",
]
