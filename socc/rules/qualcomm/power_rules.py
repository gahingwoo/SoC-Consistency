"""Qualcomm power domain rules.

Qualcomm SoCs use RPMh (Resource Power Manager-hardened) to manage
power domains.  Devices must reference either rpmpd or rpmhpd depending
on the SoC generation.  The critical rails are cx, mx, and mmcx.

Common mistakes:
- Missing rpmpd/rpmhpd node (device won't boot)
- Device references wrong rail (cx vs mmcx for multimedia peripherals)
- SPMI PMIC bus missing (no battery charging, no rail control)
"""

import re
from typing import List

from socc.model import SoC, Violation
from .._mainline import mainline_data
from ..base import BaseRule, CheckContext, iter_compatibles


def _rpm_domain_providers(model: SoC) -> list:
    """Enabled RPM / RPMh power domain controllers.

    Basis: sm8250.dtsi, ``rpmhpd: power-controller`` with "qcom,sm8250-rpmhpd";
    msm8998.dtsi, "qcom,msm8998-rpmpd".  model.devices has no *power* nodes.
    """
    return [
        node for node in (model.nodes or model.devices).values()
        if model.is_enabled(node)
        and any(re.search(r"^qcom,(.*-)?rpmh?pd$", c) for c in iter_compatibles(node))
    ]


def soc_has(soc_name: str, block: str) -> bool:
    """False if the dtsi of the SoC has no such block, so that no board can lose it.

    *block* is a key of the data file.  ipq9574.dtsi and the other IPQ router SoCs
    have neither an RPM power domain controller nor an SPMI bus, and in nord.dtsi
    the clocks, power domains and PMICs belong to firmware (nord-gearvm.dtsi).
    Without data every SoC is expected to have it.
    """
    data = mainline_data(soc_name)
    return not data or block in data


class QC001RPMhMissing(BaseRule):
    """QC-001: RPMh power domain provider node missing."""

    code = "QC-001"
    name = "RPMh Power Domain Provider Missing"
    description = (
        "Qualcomm SoCs require an RPMh (or RPM) power domain provider node. "
        "Without it, all power-managed devices fail to probe and suspend/resume breaks."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        if (not model.is_partial and not _rpm_domain_providers(model)
                and soc_has(context.soc_name, "power_domain_provider")):
            violations.append(
                self._create_violation(
                    message=(
                        "No RPMh/RPMPD power domain provider found in the device tree. "
                        "Qualcomm platforms require qcom,*-rpmhpd or qcom,*-rpmpd."
                    ),
                    impact=(
                        "All power-domain consumers (GPU, USB, modem, camera) will "
                        "fail to probe.  System may not suspend/resume correctly."
                    ),
                    suggestion=(
                        "Add an rpmhpd node:\n"
                        "  rpmhpd: power-controller {\n"
                        "    compatible = \"qcom,sdm845-rpmhpd\";\n"
                        "    #power-domain-cells = <1>;\n"
                        "    operating-points-v2 = <&rpmhpd_opp_table>;\n"
                        "  };"
                    ),
                    location="/soc",
                    affected_nodes=["rpmhpd"],
                )
            )

        return violations


class QC002SPMIMissing(BaseRule):
    """QC-002: SPMI bus / PMIC node missing."""

    code = "QC-002"
    name = "SPMI PMIC Bus Missing"
    description = (
        "Qualcomm platforms use a SPMI bus to communicate with the companion PMIC "
        "(PM8998/PM8150/PM6150).  Without it, voltage rail control, charging, and "
        "battery management are non-functional."
    )
    severity = "warning"

    # "qcom,spmi-pmic-arb" (sm8250.dtsi) or "qcom,x1e80100-spmi-pmic-arb" (hamoa.dtsi)
    _SPMI_COMPATIBLES = (
        "spmi-pmic-arb",
        "qcom,pmic-arb",
    )

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if model.is_partial or not soc_has(context.soc_name, "spmi_bus"):
            return violations

        found = any(
            any(
                spmi_compat in compat
                for compat in iter_compatibles(node)
                for spmi_compat in self._SPMI_COMPATIBLES
            )
            for node in model.devices.values() if model.is_enabled(node)
        )

        # also accept if power tree has pmic-labelled nodes
        if not found:
            pmic_nodes = [
                n for n in model.power_tree.nodes
                if "pmic" in n.lower() or "spmi" in n.lower()
            ]
            if not pmic_nodes:
                violations.append(
                    self._create_violation(
                        message=(
                            "No SPMI PMIC bus (qcom,spmi-pmic-arb) found. "
                            "Companion PMIC is absent from the device tree."
                        ),
                        impact=(
                            "Battery charging, USB-PD, regulator control, and "
                            "key voltage rails will not function."
                        ),
                        suggestion=(
                            "Add the SPMI controller node and corresponding PMIC child:\n"
                            "  spmi@c440000 { compatible = \"qcom,spmi-pmic-arb\"; ... };"
                        ),
                        location="/soc",
                        affected_nodes=["spmi"],
                    )
                )

        return violations


class QC003CXRailMissing(BaseRule):
    """QC-003: CX (core logic) power rail not present in power tree.

    Basis: sdm845.dtsi.  CX and MX are no regulators but domains of rpmhpd, used
    as ``power-domains = <&rpmhpd SDM845_CX>``; a provider without
    #power-domain-cells offers neither.  "vreg_pmu_btcmx_0p85" and
    "vreg_pmu_wlcx_0p8" (qcs9100-ride.dts) are rails of the Wi-Fi chip.
    """

    code = "QC-003"
    name = "CX Power Rail Missing"
    description = (
        "The CX rail is the primary logic supply on Qualcomm SoCs.  "
        "It must be present as a power-domain or regulator node."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if model.is_partial or any(
            "#power-domain-cells" in node.properties for node in _rpm_domain_providers(model)
        ) or not soc_has(context.soc_name, "power_domain_provider"):
            return violations

        has_cx = any(
            re.fullmatch(r"((vdd|vreg)_?)?cx", n.lower())
            for n in model.power_tree.nodes
        )
        has_mx = any(
            re.fullmatch(r"((vdd|vreg)_?)?mx", n.lower())
            for n in model.power_tree.nodes
        )

        for rail, present in [("cx", has_cx), ("mx", has_mx)]:
            if not present:
                violations.append(
                    self._create_violation(
                        message=f"Required Qualcomm power rail '{rail}' not defined in power tree.",
                        impact=(
                            f"All devices in the '{rail}' power domain will fail to probe; "
                            "deep sleep is broken without CX/MX vote management."
                        ),
                        suggestion=(
                            f"Ensure the rpmhpd node exposes the '{rail}' power domain, "
                            f"or add a regulator named vdd_{rail} that maps to the PMIC rail."
                        ),
                        location="/power-controller",
                        affected_nodes=[rail],
                    )
                )

        return violations


def register_qualcomm_power_rules(registry, soc_name: str) -> None:
    """Register Qualcomm power domain rules."""
    registry.register(QC001RPMhMissing(), soc_name)
    registry.register(QC002SPMIMissing(), soc_name)
    registry.register(QC003CXRailMissing(), soc_name)
