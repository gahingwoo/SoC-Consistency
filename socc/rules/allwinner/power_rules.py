"""Allwinner-specific power domain rules."""

from typing import List

from socc.model import SoC, Violation

from ..base import BaseRule, CheckContext, iter_compatibles


# Allwinner uses a unified PMU (AXP series) connected over RSB or TWI.
# Every board must define a PMIC supply for CPU, GPU, and IO domains.
# The "aldo", "dldo", "dcdc" naming comes from AXP PMIC families.


class AW001PMICSupplyMissing(BaseRule):
    """AW-001: Required PMIC supply not defined in device tree.

    Basis: axp803.dtsi, whose ``regulators`` children are the supplies, and
    sun50i-a64-bananapi-m64.dts, ``usb0_vbus_power-supply = <&usb_power_supply>``,
    which names a power supply ("x-powers,axp803-usb-power-supply") that reports
    VBUS and is no regulator.
    """

    code = "AW-001"
    name = "PMIC Supply Missing"
    description = (
        "Allwinner SoCs require a connected AXP PMIC; all regulator outputs "
        "used by the SoC must be declared in the device tree."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for node in model.nodes.values():
            for prop, value in node.properties.items():
                if not prop.endswith("-supply"):
                    continue
                for ref, target, _ in model.phandle_args(value, None):
                    if target is None:
                        if model.is_overlay:
                            continue  # defined in the base tree
                        problem = "is not declared"
                    elif not _is_supply(target):
                        problem = f"is {target.path}, not a regulator"
                    else:
                        continue
                    supply = model.ref_name(ref, target)
                    violations.append(self._create_violation(
                        message=f"Device {node.name!r}: {prop} references {supply!r}, which {problem}.",
                        impact=(
                            f"Device {node.name!r} cannot obtain this supply; its driver "
                            "may fail to probe."
                        ),
                        suggestion=(
                            f"Define regulator {supply!r}, e.g. under the AXP PMIC node in "
                            "your board DTS file, or fix the reference."
                        ),
                        location=node.path,
                        affected_nodes=[node.name, supply],
                    ))

        return violations


def _is_supply(node) -> bool:
    compatibles = iter_compatibles(node)
    return (
        any(p.startswith("regulator-") for p in node.properties)
        or any(c.startswith("regulator-") or c.endswith("-power-supply") for c in compatibles)
        # an output without constraints of its own
        or (node.parent is not None and node.parent.name == "regulators")
    )


class AW002RegulatorVoltageOutOfRange(BaseRule):
    """AW-002: Regulator voltage outside AXP PMIC valid range."""

    code = "AW-002"
    name = "Regulator Voltage Out of Range"
    description = (
        "AXP PMIC regulator output voltages must stay within the programmed "
        "range supported by the specific PMIC variant (AXP209/AXP803/AXP805/AXP313A)."
    )
    severity = "warning"

    # Typical valid CPU/SoC voltage range for Allwinner platforms
    _VALID_CPU_MIN = 0.81
    _VALID_CPU_MAX = 1.3

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for domain in model.power_tree.nodes.values():
            voltage_min = domain.voltage_min
            voltage_max = domain.voltage_max
            if not voltage_min and not voltage_max:
                continue

            node_name = domain.name.lower()
            if "cpu" in node_name or "dcdc" in node_name:
                if voltage_min < self._VALID_CPU_MIN or voltage_max > self._VALID_CPU_MAX:
                    violations.append(
                        self._create_violation(
                            message=(
                                f"Supply {domain.name!r} voltage range "
                                f"{voltage_min:.2f}V–{voltage_max:.2f}V is outside "
                                f"the expected CPU domain range "
                                f"[{self._VALID_CPU_MIN}V, {self._VALID_CPU_MAX}V]."
                            ),
                            impact="Incorrect voltage may damage the SoC or cause instability.",
                            suggestion=(
                                "Verify regulator-min-microvolt and regulator-max-microvolt "
                                "against the AXP PMIC datasheet for this board."
                            ),
                            location=f"/regulators/{domain.name}",
                            affected_nodes=[domain.name],
                        )
                    )

        return violations


class AW003PowerTreeCycle(BaseRule):
    """AW-003: Circular dependency in Allwinner power tree."""

    code = "AW-003"
    name = "Allwinner Power Tree Circular Dependency"
    description = (
        "The AXP PMIC supply chain must form a directed acyclic graph. "
        "Circular supply relationships will prevent the regulator framework from resolving boot order."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        cycles = model.power_tree.detect_cycles()
        for cycle in cycles:
            violations.append(
                self._create_violation(
                    message=f"Circular supply chain detected: {' -> '.join(cycle)}.",
                    impact="Kernel regulator framework will refuse to boot; system will hang in probe.",
                    suggestion="Remove the supply cycle by fixing the vin-supply phandles in the AXP PMIC subnode.",
                    location="/regulators",
                    affected_nodes=list(cycle),
                )
            )

        return violations
