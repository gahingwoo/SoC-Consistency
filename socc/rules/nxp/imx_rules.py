"""NXP i.MX series rules.

IMX-001  ARM PLL Frequency Limit
    The ARM PLL VCO output must not exceed 1800 MHz on i.MX 8M Plus.
    Programming the PLL for a higher output corrupts the clock tree and
    causes an immediate system hang.

    In a device tree the operating points of the CPUs are compared with those of
    the mainline boards of the SoC, 1800 MHz at most on i.MX 8M Plus.

IMX-002  DRAM Power Before SoC Core
    NXP Application Note AN13486 mandates that NVCC_DRAM / VDD_DRAM must
    reach its target voltage *before* VDD_SOC is enabled.  Violating this
    order causes DRAM PHY calibration to fail and the SoC will not boot.
    (Unverified: nothing in mainline states this order.  In a device tree the rule
    also reports a DRAM rail that takes its input from VDD_SOC.)
"""

import re
from collections import deque
from typing import Dict, Iterator, List, Optional, Tuple

from socc.model import SoC, Violation
from .._mainline import mainline_data
from .._peripherals import operating_points
from ..base import BaseRule, CheckContext


def _bfs_power_depths(power_tree) -> Dict[str, int]:
    """Return per-regulator power-up depth derived from the supply tree.

    Roots (regulators with no parent that supply at least one child) get
    depth 0; each child is one level deeper than its deepest parent.
    Regulators that participate in no edge at all are omitted — their
    ordering is unknown.
    """
    depths: Dict[str, int] = {}
    queue: deque = deque()
    for name in power_tree.nodes:
        has_parents = bool(power_tree.reverse_edges.get(name))
        has_children = bool(power_tree.edges.get(name))
        if not has_parents and has_children:
            depths[name] = 0
            queue.append(name)
    while queue:
        current = queue.popleft()
        for child in power_tree.edges.get(current, []):
            depth = depths[current] + 1
            if depths.get(child, -1) < depth:
                depths[child] = depth
                queue.append(child)
    return depths


def _effective_order(reg, depths: Dict[str, int]) -> Tuple[Optional[int], bool]:
    """Return (order, is_explicit) for a regulator.

    An explicitly set ``sequence_order`` (anything other than the 999
    default) wins; otherwise fall back to the BFS depth in the supply
    tree.  ``(None, False)`` means the order cannot be determined.
    """
    if reg.sequence_order != 999:
        return reg.sequence_order, True
    depth = depths.get(reg.name)
    if depth is not None:
        return depth, False
    return None, False

# ─────────────────────────────────────────────────────────────────────────────
# IMX-001  ARM PLL Frequency Limit
# ─────────────────────────────────────────────────────────────────────────────
_IMX8MP_ARM_PLL_MAX_MHZ = 1800

# Clock names that carry the ARM PLL output (the A53 domain)
_ARM_PLL_CLOCK_NAMES = {
    "arm_pll",
    "arm_a53_clk",
    "arm_a53",
    "a53_clk",
    "cpu_clk",
    "clk-arm",
    "arm-clk",
}


