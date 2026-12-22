"""Find the regulators that feed the CPU, GPU and NPU of a Rockchip board.

Shared by the PD-011 rule and ``scripts/gen_rockchip_data.py`` so that the
statistics and the check always look at the same supplies.

A rail is identified by its consumer, never by its name.  Basis:
  rk3588-base.dtsi       cpu nodes (device_type = "cpu"), gpu: gpu@fb000000
                         ("rockchip,rk3588-mali"), rknn_core_0: npu@fdab0000
                         ("rockchip,rk3588-rknn-core"); their power-domains
                         lead to pd_gpu and, via PD_NPUTOP, to pd_npu
  rk3576.dtsi            gpu: gpu@27800000 ("rockchip,rk3576-mali")
  rk3588-rock-5b-5bp-5t.dtsi
                         cpu-supply, mali-supply, npu-supply, sram-supply
"""

from __future__ import annotations

from typing import Dict, Iterator, NamedTuple, Optional, Tuple

from socc.model import SoC, IRNode
from ..base import iter_compatibles


class CoreSupply(NamedTuple):
    block: str           # "gpu", "npu" or the CPU core, e.g. "cortex-a76"
    prop: str            # e.g. "mali-supply"
    consumer: IRNode
    regulator: IRNode


def _block(node: IRNode) -> Optional[str]:
    compatibles = iter_compatibles(node)
    if node.properties.get("device_type") == "cpu":
        return compatibles[0].split(",")[-1] if compatibles else None
    for compat in compatibles:
        if compat.startswith("rockchip,") and compat.endswith("-mali"):
            return "gpu"
        if compat.endswith("-rknn-core"):
            return "npu"
    return None


def _domains(model: SoC, node: IRNode) -> Iterator[IRNode]:
    """Yield the power domains of *node* and the domains they are nested in."""
    for _, controller, args in model.phandle_args(
        node.properties.get("power-domains", []), "#power-domain-cells"
    ):
        if controller is None or not args:
            continue
        stack = list(controller.children)
        while stack:
            domain = stack.pop()
            stack.extend(domain.children)
            if domain.properties.get("reg") in ([args[0]], args[0]):
                while domain.name.startswith("power-domain@") and domain.parent is not None:
                    yield domain
                    domain = domain.parent
                break


def core_supplies(model: SoC) -> Iterator[CoreSupply]:
    """Yield every CPU / GPU / NPU supply reference that resolves."""
    blocks: Dict[str, Tuple[str, IRNode]] = {}
    for node in model.nodes.values():
        block = _block(node)
        if block is None:
            continue
        blocks[node.path] = (block, node)
        if block in ("gpu", "npu"):
            for domain in _domains(model, node):
                blocks[domain.path] = (block, domain)
    for block, node in blocks.values():
        for prop, value in node.properties.items():
            if prop.endswith("-supply"):
                for _, regulator, _ in model.phandle_args(value, None):
                    if regulator is not None:
                        yield CoreSupply(block, prop, node, regulator)


def voltage_limits_uv(regulator: IRNode) -> Tuple[Optional[int], Optional[int]]:
    """Return (min, max) in microvolts; a limit that is not declared is None."""
    values = []
    for prop in ("regulator-min-microvolt", "regulator-max-microvolt"):
        value = regulator.properties.get(prop)
        if isinstance(value, list):
            value = value[0] if value else None
        values.append(value if isinstance(value, int) and not isinstance(value, bool) else None)
    return values[0], values[1]


def supply_consumers(model: SoC) -> Dict[str, int]:
    """Number of nodes supplied by each regulator, keyed by regulator path."""
    users: Dict[str, set] = {}
    for node in model.nodes.values():
        for prop, value in node.properties.items():
            if prop.endswith("-supply"):
                for _, regulator, _ in model.phandle_args(value, None):
                    if regulator is not None:
                        users.setdefault(regulator.path, set()).add(node.path)
    return {path: len(nodes) for path, nodes in users.items()}
