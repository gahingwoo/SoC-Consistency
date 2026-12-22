"""NXP i.MX power rules (IMX-2xx series).

The i.MX 8M / 9 families pair the SoC with a companion PMIC (PCA9450 from
NXP, or BD718x7 from ROHM) that supplies the VDD_ARM and VDD_SOC core rails.

IMX-201  Companion PMIC missing
    Without the PMIC node the kernel cannot adjust core voltages for DVFS;
    the board runs at the bootloader's fixed voltage or fails to boot.

IMX-202  Core rail (VDD_ARM / VDD_SOC) missing
    Both rails must be present and supplied by the PMIC.  A missing rail means
    a CPU cluster or the SoC fabric has no controllable supply.
"""

import re
from typing import List

from socc.model import SoC, Violation
from .._scmi import PERF, POWER, is_scmi_protocol, scmi_protocol
from ..base import BaseRule, CheckContext


def _compat_of(node) -> str:
    val = getattr(node, "properties", {}).get("compatible", "")
    if isinstance(val, (list, tuple)):
        return " ".join(str(v) for v in val).lower()
    return str(val).lower()


def _controls_cpu_voltage(model: SoC) -> bool:
    """True if the CPUs name an enabled regulator whose voltage can be set."""
    return any(
        regulator is not None and model.is_enabled(regulator)
        and "regulator-fixed" not in _compat_of(regulator)
        for cpu in model.nodes.values() if cpu.properties.get("device_type") == "cpu"
        for _, regulator, _ in model.phandle_args(cpu.properties.get("cpu-supply", []), None)
    )


def _scu_controls_power(model: SoC) -> bool:
    """True on i.MX 8QM, 8QXP and 8DXL, whose SCU firmware talks to the PMIC.

    imx8qxp.dtsi: "fsl,scu-pd" in the "fsl,imx-scu" node; no mainline board of these
    SoCs describes the PMIC or a cpu-supply.
    """
    return any("fsl,scu-pd" in _compat_of(node) and model.is_enabled(node)
               for node in model.nodes.values())


def _has_pmic(model: SoC) -> bool:
    """True if an enabled chip has a ``regulators`` node, whoever made it.

    imx8mq-sr-som.dtsi: "fsl,pfuze100"; imx93-11x11-evk-common.dtsi: "nxp,pca9451a";
    imx93-imx91-lino-common.dtsi: "nxp,pf9453"; imx8mp-msc-sm2s.dtsi: "ricoh,rn5t567".
    """
    return any(node.name == "regulators" and node.parent is not None
               and "compatible" in node.parent.properties and "reg" in node.parent.properties
               and node.children and model.is_enabled(node) for node in model.nodes.values())


class IMX201PmicMissing(BaseRule):
    """IMX-201: Nothing controls the core voltages.

    Instead of a PMIC, cpu-supply may name a single regulator, a "fcs,fan53555" in
    imx8mp-prt8ml.dts.  imx95.dtsi and imx8ulp.dtsi leave the supplies to
    firmware: SCMI protocol@13 sets the CPU performance level on the former,
    protocol@11 (scmi_devpd) switches the power domains on the latter.

    imx8mm-prt8mm.dts and imx8mq-nitrogen.dts are reported: their CPUs have an
    OPP table, but no cpu-supply that names the fan53555 on the board.
    """

    code = "IMX-201"
    name = "Companion PMIC Missing (i.MX)"
    description = (
        "i.MX 8M / 9 boards rely on a PCA9450 or BD718x7 PMIC for DVFS-capable "
        "core rails.  Without it the kernel cannot scale VDD_ARM / VDD_SOC."
    )
    severity = "warning"

    _PMIC_TOKENS = (
        "nxp,pca9450a", "nxp,pca9450b", "nxp,pca9450c",
        "rohm,bd71837", "rohm,bd71847", "rohm,bd71850",
        "fsl,pf8x00", "nxp,pf8100", "nxp,pf8121a", "nxp,pf5300",
    )

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if model.is_partial:
            return violations  # the PMIC is in the base tree

        found = any(
            any(tok in _compat_of(node) for tok in self._PMIC_TOKENS)
            for node in model.devices.values() if model.is_enabled(node)
        ) or _has_pmic(model) or _controls_cpu_voltage(model) or _scu_controls_power(model) or any(
            scmi_protocol(model, number) is not None for number in (PERF, POWER))
        if not found and not model.nodes:
            found = any(
                "pmic" in n.lower() or "pca9450" in n.lower() or "bd718" in n.lower()
                for n in model.power_tree.nodes
            )

        if not found:
            violations.append(
                self._create_violation(
                    message=(
                        "No enabled PMIC (PCA9450, BD718x7, ...) and no cpu-supply with an "
                        "adjustable regulator found.  DVFS core-rail control is unavailable."
                    ),
                    impact=(
                        "The CPU runs at a single fixed voltage; cpufreq cannot "
                        "raise VDD_ARM for high OPPs, so the top frequencies are "
                        "unreachable or unstable."
                    ),
                    suggestion=(
                        "Add the PMIC under the I2C controller it sits on, e.g.:\n"
                        "  pmic@25 {\n"
                        "      compatible = \"nxp,pca9450c\";\n"
                        "      reg = <0x25>;\n"
                        "      regulators { ... };\n"
                        "  };\n"
                        "or name the regulator of the CPUs in their cpu-supply."
                    ),
                    location="/soc",
                    affected_nodes=["pmic"],
                )
            )

        return violations


