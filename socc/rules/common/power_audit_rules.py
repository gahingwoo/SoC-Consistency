"""Power-management audit rules (PWR-1xx series).

PWR-101  Always-On regulator on a non-critical supply
PWR-102  PMIC / power management IC missing wakeup-source

These rules audit the *suspend/resume* behaviour of the power tree:

PWR-101 — ``regulator-always-on`` prevents the kernel from turning off a
  regulator during suspend.  This is intentional for core rails (CPU, DDR,
  SoC fabric) but a power-leak bug when applied to peripheral supplies (USB
  hub, SD card, camera, display backlight, WiFi, audio CODEC).

PWR-102 — ``wakeup-source`` lets the interrupt of a PMIC wake the board.  It is
  expected where mainline uses it, i.e. on the Rockchip RK8xx PMICs.
"""

from __future__ import annotations

import re
from typing import Dict, FrozenSet, List, Set

from socc.model import SoC, Violation
from socc.rules.base import BaseRule, CheckContext, iter_compatibles


# ── Keyword classifiers ───────────────────────────────────────────────────────

# Keywords in a device name / compatible that indicate it is a "core" resource
# which legitimately needs always-on power (CPU cluster, DDR, SoC fabric, PLL).
_CRITICAL_KEYWORDS: FrozenSet[str] = frozenset({
    "cpu", "ddr", "dram", "lpddr", "sdram",
    "core", "npu", "gpu",
    "soc", "fabric", "interconnect",
    "pll", "cru", "pmucru",
    "arm",
})

# Keywords that identify peripherals expected to be power-gated during suspend.
_PERIPHERAL_KEYWORDS: FrozenSet[str] = frozenset({
    "usb", "typec",
    "sdmmc", "sdio", "mmc", "emmc", "sdcard",
    "camera", "csi", "ov", "ar",  # camera sensor compat prefixes
    "backlight", "bl",
    "wifi", "bt", "bluetooth", "wlan",
    "audio", "codec", "amp", "i2s", "sai", "es8", "nau", "rt56",
    "led", "rgb",
    "eth", "phy",
    "hub",
})

# Compatible-string or node-name keywords that positively identify a PMIC.
_PMIC_KEYWORDS: FrozenSet[str] = frozenset({
    "pmic",
    # Common PMIC model prefixes/names
    "rk808", "rk809", "rk817", "rk818",
    "tps65", "tps6286",
    "axp20", "axp202", "axp209", "axp22", "axp803", "axp813", "axp818",
    "mt6397", "mt6358", "mt6360",
    "bd71847", "bd71850",
    "pf5030", "pf0900",
    "mp8859", "mp5416",
    "slg3l",
    "sy8113", "sy8827",
    "fan5355", "fan53555",
    "da9063", "da9121",
    "max77686", "max77802", "max8998",
    "lp87565", "lp873x",
    "act8945a",
    "rt5759", "rt6190",
    "s2mps", "s2mpb",
})


def _get_compatible_str(props: dict) -> str:
    """Flatten a ``compatible`` property value to a single lowercase string."""
    compat = props.get("compatible", "")
    if isinstance(compat, (list, tuple)):
        return " ".join(str(c) for c in compat).lower()
    return str(compat).lower()


def _has_keyword(text: str, keywords: FrozenSet[str]) -> bool:
    return any(kw in text for kw in keywords)


def is_peripheral(text: str) -> bool:
    """Match peripheral keywords at the start of a word: "ar0330" is a camera,
    ppvar-centerlogic (rk3399-gru.dtsi) is not."""
    return any(re.search(rf"(?<![a-z]){re.escape(kw)}", text) for kw in _PERIPHERAL_KEYWORDS)


def _is_critical(text: str) -> bool:
    """Match critical keywords at the end of a word: vdd_cpu_lit and vddcpu
    count, vcc5v0_usb_socket ("soc") does not."""
    return any(re.search(rf"{re.escape(kw)}(?![a-z])", text) for kw in _CRITICAL_KEYWORDS)


# ── Reverse supply map helper ─────────────────────────────────────────────────


