"""Peripheral pin-routing rules (PIN-3xx series).

PIN-301  Phantom Peripheral — bus interface enabled but missing pinctrl routing

A bus controller (I2C, SPI, UART, PWM, CAN) can be fully initialised by the
kernel driver and show as probed in dmesg, while its signal lines are never
actually routed to physical pads because the DTS node lacks a ``pinctrl-0``
binding.  The peripheral appears functional from the kernel side but
is electrically disconnected from the board.

This is one of the most time-consuming DTS bugs to diagnose because:
  - The driver loads without errors.
  - /dev/i2cN (or /dev/ttyN, etc.) appears.
  - i2cdetect / logic-analyser trace shows no activity on the physical pins.
  - GPIO pad is still in its reset-state function (usually GPIO input with
    no pull), which may look like a floating line to external hardware.
"""

from __future__ import annotations

import re
from typing import Dict, Iterator, List, Tuple

from socc.model import SoC, IRNode, Violation
from socc.rules._mainline import mainline_data
from socc.rules._vendor_tree import is_like_mainline
from socc.rules.base import BaseRule, CheckContext, iter_compatibles


# ── Peripheral classification ─────────────────────────────────────────────────

# Bus type keywords to look for in the node name or compatible string.
# Value: human-readable description of the required signal lines.
_BUS_REQUIRED_SIGNALS: Dict[str, Tuple[str, ...]] = {
    "i2c":    ("SDA", "SCL"),
    "spi":    ("MOSI/MISO", "CLK", "CS"),
    "uart":   ("TX", "RX"),
    "serial": ("TX", "RX"),
    "usart":  ("TX", "RX"),
    "pwm":    ("PWM output",),
    "can":    ("CANBUS TX", "CANBUS RX"),
    "sdmmc":  ("CLK", "CMD", "DAT0"),
    "usdhc":  ("CLK", "CMD", "DAT0"),
    "sdhci":  ("CLK", "CMD", "DAT0"),
}

# Compatible-string keywords that identify a bus master controller node.
# Ordered longest → shortest so that e.g. "snps,dw-apb-uart" matches "uart"
# before the generic "spi" would match "spi-gpio".
_BUS_COMPAT_KEYWORDS = [
    "dw-apb-uart", "ns16550", "uart", "usart",
    "spi-nor",
    "i2c",
    "spi",
    "pwm",
    "can",
    "sdmmc", "usdhc", "sdhci",
    "serial",
]


# SD/MMC controllers named after the IP: "rockchip,rk3588-dw-mshc",
# "rockchip,rk3588-dwcmshc", "allwinner,sun50i-a64-emmc", "amlogic,meson-gx-mmc".
# Not "rockchip,rk3399-emmc-phy", "mmc-pwrseq-emmc" (a reset line), "mmc-card" or
# "qcom,mmcc-msm8996" (a clock controller).
_MMC_RE = re.compile(r"(?<![a-z0-9])(?<!pwrseq-)(dw-mshc|dwcmshc|e?mmc)(?= |$)")

# Devices that merely *consume* a bus signal (e.g. pwm-leds, pwm-fan) are not
# bus controllers and need no pinctrl of their own.
_CONSUMER_KEYWORDS = (
    "leds", "led", "backlight", "fan", "regulator", "beeper",
    "buzzer", "vibrator", "ir-tx", "ir-receiver",
    # meson-gxl-s905x-p212.dtsi, wifi32k: a clock made from a PWM output
    "pwm-clock",
)

# "rockchip,hwspinlock" is a lock; geniqup@9c0000 of sm8550.dtsi,
# "qcom,geni-se-i2c-master-hub", holds the I2C controllers and drives no pad
_NO_BUS_RE = re.compile(r"[\w-]*(?:spinlock|hwlock)|geni-se-i2c-master-hub")

# A device tree node name that states the function (DT specification 2.2.2).
_BUS_NAME_RE = re.compile(r"(i2c|spi|uart|serial|usart|pwm|can|sdmmc|usdhc|sdhci)[-_]?\d*(@.*)?")