class IMX001ArmPllFreqLimit(BaseRule):
    """IMX-001: ARM PLL frequency must not exceed 1800 MHz on i.MX 8M Plus.

    The clock names below are those of a hand-built model.  In a device tree the
    CPU rates are the OPPs, e.g. opp-1800000000 in the a53_opp_table of imx8mp.dtsi.
    `max_opp` in the data file is the highest one on any mainline board of the SoC.
    """

    code = "IMX-001"
    name = "ARM PLL Frequency Limit (i.MX8M Plus)"
    description = (
        "The ARM PLL VCO output on i.MX 8M Plus is rated at a maximum of "
        f"{_IMX8MP_ARM_PLL_MAX_MHZ} MHz.  Exceeding this value causes clock "
        "tree instability and system hang.  The operating points of the CPUs must "
        "not be above those of all mainline boards of the SoC."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        used = mainline_data(context.soc_name).get("max_opp", {}).get("cpu")
        for opp, rate in operating_points(model, "cpu") if used else ():
            if rate <= used["hz"]:
                continue
            violations.append(self._create_violation(
                message=(
                    f"CPU operating point {opp.name!r} is {rate / 1e6:g} MHz; the highest on "
                    f"{used['boards']} mainline {context.soc_name} board(s) is "
                    f"{used['hz'] / 1e6:g} MHz."
                ),
                impact="No mainline board runs the ARM PLL of this SoC so fast.",
                suggestion="Check the datasheet of the part, then correct or remove the OPP.",
                location=opp.path,
                affected_nodes=[opp.name],
            ))

        # Walk all clock nodes and inspect those matching ARM PLL names
        for clk_name, clk_node in model.clock_tree.clocks.items():
            name_lower = clk_name.lower()
            if not any(arm in name_lower for arm in _ARM_PLL_CLOCK_NAMES):
                continue

            # Clock.rate is stored in Hz
            rate_hz = getattr(clk_node, "rate", None)
            if rate_hz is None:
                continue
            freq_mhz = rate_hz / 1_000_000

            if freq_mhz is not None and freq_mhz > _IMX8MP_ARM_PLL_MAX_MHZ:
                violations.append(
                    self._create_violation(
                        message=(
                            f"ARM PLL clock '{clk_name}' configured at "
                            f"{freq_mhz:.0f} MHz exceeds the i.MX 8M Plus "
                            f"maximum of {_IMX8MP_ARM_PLL_MAX_MHZ} MHz."
                        ),
                        impact=(
                            "Over-clocking the ARM PLL VCO causes clock tree "
                            "instability; the SoC will hang or reset immediately "
                            "after PLL lock is attempted."
                        ),
                        suggestion=(
                            f"Set the ARM PLL output ≤ {_IMX8MP_ARM_PLL_MAX_MHZ} MHz.  "
                            "Use a PLL divider value that keeps the VCO within spec.  "
                            "Refer to IMX8MPRM §5.1.5 'ARM_PLL' for allowed divider "
                            "combinations."
                        ),
                        location=f"/clocks/{clk_name}",
                        affected_nodes=[clk_name],
                        severity="error",
                    )
                )

        return violations


# ─────────────────────────────────────────────────────────────────────────────
# IMX-002  DRAM Power Before SoC Core
# ─────────────────────────────────────────────────────────────────────────────

# Canonical supply names for DRAM domain on i.MX 8M family
_DRAM_SUPPLY_NAMES = {
    "nvcc_dram",
    "vdd_dram",
    "buck3",
    "dram_vdd",
    "lpddr_vdd",
}

# Canonical supply names for SoC core domain
_SOC_CORE_SUPPLY_NAMES = {
    "vdd_soc",
    "buck1",
    "vdd_core",
    "soc_vdd",
    "vddcore",
}


def _dram_rails_fed_by_core(model: SoC) -> Iterator[Tuple[str, str]]:
    """(DRAM rail, core rail above it in the supply chain), by regulator-name.

    imx8mn-evk.dts: "NVCC_DRAM_1V1"; imx8mp-verdin.dtsi: "On-module +VDD_DDR (BUCK6)";
    imx8mp-msc-sm2s.dtsi: "VCC_DRAM" and "VCC_SOC".
    """
    def rail(name: str) -> str:
        node = model.nodes.get(model.power_tree.nodes[name].path)
        text = str(node.properties.get("regulator-name", "")) if node is not None else ""
        match = re.search(r"(?:nvcc|vcc|vdd)[-_ ]?(dram|ddr|soc)(?![a-z])", text.lower())
        return "" if match is None else "core" if match.group(1) == "soc" else "dram"

    for name in model.power_tree.nodes:
        if rail(name) == "dram":
            for source in model.power_tree.find_supply_chain(name)[1:]:
                if source in model.power_tree.nodes and rail(source) == "core":
                    yield name, source


class IMX002DramBeforeSocCore(BaseRule):
    """IMX-002: NVCC_DRAM must be powered up before VDD_SOC (i.MX 8M requirement)."""

    code = "IMX-002"
    name = "DRAM Power Sequencing (i.MX8M Plus)"
    description = (
        "NXP AN13486 mandates that the DRAM supply (NVCC_DRAM / BUCK3) must "
        "reach its target voltage *before* the SoC core supply (VDD_SOC / BUCK1) "
        "is enabled.  Inverting this sequence causes DRAM PHY calibration failure "
        "and a non-bootable board."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        nodes = model.power_tree.nodes

        # Locate DRAM and SoC-core regulators in the model
        dram_regs = {
            name: reg for name, reg in nodes.items()
            if name.lower() in _DRAM_SUPPLY_NAMES
        }
        core_regs = {
            name: reg for name, reg in nodes.items()
            if name.lower() in _SOC_CORE_SUPPLY_NAMES
        }

        for dram, core in _dram_rails_fed_by_core(model):
            violations.append(self._create_violation(
                message=(
                    f"DRAM supply {dram!r} takes its input from the SoC core supply {core!r}, "
                    "so it cannot power up before it."
                ),
                impact="The DRAM rail follows the core rail, nor can it reach a higher voltage.",
                suggestion="Check the schematic for the input of the DRAM regulator.",
                location=nodes[dram].path,
                affected_nodes=[dram, core],
            ))
        if violations:
            return violations

        if not dram_regs or not core_regs:
            # Cannot validate — supply names not present in parsed model
            return violations

        depths = _bfs_power_depths(model.power_tree)

        for dram_name, dram_reg in dram_regs.items():
            for core_name, core_reg in core_regs.items():
                # Order: lower = earlier.  DRAM must have lower order.
                dram_order, dram_explicit = _effective_order(dram_reg, depths)
                core_order, core_explicit = _effective_order(core_reg, depths)
                if dram_order is None or core_order is None:
                    # No sequencing information available — cannot verify; skip.
                    continue
                # Equal explicit orders give no before/after guarantee → violation.
                # Equal tree-derived depths (e.g. siblings) are indeterminate → skip.
                inverted = dram_order > core_order or (
                    dram_order == core_order and dram_explicit and core_explicit
                )
                if inverted:
                    violations.append(
                        self._create_violation(
                            message=(
                                f"DRAM supply '{dram_name}' (sequence order "
                                f"{dram_order}) is not guaranteed to "
                                f"power up before SoC core '{core_name}' (order "
                                f"{core_order}).  NXP AN13486 requires "
                                "NVCC_DRAM stable BEFORE VDD_SOC."
                            ),
                            impact=(
                                "DRAM PHY calibration runs before DRAM is powered, "
                                "causing calibration failure.  The SoC will not proceed "
                                "past internal ROM / DDR init; board is non-bootable."
                            ),
                            suggestion=(
                                "In the DTS regulator node for NVCC_DRAM add "
                                "'regulator-boot-on' and set 'startup-delay-us' to a "
                                "value that guarantees DRAM is stable before the "
                                "VDD_SOC PMIC output ramps.  "
                                "For PCA9450C: route BUCK3 enable before BUCK1 in "
                                "the PMIC OTP sequencing register."
                            ),
                            location=f"/{dram_name}",
                            affected_nodes=[dram_name, core_name],
                            severity="error",
                        )
                    )

        return violations


# ─────────────────────────────────────────────────────────────────────────────
# Registration helper
# ─────────────────────────────────────────────────────────────────────────────

def register_nxp_rules(registry, soc_name: str = "imx8mp") -> None:
    """Register all NXP i.MX rule instances for *soc_name*."""
    registry.register(IMX001ArmPllFreqLimit(), soc_name)
    registry.register(IMX002DramBeforeSocCore(), soc_name)


__all__ = [
    "IMX001ArmPllFreqLimit",
    "IMX002DramBeforeSocCore",
    "register_nxp_rules",
]
