"""Qualcomm clock domain rules.

Qualcomm platforms use a Global Clock Controller (GCC) as the primary
clock provider, plus optional sub-system clock controllers (CAMcc, DISPcc,
VIDEOcc, GPUcc).  The GCC node is mandatory.

Key pitfalls:
- GCC node missing entirely (most other devices fail to get clocks)
- Wrong compatible string (mismatched SoC variant)
- DSP/subsystem clocks referenced without the corresponding clock controller
"""

import re
from typing import List

from socc.model import SoC, Violation
from .._mainline import mainline_data
from .._peripherals import operating_points
from ..base import BaseRule, CheckContext, iter_compatibles
from .power_rules import soc_has


class QC101GCCMissing(BaseRule):
    """QC-101: Global Clock Controller (GCC) node missing."""

    code = "QC-101"
    name = "GCC Clock Controller Missing"
    description = (
        "The Global Clock Controller (GCC) is the primary clock provider on "
        "Qualcomm SoCs.  Its absence means most peripheral clocks are unavailable."
    )
    severity = "error"

    # "qcom,gcc-sm8250" (sm8250.dtsi) or "qcom,sa8775p-gcc" (lemans.dtsi)
    _GCC_RE = re.compile(r"^qcom,(gcc-.+|.+-gcc)$")

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        # model.devices has no *clock* nodes
        found = any(
            self._GCC_RE.match(compat)
            for node in (model.nodes or model.devices).values() if model.is_enabled(node)
            for compat in iter_compatibles(node)
        )

        if not found and not model.is_partial and soc_has(context.soc_name, "clock_providers"):
            violations.append(
                self._create_violation(
                    message=(
                        "No Qualcomm GCC (Global Clock Controller) node found. "
                        "GCC is the root clock provider for most SoC peripherals."
                    ),
                    impact=(
                        "USB, PCIe, SPI, I2C, UART, and most other peripherals "
                        "will fail to obtain clocks and will not probe."
                    ),
                    suggestion=(
                        "Add a GCC clock controller node, e.g.:\n"
                        "  gcc: clock-controller@100000 {\n"
                        "    compatible = \"qcom,gcc-sdm845\";\n"
                        "    reg = <0 0x00100000 0 0x1f0000>;\n"
                        "    #clock-cells = <1>;\n"
                        "    #reset-cells = <1>;\n"
                        "    #power-domain-cells = <1>;\n"
                        "  };"
                    ),
                    location="/soc",
                    affected_nodes=["gcc"],
                )
            )

        return violations


class QC102InvalidClockFrequency(BaseRule):
    """QC-102: CPU or GPU operating point above those of the mainline boards.

    E.g. opp-670000000 in the opp-table of gpu@3d00000 (sm8250.dtsi).  `max_opp` in
    the data file is the highest one on any mainline board of the SoC.  The limits for
    clocks of a hand-built model are rough and unverified.
    """

    code = "QC-102"
    name = "Clock Frequency Outside OPP Bounds"
    description = (
        "CPU or GPU operating points must not exceed the highest one that a mainline "
        "board of the SoC has in its OPP tables."
    )
    severity = "warning"

    # Conservative sanity limits per SoC class (Hz)
    _MAX_CPU_HZ = 3_200_000_000   # 3.2 GHz — highest Snapdragon prime core
    _MAX_GPU_HZ = 1_000_000_000   # 1.0 GHz — headroom for Adreno 7xx
    _REF_XO_HZ = 19_200_000       # Qualcomm XO

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for block, used in mainline_data(context.soc_name).get("max_opp", {}).items():
            for opp, rate in operating_points(model, block):
                if rate <= used["hz"]:
                    continue
                violations.append(self._create_violation(
                    message=(
                        f"{block.upper()} operating point {opp.name!r} is {rate / 1e6:g} MHz; the "
                        f"highest on {used['boards']} mainline {context.soc_name} board(s) is "
                        f"{used['hz'] / 1e6:g} MHz."
                    ),
                    impact=f"No mainline board runs the {block.upper()} of this SoC so fast.",
                    suggestion="Check the speed grade of the part, then correct or remove the OPP.",
                    location=opp.path,
                    affected_nodes=[opp.name],
                ))

        for node_name, clock_node in model.clock_tree.clocks.items():
            freq = clock_node.rate
            if not freq:
                continue

            if "cpu" in node_name.lower() and freq > self._MAX_CPU_HZ:
                violations.append(
                    self._create_violation(
                        message=(
                            f"CPU clock {node_name!r} set to {freq / 1e6:.0f} MHz, "
                            f"which exceeds the Qualcomm max of {self._MAX_CPU_HZ / 1e6:.0f} MHz."
                        ),
                        impact="The clock is above any known Snapdragon CPU; the system may be unstable.",
                        suggestion="Set frequency to the SoC's peak OPP; consult the ACPM/LMFS table.",
                        location=f"/cpus/{node_name}",
                        affected_nodes=[node_name],
                    )
                )
            elif "gpu" in node_name.lower() and freq > self._MAX_GPU_HZ:
                violations.append(
                    self._create_violation(
                        message=(
                            f"GPU clock {node_name!r} set to {freq / 1e6:.0f} MHz, "
                            f"exceeds Adreno maximum."
                        ),
                        impact="GPU over-frequency causes lockups under 3D load.",
                        suggestion="Use the peak OPP from the gpucc OPP table.",
                        location=f"/gpu/{node_name}",
                        affected_nodes=[node_name],
                    )
                )

        return violations


