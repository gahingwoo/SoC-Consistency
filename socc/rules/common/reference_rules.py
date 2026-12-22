"""Rules on references between nodes: <&provider specifier ...>.

What Linux does with them is read from drivers/ of c912c0c963de, the mainline commit of
socc's data; each rule names the functions.
"""

import re
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from socc import dt
from socc.model import SoC, IRNode, Violation
from socc.model.soc import _flatten
from socc.refs import references, specifier_cells
from socc.rules._vendor_tree import is_vendor_tree
from socc.rules.base import BaseRule, CheckContext, iter_compatibles

from .thermal_rules import sensor_is_on_die

_NO_DEVICES = ("/aliases", "/__symbols__", "/__overrides__", "/__fixups__", "/chosen")


def _listed(names: List[str], limit: int = 5) -> str:
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" and {more} more" if more > 0 else "")


def _enabled_nodes(model: SoC) -> Iterator[IRNode]:
    for node in model.nodes.values():
        if node.parent is not None and node.path not in _NO_DEVICES and model.is_enabled(node):
            yield node


# ── REF-101 ──────────────────────────────────────────────────────────────────

# An entry may point to a node without #*-cells: of_nvmem_cell_get() in drivers/nvmem/core.c
# uses of_parse_phandle_with_optional_args(); the USB ports that drivers/usb/core/ledtrig-usbport.c
# reads from trigger-sources have none (bcm4906-netgear-r8000p.dts); tegra210.dtsi names memory
# controllers without #interconnect-cells in actmon@6000c800.
_CELLS_OPTIONAL = {"nvmem-cells", "trigger-sources", "interconnects"}
# drivers/mailbox/omap-mailbox.c: k3-am62-main.dtsi has <&mailbox0_cluster0 &mbox_m4_0>
_PHANDLE_ARGUMENT = {"mboxes"}


def _entry(model: SoC, ref: Any, target: IRNode, args: List[Any]) -> str:
    words = [f"&{model.ref_name(ref, target)}", *(a if isinstance(a, str) else f"{a:#x}" for a in args)]
    return f"<{' '.join(words)}>"


def broken_specifier(model: SoC, node: IRNode, prop: str, cells_prop: str) -> Optional[str]:
    """What is wrong with the entries of *prop*, or None.

    The cells are split as of_phandle_iterator_next() of drivers/of/base.c does it: a zero
    is an empty entry, any other cell the phandle of a node whose *cells_prop* gives the
    number of cells that follow.  In a compiled tree a cell too few shows at the next entry,
    which then begins in the middle.
    """
    cells = _flatten(node.properties[prop])
    compiled = bool(model.phandles) and all(type(c) is int for c in cells)
    previous = None
    i = 0
    while i < len(cells):
        ref = cells[i]
        i += 1
        if ref == 0:
            continue
        is_ref = isinstance(ref, str) and ref.startswith("&")
        if not is_ref and (type(ref) is not int or previous is None and not compiled):
            return None  # a macro (GEN-402), or no list of phandles at all
        target = model.resolve(ref) if is_ref or compiled else None
        raw = _flatten(target.properties.get(cells_prop)) if target is not None else [None]
        if target is not None and raw[0] is None and prop in _CELLS_OPTIONAL:
            if prop == "nvmem-cells":
                raw = [0]
            elif previous is None:
                return None
        # PD-010, DMA-002 and, on Rockchip, CK-102 report a node that is no provider
        elsewhere = (prop in ("power-domains", "iommus")
                     or prop == "clocks" and model.is_built_on("rockchip"))
        if target is not None and raw[0] is None and elsewhere:
            return None
        if previous is not None and not is_ref and type(raw[0]) is not int:
            entry, provider, size = previous
            return (f"after {entry} comes {ref:#x}, which starts no entry; {cells_prop} of "
                    f"{provider.name} is {size}")
        if target is None:
            return None  # leads nowhere: PD-001, GEN-402 and others
        if raw[0] is None:
            if (  # In a compiled tree "snps,nr-gpios = <32>" may equal a phandle
                    compiled and cells_prop == "#gpio-cells"
                    # A driver of a vendor may read bare phandles: pwm@0300a000 in
                    # Allwinner's sun50iw10p1.dtsi lists its channels in pwms
                    or prop == "pwms" and is_vendor_tree(model)):
                return None
            return f"{_entry(model, ref, target, [])} points to {target.path}, which has no {cells_prop}"
        size = raw[0]
        if type(size) is not int:
            return None
        args = cells[i:i + size]
        if prop not in _PHANDLE_ARGUMENT:
            args = args[:next((k for k, a in enumerate(args)
                               if isinstance(a, str) and a.startswith("&")), size)]
        if any(isinstance(a, str) and not a.startswith("&") for a in args):
            return None
        if len(args) < size:
            if compiled and cells_prop == "#gpio-cells" and len(cells) == 1:
                return None
            if prop == "power-domains" and not args:
                return None  # PD-010
            return (f"{_entry(model, ref, target, args)} has {len(args)} "
                    f"cell{'s' * (len(args) != 1)} after the phandle, but {cells_prop} of "
                    f"{target.name} is {size}")
        previous = (_entry(model, ref, target, args), target, size)
        i += size
    return None


