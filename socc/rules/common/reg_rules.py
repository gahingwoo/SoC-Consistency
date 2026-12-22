"""MM-006 — Register address / node-name mismatch.

A DTS node named ``i2c@fe2b0000`` declares its hardware address in the node
name *and* in the ``reg`` property.  When the two values disagree (typically
from a copy-paste error or a typo in the address), the kernel binds the driver
to the wrong MMIO window.  The node compiles without warnings but the driver
either fails to probe or silently corrupts adjacent memory.

Examples of bugs this catches:
  - ``i2c@fe2b0000`` with ``reg = <0x0 0xfe2c0000 0x0 0x1000>``  (off-by-one)
  - ``uart@feb00000`` with ``reg = <0xfeb000000 0x100>``         (extra zero)
  - ``spi@fe610000``  with ``reg = <0x0 0xfe160000 0x0 0x1000>``  (digits swapped)
"""

from __future__ import annotations

import re
from typing import List

from socc.model import SoC, Violation
from socc.model.soc import _flatten
from socc.rules.base import BaseRule, CheckContext, iter_compatibles

# Matches the hex suffix in a node name like "i2c@fe2b0000" or "spi@0,fe610000"
# We take only the LAST hex segment (after the final comma or the @).
_ADDR_RE = re.compile(r'@(?:[0-9a-fA-F]+,)*([0-9a-fA-F]+)$')


def _addr_from_name(node_name: str) -> int | None:
    """Extract the base address encoded in a node name, or None."""
    # Strip trailing path segments if present
    base = node_name.split('/')[-1]
    m = _ADDR_RE.search(base)
    if not m:
        return None
    try:
        return int(m.group(1), 16)
    except ValueError:
        return None


def _all_addrs_from_reg(reg_val) -> list:
    """Return every physical base address present in a ``reg`` property.

    Handles three common forms used on SoCs:

    * Single integer ``<addr>``
    * 2-cell groups ``<addr size>`` — 1-cell address + 1-cell size (e.g. GRF
      sub-nodes, I2C devices).  First cell of each pair is the address.
    * 4-cell groups ``<hi lo size_hi size_lo> ...`` — 2-cell address + 2-cell
      size.  Only regions where *hi* == 0 are collected (address fits in 32
      bits and can match a 32-bit node-name suffix).

    The cell-width is inferred from the total cell count:
    * ``n % 4 == 0`` → 4-cell groups (64-bit bus, typical root-level SoC nodes)
    * Otherwise        → 2-cell pairs  (32-bit bus or I2C offset)
    """
    if reg_val is None:
        return []
    if isinstance(reg_val, int):
        return [reg_val]
    cells = [c for c in reg_val if isinstance(c, int)]
    if not cells:
        return []
    n = len(cells)
    if n == 1:
        return [cells[0]]
    # 4-cell groups: hi, lo, size_hi, size_lo
    if n % 4 == 0:
        addrs = []
        for i in range(0, n, 4):
            hi, lo = cells[i], cells[i + 1]
            if hi == 0:
                addrs.append(lo)
        return addrs  # empty list is fine — all regions in high memory
    # 2-cell pairs: addr, size
    addrs = []
    for i in range(0, n - 1, 2):
        addrs.append(cells[i])
    return addrs or [cells[0]]



