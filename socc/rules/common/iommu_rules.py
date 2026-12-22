"""IOMMU/SMMU binding audit rules (DMA series).

DMA-capable devices that lack ``iommus`` entries bypass the IOMMU entirely.
On Rockchip RK3588, Qualcomm SM8250/SC7180, NXP i.MX8MP and similar SoCs
with an IOMMU/SMMU, this causes:

  * Silent DMA mapping without memory isolation
  * Potential information leakage between subsystems
  * Kernel WARN at driver probe ("no iommu group")
  * IOMMU security boundaries violated (OWASP A01 / memory safety)

Rules
─────
DMA-001  DMA-capable device node lacks required ``iommus`` property
DMA-002  ``iommus`` phandle references an undefined IOMMU controller
"""

from __future__ import annotations

from typing import List, Optional

from socc.model import SoC, Violation
from socc.model.soc import _flatten
from socc.rules.base import BaseRule, CheckContext
from socc.rules.common._classifiers import (
    compat_str as _compat_str,
    is_iommu_controller as _is_iommu_controller,
    is_dma_master,
)


def _is_dma_master(compat: str, props: dict = None) -> bool:
    """Return True only when the node is a direct DMA *client* of the IOMMU.

    Excludes syscons, connector stubs, DMA-engine clients that declare
    ``dmas``, and the DMA controller nodes (pl330 / axi-dmac) themselves.
    """
    return is_dma_master(compat, props, exclude_dma_engines=True)


# ─────────────────────────────────────────────────────────────────────────────


