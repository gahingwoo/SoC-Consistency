"""Rockchip power rules."""

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from socc.model import SoC, Violation

from .._peripherals import is_supply
from .._vendor_tree import is_vendor_tree
from ..base import BaseRule, CheckContext, iter_compatibles
from ._supplies import core_supplies, supply_consumers, voltage_limits_uv

_DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "soc" / "rockchip"


class PD001SupplyNotFound(BaseRule):
    """PD-001: Power Supply Not Found

    Covers ``*-supply`` only; ``power-domains`` is checked by PD-010.
    Basis: rk3588-rock-5b-5bp-5t.dtsi, e.g. ``vin-supply = <&vcc5v0_sys>;``
    names the label of a regulator node.  Registered for every vendor but Allwinner,
    which has AW-001; is_supply() tells what else mainline takes supplies from.
    """

    code = "PD-001"
    name = "Power Supply Not Found"
    description = "Every *-supply property must reference a regulator defined in the device tree."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check that every referenced supply exists and is a regulator."""
        violations: List[Violation] = []
        regulators = {regulator.path for regulator in model.power_tree.nodes.values()}

        if not model.nodes:  # hand-built model
            for device_name, supplies in model.device_supplies.items():
                violations += [self._missing(device_name, supply, f"/{device_name}")
                               for supply in supplies
                               if supply.split(":", 1)[0] not in model.power_tree.nodes]

        for node in model.nodes.values():
            for prop, value in node.properties.items():
                if not prop.endswith("-supply"):
                    continue
                for ref, target, _ in model.phandle_args(value, None):
                    if target is None:
                        if not model.may_be_elsewhere(ref):  # e.g. in the base tree
                            violations.append(
                                self._missing(node.name, str(ref).lstrip("&"), node.path))
                    elif target.path not in regulators and not is_supply(target):
                        violations.append(self._not_a_regulator(
                            node.name, model.ref_name(ref, target), target.path, node.path))
        return violations

    def _not_a_regulator(self, device: str, supply: str, path: str, location: str) -> Violation:
        return self._create_violation(
            message=f"Device {device} takes its supply from {supply!r} ({path}), which is not a regulator.",
            impact=f"Device {device} cannot obtain this supply; its driver may fail to probe.",
            suggestion="Point the supply property at a regulator node.",
            location=location,
            affected_nodes=[device, supply],
        )

    def _missing(self, device: str, supply: str, location: str) -> Violation:
        return self._create_violation(
            message=f"Device {device} requires power supply {supply!r} which is not defined.",
            impact=f"Device {device} cannot obtain this supply; its driver may fail to probe.",
            suggestion=f"Define regulator {supply!r} in the device tree or fix the phandle reference.",
            location=location,
            affected_nodes=[device, supply],
        )


class PD010PowerDomainNotFound(BaseRule):
    """PD-010: Power Domain Not Found

    Basis: rk3588-base.dtsi and rk3576.dtsi.  ``power: power-controller`` has
    ``#power-domain-cells = <1>`` and one ``power-domain@N`` descendant with
    ``reg = <N>`` per domain; devices use ``power-domains = <&power N>``.
    """

    code = "PD-010"
    name = "Power Domain Not Found"
    description = "power-domains must reference an existing domain of a power domain controller."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check the controller and the domain index of every reference."""
        violations: List[Violation] = []
        for node in model.nodes.values():
            if "power-domains" not in node.properties:
                continue
            for ref, target, args in model.phandle_args(
                node.properties["power-domains"], "#power-domain-cells"
            ):
                if target is None:
                    if model.may_be_elsewhere(ref):
                        continue  # e.g. defined in the base tree of an overlay
                    problem = f"{ref}, which is not defined"
                elif "#power-domain-cells" not in target.properties:
                    problem = f"at {target.path}, which is not a power domain controller"
                else:
                    domains = _domain_ids(target)
                    if not args and target.properties["#power-domain-cells"] not in (0, [0]):
                        problem = f"controller {target.path} without a domain index"
                    elif not domains or not args or args[0] in domains:
                        continue
                    else:
                        problem = f"{args[0]}, which {target.path} does not define"
                violations.append(self._create_violation(
                    message=f"Device {node.name} references power domain {problem}.",
                    impact=f"Device {node.name} cannot attach to its power domain; probe fails.",
                    suggestion="Use a domain index defined under the SoC power controller.",
                    location=node.path,
                    affected_nodes=[node.name, str(ref)],
                ))
        return violations