class REF101SpecifierLength(BaseRule):
    """REF-101: the cells of a reference do not match the provider.

    Basis: all entries of the 1,234 mainline boards match, except interconnects of sdhc in
    sdx75.dtsi, which lacks the tag cells that #interconnect-cells = <2> asks for, unlike
    all other nodes of that file.
    """

    code = "REF-101"
    name = "Wrong Number of Cells"
    description = "Each entry of clocks, resets, *-gpios and so on needs as many cells as its provider says."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        for node in _enabled_nodes(model):
            for prop in node.properties:
                if prop == "interrupts":
                    problem = self._interrupts(model, node)
                else:
                    cells_prop = specifier_cells(prop)
                    if cells_prop is None or prop == "gpios" and "gpio-hog" in node.properties:
                        continue
                    problem = broken_specifier(model, node, prop, cells_prop)
                if problem is None:
                    continue
                violations.append(self._create_violation(
                    message=f"{node.path}: {prop} cannot be split into entries: {problem}.",
                    impact="Linux takes cells of one entry for another, or finds the list too short; "
                           "the driver gets an error or the wrong resource.",
                    suggestion=f"Write each entry of {prop} as the binding of its provider describes it.",
                    location=node.path,
                    affected_nodes=[node.path],
                ))
        return violations

    @staticmethod
    def _interrupts(model: SoC, node: IRNode) -> Optional[str]:
        """of_irq_parse_one() in drivers/of/irq.c takes #interrupt-cells cells at a time."""
        if "interrupts-extended" in node.properties:
            return None  # it comes first, and Linux does not look at interrupts
        cells = _flatten(node.properties["interrupts"])
        controller = model.interrupt_parent(node)
        size = _flatten(controller.properties.get("#interrupt-cells"))[0] if controller else None
        if type(size) is not int or size < 1 or not cells or len(cells) % size == 0:
            return None
        if any(isinstance(c, str) and not c.startswith("&") for c in cells):
            return None
        return (f"it has {len(cells)} cell{'s' * (len(cells) != 1)}, but #interrupt-cells of "
                f"{controller.name} is {size}")


# ── REF-102 ──────────────────────────────────────────────────────────────────


class _Use(NamedTuple):
    device: IRNode
    prop: str
    kind: str


_BY_NAME = {
    "power-domains": "#power-domain-cells", "resets": "#reset-cells", "clocks": "#clock-cells",
    "phys": "#phy-cells", "pwms": "#pwm-cells", "io-channels": "#io-channel-cells",
    "mboxes": "#mbox-cells", "nvmem-cells": "#nvmem-cell-cells", "mmc-pwrseq": None,
    "backlight": None, "extcon": None,
}
_GPIO = re.compile(r"(.*-)?gpios?")

