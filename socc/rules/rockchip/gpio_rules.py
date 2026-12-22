"""Rockchip GPIO rules."""

from typing import Any, Dict, List, Tuple

from socc.bounds import check_bounds
from socc.model import SoC
from socc.rules._vendor_tree import is_vendor_tree
from socc.rules.base import BaseRule, Violation, CheckContext, iter_compatibles


def _flatten(value: Any) -> List[Any]:
    """Flatten arbitrarily nested property values into a single list."""
    out: List[Any] = []
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, (list, tuple)):
            stack.extend(reversed(v))
        else:
            out.append(v)
    return out


def _extract_gpio_claims(device) -> List[Tuple[str, int]]:
    """Extract GPIO pin claims from a device's ``gpios`` / ``*-gpios`` properties.

    Property values look like ``['&gpio1', 5, 0]`` (phandle, pin, flags) or a
    list of such lists.  Returns ``(controller, pin)`` tuples, where the
    controller is the phandle target name without the ``&`` prefix.
    """
    claims: List[Tuple[str, int]] = []
    props = getattr(device, "properties", None) or {}
    for prop_name, prop_val in props.items():
        if prop_name != "gpios" and not prop_name.endswith("-gpios"):
            continue
        controller = None
        expect_pin = False
        for item in _flatten(prop_val):
            if isinstance(item, str) and item.startswith("&"):
                controller = item.lstrip("&")
                expect_pin = True
            elif expect_pin and isinstance(item, int) and not isinstance(item, bool):
                claims.append((controller, item))
                expect_pin = False
    return claims


def _gpio_claims(model: SoC, device) -> List[Tuple[str, int, str]]:
    """Return ``(controller key, pin, printable pin)`` for each GPIO of *device*.

    Hand-built models without a node index are read by shape.
    """
    if not model.nodes:
        return [(c, pin, f"{c}_{pin}") for c, pin in _extract_gpio_claims(device)]
    claims = []
    for prop, value in device.properties.items():
        if prop not in ("gpio", "gpios") and not prop.endswith(("-gpio", "-gpios")):
            continue
        if prop == "rockchip,power-ctrl-gpios":
            # rk3399-box.dtsi of Rockchip's kernel names the pins of its regulators for the
            # firmware, which drives them in suspend; Linux does not request them
            continue
        for ref, target, args in model.phandle_args(value, "#gpio-cells"):
            if target is not None and args:
                claims.append((target.path, args[0], f"{model.ref_name(ref, target)}_{args[0]}"))
    return claims


def _is_regulator(node) -> bool:
    """Regulators may share one enable GPIO: rk3588-rock-5b-plus.dts drives
    vcc3v3_pcie2x1l0 and vcc3v3_4g from the same GPIO1_D2."""
    return any(c.startswith("regulator-") for c in iter_compatibles(node))


def _are_peer_hubs(model: SoC, paths: List[str]) -> bool:
    """The USB 2 and USB 3 halves of one hub chip share its reset line
    (rk3399-puma.dtsi: hub_2_0 and hub_3_0 name each other in ``peer-hub``)."""
    if len(paths) != 2:
        return False
    peers = [t.path for _, t, _ in model.phandle_args(
        model.nodes[paths[0]].properties.get("peer-hub", []), None) if t is not None]
    return peers == [paths[1]]


def _pin_states(node) -> List[Any]:
    """Values of pinctrl-0, pinctrl-1, ... that Linux can select, i.e. those with a name.

    rk3568-boardcon-sbc-v4.dts (Rockchip's 6.12 kernel) sets pinctrl-0 of &spi2 and one
    name; pinctrl-1 of the .dtsi stays, but nothing selects it.  Without any name
    only pinctrl-0 is taken as meant (&i2s3_2ch in rk3588-evb5-lp4.dtsi, 6.1 kernel).
    """
    named = len(_flatten(node.properties.get("pinctrl-names", []))) or 1
    return [v for p, v in node.properties.items()
            if p.startswith("pinctrl-") and p[8:].isdigit() and int(p[8:]) < named]


def _pads(model: SoC, node) -> set:
    """(bank, pin, function) of all pin groups that *node* selects."""
    pads = set()
    for _, group, _ in model.phandle_args(_pin_states(node), None):
        cells = _flatten(group.properties.get("rockchip,pins", [])) if group is not None else []
        pads.update(zip(cells[0::4], cells[1::4], cells[2::4]))
    return pads


