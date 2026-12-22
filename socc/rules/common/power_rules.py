"""Common power-supply rules (PD-007 / PD-008 / PD-009).

PD-007  IO-before-Core Sequencing
    An IO supply (1.8–3.3 V) that feeds a core supply (<1.2 V) must be
    enabled *before* the core supply in the power tree, so it cannot itself be
    fed by a core supply.  A core regulator that names no input is flagged.

PD-008  PMIC Channel Current Over-Commitment
    When a PMIC YAML constraint file lists ``max_current_ma`` for a channel
    and the SoC model can estimate total load, a warning is raised when the
    total theoretical draw exceeds the channel limit.

PD-009  power-domains / power-domain-names Count Mismatch
    When a device declares both lists, genpd requires equal lengths; a
    mismatch silently drops the extra references.  Vendor-agnostic.
"""

from collections import deque
from typing import Dict, List, Optional

from socc.model import SoC, Violation
from ..base import BaseRule, CheckContext

# Voltage thresholds (V) used to classify supply domains
_IO_VOLTAGE_MIN = 1.5
_IO_VOLTAGE_MAX = 3.6
_CORE_VOLTAGE_MAX = 1.25  # anything ≤ this is considered a core supply

# Default value of Regulator.sequence_order meaning "not explicitly set"
_SEQ_UNSET = 999


def _is_io_supply(reg) -> bool:
    return reg.voltage_mid is not None and _IO_VOLTAGE_MIN <= reg.voltage_mid <= _IO_VOLTAGE_MAX


def _is_core_supply(reg) -> bool:
    # 0 V is no rail: "GND" in tegra186-p2771-0000.dts
    return reg.voltage_mid is not None and 0 < reg.voltage_mid <= _CORE_VOLTAGE_MAX


def _input_is_expected(model: SoC, reg) -> bool:
    """True if *reg* is a regulator of its own that names no input supply.

    The input is not always called vin-supply: rk3399-rockpro64.dtsi, vdd_log, has
    ``pwm-supply = <&vcc5v0_sys>;`` and rk3399-gru.dtsi, ppvar_bigcpu,
    ``ctrl-supply = <&ppvar_bigcpu_pwm>;``.  An output of a PMIC names none; the
    PMIC node may (rk3588-rock-5b-5bp-5t.dtsi, pmic@0: ``vcc1-supply``), and the
    PMIC brings its outputs up by itself (imx8mp-verdin.dtsi, sc7180-trogdor.dtsi
    list no inputs).  A reference to nothing, to itself or to a node that is no
    regulator names no input either.
    """
    node = model.nodes.get(reg.path)
    if node is None:
        return True  # hand-built model
    if "compatible" not in node.properties:
        return False
    regulators = {r.path for r in model.power_tree.nodes.values()}
    return not any(
        model.may_be_elsewhere(ref) if source is None
        else source is not node and source.path in regulators
        for prop, value in node.properties.items() if prop.endswith("-supply")
        for ref, source, _ in model.phandle_args(value, None))


def _voltage(node, prop: str) -> Optional[int]:
    value = node.properties.get(prop)
    if isinstance(value, list):
        value = value[0] if value else None
    return value if type(value) is int else None


def _io_rails_fed_by_core(model: SoC):
    """Yield (IO regulator, its input) where the input is at core level.

    A regulator cannot be up before its input, so the IO rail follows the core.
    Boost converters start from a battery or a 3.3 V rail (pinenote, vbat_4g from
    1.8 V, is the lowest), never from 1.25 V or less.
    """
    for node in model.nodes.values():
        low = _voltage(node, "regulator-min-microvolt")
        if low is None or low < _IO_VOLTAGE_MIN * 1e6:
            continue
        for prop in ("vin-supply", "pwm-supply"):
            for _, source, _ in model.phandle_args(node.properties.get(prop, []), None):
                high = None if source is None else _voltage(source, "regulator-max-microvolt")
                if high is not None and high <= _CORE_VOLTAGE_MAX * 1e6:
                    yield node, source