def _domain_ids(controller) -> Set[int]:
    """Indices of all ``power-domain@N`` nodes below *controller* (they nest)."""
    ids: Set[int] = set()
    stack = list(controller.children)
    while stack:
        node = stack.pop()
        if node.name.startswith("power-domain@"):
            reg = node.properties.get("reg")
            ids.update(c for c in (reg if isinstance(reg, list) else [reg]) if isinstance(c, int))
            stack.extend(node.children)
    return ids


class PD003RegulatorCircularDependency(BaseRule):
    """PD-003: Regulator Circular Dependency"""

    code = "PD-003"
    name = "Regulator Circular Dependency"
    description = "Regulator supply relationships must form a DAG (no cycles)."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Detect circular dependencies in the power tree.
        """
        violations: List[Violation] = []

        cycles = model.power_tree.detect_cycles()
        for cycle in cycles:
            violations.append(
                self._create_violation(
                    message=f"Circular power dependency detected: {' -> '.join(cycle)}.",
                    impact="Power tree initialization fails; system hangs or loops during boot.",
                    suggestion="Inspect the supply chain and remove the cycle. Add an independent root power supply.",
                    location="/regulators",
                    affected_nodes=cycle[:-1],  # exclude duplicate tail node
                )
            )

        return violations


class PD006OrphanedRegulator(BaseRule):
    """PD-006: Regulator Without a User

    A device tree describes hardware, so a rail without a consumer node is normal: it
    feeds the DRAM or a connector.  Two kinds are worth a look:

    * A rail that Linux can switch and that is not regulator-always-on.  30 seconds
      after boot regulator_late_cleanup() in drivers/regulator/core.c turns off what
      nobody uses.
    * A rail named after a peripheral, whose node could name it as its supply.
    """

    code = "PD-006"
    name = "Regulator Without a User"
    description = (
        "No device names the regulator as its supply, although Linux will switch it off "
        "for that reason, or its name says which peripheral it feeds."
    )
    severity = "info"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check for regulators that no property refers to.
        """
        violations: List[Violation] = []

        from ..common.power_audit_rules import has_no_switch, is_peripheral  # imports this package

        orphaned = model.power_tree.get_all_orphaned()
        referenced = model.referenced_paths()
        for reg_name in orphaned:
            regulator = model.power_tree.nodes[reg_name]
            node = model.nodes.get(regulator.path)
            is_fixed = node is not None and "regulator-fixed" in iter_compatibles(node)
            if (regulator.path in referenced or (regulator.always_on and not is_fixed)
                    or "phandle" in getattr(node, "properties", {})):
                # Always-on PMIC rails feed loads the DTS does not describe, e.g.
                # vdd_ddr_s0 in rk3588-rock-5b-5bp-5t.dtsi.
                continue
            name = str(node.properties.get("regulator-name", "")) if node is not None else ""
            if node is not None and not regulator.always_on and not has_no_switch(node):
                message = (f"No device uses regulator {reg_name!r}, so Linux switches it off "
                           f"about 30 seconds after boot.")
                impact = ("None if nothing is connected.  A part that has no node, or whose node "
                          "does not name this supply, loses its power.")
                suggestion = ("If a device on the board needs the rail, name it in the *-supply "
                              "property of that device. If the part has no node, add "
                              "regulator-always-on.")
            elif node is not None and regulator.always_on and not has_no_switch(node):
                continue  # PWR-101
            elif node is None or is_peripheral(f"{node.name} {name}".lower()):
                message = f"No device names regulator {reg_name!r} as its supply."
                impact = "None for the rail itself.  Linux does not know that a device depends on it."
                suggestion = ("If the device that it feeds has a node, name the regulator in the "
                              "*-supply property there. Otherwise there is nothing to do.")
            else:
                continue
            violations.append(
                self._create_violation(
                    message=message,
                    impact=impact,
                    suggestion=suggestion,
                    location=regulator.path or f"/regulators/{reg_name}",
                    affected_nodes=[reg_name],
                )
            )

        return violations