def _are_second_source(model: SoC, paths: List[str]) -> bool:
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
    signals = [{claim[:2] for claim in _gpio_claims(model, n)}
               | {pad for pad in _pads(model, n) if pad[2] != 0} for n in nodes]
    return all(len(a & b) >= 2 for i, a in enumerate(signals) for b in signals[i + 1:])


class PIN201DuplicateDefinition(BaseRule):
    """PIN-201: GPIO Pin Duplicate Definition"""

    code = "PIN-201"
    name = "Duplicate Pin Definition"
    description = "A GPIO pin must not be claimed by more than one enabled device."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check for GPIO pins claimed by more than one device."""
        violations: List[Violation] = []
        
        # users per pin; regulators and other non-device nodes claim pins too
        pin_definitions: Dict[Tuple[str, int], Tuple[str, List[str]]] = {}
        for device_name, device in (model.nodes or model.devices).items():
            if not model.is_enabled(device):
                continue
            for controller, pin, pin_name in _gpio_claims(model, device):
                _, users = pin_definitions.setdefault((controller, pin), (pin_name, []))
                if device_name not in users:
                    users.append(device_name)

        # report pins claimed by multiple devices
        for pin_name, devices in pin_definitions.values():
            if model.nodes and (all(_is_regulator(model.nodes[d]) for d in devices)
                                or _are_peer_hubs(model, devices)
                                or len(devices) > 1 and _are_second_source(model, devices)):
                continue
            if len(devices) > 1:
                violations.append(
                    self._create_violation(
                        message=f"GPIO pin {pin_name!r} is claimed by multiple devices: {', '.join(devices)}.",
                        impact="Linux gives a GPIO to one device; the request of the other fails with -EBUSY.",
                        suggestion=(
                            "Correct the GPIO of the device that is not wired to it, or disable "
                            "the one that is not fitted."
                        ),
                        location=f"/gpio/{pin_name}",
                        affected_nodes=[pin_name] + devices,
                    )
                )
        
        return violations


class PIN202VoltageMismatch(BaseRule):
    """PIN-202: GPIO Voltage Level Mismatch"""

    code = "PIN-202"
    name = "Voltage Mismatch"
    description = "GPIO pin voltage must be compatible with the connected device."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """
        Check GPIO pin voltage compatibility with connected devices.

        Constraint format:
        {
            "gpio_voltage": {
                "gpio1_*": 3.3,  # GPIO1 bank operates at 3.3V
                "gpio2_*": 1.8   # GPIO2 bank operates at 1.8V
            },
            "device_voltage": {
                "touchscreen": 3.3,
                "sensor": 1.8
            }
        }
        """
        violations: List[Violation] = []
        
        constraints = context.metadata.get("constraints", {})
        gpio_voltage = constraints.get("gpio_voltage", {})
        device_voltage = constraints.get("device_voltage", {})
        
        if not (gpio_voltage and device_voltage):
            return violations
        
        # check GPIO connections per device
        if hasattr(model, "devices") and model.devices:
            for device_name, device in model.devices.items():
                device_volt = device_voltage.get(device_name)

                if device_volt is None:
                    continue

                for controller, pin in _extract_gpio_claims(device):
                    pin_name = f"{controller}_{pin}"
                    # look up voltage for the GPIO group (e.g. gpio1, gpio2)
                    pin_group = pin_name.split("_")[0]  # e.g. "gpio1_pa5" -> "gpio1"
                    
                    # find group voltage
                    pin_volt = None
                    for gpio_pattern, volt in gpio_voltage.items():
                        if gpio_pattern.replace("_*", "") == pin_group:
                            pin_volt = volt
                            break
                    
                    if pin_volt is not None and pin_volt != device_volt:
                        violations.append(
                            self._create_violation(
                                message=f"Device {device_name!r} ({device_volt}V) is connected "
                                        f"to GPIO pin {pin_name!r} ({pin_volt}V): voltage mismatch.",
                                impact="The logic levels do not fit; the input may see a voltage above its rating.",
                                suggestion="Add a level-shifter or reassign to a pin group at the correct voltage.",
                                location=f"/gpio/{pin_name}",
                                affected_nodes=[device_name, pin_name],
                            )
                        )
        
        return violations


def _pad_name(bank: int, pin: int) -> str:
    return f"GPIO{bank}_{'ABCD'[pin // 8]}{pin % 8}" if 0 <= pin < 32 else f"GPIO{bank} pin {pin}"


# Pinctrl groups of the SoC dtsi that mux signals a board may leave unwired.
#
# rk3588-base-pinctrl.dtsi has one `pmic-pins` group with all six PMIC_SLEEP
# outputs; every board PMIC takes the whole group, whichever outputs are wired.
# An rk806 has three control inputs (rk806_dvs1..3 in every pmic@N node), so
# PMIC_SLEEP4-6 are spare: rk3588-edgeble-neu6a-common.dtsi uses the
# PMIC_SLEEP4 pad (GPIO0_C2) for its LED.  Pads as (bank, pin).
_OPTIONAL_PADS = {"rk3588": {"pmic-pins": {(0, 18), (0, 19), (0, 30)}}}


class PIN203PadConflict(BaseRule):
    """PIN-203: Pad Claimed by Two Enabled Devices

    Follows ``pinctrl-N`` of every enabled node to its groups and compares the
    ``rockchip,pins = <bank pin function &config>`` entries.

    Basis: rk3588-base-pinctrl.dtsi for the entry format and
    rk3588-rock-5b-5bp-5t.dtsi, where hdmi0 selects hdmi0_tx_on_h =
    <4 RK_PB1 RK_FUNC_GPIO &pcfg_pull_none>.  A pad has one owner even if both
    devices ask for the same function.
    """

    code = "PIN-203"
    name = "Pad Conflict"
    description = "A pad must not be selected by the pinctrl groups of two enabled devices."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Report every pad with more than one enabled owner."""
        optional = _OPTIONAL_PADS.get(context.soc_name, {})
        optional_pads: Dict[Tuple[int, int], Dict[str, str]] = {}
        functions: Dict[Tuple[int, int, str], Any] = {}  # pad, node path -> function
        owners: Dict[Tuple[int, int], Dict[str, str]] = {}  # pad -> node path -> group
        violations: List[Violation] = []
        for node in model.nodes.values():
            if not model.is_enabled(node) or "fixed-clock" in iter_compatibles(node):
                # Linux creates no device for a fixed-clock, so its pinctrl
                # state is never applied (rk356x-base.dtsi: xin32k).
                continue
            if "compatible" not in node.properties and "reg" not in node.properties:
                # Nor for a part of another device: key-power in gpio-keys
                # (rk3399-sapphire-excavator.dtsi of Rockchip's kernel).
                continue
            states = _pin_states(node)
            if not states:
                continue
            if (any(c.endswith("-pinctrl") for c in iter_compatibles(node))
                    and "default" not in _flatten(node.properties.get("pinctrl-names", "default"))):
                # pinctrl_claim_hogs() in drivers/pinctrl/core.c takes the pins of the
                # controller itself in "default" only (rk3588-vehicle-evb-v23.dts of
                # Rockchip's kernel has "init")
                continue
            for _, group, _ in model.phandle_args(states, None):
                if group is None:
                    continue
                cells = _flatten(group.properties.get("rockchip,pins", []))
                for bank, pin, func in zip(cells[0::4], cells[1::4], cells[2::4]):
                    if not (isinstance(bank, int) and isinstance(pin, int)):
                        continue
                    functions.setdefault((bank, pin, node.path), func)
                    if (bank, pin) in optional.get(group.name, ()):
                        optional_pads.setdefault((bank, pin), {})[node.path] = group.name
                        continue
                    owners.setdefault((bank, pin), {}).setdefault(node.path, group.name)

        for (bank, pin), claims in optional_pads.items():
            # The exemption covers reuse as a plain GPIO only; a second
            # peripheral function on the same pad is still a conflict.
            others = owners.get((bank, pin), {})
            if any(functions[bank, pin, path] != 0 for path in others):
                others.update({p: g for p, g in claims.items() if p not in others})

        for (bank, pin), claims in owners.items():
            if len(claims) < 2 or _are_second_source(model, list(claims)):
                continue
            pad = _pad_name(bank, pin)
            users = ", ".join(f"{path} (group {group})" for path, group in claims.items())
            violations.append(self._create_violation(
                message=f"Pad {pad} is selected by {len(claims)} enabled devices: {users}.",
                impact="Only one device can own a pad; pinctrl refuses it to the other.",
                suggestion=f"Use another pad for one of the devices, or disable the one that does not use {pad}.",
                location=list(claims)[-1],
                affected_nodes=[pad, *claims],
            ))
        return violations


