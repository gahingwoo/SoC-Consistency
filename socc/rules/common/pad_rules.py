"""PIN-203: two enabled devices select the same pad.

Every pin controller binding has its own way to name a pad.  pad_claims() reads
those that mainline arm64 boards use; a pinctrl group in any other format is
not looked at.
"""

import re
from typing import Any, Dict, Iterator, List, NamedTuple, Tuple

from socc.model import IRNode, SoC, Violation
from socc.model.soc import _flatten
from socc.rules._scmi import PINCTRL, is_scmi_protocol
from socc.rules.base import BaseRule, CheckContext, iter_compatibles
from socc.rules._vendor_tree import is_vendor_tree
from socc.rules.rockchip.gpio_rules import _gpio_claims
from .i2c_rules import is_i2c_bus


class Claim(NamedTuple):
    """One pad (or named pad group) that a pinctrl group muxes."""
    pad: Tuple[Any, ...]  # equal for equal pads of one controller
    name: str
    setting: Any  # what the pad is set to
    is_gpio: bool = False


def _cell(node: IRNode, prop: str, default: int) -> int:
    value = _flatten(node.properties.get(prop, default))
    return value[0] if value and type(value[0]) is int else default


def _rows(node: IRNode, prop: str, width: int) -> Iterator[List[Any]]:
    cells = _flatten(node.properties[prop])
    for i in range(0, len(cells) - width + 1, width):
        yield cells[i:i + width]


def _fsl_width(controller: IRNode) -> int:
    """Cells per entry of ``fsl,pins``, 0 if the controller is not known.

    imx8qxp.dtsi has "fsl,imx8qxp-iomuxc" in the SCU firmware node: <pad mux config>
    (drivers/pinctrl/freescale/pinctrl-scu.c).  In imx8ulp.dtsi ("fsl,imx8ulp-iomuxc1")
    one register holds mux and config: <register input mux select config>
    (SHARE_MUX_CONF_REG in pinctrl-imx.c).  imx8mp-pinfunc.h and the others have
    <mux-register config-register input-register mux select config>, also behind the
    SCMI protocol of imx95.dtsi.
    """
    compatibles = iter_compatibles(controller)
    if not is_scmi_protocol(controller, PINCTRL) and not any(
            re.search(r"-iomuxc\d?$", c) for c in compatibles):
        return 0
    if controller.parent is not None and "fsl,imx-scu" in iter_compatibles(controller.parent):
        return 3
    return 5 if any(c.startswith("fsl,imx8ulp-") for c in compatibles) else 6


def rockchip_pad_name(bank: int, pin: int) -> str:
    return f"GPIO{bank}_{'ABCD'[pin // 8]}{pin % 8}" if 0 <= pin < 32 else f"GPIO{bank} pin {pin}"