def _classify_bus(node_name: str, compatible: str) -> str | None:
    """Return a bus type keyword or None if the node is not a bus controller."""
    text = (node_name + " " + compatible).lower()
    if any(kw in text for kw in _CONSUMER_KEYWORDS):
        return None
    # The name counts only if it is nothing but the function: opp-table-qspi
    # (sc7180.dtsi) and usdhc1-pwrseq (imx8mp-sr-som.dtsi) are no controllers.
    text = compatible.lower()
    if _BUS_NAME_RE.fullmatch(node_name.lower()):
        text = f"{node_name.lower()} {text}"
    text = _NO_BUS_RE.sub("", text)
    for kw in _BUS_COMPAT_KEYWORDS:
        # "amlogic,canvas" (meson-gx.dtsi) and the transceiver "ti,tcan1043"
        # (imx95-libra-rdk-fpsc.dts) are not CAN controllers
        if kw in text and (kw != "can" or re.search(r"(?<!t)can(?!vas)", text)):
            # Normalise to the canonical key used in _BUS_REQUIRED_SIGNALS
            canonical = kw.split(",")[-1].split("-")[0]   # e.g. "uart"
            # Return whichever key from _BUS_REQUIRED_SIGNALS matches
            for bus_key in _BUS_REQUIRED_SIGNALS:
                if bus_key in kw or bus_key == canonical:
                    return bus_key
    return "sdmmc" if _MMC_RE.search(compatible.lower()) else None


def _compatible_str(props) -> str:
    compatible = props.get("compatible", "")
    if isinstance(compatible, list):
        compatible = " ".join(str(c) for c in compatible)
    return str(compatible)


def _is_bus_child(ir_node) -> bool:
    """True if the node sits below a bus controller (i.e. it is a bus slave)."""
    parent = getattr(ir_node, "parent", None)
    while parent is not None:
        if _classify_bus(parent.name, _compatible_str(parent.properties)):
            return True
        if parent.name.startswith("spmi@"):
            # pmi8998.dtsi, pwm of the "qcom,pmi8998-lpg" on spmi@c440000: the
            # outputs are pins of the PMIC, not pads of the SoC
            return True
        parent = getattr(parent, "parent", None)
    return False


def _pads_need_no_pinctrl(model: SoC, node) -> bool:
    """True where mainline boards rightly omit pinctrl-0.

    * a bus without registers is none of the SoC: i2c-gpio and spi-gpio
      (meson-gxm-t95z-plus.dts of Armbian) are bit-banged, and requesting a GPIO
      selects its pad; "fsl,i2c-rpbus" runs over messages to another core.
    * rk3399-base.dtsi, "rockchip,rk3399-sdhci-5.1": eMMC pads have no mux.
    * i2c-mux-*: selects between buses with GPIOs, drives no SCL/SDA itself.
    * the console UART (``stdout-path``) of a Rockchip SoC whose dtsi gives its
      UARTs no default pins: rk3562.dtsi and rk3368.dtsi, used by
      rk3562-evb2-v10.dts (uart0) and rk3368-px5-evb.dts (uart4).  The boot
      loader already uses these pads.  rk3588-base.dtsi and rk3576.dtsi set
      pinctrl-0 on every UART, so there a missing one was removed.
    * the eMMC (``non-removable`` with an eMMC speed) of a Rockchip SoC: rk3308.dtsi
      and rk356x-base.dtsi give it no default pins, and rk3308-roc-cc.dts,
      rk3566-box-demo.dts and rk3562-evb2-v10.dts none either.  The boot
      loader has used its pads.  SD cards and Wi-Fi modules have pins on every board.
    * a PWM controller whose consumer selects the output pad: ac200-clk
      ("pwm-clock") in sun50i-h6.dtsi (linux-next) has pwms = <&pwm 1 42 0> and
      pinctrl-0 = <&pwm1_pin>, and sun50i-h6-tanix.dtsi only enables &pwm.
    """
    compatibles = iter_compatibles(node)
    if model.nodes and "reg" not in node.properties:
        return True
    if any(c == "rockchip,rk3399-sdhci-5.1" or c.startswith("i2c-mux-") for c in compatibles):
        return True
    if "#pwm-cells" in node.properties and (
            _pwm_consumer_selects_pad(model, node) or model.missing_refs):
        return True  # or the consumer may be missing: &ac200_pwm_clk in Armbian's sun50i-h6-orangepi-3-lts.dts
    if not model.is_built_on("rockchip"):
        return False
    if (any(_MMC_RE.search(c) for c in compatibles) and "non-removable" in node.properties
            and any(p == "cap-mmc-highspeed" or p.startswith("mmc-hs") for p in node.properties)):
        return True
    if not any(c.endswith("-uart") for c in compatibles):
        return False
    dtsi_sets_no_pins = any(
        other is not node and "pinctrl-0" not in other.properties
        and not model.is_enabled(other) and compatibles[0] in iter_compatibles(other)
        for other in model.nodes.values()
    )
    return dtsi_sets_no_pins and _is_console(model, node)