def _build_consumers_map(model: SoC) -> Dict[str, List[str]]:
    """Return a mapping of supply/regulator name → list of consuming device names."""
    supply_to_consumers: Dict[str, List[str]] = {}
    for dev_name, supplies in model.device_supplies.items():
        for supply in supplies:
            # strip phandle syntax ( &foo ) if present
            supply_clean = supply.strip().lstrip("&")
            supply_to_consumers.setdefault(supply_clean, []).append(dev_name)
    # Also look at power_tree consumer lists
    for reg_name, reg in model.power_tree.nodes.items():
        for consumer in reg.consumers:
            consumer_clean = consumer.strip().lstrip("&")
            supply_to_consumers.setdefault(reg_name, [])
            if consumer_clean not in supply_to_consumers[reg_name]:
                supply_to_consumers[reg_name].append(consumer_clean)
    return supply_to_consumers


# ── PWR-101 ───────────────────────────────────────────────────────────────────


def _regulator_of(model: SoC, node):
    """The power tree entry of a regulator node, or None."""
    for regulator in model.power_tree.nodes.values():
        if regulator.path and regulator.path == node.path:
            return regulator
    return None


def has_no_switch(node) -> bool:
    """True for a fixed rail without an enable line.

    regulator-always-on then only states a fact, as for vcc5v0_sys in
    rk3588-rock-5b-5bp-5t.dtsi; software could not turn it off.
    """
    compatible = _get_compatible_str(node.properties)
    return "regulator-fixed" in compatible and not any(
        prop in ("gpio", "gpios", "enable-gpio", "enable-gpios") for prop in node.properties)


def _suspend_state_is_set(model: SoC, path: str) -> bool:
    """True if ``regulator-state-mem`` says what the rail does in suspend.

    rk3588-rock-5b-5bp-5t.dtsi marks e.g. vdd2_ddr_s3 always-on together
    with regulator-on-in-suspend, and vdd_log_s0 with regulator-off-in-suspend:
    the board author has already answered the question this rule asks.
    """
    node = model.nodes.get(path)
    return node is not None and any(
        child.name == "regulator-state-mem"
        and {"regulator-on-in-suspend", "regulator-off-in-suspend"} & set(child.properties)
        for child in node.children
    )


def _is_pmic_output(node) -> bool:
    return node.parent is not None and node.parent.name.startswith("regulators")


def _feeds_soc_pads(model: SoC, path: str) -> bool:
    """True if the rail powers the IO pads of the SoC and not only a peripheral.

    That is stated by vcc-p?-supply of the pin controller (sun50i-a64-olinuxino.dts,
    reg_dcdc1), by an IO domain node (rk3368-lion.dtsi, vcc33_io) or by
    vqmmc-supply, the IO voltage on both ends of the MMC bus: rk3328-roc.dtsi
    gives vcc_sdio both to vqmmc-supply and to vccio3-supply of the io-domains.
    "vcc-io" is the name of that rail: it is vcc-pc-supply and others in
    sun50i-h700-anbernic-rg35xx-2024.dts, while sunxi-libretech-all-h3-cc.dtsi
    does not list the pads.
    """
    name = str(model.nodes[path].properties.get("regulator-name", "")).lower()
    if re.fullmatch(r"vcc[-_]?io", name):
        return True
    for node in model.nodes.values():
        is_pads = any("pinctrl" in c or c.endswith("-io-voltage-domain")
                      for c in iter_compatibles(node))
        for prop, value in node.properties.items():
            if prop == "vqmmc-supply" or (is_pads and prop.endswith("-supply")):
                if any(target is not None and target.path == path
                       for _, target, _ in model.phandle_args(value, None)):
                    return True
    return False


def _tree_consumers(model: SoC, path: str) -> List[str]:
    """Consumers that are not devices, e.g. the PMIC and power domains."""
    return [
        node.name for node in model.nodes.values()
        for prop, value in node.properties.items() if prop.endswith("-supply")
        for _, target, _ in model.phandle_args(value, None)
        if target is not None and target.path == path
    ]