def _claims_of(node: IRNode, controller: IRNode) -> Iterator[Claim]:
    props = node.properties
    if "rockchip,pins" in props:
        # rk3588-base-pinctrl.dtsi: <bank pin function &config>
        for bank, pin, function, _ in _rows(node, "rockchip,pins", 4):
            if isinstance(bank, int) and isinstance(pin, int):
                yield Claim((bank, pin), rockchip_pad_name(bank, pin), function, function == 0)
    elif "fsl,pins" in props:
        width = _fsl_width(controller)
        for row in _rows(node, "fsl,pins", width) if width else ():
            # A pad without a mux register is known by its config register
            register = row[0] if width != 6 or row[0] else ("config", row[1])
            name = str(row[0]) if width == 3 else f"{row[0] if width != 6 or row[0] else row[1]:#x}"
            yield Claim((register,), f"{name} of {controller.name}", tuple(row[1:]))
    elif "pinctrl-single,pins" in props:
        # k3-pinctrl.h, AM62X_IOPAD(pa, val, muxmode): <offset value>; one more cell
        # with #pinctrl-cells = <2>
        for row in _rows(node, "pinctrl-single,pins", 1 + _cell(controller, "#pinctrl-cells", 1)):
            yield Claim((row[0],), f"{row[0]:#x} of {controller.name}", tuple(row[1:]))
    elif "pinctrl-single,bits" in props:
        # fsl-lx2160a.dtsi, i2c0_scl: <offset value mask>
        for offset, value, mask in _rows(node, "pinctrl-single,bits", 3):
            yield Claim((offset, mask), f"{offset:#x} mask {mask:#x} of {controller.name}", value)
    elif "pinmux" in props:
        # s32g2.dtsi: S32G_PINMUX(pin, function) is pin << 4 | function; mt8195-pinfunc.h,
        # sky1-pinfunc.h and amlogic,pinctrl.h: pin << 8 | function
        shift = 4 if any(c.startswith("nxp,s32") for c in iter_compatibles(controller)) else 8
        for value in _flatten(props["pinmux"]):
            if type(value) is int:
                pin, function = value >> shift, value & ((1 << shift) - 1)
                yield Claim((pin,), f"{pin} of {controller.name}", function, function == 0)
    elif "brcm,pins" in props:
        # bcm2711-rpi.dtsi; without brcm,function only the pull is set
        if "brcm,function" in props:
            functions = _flatten(props["brcm,function"])
            for i, pin in enumerate(_flatten(props["brcm,pins"])):
                if type(pin) is not int:
                    break  # audio_pins: `brcm,pins;` in bcm2710-rpi-cm0.dts, Raspberry Pi's kernel
                function = functions[i if len(functions) > 1 and i < len(functions) else 0]
                yield Claim((pin,), f"{pin} of {controller.name}", function, function in (0, 1))
    elif "nvidia,pins" in props:
        for pin in _flatten(props["nvidia,pins"]) if "nvidia,function" in props else ():
            yield Claim((pin,), f"{pin} of {controller.name}", props["nvidia,function"])
    elif "function" in props:
        # Allwinner, Amlogic, Qualcomm, MediaTek MT7622 and later routers, BCM2712
        function = props["function"]
        for prop in ("pins", "groups"):
            for pin in _flatten(props.get(prop, [])):
                yield Claim((prop, pin), f"{pin} of {controller.name}", function,
                            str(function).startswith("gpio"))


def pad_claims(group: IRNode) -> List[Tuple[IRNode, Claim]]:
    """(pin controller, claim) for every pad that *group* or its subnodes mux."""
    controller = group.parent
    while (controller is not None and "compatible" not in controller.properties
           and not is_scmi_protocol(controller, PINCTRL)):
        controller = controller.parent
    if controller is None:
        return []
    return [(controller, claim) for node in (group, *group.children)
            for claim in _claims_of(node, controller)]


def _groups_of(model: SoC, node: IRNode) -> Iterator[Tuple[str, IRNode]]:
    """(state name, group) for each pinctrl state of *node* that Linux can select.

    Those are the ones with a name: rk3568-boardcon-sbc-v4.dts (Rockchip's 6.12 kernel)
    sets pinctrl-0 of &spi2 and one name; pinctrl-1 of the .dtsi stays, but nothing
    selects it.  Without any name only pinctrl-0 is taken as meant (&i2s3_2ch in
    rk3588-evb5-lp4.dtsi of its 6.1 kernel).
    """
    names = _flatten(node.properties.get("pinctrl-names", []))
    for prop, value in node.properties.items():
        if prop.startswith("pinctrl-") and prop[8:].isdigit():
            index = int(prop[8:])
            if index >= (len(names) or 1):
                continue
            for _, group, _ in model.phandle_args(value, None):
                if group is not None:
                    yield str(names[index]) if index < len(names) else str(index), group


# Pinctrl groups of the SoC dtsi that mux signals a board may leave unwired.
#
# rk3588-base-pinctrl.dtsi has one `pmic-pins` group with all six PMIC_SLEEP
# outputs; every board PMIC takes the whole group, whichever outputs are wired.
# An rk806 has three control inputs (rk806_dvs1..3 in every pmic@N node), so
# PMIC_SLEEP4-6 are spare: rk3588-edgeble-neu6a-common.dtsi uses the
# PMIC_SLEEP4 pad (GPIO0_C2) for its LED.  Pads as (bank, pin).
_OPTIONAL_PADS = {"rk3588": {"pmic-pins": {(0, 18), (0, 19), (0, 30)}}}