def _tree_routes_pads(model: SoC, node) -> bool:
    """True if this tree gives pins to every other enabled device like *node*.

    For trees that mainline says nothing about: a vendor kernel, or a SoC without
    data.  There is no other device like the flash controller, and Rockchip's
    kernel leaves its pads to the boot loader (sfc: spi@fe300000 in rk3568.dtsi of
    its 6.1 kernel has no pinctrl-0, nor has any board).  SoCs like the BCM4708 have
    pads of a fixed function.  A UART that may be the console works with the pads
    of the boot loader as well, and so does a PWM that sets a core voltage.  A PWM
    that nothing uses drives nothing (adma_pwm: pwm@5a190000 in imx8-ss-dma.dtsi is
    always enabled).  The I2C bus of an HDMI output has pads of its own (ddc = <&i2c2>
    in bcm2835-common.dtsi), and an "i2c-mux-pinctrl" selects those of its i2c-parent.
    A user may select the pads as well: the bluetooth node on serial@11005000 in
    mt7622-smartrg-sdg-841-t6.dts (OpenWrt) switches them at runtime.
    """
    alike = [other for other in model.nodes.values()
             if other is not node and iter_compatibles(other)[:1] == iter_compatibles(node)[:1]
             and model.is_enabled(other)]
    if not alike or not all("pinctrl-0" in other.properties for other in alike):
        return False
    if "#pwm-cells" in node.properties:
        users = [user for user in _users(model, node, "pwms")
                 if "pwm-regulator" not in iter_compatibles(user)]
        if not users or any("pinctrl-0" in user.properties for user in users):
            return False
    if any("pinctrl-0" in child.properties for child in node.children):
        return False
    if any(_users(model, node, r"ddc(-i2c-bus)?|i2c-parent")):
        return False
    is_uart = _classify_bus(node.name, _compatible_str(node.properties)) in ("uart", "serial")
    return not (is_uart and _may_be_console(model, node))


def _users(model: SoC, target, prop_pattern: str) -> Iterator[IRNode]:
    """Enabled nodes that name *target* in a property that matches."""
    for node in model.nodes.values():
        for prop, value in node.properties.items():
            if re.fullmatch(prop_pattern, prop) and model.is_enabled(node) and any(
                    found is not None and found.path == target.path
                    for _, found, _ in model.phandle_args(value, "#pwm-cells")):
                yield node


def _pwm_consumer_selects_pad(model: SoC, controller) -> bool:
    """True if an enabled consumer of *controller* has a PWM group in pinctrl-0."""
    for consumer in model.nodes.values():
        if ("pwms" not in consumer.properties or "pinctrl-0" not in consumer.properties
                or not model.is_enabled(consumer)):
            continue
        used = model.phandle_args(consumer.properties["pwms"], "#pwm-cells")
        if not any(p is not None and p.path == controller.path for _, p, _ in used):
            continue
        for _, group, _ in model.phandle_args(consumer.properties["pinctrl-0"], None):
            # The function of an i.MX pad is a number in fsl,pins; pwm-fan of
            # imx93-phyboard-nash-pwm-fan.dtso selects the pad of &tpm6 as fangrp
            if group is not None and (str(group.properties.get("function", "")).startswith("pwm")
                                      or "fsl,pins" in group.properties):
                return True
    return False


def _is_console(model: SoC, node) -> bool:
    chosen, aliases = model.nodes.get("/chosen"), model.nodes.get("/aliases")
    if chosen is None:
        return False
    console = str(chosen.properties.get("stdout-path", "")).split(":")[0]
    if console.startswith("serial"):
        alias = aliases.properties.get(console) if aliases is not None else None
        if alias is None and not model.labels:
            # rk3562.dtsi has no serialN alias and a DTB has no labels, so
            # the console cannot be told from other UARTs.
            return True
        console = alias or f"&uart{console[6:]}"
        console = console[0] if isinstance(console, list) else console
    if not isinstance(console, str) or not console:
        return False
    target = model.nodes.get(console) if console.startswith("/") else model.resolve(console)
    return target is not None and target.path == node.path


def _may_be_console(model: SoC, node) -> bool:
    """False if the board names another console.

    amlogic-a4-a113l2-ba400.dts and msm8998-xiaomi-sagit.dts have no stdout-path.
    """
    chosen = model.nodes.get("/chosen")
    return chosen is None or not chosen.properties.get("stdout-path") or _is_console(model, node)


def uarts(model: SoC) -> Iterator[Tuple[IRNode, bool]]:
    """Yield (enabled UART of the SoC, whether it has pinctrl-0).

    For scripts/gen_soc_data.py, which derives `uarts_without_pins` from it.
    """
    for node in model.devices.values():
        compatible = _compatible_str(node.properties)
        if (compatible and model.is_enabled(node) and not _is_bus_child(node)
                and _classify_bus(node.name, compatible) in ("uart", "serial")):
            yield node, "pinctrl-0" in node.properties


