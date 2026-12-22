"""Rockchip GPIO rules."""

from typing import Any, Dict, List, Tuple

from socc.bounds import check_bounds
from socc.dt import aliases
from socc.model import SoC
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


def _pin_names(model: SoC, device) -> List[str]:
    """GPIOs of *device* as gpio1_5, in a compiled tree by /aliases (rk3588-base.dtsi,
    ``gpio1 = &gpio1``)."""
    if not model.phandles:
        return [f"{c}_{pin}" for c, pin in _extract_gpio_claims(device)]
    names = {path: alias for alias, path in aliases(model).items()}
    return [f"{names[path]}_{pin}" for path, pin, _ in _gpio_claims(model, device) if path in names]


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


class PIN201DuplicateDefinition(BaseRule):
    """PIN-201: GPIO Pin Duplicate Definition"""

    code = "PIN-201"
    name = "Duplicate Pin Definition"
    description = "A GPIO pin must not be claimed by more than one enabled device."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check for GPIO pins claimed by more than one device."""
        from socc.rules.common.pad_rules import are_second_source  # imports this package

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
                                or len(devices) > 1 and are_second_source(model, devices)):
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
                device_volt = device_voltage.get(device_name, device_voltage.get(device.name))

                if device_volt is None:
                    continue

                for pin_name in _pin_names(model, device):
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
    has ``gpio-ranges = <&pinctrl N 0 32>`` (32 pins per bank).

    BND-001 to BND-003 are common rules: no mainline board of any vendor uses a
    line outside the number its controller states."""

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
    registry.register(PIN204InvalidPad(), soc_name)
