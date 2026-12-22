"""Find the regulators that feed the CPU, GPU and NPU of a Rockchip board.

Shared by the PD-011 rule and ``scripts/gen_rockchip_data.py`` so that the
statistics and the check always look at the same supplies.

A rail is identified by its consumer, never by its name.  Basis:
  rk3588-base.dtsi       cpu nodes (device_type = "cpu"), gpu: gpu@fb000000
                         ("rockchip,rk3588-mali"), rknn_core_0: npu@fdab0000
                         ("rockchip,rk3588-rknn-core"), pd_gpu / pd_npu domains
  rk3576.dtsi            gpu: gpu@27800000 ("rockchip,rk3576-mali")
  rk3588-rock-5b-5bp-5t.dtsi
                         cpu-supply, mali-supply, npu-supply, sram-supply
"""

from __future__ import annotations

from typing import Iterator, NamedTuple, Optional, Tuple

from socc.model import SoC, IRNode
from ..base import iter_compatibles

_DOMAIN_LABELS = {"pd_gpu": "gpu", "pd_npu": "npu"}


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


def core_supplies(model: SoC) -> Iterator[CoreSupply]:
    """Yield every CPU / GPU / NPU supply reference that resolves."""
    domains = {model.labels.get(label): block for label, block in _DOMAIN_LABELS.items()}
    for node in model.nodes.values():
        block = _block(node) or domains.get(node.path)
        if block is None:
            continue
        for prop, value in node.properties.items():
            if prop.endswith("-supply"):
                for _, regulator, _ in model.phandle_args(value, None):
                    if regulator is not None:
                        yield CoreSupply(block, prop, node, regulator)


def voltage_range_uv(regulator: IRNode) -> Optional[Tuple[int, int]]:
    """Return (min, max) in microvolts, or None unless both are declared."""
    values = []
    for prop in ("regulator-min-microvolt", "regulator-max-microvolt"):
        value = regulator.properties.get(prop)
        if isinstance(value, list):
            value = value[0] if value else None
        if not isinstance(value, int) or isinstance(value, bool):
            return None
        values.append(value)
    return values[0], values[1]
