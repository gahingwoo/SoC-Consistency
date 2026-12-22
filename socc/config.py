"""Config file loader for .socc.yaml."""

from pathlib import Path
from typing import Optional

import click
import yaml


DEFAULT_CONFIG = {
    "default_soc": "auto",
    "ignore_rules": [],
    "min_severity": "info",
    "format": "text",
}

_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
_CHOICES = {
    "min_severity": list(_SEVERITY_ORDER),
    "format": ["text", "json", "sarif", "annotations"],
}


def load_config(cwd: Optional[str] = None) -> dict:
    """Load .socc.yaml from *cwd* (or CWD if None), merging with defaults."""
    search_dir = Path(cwd) if cwd else Path.cwd()
    home = Path.home()
    config_path = None
    if search_dir != search_dir.parent:  # never read /.socc.yaml
        candidate = search_dir / ".socc.yaml"
        if candidate.exists():
            config_path = candidate
    if config_path is None:
        # also check parent dirs, stopping at $HOME (inclusive) or before the
        # filesystem root — the walk never picks up /.socc.yaml, even when
        # the current directory is outside the home directory.
        for parent in search_dir.parents:
            if parent == parent.parent:  # filesystem root
                break
            candidate = parent / ".socc.yaml"
            if candidate.exists():
                config_path = candidate
                break
            if parent == home:  # do not ascend past $HOME
                break
        if config_path is None:
            return dict(DEFAULT_CONFIG)

    config = dict(DEFAULT_CONFIG)

    def warn(problem: str) -> None:
        click.echo(f"Warning: {config_path}: {problem}", err=True)

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        warn(f"not used, cannot be read ({exc or type(exc).__name__})")
        return config
    if raw is None:
        return config
    if not isinstance(raw, dict):
        warn("not used, it must be a mapping such as 'min_severity: warning'")
        return config

    for key, value in raw.items():
        if key not in config:
            warn(f"unknown setting {key!r}; known: {', '.join(config)}")
        elif key == "ignore_rules":
            if isinstance(value, list):
                config[key] = [str(rule) for rule in value]
            elif value is not None:
                warn(f"ignore_rules must be a list such as [PWR-101], not {value!r}")
        elif key == "default_soc":
            config[key] = str(value)
        elif value in _CHOICES[key]:
            config[key] = value
        else:
            warn(f"{key} must be one of {', '.join(_CHOICES[key])}, not {value!r}")
    return config


def filter_by_severity(violations: list, min_severity: str) -> list:
    """Return violations whose severity is >= *min_severity*."""
    threshold = _SEVERITY_ORDER.get(min_severity, 2)
    return [v for v in violations if _SEVERITY_ORDER.get(v.severity, 2) <= threshold]


SAMPLE_CONFIG = """\
# socc configuration file
# https://github.com/gahingwoo/SoC-Consistency

# Target SoC (rk3588 | rk3566 | rk3399 | auto)
default_soc: auto

# Rules to suppress globally (e.g. informational rules you don't care about)
ignore_rules: []
#  - PD-006   # unused regulator
#  - CK-104   # unused clock provider
#  - GEN-401  # orphaned node

# Minimum severity to report (error | warning | info)
min_severity: info

# Default output format (text | json | sarif | annotations)
format: text
"""
