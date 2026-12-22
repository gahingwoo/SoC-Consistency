"""Load the external limits given with ``socc check --constraints``."""

from __future__ import annotations

from typing import Any, Dict

import yaml

# Shape of each section: "entries" maps a name to a mapping of numbers,
# "numbers" maps a name to a number, "lists" maps a name to numbers.
_SECTIONS = {
    "regulators": "entries",
    "consumer_current_ma": "numbers",
    "clocks": "entries",
    "clock_dividers": "lists",
    "gpio_allocation": "entries",
    "gpio_voltage": "numbers",
    "device_voltage": "numbers",
    "bus_slaves": "entries",
    "bus_frequency": "numbers",
    "device_bus_freq": "numbers",
    "slave_latency": "entries",
    "memory": "entries",
    "memory_timing": "entries",
    "memory_capacity": "numbers",
    "interrupt_allocation": "entries",
    "interrupt_priority": "entries",
    "priority_constraints": "numbers",
}


def load_constraints(path: str) -> Dict[str, Any]:
    """Read and validate a constraints file.

    Raises ValueError on anything a rule could misread: a typo in a section
    name or a value of the wrong type must not look like a passed check.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must be a mapping of sections")
    result: Dict[str, Any] = {}
    for section, content in raw.items():
        shape = _SECTIONS.get(section)
        if shape is None:
            raise ValueError(f"unknown section {section!r}; known: {', '.join(sorted(_SECTIONS))}")
        if not isinstance(content, dict):
            raise ValueError(f"section {section!r} must be a mapping")
        result[section] = {
            name: _convert(value, shape, f"{section}.{name}") for name, value in content.items()
        }
    return result


def _convert(value: Any, shape: str, where: str) -> Any:
    if shape == "entries":
        if value is None:
            return {}  # `vdd_foo:` only declares that the regulator exists
        if not isinstance(value, dict):
            raise ValueError(f"{where} must be a mapping")
        return {
            key: item if key in ("type", "bank") else _number(item, f"{where}.{key}")
            for key, item in value.items()
        }
    if shape == "lists":
        if not isinstance(value, list):
            raise ValueError(f"{where} must be a list")
        return [_number(item, where) for item in value]
    return _number(value, where)


def _number(value: Any, where: str) -> Any:
    """Accept numbers and numeric strings; YAML 1.1 reads 2.4e9 as a string."""
    if isinstance(value, str):
        for convert in (lambda text: int(text, 0), float):
            try:
                value = convert(value)
                break
            except ValueError:
                continue
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise ValueError(f"{where} must be a number, not {value!r}")
    return value
