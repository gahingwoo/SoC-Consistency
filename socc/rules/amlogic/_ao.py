"""The always-on (AO) devices of an Amlogic SoC.

Node names do not tell: uart_AO is a label of serial@3000.  The devices sit on one
bus with the AO clock controller, bus@ff800000 in meson-g12-common.dtsi and
bus@c8100000 in meson-gx.dtsi ("amlogic,meson-*-aoclkc").
"""

from typing import Iterator

from socc.model import IRNode, SoC

from ..base import iter_compatibles


def ao_devices(model: SoC) -> Iterator[IRNode]:
    """Enabled nodes on the AO bus; none if the tree has no AO clock controller."""
    for controller in model.nodes.values():
        if not any(c.endswith("-aoclkc") for c in iter_compatibles(controller)):
            continue
        bus = controller.parent
        while bus is not None and "simple-bus" not in iter_compatibles(bus):
            bus = bus.parent
        for node in bus.children if bus is not None else ():
            if model.is_enabled(node):
                yield node
