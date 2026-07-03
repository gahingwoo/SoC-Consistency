"""Rockchip GPIO rules."""

from typing import Any, Dict, List, Tuple

from socc.model import SoC
from socc.rules.base import BaseRule, Violation, CheckContext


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


class PIN201DuplicateDefinition(BaseRule):
    """PIN-201: GPIO Pin Duplicate Definition"""

    code = "PIN-201"
    name = "Duplicate Pin Definition"
    description = "A GPIO pin must not be claimed by more than one device."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        """Check for GPIO pins claimed by more than one device."""
        violations: List[Violation] = []
        
        # count usage per pin
        pin_definitions: Dict[str, List[str]] = {}

        # walk device list
        if hasattr(model, "devices") and model.devices:
            for device_name, device in model.devices.items():
                for controller, pin in _extract_gpio_claims(device):
                    pin_name = f"{controller}_{pin}"
                    if pin_name not in pin_definitions:
                        pin_definitions[pin_name] = []
                    if device_name not in pin_definitions[pin_name]:
                        pin_definitions[pin_name].append(device_name)
        
        # report pins claimed by multiple devices
        for pin_name, devices in pin_definitions.items():
            if len(devices) > 1:
                violations.append(
                    self._create_violation(
                        message=f"GPIO pin {pin_name!r} is claimed by multiple devices: {', '.join(devices)}.",
                        impact="Hardware conflict; multiple drivers may short-circuit or corrupt logic.",
                        suggestion="Reassign GPIO pins so each device has a unique pin.",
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
                                impact="ESD damage or logic incompatibility; communication will fail.",
                                suggestion="Add a level-shifter or reassign to a pin group at the correct voltage.",
                                location=f"/gpio/{pin_name}",
                                affected_nodes=[device_name, pin_name],
                            )
                        )
        
        return violations


def register_rockchip_gpio_rules(registry, soc_name: str) -> None:
    """Register Rockchip GPIO rules."""
    registry.register(PIN201DuplicateDefinition(), soc_name)
    registry.register(PIN202VoltageMismatch(), soc_name)