# kind -> what the consumer gets, with the function that decides it
_IMPACT = {
    # regulator_get*() return -EPROBE_DEFER if the node exists and no regulator is registered
    # for it, also regulator_get_optional(): of_regulator_dev_lookup(), regulator/of_regulator.c
    "supply": "The regulator is never registered, so a driver that asks for it is deferred for ever.",
    # genpd_dev_pm_attach() before the probe of the driver; __genpd_dev_pm_attach() ends in
    # driver_deferred_probe_check_state(), which returns an error in any case
    "power-domains": "Linux cannot attach the power domain, and does not probe a device without it.",
    # __reset_control_get_from_provider() in reset/core.c: -EPROBE_DEFER, also if optional
    "resets": "The reset line never appears, so a driver that asks for it is deferred for ever.",
    # of_clk_get_hw_from_clkspec() in clk/clk.c: -ENOENT; before that -EPROBE_DEFER
    "clocks": "The clocks never appear; a driver that needs one does not probe.",
    # _of_phy_get_with_args() in phy/phy-core.c: -EPROBE_DEFER without a provider, -ENODEV if
    # only the port is disabled
    "phys": "The PHY never appears, so a driver that asks for it does not probe.",
    "phy-port": "Linux leaves the PHY as the boot loader set it up, or as it is after reset.",
    # fwnode_to_pwmchip() in pwm/core.c: -EPROBE_DEFER
    "pwms": "The PWM never appears, so the driver is deferred for ever.",
    # of_find_gpio() in gpio/gpiolib-of.c: -EPROBE_DEFER without a chip for the node
    "gpios": "The GPIO never appears, so a driver that asks for it is deferred for ever.",
    # of_irq_get() in of/irq.c: -EPROBE_DEFER without a domain for the controller
    "interrupts": "The interrupt cannot be requested; a driver that needs it does not probe.",
    # iio/inkern.c, mailbox/mailbox.c, nvmem/core.c, extcon/extcon.c: -EPROBE_DEFER
    "io-channels": "The ADC channel never appears, so the driver is deferred for ever.",
    "mboxes": "The mailbox never appears, so the driver is deferred for ever.",
    "nvmem-cells": "The cell cannot be read, so a driver that asks for it is deferred for ever.",
    "extcon": "The connector state never appears, so a driver that asks for it is deferred for ever.",
    # mmc_pwrseq_alloc() in mmc/core/pwrseq.c, called by mmc_of_parse(): -EPROBE_DEFER
    "mmc-pwrseq": "The host is deferred for ever, so its card or Wi-Fi chip is not found.",
    # of_find_backlight() in video/backlight/backlight.c: -EPROBE_DEFER
    "backlight": "The backlight never appears, so the panel is deferred for ever.",
    # snd_soc_get_dlc() in sound/soc/soc-core.c: -EPROBE_DEFER if no component is registered
    "sound-dai": "Linux registers a sound card only as a whole, so there is no sound from this one.",
    # The driver of the sensor registers the zone: thermal/thermal_of.c
    "thermal-sensors": "Linux does not register the zone: no temperature, no throttling and no "
                       "shutdown by Linux when it gets too hot.",
}


def _is_fixed_regulator(node: IRNode) -> bool:
    return any(c in ("regulator-fixed", "regulator-gpio", "pwm-regulator") for c in iter_compatibles(node))