class RegNameMismatchRule(BaseRule):
    """MM-006: Register address / node-name mismatch."""

    code        = "MM-006"
    name        = "Register Address / Node-Name Mismatch"
    severity    = "error"
    description = (
        "The hexadecimal address suffix in the node name (e.g. i2c@fe2b0000) "
        "does not match the base address declared in the reg property. "
        "This is almost always a copy-paste or typo error."
    )

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        if model.nodes:
            return self._check_tree(model)

        for dev_name, dev_node in model.devices.items():
            name_addr = _addr_from_name(dev_name)
            if name_addr is None:
                continue  # node name has no @hex suffix — skip

            reg_val  = dev_node.properties.get("reg")
            if reg_val is None:
                continue  # no reg property — skip

            reg_addrs = _all_addrs_from_reg(reg_val)
            if not reg_addrs:
                continue

            if name_addr not in reg_addrs:
                # Report the first address from the reg for context
                reg_addr = reg_addrs[0]
                violations.append(self._create_violation(
                    message=(
                        f"Node is named {dev_name!r} (address 0x{name_addr:08x}) "
                        f"but its reg property declares base address "
                        f"0x{reg_addr:08x}."
                    ),
                    impact=(
                        "The kernel driver will be mapped to the wrong MMIO "
                        "window.  The peripheral will either fail to probe or "
                        "corrupt adjacent memory regions."
                    ),
                    suggestion=(
                        f"Fix the mismatch — either rename the node to "
                        f"match{dev_name.split('@')[0]}@{reg_addr:x}, or correct "
                        f"the reg property to <… 0x{name_addr:08x} …>."
                    ),
                    location=f"/{dev_name}",
                    affected_nodes=[dev_name],
                ))

        return violations


    def _check_tree(self, model: SoC) -> List[Violation]:
        """Decode reg with the cell sizes of the parent.

        Basis: rk3399-base.dtsi, cpu@100 with ``reg = <0x0 0x100>`` under
        ``#address-cells = <2>``, and rk356x-base.dtsi, video-codec@fdea0400
        whose window <0xfdea0000 0x800> contains the unit address.
        """
        violations: List[Violation] = []
        for node in model.nodes.values():
            if not model.is_enabled(node):
                continue
            parent = node.parent
            if (parent is not None and "#address-cells" not in parent.properties
                    and (model.is_partial or model.is_below_missing(node))):
                continue  # the cell sizes are in the base tree or in a missing .dtsi
            leftover = _incomplete_reg(node)
            if leftover:
                violations.append(self._create_violation(
                    message=f"reg of {node.name!r} {leftover}.",
                    impact=("Where Linux maps registers it splits reg by these sizes and gets a wrong "
                            "address.  Code that reads reg itself, as for SPI chip selects "
                            "and display or camera ports, is not affected."),
                    suggestion=("Give every address and size the number of cells that the parent "
                                "defines, or correct #address-cells and #size-cells of the parent."),
                    location=node.path,
                    affected_nodes=[node.name],
                ))
                continue
            regions = reg_regions(node)
            unit = node.name.partition("@")[2]
            if not regions or not re.fullmatch(r"[0-9a-fA-F]+(,[0-9a-fA-F]+)*", unit):
                continue
            last = unit.split(",")[-1]
            wanted = int(last, 16)
            if (last.isdigit() and any(start == int(last) for start, _ in regions)
                    and _is_counted_in_decimal(node, int(last))):
                continue
            # A unit address a little above the base is fine, a whole other
            # block that a too large size happens to cover is not.  Nor is it wrong to
            # name the page a block starts in: rng@ff0b0000 in Rockchip's px30.dtsi
            # (6.1 kernel) uses the registers from 0xff0b0400 on.
            if any(
                start <= address < start + min(max(size, 1), 0x1000)
                or (address and address % 0x1000 == 0 and size and 0 < start - address < 0x1000
                    and start == regions[0][0])
                for start, size in regions
                for address in {wanted, (start >> 32 << 32) | wanted}
            ):
                continue
            actual = regions[0][0]
            if _has_other_convention(node, unit, wanted, regions):
                continue
            violations.append(self._create_violation(
                message=(
                    f"Node is named {node.name!r} (address 0x{wanted:08x}) but its reg "
                    f"property declares base address 0x{actual:08x}."
                ),
                impact=("Linux uses the address in reg.  If that one is right, the name only "
                        "misleads; if the name is right, the driver gets the wrong registers."),
                suggestion=(
                    f"Rename the node to {node.name.split('@')[0]}@{actual:x}, or correct reg."
                ),
                location=node.path,
                affected_nodes=[node.name],
            ))
        return violations


def _is_counted_in_decimal(node, number: int) -> bool:
    """True if the unit address is a number that is written in decimal on purpose.

    By binding: `power-domain@RK3588_PD_GPU` in rk3588-base.dtsi (and pd_vdpu@11 below the
    power controller in rk3562.dtsi of Rockchip's kernel), `dai-link@25 { reg =
    <LPASS_CDC_DMA_VA_TX0>; }` (25) in sc7280-idp.dtsi, compute-cb@11 below "qcom,fastrpc" in
    kodiak.dtsi, dai@22 below "qcom,q6afe-dais" in sdm845-db845c.dts, dai@16 below
    "qcom,q6apm-lpass-dais" in qcs8550-ayntec-common.dtsi, and by habit the addresses on MDIO
    (rk3582-radxa-e54c.dts, ethernet-switch@29).

    By counting: led@10 follows led@9 and is not an address (sm8250-retroidpocket-rp5.dts of
    Armbian).  Without the numbers before it the name may as well be a hexadecimal one and
    reg wrong: `rmi4-f11@11 { reg = <11>; }` in msm8916-motorola-common.dtsi, or
    `rtc@51 { reg = <51>; }`.
    """
    parent = node.parent
    if (node.name.startswith(("power-domain@", "dai-link@")) or parent.name.startswith(("mdio", "ethernet-phy-package"))
            or _is_below(node, "#power-domain-cells")
            or any(c in ("qcom,fastrpc", "qcom,q6afe-dais", "qcom,q6apm-lpass-dais")
                   for c in iter_compatibles(parent))):
        return True
    if number < 10 or parent.properties.get("#size-cells") not in (0, [0]):
        return False
    counted = {child.name.partition("@")[2] for child in parent.children
               if _flatten(child.properties.get("reg", 0))[:1] == [_decimal(child)]}
    return all(str(n) in counted for n in range(9, number))