class QC103SubsystemFirmwareMissing(BaseRule):
    """QC-103: DSP/subsystem firmware load path not declared.

    `remoteprocs_with_firmware` in the data file lists the compatibles that have a
    firmware-name on every mainline board that enables them, e.g.
    "qcom,sdm845-adsp-pas".  Without the property the driver looks for a generic file
    name; the enabled "qcom,sm8250-adsp-pas" of sm8250-sony-xperia-edo-pdx203.dts does
    so on purpose or by mistake, which is why that one is not listed.
    """

    code = "QC-103"
    name = "Subsystem Firmware Node Missing"
    description = (
        "Qualcomm DSP subsystems (ADSP, CDSP, MODEM) require a remoteproc node "
        "with a firmware-name property.  Without it, the subsystem will not start "
        "and dependent services (audio, AI, modem) are unavailable."
    )
    severity = "warning"

    _SUBSYSTEM_NODES = ("adsp", "cdsp", "mpss", "slpi")

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        expected = mainline_data(context.soc_name).get("remoteprocs_with_firmware", ())
        for node in model.nodes.values():
            compatibles = iter_compatibles(node)
            if (model.is_overlay or not set(compatibles) & set(expected)
                    or "firmware-name" in node.properties or not model.is_enabled(node)):
                continue
            violations.append(self._create_violation(
                message=(
                    f"Remote processor {node.name!r} ({compatibles[0]}) has no firmware-name, "
                    f"unlike on every mainline {context.soc_name} board that enables it."
                ),
                impact=(
                    "The driver looks for a generic file name; if there is none, the "
                    "subsystem (audio, AI, modem) does not start."
                ),
                suggestion="Add firmware-name with the path of the firmware for this board.",
                location=node.path,
                affected_nodes=[node.name],
            ))

        # Check if any remoteproc/subsystem node is present
        has_remoteproc = any(
            "remoteproc" in dev.lower() or "adsp" in dev.lower() or "cdsp" in dev.lower()
            for dev in model.devices
        )

        # Only warn if there are clock consumers but no remoteproc
        has_subsys_clocks = any(
            any(sub in clk.lower() for sub in self._SUBSYSTEM_NODES)
            for clks in model.device_clocks.values()
            for clk in clks
        )

        if has_subsys_clocks and not has_remoteproc:
            violations.append(
                self._create_violation(
                    message=(
                        "Subsystem clocks are referenced but no remoteproc/subsystem node found. "
                        "ADSP/CDSP firmware will not be loaded."
                    ),
                    impact="Audio routing via ADSP and AI inference via CDSP will be unavailable.",
                    suggestion=(
                        "Add remoteproc nodes for each required subsystem:\n"
                        "  remoteproc@17300000 {\n"
                        "    compatible = \"qcom,sm8250-adsp-pas\";\n"
                        "    firmware-name = \"qcom/sm8250/adsp.mbn\";\n"
                        "  };"
                    ),
                    location="/soc",
                    affected_nodes=list(self._SUBSYSTEM_NODES),
                )
            )

        return violations


def register_qualcomm_clock_rules(registry, soc_name: str) -> None:
    """Register Qualcomm clock rules."""
    registry.register(QC101GCCMissing(), soc_name)
    registry.register(QC102InvalidClockFrequency(), soc_name)
    registry.register(QC103SubsystemFirmwareMissing(), soc_name)