class REF102DisabledProvider(BaseRule):
    """REF-102: an enabled device uses a disabled provider.

    fw_devlink ignores a disabled supplier (of_link_to_phandle() in drivers/of/property.c),
    so the subsystem decides, see _IMPACT.  An error if the subsystem or a generic driver
    asks for the resource in any case; otherwise a warning, as the driver may not use it.

    Not looked at, because a device works without them:
      * iommus: of_iommu_xlate() in drivers/iommu/of_iommu.c returns -ENODEV, and the device
        uses addresses as they are (usb@4c100000 on the imx95 boards);
      * dmas: spi-geni-qcom.c and i2c-qcom-geni.c ask for them only if the FIFO is off, and
        the UART drivers go on without (gpi_dma0 stays off on the x1e80100 boards);
      * cooling-device: a disabled GPU gives off no heat;
      * phy-handle: U-Boot chooses the PHYs of fsl-ls1046a-qds.dts.
    Nor
      * a clock if the device has another provider that works, or if a PHY makes it:
        vop@fdd90000 of rk3588-base.dtsi can use the PLL of a HDMI PHY, which is off on
        boards without that port;
      * a device that only disabled ones refer to: gmu@3d6a000 in sa8540p-ride.dts;
      * "fail-needs-probe": Linux enables the one that is fitted
        (drivers/platform/chrome/chromeos_of_hw_prober.c).
    """

    code = "REF-102"
    name = "Disabled Provider"
    description = "An enabled device needs a regulator, clock, reset, PHY, GPIO or the like of a disabled node."
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        if model.is_partial:
            return []  # the other part may enable it
        uses: Dict[str, List[_Use]] = {}
        for node in _enabled_nodes(model):
            for provider, use in self._uses(model, node):
                found = uses.setdefault(provider.path, [])
                if use not in found[-3:]:
                    found.append(use)
        if not uses:
            return []
        idle = self._idle(model)
        violations: List[Violation] = []
        for path, users in uses.items():
            by_kind: Dict[str, List[_Use]] = {}
            for use in users:
                if use.device.path not in idle:
                    by_kind.setdefault(use.kind, []).append(use)
            for kind, of_kind in by_kind.items():
                violations.append(self._report(model, model.nodes[path], kind, of_kind))
        return violations

    def _report(self, model: SoC, provider: IRNode, kind: str, uses: List[_Use]) -> Violation:
        off = provider
        while not self._is_off(off):
            off = off.parent
        names = list(dict.fromkeys(f"{use.device.path} ({use.prop})" for use in uses))
        severity = ("info" if kind == "phy-port" and all(_is_usb(u.device) for u in uses)
                    else "error" if any(self._is_certain(model, use) for use in uses) else "warning")
        return self._create_violation(
            message=(f"{provider.path} is disabled"
                     + (f" with {off.path}" if off is not provider else "")
                     + f", but {'an enabled node uses' if len(names) == 1 else 'enabled nodes use'} it: "
                     + _listed(names) + "."),
            impact=_IMPACT[kind],
            suggestion=(f"If the board has {off.name}, set its status to \"okay\"; if not, disable "
                        f"what uses it as well, or correct {uses[0].prop} there."),
            location=uses[0].device.path,
            affected_nodes=[provider.path, *dict.fromkeys(use.device.path for use in uses)],
            severity=severity,
        )

    @staticmethod
    def _is_off(node: IRNode) -> bool:
        status = _flatten(node.properties.get("status", "okay"))
        return bool(status) and status[0] not in ("okay", "ok", "reserved", "fail-needs-probe")

    def _off(self, node: Optional[IRNode]) -> bool:
        while node is not None:
            if self._is_off(node):
                return True
            node = node.parent
        return False

    def _uses(self, model: SoC, node: IRNode) -> Iterator[Tuple[IRNode, _Use]]:
        """(disabled provider, use) for the properties of an enabled node."""
        compatibles = iter_compatibles(node)
        for prop, value in node.properties.items():
            if value is True:
                continue
            if prop in ("interrupts", "interrupts-extended"):
                if compatibles:
                    controllers = [irq.controller for irq in dt.interrupts(model, node)]
                    # Without all of them; a wake-up line of its own is optional
                    if controllers and all(self._off(c) for c in controllers):
                        yield controllers[0], _Use(node, prop, "interrupts")
                continue
            if prop.endswith("-supply"):
                kind, cells_prop = "supply", None
            elif prop == "sound-dai":
                kind, cells_prop = prop, "#sound-dai-cells"
            elif prop == "thermal-sensors":
                kind, cells_prop = prop, "#thermal-sensor-cells"
            elif prop in _BY_NAME:
                kind, cells_prop = prop, _BY_NAME[prop]
            elif _GPIO.fullmatch(prop) and "gpio-hog" not in node.properties:
                kind, cells_prop = "gpios", "#gpio-cells"
            else:
                continue
            if not compatibles and kind != "thermal-sensors" and (
                    kind not in ("gpios", "pwms", "sound-dai") or not _is_part_of_a_device(node)):
                continue
            targets = [target for _, target, _ in model.phandle_args(value, cells_prop)]
            off = [target for target in targets if target is not None and self._off(target)
                   # A node that is no provider is the wrong one: REF-101 and others
                   and (cells_prop in target.properties or kind == "nvmem-cells" or cells_prop is None)]
            if not off:
                continue
            if kind == "clocks" and not self._needs_clocks(node, targets, off):
                continue
            if kind == "thermal-sensors" and not sensor_is_on_die(model, node.name, {}):
                continue  # pm8010.dtsi: the PMIC is not on every board
            for target in off:
                port = kind == "phys" and "compatible" not in target.properties and not self._off(target.parent)
                yield target, _Use(node, prop, "phy-port" if port else kind)

    @staticmethod
    def _needs_clocks(node: IRNode, targets: List[Optional[IRNode]], off: List[IRNode]) -> bool:
        if "#clock-cells" in node.properties:
            # A controller lists every possible parent, among them PHYs and other
            # controllers; without the oscillator there is nothing to start from
            return any(set(iter_compatibles(t)) & {"fixed-clock", "fixed-factor-clock"} for t in off)
        if len(off) < len(targets) or node.parent.name == "cpus":
            return False
        if any("#phy-cells" in t.properties for t in off):
            return False
        # devm_clk_bulk_get_optional() in pinctrl/qcom/pinctrl-lpass-lpi.c; the audio DSP
        # that makes these clocks is off on sm8250-hdk.dts and others
        return not any(c.endswith("-lpass-lpi-pinctrl") for c in iter_compatibles(node))

    @staticmethod
    def _is_certain(model: SoC, use: _Use) -> bool:
        """True if the kernel asks for the resource whatever the device is."""
        node, kind = use.device, use.kind
        compatibles = iter_compatibles(node)
        if kind == "supply":
            # mmc_regulator_get_supply() in mmc/core/regulator.c; reg_fixed_voltage_probe()
            # and regulator_register() in regulator/
            return (re.match(r"(mmc|sdhci|sdio)(@|$)", node.name) is not None
                    and use.prop in ("vmmc-supply", "vqmmc-supply")
                    or use.prop == "vin-supply" and _is_fixed_regulator(node))
        if kind == "power-domains":
            # only a single domain is attached by the core, and only to devices on a bus
            return node.parent.name != "cpus" and len([1 for _ in model.phandle_args(
                node.properties["power-domains"], "#power-domain-cells")]) == 1
        if kind == "pwms":
            return any(c.startswith("pwm-") for c in compatibles)
        if kind == "gpios":
            return _is_fixed_regulator(node)
        if kind == "interrupts":
            # i2c_device_probe() and spi_probe() stop at -EPROBE_DEFER
            return dt.bus_of(node) in ("i2c", "spi")
        return kind == "mmc-pwrseq" or kind == "io-channels" and "adc-keys" in compatibles

    @staticmethod
    def _idle(model: SoC) -> Set[str]:
        """Nodes that others refer to, but no enabled one."""
        by_enabled, by_any = set(), set()
        for node in model.nodes.values():
            if node.path in _NO_DEVICES:
                continue
            enabled = model.is_enabled(node)
            for _, ref in references(model, node):
                if ref.path is not None and not ref.path.startswith(f"{node.path}/"):
                    by_any.add(ref.path)
                    if enabled:
                        by_enabled.add(ref.path)
        return by_any - by_enabled