class PIN204InvalidPad(BaseRule):
    """PIN-204: Pad Does Not Exist

    Basis: rk3588-base-pinctrl.dtsi and rk3576-pinctrl.dtsi, whose entries are
    <bank pin function &config> with pin 0-31, and the gpio-bank nodes of
    rk3588-base.dtsi / rk3576.dtsi, which give the number of banks.
    """

    code = "PIN-204"
    name = "Pad Does Not Exist"
    description = "rockchip,pins must name an existing bank and pin with numeric values."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check every pinctrl group."""
        banks = sum("rockchip,gpio-bank" in iter_compatibles(n) for n in model.nodes.values())
        violations: List[Violation] = []
        for node in model.nodes.values():
            cells = _flatten(node.properties.get("rockchip,pins", []))
            if len(cells) % 4:
                violations.append(self._create_violation(
                    message=(
                        f"Pinctrl group {node.name}: rockchip,pins has {len(cells)} cells; "
                        f"each entry needs 4 (bank pin function &config)."
                    ),
                    impact="The group cannot be parsed, so its device does not get its pads.",
                    suggestion="Complete the rockchip,pins entry.",
                    location=node.path,
                    affected_nodes=[node.name],
                ))
                continue
            for i in range(0, len(cells), 4):
                bank, pin, func = cells[i:i + 3]
                if not all(type(c) is int for c in (bank, pin, func)):
                    problem = f"<{bank} {pin} {func}> is not numeric; run the C preprocessor first"
                elif not 0 <= pin < 32:
                    problem = f"bank {bank} has no pin {pin} (valid: 0-31)"
                elif banks and not 0 <= bank < banks:
                    problem = f"there is no GPIO bank {bank} (valid: 0-{banks - 1})"
                else:
                    continue
                violations.append(self._create_violation(
                    message=f"Pinctrl group {node.name}: {problem}.",
                    impact="The group cannot be applied, so its device does not get its pads.",
                    suggestion="Correct the rockchip,pins entry.",
                    location=node.path,
                    affected_nodes=[node.name],
                ))
        return violations


class _BoundsRule(BaseRule):
    """Expose the findings of ``socc analyze bounds`` for one rule code."""

    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        return [
            self._create_violation(
                message=f"{issue.node_name}: {issue.prop_name}: {issue.description}.",
                impact="The controller has no such line; the request fails at probe.",
                suggestion=issue.suggestion,
                location=issue.node_path,
                affected_nodes=[issue.node_name, issue.resource],
            )
            for issue in check_bounds(model).issues
            if issue.rule_id == self.code
        ]


class BND001GpioOutOfRange(_BoundsRule):
    """BND-001. Basis: rk3588-base.dtsi and rk3576.dtsi, where every GPIO bank
    has ``gpio-ranges = <&pinctrl N 0 32>`` (32 pins per bank)."""

    code = "BND-001"
    name = "GPIO Index Out of Range"
    description = "A GPIO specifier must use a pin that exists in the bank."


class BND002DmaOutOfRange(_BoundsRule):
    """BND-002. Basis: no enabled node of any rk3588*.dts / rk3576*.dts uses a
    ``dmas`` request line above 31 (rk3588-base.dtsi, rk3576.dtsi)."""

    code = "BND-002"
    name = "DMA Channel Out of Range"
    description = "A DMA specifier must use a channel that exists in the controller."


class BND003PwmOutOfRange(_BoundsRule):
    """BND-003. Basis: ``pwms`` entries of all rk3588*.dts / rk3576*.dts; each
    Rockchip PWM node has a single output, index 0."""

    code = "BND-003"
    name = "PWM Channel Out of Range"
    description = "A PWM specifier must use a channel that exists in the controller."


def register_rockchip_gpio_rules(registry, soc_name: str) -> None:
    """Register Rockchip GPIO rules."""
    registry.register(PIN201DuplicateDefinition(), soc_name)
    registry.register(PIN202VoltageMismatch(), soc_name)
    registry.register(PIN203PadConflict(), soc_name)
    registry.register(PIN204InvalidPad(), soc_name)
    registry.register(BND001GpioOutOfRange(), soc_name)
    registry.register(BND002DmaOutOfRange(), soc_name)
    registry.register(BND003PwmOutOfRange(), soc_name)