class IMX202CoreRailMissing(BaseRule):
    """IMX-202: VDD_ARM / VDD_SOC core rail missing from the power tree.

    VDD_ARM is the rail the CPU nodes name in cpu-supply, whatever it is called
    (imx8mp-msc-sm2s.dtsi, ``cpu-supply = <&vcc_arm>``; imx8mp-prt8ml.dts, a
    fan53555), or a regulator of that name (imx8mp-sr-som.dtsi, BUCK2).  Nothing
    in imx8mp.dtsi consumes VDD_SOC, so it is looked up by name.

    Names prove nothing on a board whose supplies are not numbered BUCKn as those
    of the PCA9450 and BD718x7 are: imx8mq-evk.dts has a "fsl,pfuze100" with
    ``sw1ab`` and ``sw1c``, imx8mm-prt8mm.dts and imx8mq-nitrogen.dts only have
    fan53555 regulators, and neither names VDD_SOC or, the last two, VDD_ARM.

    imx95.dtsi: ``power-domains = <&scmi_perf IMX95_PERF_A55>`` in every CPU node;
    firmware sets the voltage, so no regulator is described.
    """

    code = "IMX-202"
    name = "Core Power Rail Missing (i.MX)"
    description = (
        "VDD_ARM supplies the CPU cluster and VDD_SOC supplies the SoC fabric. "
        "Both must be present as regulators in the power tree."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        names = [n.lower() for n in model.power_tree.nodes]

        # Don't fire on a model with no power tree at all (parser found nothing);
        # the PMIC-missing rule already covers that case.
        if not names or model.is_partial:
            return violations

        # Rails are labelled freely ("reg_arm", "VCC_SOC", "fan53555")
        names += [str(n.properties["regulator-name"]).lower() for n in model.nodes.values()
                  if "regulator-name" in n.properties]
        rail_aliases = {
            "vdd_arm": ("vdd_arm", "vddarm", "buck2", "arm_dvfs"),
            "vdd_soc": ("vdd_soc", "vddsoc", "vcc_soc", "buck1", "soc_dvfs"),
        }
        undecidable = bool(model.nodes) and not any(
            re.fullmatch(r"buck\d+", n.name.lower()) for n in model.nodes.values())
        cpus = [n for n in model.nodes.values() if n.properties.get("device_type") == "cpu"]
        for rail, aliases in rail_aliases.items():
            found = any(any(a in n for a in aliases) for n in names)
            if rail == "vdd_arm":
                found = found or any(
                    regulator is not None
                    for cpu in cpus
                    for _, regulator, _ in model.phandle_args(
                        cpu.properties.get("cpu-supply", []), None)
                ) or any(
                    domain is not None and is_scmi_protocol(domain, PERF)
                    and model.is_enabled(domain)
                    for cpu in cpus
                    for _, domain, _ in model.phandle_args(
                        cpu.properties.get("power-domains", []), "#power-domain-cells")
                )
            found = found or undecidable
            if not found:
                violations.append(
                    self._create_violation(
                        message=(
                            f"Required i.MX core rail '{rail}' not found in the "
                            f"power tree (looked for {', '.join(aliases)})."
                        ),
                        impact=(
                            f"The domain supplied by {rail} has no controllable "
                            "regulator; DVFS and suspend voltage management break."
                        ),
                        suggestion=(
                            f"Expose {rail} as a PMIC buck regulator and reference "
                            f"it from the CPU OPP table via 'cpu-supply' / "
                            f"'{rail.replace('vdd_', '')}-supply'."
                        ),
                        location="/power",
                        affected_nodes=[rail],
                    )
                )

        return violations


def register_nxp_power_rules(registry, soc_name: str) -> None:
    """Register NXP i.MX power rules."""
    registry.register(IMX201PmicMissing(), soc_name)
    registry.register(IMX202CoreRailMissing(), soc_name)
