"""I2C address rules (BUS-404)."""

import re
from typing import Dict, List

from socc.model import SoC, IRNode, Violation

from ..base import BaseRule, CheckContext, iter_compatibles

# Flag bits of an I2C reg cell (dt-bindings/i2c/i2c.h: I2C_TEN_BIT_ADDRESS,
# I2C_OWN_SLAVE_ADDRESS)
_ADDRESS_MASK = 0x3FFFFFFF


def is_i2c_bus(node: IRNode) -> bool:
    return bool(re.match(r"i2c(@|-?\d|$)", node.name)) or any(
        c.endswith("-i2c") for c in iter_compatibles(node)
    )


class BUS404DuplicateI2cAddress(BaseRule):
    """BUS-404: Duplicate I2C Address

    Basis: rk3588-rock-5b-5bp-5t.dtsi, where &i2c1 has
    ``vdd_npu_s0: regulator@42`` with ``reg = <0x42>``.  On all mainline arm64
    boards of the supported vendors the enabled devices of a bus have distinct addresses.
    """

    code = "BUS-404"
    name = "Duplicate I2C Address"
    description = "Two enabled devices on one I2C bus must not share an address."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Compare reg of the enabled children of every enabled I2C bus."""
        violations: List[Violation] = []
        for bus in model.nodes.values():
            if not is_i2c_bus(bus) or not model.is_enabled(bus):
                continue
            users: Dict[int, List[IRNode]] = {}
            for device in bus.children:
                if not model.is_enabled(device):
                    continue
                reg = device.properties.get("reg", [])
                cells = reg if isinstance(reg, list) else [reg]
                for cell in cells:
                    for value in cell if isinstance(cell, list) else [cell]:
                        if isinstance(value, int):
                            users.setdefault(value & _ADDRESS_MASK, []).append(device)
            for address, devices in users.items():
                if len(devices) < 2:
                    continue
                names = ", ".join(d.name for d in devices)
                violations.append(self._create_violation(
                    message=f"I2C address 0x{address:02x} on {bus.name} is used by {len(devices)} enabled devices: {names}.",
                    impact="Both devices answer the same transfers; Linux registers only the first.",
                    suggestion="Correct reg of one device, or disable the one that is not fitted.",
                    location=devices[-1].path,
                    affected_nodes=[bus.name, *(d.name for d in devices)],
                ))
        return violations


def register_i2c_rules(registry, soc_name: str = "common") -> None:
    """Register BUS-404."""
    registry.register(BUS404DuplicateI2cAddress(), soc_name)