# Pin controllers whose driver lets devices share a pad that is a GPIO:
# function_is_gpio in drivers/pinctrl/qcom/pinctrl-msm.c, sunxi/pinctrl-sunxi.c
# and bcm/pinctrl-brcmstb.c, used by pin_request() in drivers/pinctrl/pinmux.c.
# hamoa-lenovo-ideacentre-mini-01q8x10.dts: two regulators share nvme-reg-en-state.
_SHARES_GPIOS = ("qcom,", "allwinner,", "brcm,bcm2712")


class _Owner(NamedTuple):
    group: IRNode
    claim: Claim


def are_second_source(model: SoC, paths: List[str]) -> bool:
    """True for parts of a vendor's reference board of which one is fitted.

    rk3576-evb1-v10.dtsi of Rockchip's kernel enables the touch controllers gt1x@14
    and hynitron@5a with the same interrupt and reset line, and up to six cameras on
    one connector.  The driver of a missing chip fails and gives its pins back.
    Such parts are on one bus and share at least two signals; a single
    shared pin is more likely a mistake.  Mainline describes what is fitted.
    """
    if not is_vendor_tree(model):
        return False
    nodes = [model.nodes[p] for p in paths]
    bus = nodes[0].parent
    if (bus is None or bus.properties.get("#size-cells") not in (0, [0])
            or any(n.parent is not bus for n in nodes)):
        return False
    signals = [
        {("gpio", *claim[:2]) for claim in _gpio_claims(model, n)}
        | {(controller.path, *claim.pad) for _, group in _groups_of(model, n)
           for controller, claim in pad_claims(group) if not claim.is_gpio}
        for n in nodes]
    return all(len(a & b) >= 2 for i, a in enumerate(signals) for b in signals[i + 1:])