def _is_part_of_a_device(node: IRNode) -> bool:
    """True for a key of gpio-keys or a link of a sound card, which its driver reads.
    /soc/wifi_pwm_conf/pwm_channel1_conf in Amlogic's kernel belongs to no device."""
    while node.parent is not None:
        if "compatible" in node.properties:
            return "simple-bus" not in iter_compatibles(node)
        node = node.parent
    return False


def _is_usb(node: IRNode) -> bool:
    """usb_phy_roothub_add_phy() in drivers/usb/core/phy.c, dwc2_lowlevel_hw_init() in
    usb/dwc2/platform.c and dwc3_core_get_phy() in usb/dwc3/core.c go on after -ENODEV."""
    return re.match(r"(usb|dwc3)(@|$)", node.name) is not None


# ── REF-103 ──────────────────────────────────────────────────────────────────

_NAMED = {
    "clocks": "clock-names", "resets": "reset-names", "phys": "phy-names", "dmas": "dma-names",
    "pwms": "pwm-names", "mboxes": "mbox-names", "io-channels": "io-channel-names",
    "nvmem-cells": "nvmem-cell-names",
}


class REF103NameWithoutEntry(BaseRule):
    """REF-103: clock-names and the like name an entry that does not exist.

    A driver finds a clock by the position of its name in clock-names (of_parse_clkspec()
    in drivers/clk/clk.c; the other subsystems do the same with
    of_property_match_string()), then reads the entry at that position.

    Basis: on the 1,234 mainline boards no such property is missing, and seven nodes have
    fewer entries than names: cpu@1 to cpu@3 in mt8365.dtsi and cpu@3 in mt8516.dtsi, where
    the third name has no clock, and &fec1 in imx8mm-tx8m-1610.dtsi on two boards, which
    replaces the five clocks of imx8mm.dtsi by four.  All of them work without, so this is a
    warning.
    power-domain-names is checked by PD-009.  Not looked at: interrupt-names, where the
    last name may stand for an optional interrupt (serial@11000000 in mt7988a.dtsi).
    """

    code = "REF-103"
    name = "Name Without Entry"
    description = "clock-names, reset-names and the like must not have more names than there are entries."
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        for node in _enabled_nodes(model):
            for prop, names_prop in _NAMED.items():
                names = [n for n in _flatten(node.properties.get(names_prop, []))
                         if isinstance(n, str) and n]
                if not names or model.is_below_missing(node):
                    continue
                count = self._entries(model, node, prop)
                if count is None or count >= len(names):
                    continue
                missing = names[count:]
                violations.append(self._create_violation(
                    message=(f"{node.path}: {names_prop} has {len(names)} name{'s' * (len(names) > 1)}, but "
                             + (f"{prop} has only {count} entr{'y' if count == 1 else 'ies'}" if count
                                else f"there is no {prop}")
                             + f"; nothing belongs to {_listed([repr(n) for n in missing])}."),
                    impact="The driver finds the name, but no entry for it, and does not get the resource.",
                    suggestion=f"Add what is missing to {prop}, in the order of {names_prop}.",
                    location=node.path,
                    affected_nodes=[node.path],
                ))
        return violations

    @staticmethod
    def _entries(model: SoC, node: IRNode, prop: str) -> Optional[int]:
        """Number of entries of *prop*, empty ones included; None if it cannot be told."""
        if prop not in node.properties:
            return 0
        cells_prop = specifier_cells(prop)
        cells = _flatten(node.properties[prop])
        if broken_specifier(model, node, prop, cells_prop) is not None:
            return None  # REF-101
        i = count = 0
        while i < len(cells):
            if cells[i] != 0:
                target = (model.resolve(cells[i]) if type(cells[i]) is int and model.phandles
                          or isinstance(cells[i], str) and cells[i].startswith("&") else None)
                if target is None:
                    return None
                size = _flatten(target.properties.get(cells_prop, 0))[0]
                i += size if type(size) is int else 0
            i += 1
            count += 1
        return count