class DMA001MissingIommuBinding(BaseRule):
    """DMA-001: DMA-capable device lacks ``iommus`` property.

    On SoCs that have an IOMMU (see ``iommu_controllers`` in the constraint
    metadata), every DMA bus master must declare ``iommus = <&iommu DOMAIN_ID>``
    to be assigned to an isolation group.  Devices without this binding bypass
    the IOMMU and can address all of physical memory unconstrained.

    The rule is suppressed when no IOMMU controller exists in the model
    (i.e. the SoC genuinely has no IOMMU) to avoid false positives on
    microcontroller-class SoCs.
    """

    code = "DMA-001"
    name = "DMA-Capable Device Missing IOMMU Binding"
    description = (
        "A DMA-capable device node does not declare ``iommus``.  "
        "On SoCs with an IOMMU/SMMU, this bypasses memory isolation and "
        "allows the device to access all of physical memory unconstrained."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if not model.devices:
            return violations

        # Detect whether this SoC has any IOMMU controller nodes.
        # If there are none, skip the rule (bare-metal SoCs without IOMMU).
        iommu_controllers: List[str] = []
        for dev_name, dev_node in model.devices.items():
            compat = _compat_str(dev_node.properties)
            if _is_iommu_controller(compat):
                iommu_controllers.append(dev_name)

        # Also accept an explicit list from constraint metadata.
        meta_controllers = context.metadata.get("iommu_controllers", [])
        iommu_controllers = iommu_controllers or meta_controllers

        if not iommu_controllers:
            return violations  # SoC has no IOMMU — rule is N/A

        if model.is_built_on("rockchip"):
            # Rockchip has one IOMMU per device; elsewhere (arm,smmu) devices
            # share one, so each has to be judged by itself, as below.
            return self._check_unused_iommus(model)

        for dev_name, dev_node in model.devices.items():
            compat = _compat_str(dev_node.properties)
            if not _is_dma_master(compat, dev_node.properties):
                continue
            if _is_iommu_controller(compat):
                continue  # skip the controller itself
            # display-subsystem is a virtual bus aggregator, not a DMA master itself.
            if "display-subsystem" in compat:
                continue
            has_iommus = dev_node.has_property("iommus")
            if not has_iommus:
                violations.append(self._create_violation(
                    message=(
                        f"Device '{dev_name}' ({compat.split()[0]!r}) is a DMA "
                        f"bus master but has no 'iommus' property."
                    ),
                    impact=(
                        "Without an IOMMU group assignment the device can perform "
                        "DMA to any physical address.  This bypasses memory "
                        "isolation and may allow information leakage between "
                        "subsystems or overwrite kernel memory."
                    ),
                    suggestion=(
                        f"Add an iommus binding to {dev_name!r}, e.g.:\n"
                        f"  &{dev_name} {{\n"
                        f"      iommus = <&{iommu_controllers[0]} 0>;\n"
                        f"  }};\n"
                        "Replace 0 with the correct IOMMU stream/domain ID from "
                        "the SoC TRM."
                    ),
                    location=f"/{dev_name}",
                    affected_nodes=[dev_name],
                ))
        return violations


    def _check_unused_iommus(self, model: SoC) -> List[Violation]:
        """Report enabled IOMMUs that no device is attached to.

        A device without ``iommus`` is normal: rk3588-base.dtsi has none on
        gpu (it has its own MMU), usb, pcie (``iommu-map``) or csi.  An enabled
        IOMMU nobody uses is not; every enabled one on the mainline Rockchip
        boards is referenced.  The device it serves is the one just below it,
        e.g. rga@fdb60000 and iommu@fdb60f00.
        """
        used = set()
        for node in model.nodes.values():
            for _, target, _ in model.phandle_args(
                node.properties.get("iommus", []), "#iommu-cells"
            ):
                if target is not None:
                    used.add(target.path)
            # iommu-map = <rid-base &iommu iommu-base length>
            for cell in _flatten(node.properties.get("iommu-map", [])):
                target = model.resolve(cell)
                if target is not None:
                    used.add(target.path)
        violations: List[Violation] = []
        for iommu in model.nodes.values():
            if ("#iommu-cells" not in iommu.properties or iommu.path in used
                    or not model.is_enabled(iommu) or model.is_overlay):
                continue
            master = _master_below(model, iommu)
            subject = f"Device '{master.name}'" if master is not None else "No device"
            detail = (
                f"has no 'iommus' property, while the enabled IOMMU '{iommu.name}' "
                f"next to it is not used by any device."
                if master is not None else f"uses the enabled IOMMU '{iommu.name}'."
            )
            violations.append(self._create_violation(
                message=f"{subject} {detail}",
                impact="The IOMMU translates nothing; the device it serves uses physical addresses.",
                suggestion="Reference the IOMMU from the device it serves, or disable it.",
                location=(master or iommu).path,
                affected_nodes=[n.name for n in (master, iommu) if n is not None],
            ))
        return violations


def _unit_address(node) -> Optional[int]:
    try:
        return int(node.name.partition("@")[2], 16)
    except ValueError:
        return None


def _master_below(model: SoC, iommu):
    """The enabled sibling with the highest address below *iommu*, within 64 KiB."""
    address = _unit_address(iommu)
    if address is None or iommu.parent is None:
        return None
    candidates = [
        (a, n) for n in iommu.parent.children for a in [_unit_address(n)]
        if a is not None and address - 0x10000 < a < address
        and "#iommu-cells" not in n.properties and "iommus" not in n.properties
        and model.is_enabled(n)
    ]
    return max(candidates, key=lambda c: c[0])[1] if candidates else None


class DMA002IommuPhandelUndefined(BaseRule):
    """DMA-002: ``iommus`` phandle references an undefined IOMMU controller.

    The label referenced inside ``iommus = <&label ...>`` must resolve to an
    existing IOMMU controller node.  A dangling phandle reference produces a
    dtc compile warning and causes the kernel to silently skip IOMMU setup for
    the device.
    """

    code = "DMA-002"
    name = "IOMMU Phandle Undefined"
    description = (
        "The ``iommus`` property references an IOMMU controller that is not "
        "defined in the device tree.  The kernel will skip IOMMU attachment "
        "for this device, leaving it unconstrained."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        # Basis: rk3588-base.dtsi, e.g. `iommus = <&rknn_mmu_0>;` where the
        # label belongs to `rknn_mmu_0: iommu@fdab9000`.  A label names a node,
        # it is not the node's name, so resolve it before judging the target.
        violations: List[Violation] = []
        for node in model.nodes.values():
            if "iommus" not in node.properties:
                continue
            for ref, target, _ in model.phandle_args(
                node.properties["iommus"], "#iommu-cells"
            ):
                if target is None:
                    if model.is_overlay:
                        continue  # defined in the base tree
                    problem = "is not defined anywhere in the device tree"
                elif ("#iommu-cells" in target.properties
                        or _is_iommu_controller(_compat_str(target.properties))):
                    continue
                else:
                    problem = f"is {target.path}, which is not an IOMMU controller"
                violations.append(self._create_violation(
                    message=f"Device '{node.name}' iommus references '{ref}', which {problem}.",
                    impact="The device cannot be attached to an IOMMU.",
                    suggestion=(
                        "Point iommus at the label of the IOMMU node that serves "
                        "this device."
                    ),
                    location=node.path,
                    affected_nodes=[node.name, str(ref)],
                ))
        return violations


# ── Registration ──────────────────────────────────────────────────────────────


def register_iommu_rules(registry, soc_name: str = "common") -> None:
    """Register all DMA/IOMMU rules into *registry*."""
    registry.register(DMA001MissingIommuBinding(), soc_name)
    registry.register(DMA002IommuPhandelUndefined(), soc_name)


__all__ = [
    "DMA001MissingIommuBinding",
    "DMA002IommuPhandelUndefined",
    "register_iommu_rules",
]