def _bfs_power_depths(power_tree) -> Dict[str, int]:
    """Return per-regulator power-up depth derived from the supply tree.

    Roots (regulators with no parent that supply at least one child) get
    depth 0; each child is one level deeper than its deepest parent.
    Regulators that participate in no edge at all are omitted — their
    ordering is unknown.
    """
    depths: Dict[str, int] = {}
    queue: deque = deque()
    for name in power_tree.nodes:
        has_parents = bool(power_tree.reverse_edges.get(name))
        has_children = bool(power_tree.edges.get(name))
        if not has_parents and has_children:
            depths[name] = 0
            queue.append(name)
    while queue:
        current = queue.popleft()
        for child in power_tree.edges.get(current, []):
            depth = depths[current] + 1
            if depths.get(child, -1) < depth:
                depths[child] = depth
                queue.append(child)
    return depths


def _effective_order(reg, depths: Dict[str, int]) -> Optional[int]:
    """Explicit sequence_order if set, else BFS tree depth, else None."""
    if reg.sequence_order != _SEQ_UNSET:
        return reg.sequence_order
    return depths.get(reg.name)


class PD007IOBeforeCoreSequence(BaseRule):
    """PD-007: IO supply must precede dependent core supply in the power tree."""

    code = "PD-007"
    name = "IO Power Before Core Power"
    description = (
        "An IO-level supply (1.5–3.6 V) that is the direct parent of a core "
        "supply (≤1.25 V) must appear earlier in the startup sequence.  "
        "Reported are an IO supply that is itself fed by a core supply, and a "
        "core regulator that names no input supply, so that its place in the "
        "sequence is unknown."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        nodes = model.power_tree.nodes
        tree_has_edges = any(model.power_tree.edges.values())
        depths = _bfs_power_depths(model.power_tree)

        for node, source in _io_rails_fed_by_core(model):
            violations.append(self._create_violation(
                message=(
                    f"IO supply {node.name!r} "
                    f"({_voltage(node, 'regulator-min-microvolt') / 1e6:.2f} V or more) is fed by "
                    f"{source.name!r}, which delivers at most "
                    f"{_voltage(source, 'regulator-max-microvolt') / 1e6:.2f} V."
                ),
                impact="The IO rail cannot come up before the core rail, nor reach its voltage.",
                suggestion="Check the schematic for the input of the regulator and the two voltages.",
                location=node.path,
                affected_nodes=[node.name, source.name],
            ))

        for reg_name, reg in nodes.items():
            if not _is_core_supply(reg):
                continue  # only check core supplies

            parents = model.power_tree.reverse_edges.get(reg_name, [])
            if not parents:
                # Only meaningful when supply-tree data is present at all:
                # sun8i-h3-orangepi-pc.dts describes no inputs whatsoever.
                if tree_has_edges and _input_is_expected(model, reg):
                    violations.append(
                        self._create_violation(
                            message=(
                                f"Core supply {reg_name!r} ({reg.voltage_min:.2f}–"
                                f"{reg.voltage_max:.2f} V) names no input supply, unlike other "
                                f"regulators of this board."
                            ),
                            impact=(
                                "Linux does not know which rail has to be up first, and may turn "
                                "the input off as unused."
                            ),
                            suggestion=(
                                f"Add the input to {reg_name!r}: vin-supply, or pwm-supply for a "
                                f"pwm-regulator."
                            ),
                            location=reg.path or f"/regulators/{reg_name}",
                            affected_nodes=[reg_name],
                        )
                    )
                continue

            for parent_name in parents:
                parent = nodes.get(parent_name)
                if parent is None:
                    continue
                # IO parent → core child: check that IO comes first
                if _is_io_supply(parent):
                    parent_order = _effective_order(parent, depths)
                    child_order = _effective_order(reg, depths)
                    if parent_order is None or child_order is None:
                        continue  # cannot verify — skip
                    # Only a genuinely inverted order is a violation; equal
                    # orders are indeterminate and cannot be verified.
                    if parent_order > child_order:
                        violations.append(
                            self._create_violation(
                                message=(
                                    f"IO supply {parent_name!r} (seq {parent_order}) "
                                    f"does not precede core supply {reg_name!r} "
                                    f"(seq {child_order}) — IO-before-core violated."
                                ),
                                impact="Core logic may power up before IO reference is stable.",
                                suggestion=(
                                    f"Increase the sequence_order of {reg_name!r} or add "
                                    f"regulator-enable-ramp-delay to {parent_name!r}."
                                ),
                                location=f"/regulators/{parent_name}",
                                affected_nodes=[parent_name, reg_name],
                            )
                        )

        return violations


def _draw_ma(model: SoC, consumer: str, draws: Dict[str, float]) -> float:
    """Current of *consumer*, which the user may name by node or label."""
    if consumer in draws:
        return draws[consumer]
    node = model.devices.get(consumer)
    names = [] if node is None else [
        node.name, *(label for label, path in model.labels.items() if path == node.path)]
    return next((draws[name] for name in names if name in draws), 0)


class PD008CurrentOvercommit(BaseRule):
    """PD-008: Sum of device loads exceeds PMIC channel current limit."""

    code = "PD-008"
    name = "PMIC Channel Current Over-Commitment"
    description = (
        "When a PMIC YAML spec defines max_current_ma for a regulator channel, "
        "and the total theoretical load (derived from consumer count × average "
        "draw estimate, or explicit metadata) exceeds that limit, a warning is "
        "raised to prompt manual review."
    )
    severity = "warning"

    # Rough per-consumer current estimates by supply type (mA)
    _CONSUMER_DRAW_MA = {
        "core": 500,
        "io": 100,
        "ldo": 50,
        "fixed": 0,     # board-level fixed rail — not our concern
        "unknown": 80,
    }

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        # Per-regulator current override from metadata (e.g. loaded from YAML constraints)
        current_overrides: dict = context.metadata.get("regulator_current_ma", {})
        constraints = context.metadata.get("constraints", {})
        explicit_draws: dict = constraints.get(
            "consumer_current_ma", context.metadata.get("consumer_current_ma", {}))

        for reg_name, reg in model.power_tree.nodes.items():
            limit = reg.max_current_ma
            node = model.nodes.get(reg.path)
            # by label or, as a compiled tree has none, by regulator-name
            names = [reg_name, *([str(node.properties.get("regulator-name"))] if node else [])]
            if limit <= 0:
                # Check if constraint YAML provided a value
                limit = current_overrides.get(reg_name, 0)
            for name in names:
                if limit <= 0:
                    limit = constraints.get("regulators", {}).get(name, {}).get("max_current_ma", 0)
            if limit <= 0:
                continue  # no limit known — skip

            # Estimate total draw
            if explicit_draws:
                total = sum(_draw_ma(model, c, explicit_draws) for c in reg.consumers)
            else:
                # Fall back to heuristic based on regulator type and consumer count
                reg_type_key = "core" if _is_core_supply(reg) \
                    else ("io" if _is_io_supply(reg) else "ldo")
                per_consumer = self._CONSUMER_DRAW_MA.get(
                    reg.type.lower(), self._CONSUMER_DRAW_MA[reg_type_key]
                )
                total = len(reg.consumers) * per_consumer

            if total > limit:
                violations.append(
                    self._create_violation(
                        message=(
                            f"[WARNING] PD-008 {reg_name} total theoretical load "
                            f"({total:g}mA) exceeds PMIC channel limit ({limit:g}mA)"
                            + ("" if explicit_draws else "; the load is a rough guess per consumer")
                        ),
                        impact=(
                            "PMIC may enter over-current protection (OCP), causing "
                            "unexpected resets or power rail collapse under load."
                        ),
                        suggestion=(
                            f"Reduce consumers on {reg_name!r}, split load across "
                            f"additional channels, or select a higher-current PMIC variant."
                        ),
                        location=reg.path or f"/regulators/{reg_name}",
                        affected_nodes=[reg_name] + list(reg.consumers),
                    )
                )

        return violations


class PD009PowerDomainNamesMismatch(BaseRule):
    """PD-009: power-domains / power-domain-names count mismatch.

    In the Linux kernel's generic power domain framework (genpd), when a
    device declares both ``power-domains`` and ``power-domain-names``, the
    two lists must have the same number of entries.  A mismatch causes
    ``of_pm_find_power_domain_dev()`` to return NULL for the extra entries,
    silently failing to attach the power domain.  The device probe either
    falls back to an un-gated domain or emits a cryptic ENODEV error.

    This is one of the most common silent bugs in vendor BSP DTS files for
    modern multi-cluster SoCs (RK3588, i.MX8MP, SM8250); the check is
    vendor-agnostic and lives in the common rule set.
    """

    code = "PD-009"
    name = "power-domain-names Count Mismatch"
    description = (
        "The number of entries in ``power-domains`` and ``power-domain-names`` "
        "must be identical.  A mismatch silently drops the extra power-domain "
        "references, leaving sub-domains un-gated."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        for dev_name, dev_node in model.devices.items():
            pd_val = dev_node.properties.get("power-domains")
            pdn_val = dev_node.properties.get("power-domain-names")
            if pd_val is None or pdn_val is None:
                continue  # either property absent — not a mismatch
            # Normalise to lists for counting
            pd_list = pd_val if isinstance(pd_val, (list, tuple)) else [pd_val]
            pdn_list = pdn_val if isinstance(pdn_val, (list, tuple)) else [pdn_val]
            if model.nodes:
                # In a compiled DTB every reference is a number, so only
                # #power-domain-cells separates it from its arguments:
                # sc7180.dtsi, gmu@506a000 is <&gpucc CX_GDSC>, <&gpucc GX_GDSC>.
                entries = list(model.phandle_args(pd_val, "#power-domain-cells"))
                if any(target is None or "#power-domain-cells" not in target.properties
                       for _, target, _ in entries):
                    continue  # the length of such an entry is unknown
                pd_list = [ref for ref, _, _ in entries]
            # Filter out numeric phandle cell arguments; count phandle entries
            pd_phandles = [v for v in pd_list if isinstance(v, str) and v.startswith("&")]
            # If the parser stores as flat list of mixed phandle+int, fall back
            # to the raw list length for the phandle side
            pd_count = len(pd_phandles) if pd_phandles else len(pd_list)
            pdn_count = len(pdn_list)
            if pd_count != pdn_count:
                violations.append(self._create_violation(
                    message=(
                        f"Device '{dev_name}' has {pd_count} power-domains "
                        f"but {pdn_count} power-domain-names entries."
                    ),
                    impact=(
                        "of_pm_find_power_domain_dev() returns NULL for the "
                        "mismatched entries.  Affected sub-domains may remain "
                        "permanently gated or permanently enabled, causing "
                        "driver probe failure (ENODEV) or unexpected power draw."
                    ),
                    suggestion=(
                        f"Ensure power-domain-names has exactly {pd_count} "
                        "string entries — one per phandle in power-domains:\n"
                        f"  power-domain-names = "
                        + ", ".join(f'"pd{i}"' for i in range(pd_count)) + ";"
                    ),
                    location=f"/{dev_name}",
                    affected_nodes=[dev_name],
                ))
        return violations


def register_common_power_rules(registry, soc_name: str = "common") -> None:
    """Register PD-007, PD-008 and PD-009 into *registry*."""
    registry.register(PD007IOBeforeCoreSequence(), soc_name)
    registry.register(PD008CurrentOvercommit(), soc_name)
    registry.register(PD009PowerDomainNamesMismatch(), soc_name)


__all__ = [
    "register_common_power_rules",
    "PD007IOBeforeCoreSequence",
    "PD008CurrentOvercommit",
    "PD009PowerDomainNamesMismatch",
]