# ── Rule class ────────────────────────────────────────────────────────────────


class PIN301PhantomPinmux(BaseRule):
    """PIN-301: Bus interface enabled but ``pinctrl-0`` is absent.

    Checks every device node that has ``status = "okay"`` and whose name or
    compatible string identifies it as a communication bus controller.  A
    missing ``pinctrl-0`` property means the driver will probe successfully
    but its signal lines will never be routed to physical pads — the classic
    phantom-peripheral failure.

    A UART that no mainline board of the SoC gives pins (`uarts_without_pins` in
    the data file) is not reported unless the board names another console: the
    boot loader has set up the pads of these consoles.  E.g. ``&uart2 { status =
    "okay"; }`` in sm8150-hdk.dts and every other SM8150 board, and serial@a90000
    of sm8150.dtsi has no pins.
    """

    code = "PIN-301"
    name = "Phantom Peripheral — Missing Pinctrl Routing"
    description = (
        "A bus interface (I2C, SPI, UART, PWM, CAN, SD/MMC) is enabled "
        "(status = \"okay\") but has no pinctrl-0 binding.  The driver "
        "probes, /dev/* appears, but the physical pads remain in their "
        "default GPIO state — the peripheral is electrically disconnected "
        "from the board."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if model.is_partial:
            return violations  # pinctrl-0 may be set in the base tree
        without_pins = mainline_data(context.soc_name).get("uarts_without_pins", ())
        comparable = is_like_mainline(model, context.soc_name)

        for node_name, ir_node in model.devices.items():
            props = ir_node.properties

            # Only active (enabled) nodes.  Per the DT spec an absent
            # status property means the node is enabled.
            status = props.get("status", "okay")
            if isinstance(status, (list, tuple)):
                status = status[0] if status else "okay"
            if status not in ("okay", "ok"):
                continue

            # Determine compatible string
            compatible_str = _compatible_str(props)

            # Linux creates no device for a node without compatible: pin groups
            # (can-grp in imx8mp-evk.dts), GPIO hogs, and the i2c-bus@0 of a
            # Qualcomm CCI (sdm845.dtsi), whose pads its parent selects.
            if model.nodes and not compatible_str:
                continue

            # Classify on the node's own name (the dict key may be a full
            # path whose ancestors would false-match, e.g. /i2c@X/…/ports)
            bus_type = _classify_bus(ir_node.name, compatible_str)
            if bus_type is None:
                continue

            if ((ir_node.path in without_pins and _may_be_console(model, ir_node))
                    or _pads_need_no_pinctrl(model, ir_node)):
                continue

            # Bus slaves (e.g. a spi-nor flash under a SPI controller) get
            # their signals routed by the controller, not by themselves.
            if _is_bus_child(ir_node):
                continue

            if not comparable and not _tree_routes_pads(
                    model, model.nodes.get(ir_node.path, ir_node)):
                continue

            # The bus this chip is on may be a block of a label that the tree lacks
            if model.is_below_missing(ir_node):
                continue

            # Check for pinctrl binding
            has_pinctrl = (
                props.get("pinctrl-0") not in (None, True, [], "")
                # hand-built models may only carry the names
                or (not model.nodes and "pinctrl-names" in props)
            )
            if has_pinctrl:
                continue   # binding present — pass

            required = ", ".join(_BUS_REQUIRED_SIGNALS.get(bus_type, ("signal lines",)))
            short_compat = (
                compatible_str.split(",")[-1].strip()
                if "," in compatible_str
                else compatible_str
            )

            violations.append(
                self._create_violation(
                    message=(
                        f"Phantom peripheral: {node_name} ({short_compat}) is "
                        f"enabled but has no pinctrl-0 binding."
                    ),
                    impact=(
                        f"Linux does not connect {required} to pads.  The controller "
                        f"probes, but reaches its devices only if the boot loader has "
                        f"already set up the pads."
                    ),
                    suggestion=(
                        f"Name the pin group that the board is wired to, from the pin "
                        f"controller node of the SoC .dtsi:\n"
                        f"\n"
                        f"    pinctrl-names = \"default\";\n"
                        f"    pinctrl-0 = <&label_of_the_pin_group>;"
                    ),
                    location=ir_node.path,
                    affected_nodes=[node_name],
                )
            )

        return violations


def register_pin_rules(registry, soc_name: str = "common") -> None:
    """Register PIN-3xx rules into *registry*."""
    registry.register(PIN301PhantomPinmux(), soc_name)


__all__ = [
    "PIN301PhantomPinmux",
    "register_pin_rules",
]