class PWR101AlwaysOnPeripheralRail(BaseRule):
    """PWR-101: ``regulator-always-on`` on a non-critical peripheral supply.

    If a regulator powers only peripheral devices (USB, SD, camera, audio,
    WiFi, backlight, Ethernet) and is marked ``regulator-always-on``, the
    supply cannot be disabled during system suspend.  This wastes power and
    can cause significant standby current leakage.

    The rule fires with *warning* severity (not error) because ``regulator-
    always-on`` is occasionally required to work around missing regulator-
    control logic, but it should always be reviewed.

    Two kinds of rail are not peripheral-only and are not reported:
      - rails that also power the IO pads of the SoC, see _feeds_soc_pads
      - PMIC outputs whose regulator-name does not name a peripheral.  They feed
        more than the tree lists: sun55i-t527-orangepi-4a.dts names one
        "vcc-cvp-pc-lvds-mcsi-pk-efuse-pcie-edp-1v8", and imx8mp-skov-reva.dtsi
        lists an ADC and the SD card on "VDD_3V3".  "avdd-csi" in sun50i-a64-amarula-relic.dts
        or "vcc-phy" in sun50i-a64-bananapi-m64.dts say what they are for.
    """

    code = "PWR-101"
    name = "Always-On Regulator on Non-Critical Peripheral Rail"
    description = (
        "A regulator is marked regulator-always-on but appears to supply only "
        "peripheral devices that should be power-gated during suspend.  "
        "This prevents the kernel power management from disabling the rail "
        "during sleep, causing standby power leakage."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        consumers_map = _build_consumers_map(model)

        # model.devices leaves out nodes named *regulator*, i.e. most rails
        rails = ((n.name, n) for n in model.nodes.values()) if model.nodes else model.devices.items()
        for node_name, ir_node in rails:
            props = ir_node.properties

            # Only look at regulator nodes with always-on flag
            if "regulator-always-on" not in props:
                continue

            regulator = _regulator_of(model, ir_node)
            if model.nodes and has_no_switch(ir_node):
                continue
            if _suspend_state_is_set(model, ir_node.path):
                continue

            # Exclude the node itself if it looks like a core/critical resource
            compat = _get_compatible_str(props)
            node_lower = node_name.lower()
            # `dcdc-reg7` says nothing; its regulator-name (vdd_ddr_s0) does
            combined = f"{node_lower} {compat} {props.get('regulator-name', '')}".lower()

            if _is_critical(combined):
                continue  # legitimately always-on (CPU rail, DDR rail, etc.)

            # Gather this regulator's known consumers
            consumers = consumers_map.get(node_name, [])
            # Supplies are recorded under the regulator's label
            if regulator is not None and regulator.name != node_name:
                consumers = consumers + consumers_map.get(regulator.name, [])
            labels: List[str] = []
            if regulator is not None:
                # ... and other regulators may be fed from it (vin-supply)
                labels = model.power_tree.edges.get(regulator.name, [])
                in_tree = _tree_consumers(model, ir_node.path)
                consumers = consumers + labels + in_tree
                labels = [label for label in labels if label not in in_tree]
            consumers = list(dict.fromkeys(consumers))

            if not consumers:
                # A rail without a consumer in the tree feeds something that has no
                # node, such as the DRAM.  Without regulator-always-on Linux would turn
                # it off, so the property is right there.  Only a rail named after
                # a peripheral is worth a look.
                if model.nodes and not is_peripheral(
                        f"{node_lower} {props.get('regulator-name', '')}".lower()):
                    continue
                violations.append(
                    self._create_violation(
                        message=(
                            f"{node_name} is always on (regulator-always-on), and no device "
                            f"names it as its supply."
                        ),
                        impact=(
                            "The rail stays powered in suspend.  That is right if it feeds "
                            "a part without a node."
                        ),
                        suggestion=(
                            f"If the part has a node, name {node_name} as its supply first. "
                            f"Only then can regulator-always-on go; before, Linux would turn "
                            f"the rail off."
                        ),
                        location=ir_node.path,
                        affected_nodes=[node_name],
                        severity="info",
                    )
                )
                continue

            # Classify consumers
            critical_consumers: List[str] = []
            peripheral_consumers: List[str] = []
            for c in consumers:
                c_lower = c.lower()
                if _is_critical(c_lower):
                    critical_consumers.append(c)
                elif is_peripheral(c_lower):
                    peripheral_consumers.append(c)

            if critical_consumers:
                continue   # feeds a core resource — always-on is justified

            if model.nodes and peripheral_consumers and (
                    _feeds_soc_pads(model, ir_node.path)
                    or (_is_pmic_output(ir_node)
                        and not is_peripheral(str(props.get("regulator-name", "")).lower()))):
                continue

            if model.nodes and set(peripheral_consumers) <= set(labels):
                # k3-am642-sk.dts: only the label of regulator-4, wlan_en, names a
                # peripheral, and a compiled tree has no labels
                continue

            if peripheral_consumers:
                consumers_str = ", ".join(peripheral_consumers[:4])
                violations.append(
                    self._create_violation(
                        message=(
                            f"{node_name} is always on (regulator-always-on), although it can be "
                            f"switched and the device tree lists only peripherals on it: "
                            f"{consumers_str}."
                        ),
                        impact="The rail stays powered in suspend, which costs standby current.",
                        suggestion=(
                            "Keep the property if the rail also feeds something without a node, or "
                            "if one of these devices must wake the board or its driver does not "
                            "turn the supply on. Otherwise try the board without it: Linux then "
                            "switches the rail with its users."
                        ),
                        location=ir_node.path,
                        affected_nodes=[node_name] + peripheral_consumers[:4],
                    )
                )

        return violations


# ── PWR-102 ───────────────────────────────────────────────────────────────────


# PMICs whose mainline nodes have wakeup-source.  Of the pmic@* nodes with an
# interrupt in arch/arm64/boot/dts/rockchip: 6 of 6 rk805, 14 of 21 rk808,
# 38 of 39 rk809, 11 of 13 rk817 and 1 of 2 rk818.  The bindings of rk801 and
# rk816 list the property as well; rk806 is 0 of 58.
_WAKEUP_PMIC_RE = re.compile(r"rockchip,rk8(01|05|08|09|16|17|18)")


class PWR102PMICMissingWakeupSource(BaseRule):
    """PWR-102: PMIC control node is missing ``wakeup-source``.

    The property lets the interrupt of the PMIC (power key, RTC alarm) wake the
    board from suspend.  Mainline uses it for the Rockchip RK8xx PMICs, e.g.
    rk3399-rockpro64.dtsi (pmic@1b), and their bindings list it.  Not one of the
    mainline nodes of an AXP (sun50i-a64-*.dts), PCA9450 or BD71847 (imx8mp-*.dts,
    imx8mm-*.dts), Qualcomm SPMI PMIC, RK806 or TPS65185 has it, so its absence
    says nothing there; the AXP power key driver enables wakeup by itself
    (device_init_wakeup() in drivers/input/misc/axp20x-pek.c).
    """

    code = "PWR-102"
    name = "PMIC Control Node Missing wakeup-source"
    description = (
        "A PMIC node does not have the wakeup-source property that mainline boards "
        "with this PMIC have.  Without it the PMIC interrupt (power key, RTC alarm) "
        "may not wake the board from suspend."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []

        for node_name, ir_node in model.devices.items():
            props = ir_node.properties

            compat = _get_compatible_str(props)
            # The key may be a path; only the node itself counts, not the
            # regulators and pin groups below a pmic@N.
            combined = ir_node.name.lower() + " " + compat

            if not compat or not _has_keyword(combined, _PMIC_KEYWORDS):
                continue
            if model.nodes and "interrupts" not in props and "interrupts-extended" not in props:
                continue  # no interrupt line (rk8602, tps62864): cannot wake anything
            if not any(_WAKEUP_PMIC_RE.fullmatch(c) for c in iter_compatibles(ir_node)):
                continue

            # Only flag if the node is enabled
            status = props.get("status", "okay")
            if status not in ("okay", "ok", ""):
                continue

            # Check for wakeup-source
            if "wakeup-source" in props:
                continue

            violations.append(
                self._create_violation(
                    message=(
                        f"PMIC node {node_name!r} is missing the "
                        f"wakeup-source property."
                    ),
                    impact=(
                        "The interrupt of the PMIC (power key, RTC alarm) may "
                        "not wake the board from suspend."
                    ),
                    suggestion=(
                        f"Add  wakeup-source;  to the {node_name} DTS node:\n"
                        f"\n"
                        f"    &{node_name} {{\n"
                        f"        wakeup-source;\n"
                        f"    }};\n"
                        f"\n"
                        f"Also ensure the PMIC interrupt pin is mapped in "
                        f"the interrupt-controller and has an appropriate "
                        f"GPIO wake configuration (gpio-key,wakeup)."
                    ),
                    location=ir_node.path,
                    affected_nodes=[node_name],
                )
            )

        return violations


# ── Registration ──────────────────────────────────────────────────────────────


def register_power_audit_rules(registry, soc_name: str = "common") -> None:
    """Register PWR-1xx rules into *registry*."""
    registry.register(PWR101AlwaysOnPeripheralRail(), soc_name)
    registry.register(PWR102PMICMissingWakeupSource(), soc_name)


__all__ = [
    "PWR101AlwaysOnPeripheralRail",
    "PWR102PMICMissingWakeupSource",
    "register_power_audit_rules",
]