class PIN203PadConflict(BaseRule):
    """PIN-203: Pad Claimed by Two Enabled Devices

    Follows the pinctrl states of every enabled node to their groups and compares
    the pads, see pad_claims() for the formats.

    Basis: rk3588-base-pinctrl.dtsi for the entry format and
    rk3588-rock-5b-5bp-5t.dtsi, where hdmi0 selects hdmi0_tx_on_h =
    <4 RK_PB1 RK_FUNC_GPIO &pcfg_pull_none>.  A pad has one owner even if both
    devices ask for the same function: pin_request() in drivers/pinctrl/pinmux.c.

    Except on Rockchip only the states "default" and "init" count, which Linux
    selects before it probes a device (drivers/base/pinctrl.c).  Drivers switch
    to others in turn: in tegra210-p2371-2180.dts, sor@54580000 ("aux", "i2c",
    "off") and i2c@7000c700 share the pads of dpaux@54040000.

    Not reported either:
      * two chips on one I2C bus with the same group: only one of them is fitted,
        e.g. touchscreen@10 or touchscreen@2c in mt8183-kukui-jacuzzi-burnet.dts;
      * equal settings behind the SCMI pin control protocol (imx95.dtsi):
        pinctrl-imx-scmi.c writes them without claiming the pad.
    """

    code = "PIN-203"
    name = "Pad Conflict"
    description = "A pad must not be selected by the pinctrl groups of two enabled devices."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Report the pads with more than one enabled owner, together if the owners are the same."""
        optional = _OPTIONAL_PADS.get(context.soc_name, {})
        # (controller, pad) -> node path -> what it selects
        optional_pads: Dict[Tuple[Any, ...], Dict[str, _Owner]] = {}
        owners: Dict[Tuple[Any, ...], Dict[str, _Owner]] = {}
        controllers: Dict[str, IRNode] = {}
        any_state = model.is_built_on("rockchip")
        for node in model.nodes.values():
            if not model.is_enabled(node) or "fixed-clock" in iter_compatibles(node):
                # Linux creates no device for a fixed-clock, so its pinctrl
                # state is never applied (rk356x-base.dtsi: xin32k).
                continue
            if "compatible" not in node.properties and "reg" not in node.properties:
                # Nor for a part of another device: key-power in gpio-keys
                # (rk3399-sapphire-excavator.dtsi of Rockchip's kernel).
                continue
            is_controller = any(re.search(r"-(pinctrl|iomuxc)$", c) for c in iter_compatibles(node))
            for state, group in _groups_of(model, node):
                if not any_state and state not in ("default", "init"):
                    continue
                if is_controller and state == "init":
                    # pinctrl_claim_hogs() in drivers/pinctrl/core.c takes the pins of the
                    # controller itself in "default" only (rk3588-vehicle-evb-v23.dts of
                    # Rockchip's kernel has "init")
                    continue
                for controller, claim in pad_claims(group):
                    controllers[controller.path] = controller
                    spare = claim.pad in optional.get(group.name, ())
                    (optional_pads if spare else owners).setdefault(
                        (controller.path, *claim.pad), {}).setdefault(node.path, _Owner(group, claim))

        for key, claims in optional_pads.items():
            # The exemption covers reuse as a plain GPIO only; a second
            # peripheral function on the same pad is still a conflict.
            others = owners.get(key, {})
            if any(not owner.claim.is_gpio for owner in others.values()):
                others.update({p: owner for p, owner in claims.items() if p not in others})

        # (controller, device and group of each owner) -> pads: groups that collide usually do
        # so on several, such as eMMC and SPI NAND on ipq5332-rdp441.dts
        conflicts: Dict[Tuple[Any, ...], List[str]] = {}
        for key, claims in owners.items():
            if (len(claims) < 2 or _may_share(model, controllers[key[0]], claims)
                    or are_second_source(model, list(claims))):
                continue
            users = tuple((path, owner.group.path, owner.group.name) for path, owner in claims.items())
            conflicts.setdefault((key[0], users), []).append(next(iter(claims.values())).claim.name)

        violations: List[Violation] = []
        for (controller_path, users), pads in conflicts.items():
            paths = [path for path, _, _ in users]
            listed, others = pads[0], "another pad"
            if len(pads) > 1:
                # "gpio8 of pinctrl@1000000": the name of the controller once is enough
                *names, last = [pad.partition(" of ")[0] for pad in pads]
                listed = f"{', '.join(names)} and {last}{''.join(pads[0].partition(' of ')[1:])}"
                others = "other pads"
            violations.append(self._create_violation(
                message=(f"Pad{'s' * (len(pads) > 1)} {listed} {'is' if len(pads) == 1 else 'are'} "
                         f"selected by {len(paths)} enabled devices: "
                         + ", ".join(f"{path} (group {group})" for path, _, group in users) + "."),
                impact=("The setting that Linux writes last wins."
                        if is_scmi_protocol(controllers[controller_path], PINCTRL) else
                        "Only one device can own a pad; pinctrl refuses it to the other."),
                suggestion=(f"Use {others} for one of the "
                            f"devices, or disable the one that does not use {listed}."),
                location=paths[-1],
                affected_nodes=[*pads, *paths],
            ))
        return violations


def _may_share(model: SoC, controller: IRNode, claims: Dict[str, _Owner]) -> bool:
    owners = list(claims.values())
    if (all(owner.claim.is_gpio for owner in owners)
            and any(c.startswith(_SHARES_GPIOS) for c in iter_compatibles(controller))):
        return True
    if is_scmi_protocol(controller, PINCTRL) and len({str(o.claim.setting) for o in owners}) == 1:
        return True
    buses = {id(model.nodes[path].parent) for path in claims}
    return (len(buses) == 1 and len({o.group.path for o in owners}) == 1
            and is_i2c_bus(model.nodes[next(iter(claims))].parent))


def register_pad_rules(registry, soc_name: str = "common") -> None:
    """Register PIN-203."""
    registry.register(PIN203PadConflict(), soc_name)
