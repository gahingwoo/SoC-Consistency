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

from typing import Iterator, List, Optional, Tuple

from socc.model import IRNode, SoC, Violation
from socc.model.soc import _flatten
from socc.rules._mainline import mainline_data
from socc.rules._vendor_tree import is_like_mainline
from socc.rules.base import BaseRule, CheckContext, iter_compatibles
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


def is_attached(node: IRNode) -> bool:
    """True if the node names its IOMMU; PCIe hosts use iommu-map (sdm845.dtsi)."""
    return "iommus" in node.properties or "iommu-map" in node.properties


def detached_masters(model: SoC, soc_name: str) -> Iterator[IRNode]:
    """Enabled devices that every mainline board attaches to an IOMMU, but not this one.

    Which device sits behind an IOMMU is a fact of the SoC that its name does not
    tell: sun50i-h6.dtsi attaches the display mixer and the video engine to
    iommu@30f0000, and neither usb@5101000 nor gpu@1800000.  In sm8250.dtsi it
    is the "snps,dwc3" node inside usb@a6f8800 that has iommus, not the wrapper.
    So the list comes from mainline (``iommu_masters`` in the data file).
    """
    masters = mainline_data(soc_name).get("iommu_masters", ())
    for node in model.nodes.values():
        compatibles = iter_compatibles(node)
        # Up to 6.18, usb@a6f8800 in x1e80100.dtsi is a wrapper; its child has the iommus
        if (compatibles and compatibles[0] in masters and not is_attached(node)
                and not any(is_attached(child) for child in node.children
                            if child.name.startswith(node.name.partition("@")[0] + "@"))
                and model.is_enabled(node)):
            yield node


def _is_covered(node: IRNode) -> bool:
    """True if the node, one inside it or one around it is attached to an IOMMU."""
    def below(n: IRNode) -> bool:
        return is_attached(n) or any(below(child) for child in n.children)

    current = node.parent
    while current is not None:
        if is_attached(current):
            return True
        current = current.parent
    return below(node)


def unprotected_masters(model: SoC, soc_name: str) -> List[IRNode]:
    """Devices that should be behind an IOMMU of this SoC but are not.

    Shared by DMA-001 and SEC-201.  Without `iommu_masters` for the SoC the devices are
    recognised by their compatible, but not on a SoC that mainline data does not cover
    or in a vendor tree: many masters have no IOMMU by design (gpu@53100000 in NXP's
    imx8qm.dtsi, usb@200000 behind the PCIe of the BCM2712).
    """
    if model.is_partial or not (
            model.is_built_on("rockchip") or is_like_mainline(model, soc_name)):
        return []
    if "iommu_masters" in mainline_data(soc_name):
        return list(detached_masters(model, soc_name))
    nodes = model.nodes or model.devices
    if not any(_is_iommu_controller(_compat_str(node.properties)) for node in nodes.values()):
        return []  # nothing to attach to
    if model.is_built_on("rockchip"):
        # Rockchip has one IOMMU per device, so an unused one tells which device
        return [master for _, master in _unused_iommus(model) if master is not None]
    found: List[IRNode] = []
    for node in nodes.values():
        compat = _compat_str(node.properties)
        if (_is_dma_master(compat, node.properties) and not _is_iommu_controller(compat)
                # a virtual device that only groups the display nodes
                and "display-subsystem" not in compat
                and model.is_enabled(node) and not _is_covered(node)
                # the port or the core inside a reported PCIe or USB node
                and not any(node.parent is master for master in found)):
            found.append(node)
    return found


# ─────────────────────────────────────────────────────────────────────────────


class DMA001MissingIommuBinding(BaseRule):
    """DMA-001: DMA-capable device lacks ``iommus`` property.

    Reported are the devices of unprotected_masters().  A SoC without an IOMMU
    has none.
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
        if model.is_built_on("rockchip"):
            return self._check_unused_iommus(model)
        known = "iommu_masters" in mainline_data(context.soc_name)
        return [self._create_violation(
            message=(
                f"Device '{node.name}' ({iter_compatibles(node)[0]!r}) has no 'iommus' property"
                + (f", but every mainline {context.soc_name} board attaches it to an IOMMU."
                   if known else ", although it is a DMA bus master and the SoC has an IOMMU.")
            ),
            impact="Its DMA is not translated: it fails, or reaches all of the memory.",
            suggestion="Restore the iommus (PCIe: iommu-map) property of the SoC dtsi.",
            location=node.path,
            affected_nodes=[node.name],
        ) for node in unprotected_masters(model, context.soc_name)]

    def _check_unused_iommus(self, model: SoC) -> List[Violation]:
        violations: List[Violation] = []
        for iommu, master in _unused_iommus(model):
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


def _unused_iommus(model: SoC) -> Iterator[Tuple[IRNode, Optional[IRNode]]]:
    """Yield enabled IOMMUs that no device is attached to, and the device they serve.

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
    for iommu in model.nodes.values():
        if ("#iommu-cells" not in iommu.properties or iommu.path in used
                or not model.is_enabled(iommu) or model.is_partial):
            continue
        yield iommu, _master_below(model, iommu)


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
                    if model.may_be_elsewhere(ref):
                        continue  # e.g. defined in the base tree of an overlay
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
