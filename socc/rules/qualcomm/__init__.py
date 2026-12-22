"""Qualcomm rule set initializer."""

from .power_rules import (
    QC001RPMhMissing, QC002SPMIMissing, QC003CXRailMissing,
    register_qualcomm_power_rules,
)
from .clock_rules import (
    QC101GCCMissing, QC102InvalidClockFrequency, QC103SubsystemFirmwareMissing,
    register_qualcomm_clock_rules,
)
from .gpio_rules import (
    QC201TLMMControllerMissing, QC202TLMMVoltageConflict, QC203UARTDebugNodeMissing,
    register_qualcomm_gpio_rules,
)
# not specific to Rockchip
from ..rockchip.power_rules import PD001SupplyNotFound, PD003RegulatorCircularDependency


# Qualcomm SoC family names recognized by this rule set.
# Use the "qcom,<soc>" compatible prefix (without the "qcom," part here).
QUALCOMM_SOC_NAMES = {
    "sdm845",     # Snapdragon 845 — DB845c, various phones
    "sm8250",     # Snapdragon 865 — RB5, flagship phones (2020)
    "sm8150",     # SM8150, SA8155P
    "sm8350",     # Snapdragon 888 — RB5 Gen2
    "sm8450",     # Snapdragon 8 Gen1
    "sc7180",     # SC7180 — ARM Chromebooks (Acer Spin 513, HP x2 11)
    "sc7280",     # SC7280 / Snapdragon 7c Gen2 — Chromebooks
    "sc8280xp",   # Snapdragon 8cx Gen3 — ThinkPad X13s, Surface Pro 9 (5G)
    "qcs6490",    # QCS6490 / Snapdragon 778G industrial — Qualcomm RB3 Gen2
    "qcs9100",    # QCS9100 — edge AI platform (preview)
    "msm8996",    # MSM8996, APQ8096 — DB820c
    "msm8998",    # Snapdragon 835 (legacy, still seen in dev boards)
    # with data from mainline, see scripts/gen_soc_data.py for the dtsi
    "eliza",
    "glymur",
    "ipq5018",
    "ipq5210",
    "ipq5332",
    "ipq5424",
    "ipq6018",
    "ipq8074",
    "ipq9574",
    "ipq9650",
    "msm8916",
    "msm8939",
    "nord",
    "qcm2290",
    "qcs404",
    "qcs8300",
    "qdu1000",
    "sar2130p",
    "sdm660",
    "sdx75",
    "shikra",
    "sm4450",
    "sm6115",
    "sm6150",
    "sm8550",
    "sm8650",
    "x1e80100",
    "x1p42100",
}


def register_qualcomm_rules(registry, soc_name: str) -> None:
    """Register all Qualcomm validation rules for *soc_name*.

    Args:
        registry: Rule registry instance.
        soc_name: SoC name, e.g. ``"sdm845"`` or ``"sm8250"``.
    """
    register_qualcomm_power_rules(registry, soc_name)
    register_qualcomm_clock_rules(registry, soc_name)
    register_qualcomm_gpio_rules(registry, soc_name)
    registry.register(PD001SupplyNotFound(), soc_name)
    registry.register(PD003RegulatorCircularDependency(), soc_name)


__all__ = [
    "register_qualcomm_rules",
    "QUALCOMM_SOC_NAMES",
    "QC001RPMhMissing",
    "QC002SPMIMissing",
    "QC003CXRailMissing",
    "QC101GCCMissing",
    "QC102InvalidClockFrequency",
    "QC103SubsystemFirmwareMissing",
    "QC201TLMMControllerMissing",
    "QC202TLMMVoltageConflict",
    "QC203UARTDebugNodeMissing",
]
