"""Security isolation audit rules (SEC-2xx series).

Checks DTS configurations for TrustZone / TEE isolation violations that
could allow a Normal-world process or DMA master to access Secure-world
memory or peripherals.

SEC-201  Secure carveout overlaps a DMA master's accessible range
SEC-202  Cryptographic / security peripheral accessible from Normal-world
SEC-203  Debug-triggering interface left enabled (JTAG, CoreSight, ETM)
SEC-204  Trusted firmware (ATF/OP-TEE) region is writeable from NS-DMA

These rules are *static DTS* checks — they cannot replace a full TrustZone
security review, but they catch the most common misconfiguration patterns
that lead to CVEs.
"""

from __future__ import annotations

import re
from typing import FrozenSet, List, Optional, Tuple

from socc.explain import mainline_compatibles
from socc.model import SoC, Violation
from socc.rules._mainline import mainline_data
from socc.rules._vendor_tree import is_like_mainline
from socc.rules.base import BaseRule, CheckContext, iter_compatibles
from socc.rules.common._classifiers import is_dma_master
from socc.rules.common.iommu_rules import unprotected_masters


# ── Classifier sets ───────────────────────────────────────────────────────────

_SECURE_NAME_KEYWORDS: FrozenSet[str] = frozenset({
    "optee", "op-tee", "tee", "trustzone", "tz",
    "secure", "atf", "tfa", "trusted",
    "sec-region", "fw-ddr",
})

_CRYPTO_COMPAT: FrozenSet[str] = frozenset({
    "crypto", "trng", "rng", "prng",
    "otp", "efuse",
    "secure-rtc",
    "trusty",
    "rockchip,rk3588-crypto",
    "arm,cryptocell",
    "qcom,crypto",
    "mxs-dcp",
    "caam",
})

_DEBUG_COMPAT: FrozenSet[str] = frozenset({
    "coresight", "arm,etm", "arm,ptm", "arm,cti",
    "jtag",
})

_SECURE_MEM_PROPS: FrozenSet[str] = frozenset({
    "no-map", "reusable",
})


def _get_compatible_str(props: dict) -> str:
    compat = props.get("compatible", "")
    if isinstance(compat, (list, tuple)):
        return " ".join(str(c) for c in compat).lower()
    return str(compat).lower()


def _has_kw(text: str, kws: FrozenSet[str]) -> bool:
    return any(kw in text for kw in kws)


def _names_secure_memory(text: str) -> bool:
    """Match whole words, so that "arm,smmu-v3" or "steer" do not count."""
    words = f"-{re.sub(r'[^a-z0-9]+', '-', text.lower())}-"
    return any(f"-{kw}-" in words for kw in _SECURE_NAME_KEYWORDS)


def _get_reg_range(props: dict) -> Optional[Tuple[int, int]]:
    """Extract (base_addr, size) from a reg property if possible."""
    reg = props.get("reg")
    if isinstance(reg, (list, tuple)) and len(reg) >= 2:
        try:
            return (int(reg[0]), int(reg[1]))
        except (TypeError, ValueError):
            pass
    return None


def _ranges_overlap(a_start: int, a_size: int, b_start: int, b_size: int) -> bool:
    a_end = a_start + a_size
    b_end = b_start + b_size
    return a_start < b_end and b_start < a_end


# ── SEC-201 ───────────────────────────────────────────────────────────────────