# ── REF-104 ──────────────────────────────────────────────────────────────────

# Generic device -> properties of which its probe needs one
_REQUIRED = {
    "pwm-backlight": ("pwms",),                # devm_pwm_get() in video/backlight/pwm_bl.c
    "pwm-beeper": ("pwms",),                   # input/misc/pwm-beeper.c
    "pwm-clock": ("pwms",),                    # clk/clk-pwm.c
    "pwm-fan": ("pwms",),                      # hwmon/pwm-fan.c
    "pwm-regulator": ("pwms",),                # regulator/pwm-regulator.c
    "pwm-vibrator": ("pwms",),                 # input/misc/pwm-vibra.c
    "adc-keys": ("io-channels",),              # devm_iio_channel_get(), input/keyboard/adc-keys.c
    "current-sense-shunt": ("io-channels",),   # iio/afe/iio-rescale.c
    "generic-adc-thermal": ("io-channels",),   # thermal/thermal-generic-adc.c
    "voltage-divider": ("io-channels",),       # iio/afe/iio-rescale.c
    "gpio-ir-receiver": ("gpios", "gpio"),     # media/rc/gpio-ir-recv.c
    "gpio-mux": ("mux-gpios",),                # mux/gpio.c
}


class REF104GenericDeviceWithoutResource(BaseRule):
    """REF-104: a device that only is a use of a PWM, ADC channel or GPIO names none.

    Basis: each driver in _REQUIRED ends its probe with an error without it, and all such
    nodes of the 1,234 mainline boards have it.
    """

    code = "REF-104"
    name = "Generic Device Without Its Resource"
    description = "pwm-fan, pwm-backlight, adc-keys and the like must name the PWM, ADC channel or GPIO they use."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if model.is_partial:
            return violations
        for node in _enabled_nodes(model):
            for compatible in iter_compatibles(node):
                props = _REQUIRED.get(compatible)
                if props is None or any(p in node.properties for p in props):
                    continue
                violations.append(self._create_violation(
                    message=f"{node.path} ({compatible}) has no {props[0]}.",
                    impact="Its driver has nothing to work with and stops with an error.",
                    suggestion=f"Add {props[0]} as the board is wired, or disable the node.",
                    location=node.path,
                    affected_nodes=[node.path],
                ))
        return violations


def register_reference_rules(registry, soc_name: str = "common") -> None:
    """Register the rules on references."""
    registry.register(REF101SpecifierLength(), soc_name)
    registry.register(REF102DisabledProvider(), soc_name)
    registry.register(REF103NameWithoutEntry(), soc_name)
    registry.register(REF104GenericDeviceWithoutResource(), soc_name)