def _constraint(model: SoC, name: str, section: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Entry of the constraints for a regulator, or None.

    The file may use the label or the regulator-name.  They are mostly equal
    (rk3588-rock-5b-5bp-5t.dtsi, vdd_npu_s0), and a compiled tree only has the latter.
    """
    node = model.nodes.get(model.power_tree.nodes[name].path)
    names = [name, *([str(node.properties.get("regulator-name")), node.name] if node else [])]
    return next((section[n] for n in names if n in section), None)


class PD002RegulatorNotDefined(BaseRule):
    """PD-002: Regulator Not Defined in Constraints"""

    code = "PD-002"
    name = "Regulator Not Defined"
    description = "Regulators defined in the device tree must be declared in the SoC constraint file."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check that regulators are declared in the constraint file.
        """
        violations: List[Violation] = []
        
        # constraints are passed via context
        constraints = context.metadata.get("constraints", {})
        if "regulators" in constraints:
            for reg_name in model.power_tree.nodes.keys():
                if _constraint(model, reg_name, constraints["regulators"]) is None:
                    violations.append(
                        self._create_violation(
                            message=f"Regulator {reg_name!r} is not declared in the SoC constraints.",
                            impact="Device tree disagrees with SoC spec; driver misconfiguration likely.",
                            suggestion=f"Add {reg_name!r} to the constraints file, or correct the regulator name in the DTS.",
                            location=f"/regulators/{reg_name}",
                            affected_nodes=[reg_name],
                        )
                    )
        
        return violations


class PD004VoltageOutOfRange(BaseRule):
    """PD-004: Voltage Range Out of Specification"""

    code = "PD-004"
    name = "Voltage Out of Range"
    description = "Regulator output voltage must be within SoC specification."
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check regulator voltage ranges against the constraint spec.

        Constraint format:
        {
            "regulators": {
                "vdd_core": {
                    "min_voltage": 0.8,
                    "max_voltage": 1.1
                }
            }
        }
        """
        violations: List[Violation] = []
        
        constraints = context.metadata.get("constraints", {})
        if "regulators" in constraints:
            regulators = constraints["regulators"]
            
            for reg_name, regulator in model.power_tree.nodes.items():
                spec = _constraint(model, reg_name, regulators)
                if spec is not None:
                    spec_min = spec.get("min_voltage", 0)
                    spec_max = spec.get("max_voltage", float("inf"))
                    
                    # validate voltage bounds
                    if regulator.voltage_min is not None and regulator.voltage_min < spec_min:
                        violations.append(
                            self._create_violation(
                                message=f"Regulator {reg_name!r} minimum voltage {regulator.voltage_min}V "
                                        f"is below specification {spec_min}V.",
                                impact="The rail can be set below the limit given in the constraints.",
                                suggestion=f"Set minimum voltage to >= {spec_min}V.",
                                location=f"/regulators/{reg_name}",
                                affected_nodes=[reg_name],
                            )
                        )
                    
                    if regulator.voltage_max is not None and regulator.voltage_max > spec_max:
                        violations.append(
                            self._create_violation(
                                message=f"Regulator {reg_name!r} maximum voltage {regulator.voltage_max}V "
                                        f"exceeds specification {spec_max}V.",
                                impact="The rail can be set above the limit given in the constraints.",
                                suggestion=f"Set maximum voltage to <= {spec_max}V.",
                                location=f"/regulators/{reg_name}",
                                affected_nodes=[reg_name],
                            )
                        )
        
        return violations


class PD005LoadImbalance(BaseRule):
    """PD-005: Regulator Load Imbalance"""

    code = "PD-005"
    name = "Load Imbalance"
    description = "Detect load imbalance on a single regulator."
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check for load imbalance on a single regulator.
        """
        violations: List[Violation] = []

        # Sharing a rail is normal (vcc5v0_sys feeds a dozen regulators), so
        # compare with the busiest rail of all mainline boards of the SoC.
        # A vendor tree describes other parts, such as every camera that may be fitted.
        limit = mainline_data(context.soc_name).get("max_supply_consumers")
        if is_vendor_tree(model):
            return violations
        if limit is not None and model.nodes:
            for path, count in supply_consumers(model).items():
                if count > limit:
                    name = _regulator_name(model.nodes[path])
                    violations.append(self._create_violation(
                        message=(
                            f"Regulator {name!r} feeds {count} consumers; no mainline "
                            f"{context.soc_name} board has more than {limit} on one regulator."
                        ),
                        impact="A fault on this rail affects an unusually large part of the board.",
                        suggestion="Check the schematic for a wrong supply reference.",
                        location=path,
                        affected_nodes=[name],
                    ))
            return violations

        # count loads per regulator
        regulator_loads = {reg: 0 for reg in model.power_tree.nodes.keys()}
        
        for device_name, supplies in model.device_supplies.items():
            for supply in supplies:
                if supply in regulator_loads:
                    regulator_loads[supply] += 1
        
        # compute average load
        total_loads = sum(regulator_loads.values())
        if total_loads > 0:
            avg_load = total_loads / len(regulator_loads)
            threshold = avg_load * 1.5  # allow up to 1.5x average
            
            for reg_name, load_count in regulator_loads.items():
                if load_count > threshold and load_count > 2:
                    violations.append(
                        self._create_violation(
                            message=f"Regulator {reg_name!r} load ({load_count} devices) "
                                    f"is >1.5x the average ({avg_load:.1f}).",
                            impact="A single failure affects many devices, reducing reliability.",
                            suggestion="Distribute load across multiple regulators or add a backup.",
                            location=f"/regulators/{reg_name}",
                            affected_nodes=[reg_name],
                        )
                    )
        
        return violations


# rk3566 boards use rk356x-base.dtsi like rk3568; both share one data file
_DATA_FILE = {"rk3566": "rk3568"}


@lru_cache(maxsize=None)
def mainline_data(soc_name: str) -> Dict[str, Any]:
    """Load the SoC data file; the values used here are generated by
    scripts/gen_rockchip_data.py."""
    path = _DATA_DIR / f"{_DATA_FILE.get(soc_name, soc_name)}.yaml"
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _mainline_supply_ranges(soc_name: str) -> Dict[Tuple[str, str], Dict[str, Any]]:
    return {(e["block"], e["property"]): e
            for e in (mainline_data(soc_name).get("supply_ranges") or [])}


class PD011SupplyOutsideMainlineRange(BaseRule):
    """PD-011: Core Supply Voltage Differs From All Mainline Boards

    Basis: every arch/arm64/boot/dts/rockchip/rk3588*.dts and rk3576*.dts at
    the commit recorded in the data file; e.g. rk3588-rock-5b-5bp-5t.dtsi sets
    vdd_npu_s0 and vdd_gpu_s0 to 550000-950000.  The range is what mainline
    boards use, not an electrical limit, so the finding only asks for a check.

    A vendor tree comes with OPP tables of its own, which reach lower or higher (all
    PX30 boards of Rockchip's 6.1 kernel allow 0.85 V).  There only a supply whose whole
    range lies outside the one of mainline is reported.
    """

    code = "PD-011"
    name = "Core Supply Outside Mainline Range"
    description = (
        "The voltage range of a CPU, GPU or NPU supply must lie within the range "
        "used by the mainline boards of the same SoC."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Compare each CPU / GPU / NPU supply with the mainline range."""
        ranges = _mainline_supply_ranges(context.soc_name)
        vendor = is_vendor_tree(model)
        violations: List[Violation] = []
        reported: Set[str] = set()
        for supply in core_supplies(model):
            spec = ranges.get((supply.block, supply.prop))
            path = supply.regulator.path
            if spec is None or path in reported:
                continue
            low, high = voltage_limits_uv(supply.regulator)
            declared = [v for v in (low, high) if v is not None]
            if len(declared) == 2 and low > high:
                continue  # PD-012
            if all(spec["min_uv"] <= v <= spec["max_uv"] for v in declared):
                continue
            if vendor and declared[0] <= spec["max_uv"] and declared[-1] >= spec["min_uv"]:
                continue
            used = "-".join("unset" if v is None else f"{v / 1e6:.3f}" for v in (low, high))
            reported.add(path)
            name = _regulator_name(supply.regulator)
            violations.append(self._create_violation(
                message=(
                    f"Regulator {name!r} supplies the {supply.block} ({supply.prop}) with "
                    f"{used} V; this differs from all "
                    f"{spec['boards']} mainline {context.soc_name} board(s) that describe "
                    f"this supply ({spec['min_uv'] / 1e6:.3f}-{spec['max_uv'] / 1e6:.3f} V). "
                    f"Please check the schematic."
                ),
                impact="No mainline board uses this voltage range for this supply.",
                suggestion=(
                    "Check the schematic, then correct regulator-min-microvolt / "
                    "regulator-max-microvolt if they are wrong."
                ),
                location=path,
                affected_nodes=[name, supply.consumer.name],
            ))
        return violations


class PD012InvertedVoltageRange(BaseRule):
    """PD-012: Regulator Minimum Voltage Above Maximum

    Basis: rk3588-rock-5b-5bp-5t.dtsi and every other mainline board declare
    regulator-min-microvolt <= regulator-max-microvolt.
    """

    code = "PD-012"
    name = "Inverted Regulator Voltage Range"
    description = "regulator-min-microvolt must not exceed regulator-max-microvolt."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Report regulators whose minimum is above their maximum."""
        violations: List[Violation] = []
        for node in model.nodes.values():
            volts = voltage_limits_uv(node)
            if None in volts or volts[0] <= volts[1]:
                continue
            name = _regulator_name(node)
            violations.append(self._create_violation(
                message=(
                    f"Regulator {name!r} has regulator-min-microvolt ({volts[0]}) above "
                    f"regulator-max-microvolt ({volts[1]})."
                ),
                impact="No voltage satisfies both limits; the regulator cannot be registered.",
                suggestion="Swap or correct the two values.",
                location=node.path,
                affected_nodes=[name],
            ))
        return violations


def _regulator_name(node) -> str:
    name = node.properties.get("regulator-name")
    return name if isinstance(name, str) else node.name


# PD-009 (power-domains / power-domain-names count mismatch) was vendor-agnostic
# and moved to the common rule set — see socc.rules.common.power_rules.


def register_rockchip_power_rules(registry, soc_name: str) -> None:
    """Register Rockchip power rules."""
    registry.register(PD001SupplyNotFound(), soc_name)
    registry.register(PD002RegulatorNotDefined(), soc_name)
    registry.register(PD003RegulatorCircularDependency(), soc_name)
    registry.register(PD004VoltageOutOfRange(), soc_name)
    registry.register(PD005LoadImbalance(), soc_name)
    registry.register(PD006OrphanedRegulator(), soc_name)
    registry.register(PD011SupplyOutsideMainlineRange(), soc_name)