class SEC201SecureMemoryLeakage(BaseRule):
    """SEC-201: DMA master may access OP-TEE / secure carveout memory.

    Looks for reserved-memory nodes that are marked ``no-map`` (typically
    OP-TEE, TF-A, or TEE carveouts) and for DMA-capable peripherals.  If a
    DMA master has an accessible memory window that overlaps the secure
    carveout the rule fires.

    Reported are a DMA master whose ``memory-region`` is a secure region (error)
    and, on a SoC with an IOMMU, a master that lost its place behind it while
    secure regions exist (warning; see unprotected_masters).  A master that is not
    behind an IOMMU in mainline either is no finding: sm8250-xiaomi-elish-boe.dts
    has a secure region and pcie@1c00000 with iommu-map, and TrustZone keeps
    other masters out of its memory without the help of Linux.
    """

    code = "SEC-201"
    name = "DMA Master May Access Secure Memory Carveout"
    description = (
        "A DMA-capable peripheral (VPU, GPU, ISP, DMA controller) has "
        "potential access to a memory region marked no-map, which is "
        "typically used for OP-TEE / TF-A secure carveouts.  Exploitation "
        "can leak TrustZone secrets or allow privilege escalation."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        # Find the secure memory regions.  model.devices leaves out the children
        # of /reserved-memory.  no-map alone does not make a region secure:
        # rk3588-base.dtsi marks the SCMI shmem@10f000 no-map.
        secure_nodes = [
            (name, node)
            for name, node in (
                ((n.name, n) for n in model.nodes.values()
                 if n.parent is not None and n.parent.name == "reserved-memory") if model.nodes
                else model.devices.items()
            )
            if "reg" in node.properties and (
                _names_secure_memory(name)
                or _names_secure_memory(_get_compatible_str(node.properties))
            )
        ]

        if not secure_nodes:
            return []

        secure_ranges: List[Tuple[str, int, int]] = []
        for sname, snode in secure_nodes:
            r = _get_reg_range(snode.properties)
            if r:
                secure_ranges.append((sname, r[0], r[1]))

        unprotected = {node.path for node in unprotected_masters(model, context.soc_name)}

        for dev_name, dev_node in model.devices.items():
            if not model.is_enabled(dev_node):
                continue
            compat = _get_compatible_str(dev_node.properties)
            overlaps_secure = False
            overlap_name = ""
            mem_region = dev_node.properties.get("memory-region")
            # A DMA engine (pl330 / axi-dmac) can itself reach secure memory, so
            # — unlike the IOMMU rule — we do *not* exclude controller nodes here.
            # The key may be a path; only the name of the node itself counts.
            if mem_region and "display-subsystem" not in compat and is_dma_master(
                compat, dev_node.properties,
                name=dev_node.name, match_name=True, exclude_dma_engines=False,
            ):
                mem_str = str(mem_region).lower()
                for _, region, _ in model.phandle_args(mem_region, None):
                    if any(region is node for _, node in secure_nodes):
                        overlaps_secure, overlap_name = True, region.name
                for sname, _ in secure_nodes:
                    if sname.lower() in mem_str:
                        overlaps_secure = True
                        overlap_name = sname
                        break

            if (overlaps_secure or dev_node.path in unprotected) and secure_ranges:
                severity = "error" if overlaps_secure else "warning"
                msg = (
                    f"DMA master {dev_name!r} "
                    + (
                        f"has memory-region pointing at secure node {overlap_name!r}."
                        if overlaps_secure
                        else "is not attached to the IOMMU (iommus property missing) while "
                             "secure carveout(s) exist in the system."
                    )
                )
                violations.append(
                    self._create_violation(
                        message=msg,
                        impact=(
                            "Only the TrustZone memory firewall, if the firmware sets it "
                            "up, keeps this master away from the secure memory."
                        ),
                        suggestion=(
                            f"Point memory-region of {dev_name} at a region that is not "
                            f"reserved for the secure world."
                            if overlaps_secure else
                            f"Restore the iommus (PCIe: iommu-map) property that the .dtsi of "
                            f"the SoC gives {dev_name}."
                        ),
                        location=dev_node.path,
                        affected_nodes=[dev_name] + [sn for sn, _ in secure_nodes],
                        severity=severity,
                    )
                )

        return violations


# ── SEC-202 ───────────────────────────────────────────────────────────────────


def is_security_block(node) -> bool:
    """True for a crypto engine, RNG, fuse block or CAAM job ring of the SoC.

    A chip on I2C or SPI (imx8mp-ultra-mach-sbc.dts, crypto@35, an ATECC508A) is
    none: it does not belong to TrustZone.  Nor is a cell layout inside a fuse
    block (rk3568-qnap-ts233.dts, nvmem-layout).
    """
    compat = _get_compatible_str(node.properties)
    if not compat or "fixed-layout" in compat:
        return False
    if {"user-otp", "factory-otp"} & set(iter_compatibles(node)):
        return False  # part of a flash chip: otp-1 in fsl-ls1028a-kontron-sl28.dts
    if node.parent is not None and node.parent.properties.get("#size-cells") in (0, [0]):
        return False
    return (_has_kw(compat, _CRYPTO_COMPAT) or _has_kw(node.name.lower(), _CRYPTO_COMPAT)
            or "sec-v4.0-job-ring" in compat)


def _is_reserved(node, soc_name: str) -> bool:
    """True if mainline does not hand this block to Linux.

    ``security_blocks`` in the data file has the compatibles of the blocks that
    the SoC dtsi enables for every board (sm8250.dtsi: crypto@1dfa000,
    rng@793000, efuse@784000) or some board does (fsl-lx2160a-rdb.dts:
    crypto@8000000), and the nodes disabled on all of them: in imx8mp.dtsi jr@1000,
    the first job ring of the CAAM, is off while jr@2000 and jr@3000 are on.
    """
    blocks = mainline_data(soc_name).get("security_blocks")
    if blocks is None:
        return not _is_normal_world_block(node)
    if not set(iter_compatibles(node)) & mainline_compatibles():
        # The block of another kernel release: crypto@10320000 of mt7986a.dtsi was
        # "inside-secure,safexcel-eip97" in 6.18
        return False
    return node.name in blocks["disabled"] or not (
        set(iter_compatibles(node)) & set(blocks["enabled"]))


def _is_normal_world_block(node) -> bool:
    """Rockchip RNG and OTP blocks that mainline drives from Linux.

    rk3588-base.dtsi (rng@fe378000, efuse@fecc0000) and rk3576.dtsi
    (rng@2a410000, otp@2a580000) enable them for every board, and so do
    rk3399-base.dtsi and rk3328.dtsi with their crypto engines.
    """
    return any(re.fullmatch(r"rockchip,([a-z0-9]+-(rng|otp|efuse)|rk3(399|328)-crypto)", c)
               for c in iter_compatibles(node))


class SEC202CryptoAccessibleFromNS(BaseRule):
    """SEC-202: Security block enabled that mainline does not give to Linux.

    Linux drives the crypto engine, RNG and fuses of most SoCs, and their dtsi
    enable them, so an enabled block is no finding by itself.  Reported is one
    that the SoC dtsi disables or does not have; see _is_reserved.
    """

    code = "SEC-202"
    name = "Cryptographic Peripheral Accessible from Normal-World"
    description = (
        "A cryptographic engine, TRNG or OTP/eFuse node is enabled that no mainline "
        "board of the SoC gives to Linux.  It may be reserved for the Secure World "
        "(OP-TEE / TF-A)."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if not is_like_mainline(model, context.soc_name):
            return violations  # a vendor kernel and its firmware agree on other blocks

        for dev_name, dev_node in model.devices.items():
            compat = _get_compatible_str(dev_node.properties)
            if (not is_security_block(dev_node) or not model.is_enabled(dev_node)
                    or model.is_below_missing(dev_node)):
                continue
            if not _is_reserved(dev_node, context.soc_name):
                continue

            violations.append(
                self._create_violation(
                    message=(
                        f"Crypto/security peripheral {dev_name!r} is enabled "
                        f"in Normal-world DTS ({compat.split()[0]}), unlike on mainline boards."
                    ),
                    impact=(
                        "If the firmware reserves the block for the Secure World, its "
                        "driver faults or fails to probe; if not, Linux shares it with "
                        "the firmware."
                    ),
                    suggestion=(
                        f"Find out whether the firmware of the board leaves {dev_name} to Linux; "
                        f"if it does not, disable the node."
                    ),
                    location=dev_node.path,
                    affected_nodes=[dev_name],
                )
            )

        return violations


# ── SEC-203 ───────────────────────────────────────────────────────────────────


class SEC203DebugInterfaceEnabled(BaseRule):
    """SEC-203: CoreSight / JTAG / ETM components enabled, one finding per board."""

    code = "SEC-203"
    name = "Debug / Trace Interface Enabled in Production DTS"
    description = (
        "Hardware debug or trace components (CoreSight ETM/PTM/CTI, JTAG) are "
        "enabled in the DTS.  Production builds may not need them."
    )
    severity = "info"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        # One trace system is one finding: sc7180.dtsi alone describes 43 parts of it
        # (etm@7040000, funnel@6041000, replicator@6046000, ...).
        parts = [
            node for node in model.devices.values()
            if model.is_enabled(node) and (
                _has_kw(_get_compatible_str(node.properties), _DEBUG_COMPAT)
                or _has_kw(node.name.lower(), frozenset({"coresight", "etm", "ptm", "jtag"})))
            and "compatible" in node.properties
        ]
        if not parts:
            return []
        names = ", ".join(repr(node.name) for node in parts[:4])
        return [self._create_violation(
            message=(
                f"{len(parts)} debug / trace component(s) enabled: {names}"
                + (", ..." if len(parts) > 4 else "") + "."
            ),
            impact=(
                "Linux can trace the CPUs through CoreSight.  Whether an external "
                "debugger can attach is decided by fuses and firmware, not by the "
                "device tree."
            ),
            suggestion=(
                "Nothing to do on a development board. A product that needs no tracing "
                "can set status = \"disabled\" on these nodes."
            ),
            location=parts[0].path,
            affected_nodes=[node.name for node in parts],
        )]


# ── Registration ──────────────────────────────────────────────────────────────


def register_sec_rules(registry, soc_name: str = "common") -> None:
    """Register SEC-2xx rules."""
    registry.register(SEC201SecureMemoryLeakage(), soc_name)
    registry.register(SEC202CryptoAccessibleFromNS(), soc_name)
    registry.register(SEC203DebugInterfaceEnabled(), soc_name)


__all__ = [
    "SEC201SecureMemoryLeakage",
    "SEC202CryptoAccessibleFromNS",
    "SEC203DebugInterfaceEnabled",
    "register_sec_rules",
]
