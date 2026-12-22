"""Vendor-kernel-to-mainline compatibility audit rules (COMP-1xx series).

COMP-101  Deprecated Vendor BSP Binding Detected

Vendor kernel trees (Rockchip, Allwinner, Amlogic, NXP, Qualcomm BSP) often
carry compatible strings, DT properties, or node names that were renamed,
split, or removed before or during mainline upstreaming.  A DTS written
against a vendor 5.10/6.1 BSP kernel may fail to compile, trigger binding
warnings, or silently misconfigure hardware under mainline 6.6+.

This module contains a curated database of known vendor-to-mainline binding
renames, maintained manually from upstream Linux DT binding changelogs and
commit history.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

from socc.model import SoC, Violation
from socc.rules._vendor_tree import is_vendor_tree
from socc.rules.base import BaseRule, CheckContext


# ── Deprecated binding database ───────────────────────────────────────────────
#
# Format:
#   vendor_compatible_string: (mainline_replacement, since_kernel, description)
#
# "since_kernel" is the first mainline version where the replacement is
# required; the deprecated name may still compile on older kernels.
#
# A string that a mainline dtsi uses is not deprecated.  rk3399-base.dtsi has
# "rockchip,rk3399-vop-big" and "-vop-lit", sun6i-a31.dtsi "allwinner,sun6i-a31-dma",
# sun4i-a10.dtsi "allwinner,sun4i-a10-tcon", msm8916.dtsi "qcom,smd-rpm".

@dataclass
class _BindingEntry:
    replacement: str        # mainline compatible string, "" if mainline has none
    since_kernel: str       # e.g. "6.8"
    description: str        # one-line explanation of what changed


_DEPRECATED_BINDINGS: Dict[str, _BindingEntry] = {

    # ── Rockchip ──────────────────────────────────────────────────────────────

    # VOP (display pipeline) — rk3588
    "rockchip,rk3588-vop-core": _BindingEntry(
        replacement="rockchip,rk3588-vop",
        since_kernel="6.8",
        description="VOP compatible split into -vop/-vop2; vendor BSP used -vop-core",
    ),
    # Crypto
    "rockchip,rk3588s-crypto": _BindingEntry(
        replacement="",
        since_kernel="",
        description="Mainline has no binding for the RK3588 crypto engine",
    ),
    # CRU / clock
    "rockchip,rk3568-pmu-cru": _BindingEntry(
        replacement="rockchip,rk3568-pmucru",
        since_kernel="5.15",
        description="Hyphen placement changed during upstream review",
    ),
    # RGA (2D accelerator)
    "rockchip,rga2": _BindingEntry(
        replacement="rockchip,rk3288-rga",
        since_kernel="6.1",
        description="RGA2 renamed to match the hardware generation",
    ),
    # ISP
    "rockchip,rkisp1": _BindingEntry(
        replacement="rockchip,rk3399-cif-isp",
        since_kernel="5.11",
        description="Mainline names the ISP per SoC, e.g. isp0@ff910000 in rk3399-base.dtsi",
    ),
    "rockchip,rk3568-hdmi": _BindingEntry(
        replacement="rockchip,rk3568-dw-hdmi",
        since_kernel="6.0",
        description="Mainline names the IP, e.g. hdmi@fe0a0000 in rk356x-base.dtsi",
    ),

    # ── Allwinner ─────────────────────────────────────────────────────────────

    "allwinner,sun50i-h616-ledc": _BindingEntry(
        replacement="",
        since_kernel="",
        description="Mainline has the LED controller of the A100, D1, R329 and A523, "
                    "see allwinner,sun50i-a100-ledc.yaml",
    ),
    "allwinner,sun8i-a83t-de2-mixer": _BindingEntry(
        replacement="allwinner,sun8i-a83t-de2-mixer-0",
        since_kernel="4.20",
        description="Mainline tells the two mixers apart, see sun8i-a83t.dtsi",
    ),

    # ── Amlogic ───────────────────────────────────────────────────────────────

    "amlogic,meson-gxl-vdec": _BindingEntry(
        replacement="amlogic,gxl-vdec",
        since_kernel="5.15",
        description="Vendor used meson- prefix; mainline dropped it for vdec",
    ),
    "amlogic,meson-axg-sound-card": _BindingEntry(
        replacement="amlogic,axg-sound-card",
        since_kernel="5.5",
        description="ASoC sound card binding dropped meson- prefix on upstreaming",
    ),
    "amlogic,meson-g12b-ddr-pll": _BindingEntry(
        replacement="",
        since_kernel="",
        description="Mainline has no DDR PLL node; meson-g12b.dtsi has a "
                    "\"amlogic,g12b-ddr-pmu\" for bandwidth counters",
    ),
    "amlogic,meson-sm1-ao-clkc": _BindingEntry(
        replacement="amlogic,meson-g12a-aoclkc",
        since_kernel="5.6",
        description="SM1 AO clock controller reuses G12A binding",
    ),

    # ── Qualcomm ──────────────────────────────────────────────────────────────

    "qcom,msm-vidc": _BindingEntry(
        replacement="qcom,sm8250-venus",
        since_kernel="5.13",
        description="Venus video codec renamed per-SoC during upstreaming",
    ),
    "qcom,external-bus-interconnect": _BindingEntry(
        replacement="",
        since_kernel="",
        description="Mainline has one node per NoC, named after the SoC, e.g. "
                    "\"qcom,sdm845-config-noc\" in sdm845.dtsi",
    ),
    "qcom,sdm845-cdsp-pil": _BindingEntry(
        replacement="qcom,sdm845-cdsp-pas",
        since_kernel="5.14",
        description="PIL renamed to PAS (Peripheral Authentication Service)",
    ),

    # ── NXP i.MX ──────────────────────────────────────────────────────────────

    "fsl,imx8mm-blk-ctrl": _BindingEntry(
        replacement="fsl,imx8mm-disp-blk-ctrl",
        since_kernel="5.19",
        description="Mainline has one node per subsystem: this one, and "
                    "\"fsl,imx8mm-vpu-blk-ctrl\" for the VPU, see imx8mm.dtsi",
    ),
    "fsl,imx8mp-blk-ctrl": _BindingEntry(
        replacement="fsl,imx8mp-media-blk-ctrl",
        since_kernel="5.19",
        description="Block control nodes got subsystem-specific names",
    ),
    "fsl,imx8-ss-sai": _BindingEntry(
        replacement="fsl,imx8qm-sai",
        since_kernel="5.16",
        description="Generic i.MX8 SAI compatible replaced by per-SoC variant",
    ),
    "fsl,imx-snvs-pwrkey": _BindingEntry(
        replacement="fsl,sec-v4.0-pwrkey",
        since_kernel="5.10",
        description="Mainline names the SNVS power key after the SEC block, "
                    "see snvs-powerkey in imx8mp.dtsi",
    ),
    "fsl,imx8mp-audiomix-blk-ctrl": _BindingEntry(
        replacement="fsl,imx8mp-audio-blk-ctrl",
        since_kernel="6.1",
        description="AudioMix block control compatible simplified",
    ),
}


# ── Helper ────────────────────────────────────────────────────────────────────


def _iter_compatibles(ir_node) -> List[str]:
    """Return all compatible strings for an IRNode as a flat list."""
    compat = ir_node.properties.get("compatible", "")
    if isinstance(compat, (list, tuple)):
        return [str(c) for c in compat]
    if compat:
        return [str(compat)]
    return []


# ── Rule ──────────────────────────────────────────────────────────────────────


class COMP101DeprecatedVendorBinding(BaseRule):
    """COMP-101: Deprecated vendor BSP binding detected.

    Scans all device nodes for compatible strings that are known to be
    vendor BSP-specific or renamed before/during upstreaming to mainline
    Linux.  Using these strings against a mainline kernel causes binding
    probe failures or missing driver attachment.
    """

    code = "COMP-101"
    name = "Deprecated Vendor BSP Binding"
    description = (
        "A compatible string exists only in a vendor BSP kernel (or was "
        "renamed during mainline upstreaming).  The device will not be "
        "recognised by a mainline kernel using this binding."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        if is_vendor_tree(model):
            return []  # its kernel has these drivers, and much more is unknown to mainline
        return self.renamed(model)

    def renamed(self, model: SoC) -> List[Violation]:
        """All of them, for "socc audit bindings", which is asked about mainline."""
        violations: List[Violation] = []
        # model.devices has no *clock* and *power* nodes, e.g. a "rockchip,rk3568-pmu-cru"
        nodes = {node.path: node.name for node in model.nodes.values()}
        keys = {node.path: key for key, node in model.devices.items()}
        for path, name in (nodes or keys).items():
            node_name = keys.get(path, name)
            ir_node = model.nodes.get(path) or model.devices[keys[path]]
            for compat in _iter_compatibles(ir_node):
                entry = _DEPRECATED_BINDINGS.get(compat)
                if entry is None:
                    continue

                violations.append(
                    self._create_violation(
                        message=(
                            f"Deprecated vendor BSP binding: "
                            f"{compat!r} (node: {node_name})"
                        ),
                        impact=(
                            f"{entry.description}. "
                            f"On mainline Linux the device will not match "
                            f"any driver."
                        ),
                        suggestion=(
                            f"Replace {compat!r} with "
                            f"{entry.replacement!r} "
                            f"(mainline {entry.since_kernel}+)."
                            if entry.replacement else
                            "Remove the node, or keep it for the vendor kernel only."
                        ),
                        location=ir_node.path,
                        affected_nodes=[node_name],
                    )
                )

        return violations


def register_compat_rules(registry, soc_name: str = "common") -> None:
    """Register COMP-1xx rules into *registry*."""
    registry.register(COMP101DeprecatedVendorBinding(), soc_name)


__all__ = [
    "COMP101DeprecatedVendorBinding",
    "register_compat_rules",
    "_DEPRECATED_BINDINGS",
]