def _is_below(node, prop: str) -> bool:
    """True if a node around *node* has *prop*; power domains nest."""
    parent = node.parent
    while parent is not None:
        if prop in parent.properties and _cell_count(parent, "#size-cells", 1) == 0:
            return True
        parent = parent.parent
    return False


def _decimal(node):
    unit = node.name.partition("@")[2]
    return int(unit) if unit.isdigit() else None


def _has_other_convention(node, unit: str, wanted: int, regions: list) -> bool:
    """Bindings whose unit address is not simply the first reg address."""
    if set(regions) == {(0, 0)} and _cell_count(node.parent, "#size-cells", 1):
        # left to the boot loader: the NAND partitions of s4_s905y4_ap222_linux-nand.dts (Khadas)
        return True
    if {"arm,gic-400", "nvidia,tegra210-agic"} & set(iter_compatibles(node)):
        # rk3308.dtsi: interrupt-controller@ff580000 names the GIC aperture;
        # the distributor in reg starts 4 KiB into it, and so it does in the
        # interrupt-controller@2a40000 of tegra186.dtsi.  In fsl-ls1046a.dtsi
        # (interrupt-controller@1400000, reg 0x1410000) and mt7622.dtsi it is 64 KiB.
        return regions[0][0] - wanted in (0x1000, 0x10000)
    if "bits" in node.properties and unit.count(",") == 1:
        # Fuse cells that share a byte: pciephy-rx-ln0@191,2 with reg = <0x191 0x1>
        # and bits = <4 4> in mt8195.dtsi
        return int(unit.split(",")[0], 16) == regions[0][0]
    if (_cell_count(node.parent, "#address-cells", 2) == 2
            and _cell_count(node.parent, "#size-cells", 1) == 0):
        # Two independent numbers, the first of which is the unit address:
        # USB interface@0 with <interface configuration>
        # (rk3399-kobol-helios64.dts), SPMI pmic@2 with <slave type>.
        # A first cell of 0 may also be the high half of an address (cpu@100).
        first = _flatten(node.properties["reg"])[0]
        return first == int(unit.split(",")[0], 16) and (
            first != 0 or node.name.startswith("interface@"))
    return False


def reg_regions(node) -> list:
    """Return ``(address, size)`` for each reg entry of *node*.

    Empty if reg cannot be compared with the unit address: no parent, PCI
    (reg encodes device and function) or unexpanded macros.
    """
    parent = node.parent
    if parent is None or "reg" not in node.properties:
        return []
    cells = _flatten(node.properties["reg"])
    n_addr = _cell_count(parent, "#address-cells", 2)
    n_size = _cell_count(parent, "#size-cells", 1)
    if (n_addr not in (1, 2) or parent.properties.get("device_type") == "pci"
            or not all(type(c) is int for c in cells)):
        return []
    step = n_addr + n_size

    def join(part):
        value = 0
        for cell in part:
            value = value << 32 | cell & 0xFFFFFFFF
        return value

    return [
        (join(cells[i:i + n_addr]), join(cells[i + n_addr:i + step]))
        for i in range(0, len(cells) - step + 1, step)
    ]


def _incomplete_reg(node) -> str:
    """Describe a reg whose length does not fit the parent's cell sizes."""
    reg = node.properties.get("reg")
    if node.parent is None or not isinstance(reg, list):
        return ""
    step = (_cell_count(node.parent, "#address-cells", 2)
            + _cell_count(node.parent, "#size-cells", 1))
    count = len(_flatten(reg))
    if step and count and count % step:
        undefined = [p for p in ("#address-cells", "#size-cells") if p not in node.parent.properties]
        return (f"has {count} cell{'s' * (count != 1)}, but each entry needs {step}"
                + (f": its parent {node.parent.name!r} has no {' and '.join(undefined)}, so the "
                   f"defaults 2 and 1 apply" if undefined else ""))
    return ""


def _cell_count(node, prop: str, default: int) -> int:
    value = _flatten(node.properties.get(prop, default))
    return value[0] if value and type(value[0]) is int else default


def register_reg_rules(registry, soc_name: str = "common") -> None:
    registry.register(RegNameMismatchRule(), soc_name)
