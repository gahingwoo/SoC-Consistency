"""Bring-up test script generator.

Usage:
    socc generate tests board.dts  [--output bring_up.sh]

Generates a self-contained bash script for the running board.  Linux links every
device to its device-tree node (``of_node`` in sysfs), so the script checks for
each enabled node of the classes below that the device exists and that a driver
is bound to it, and for each regulator that it is registered:

  I2C and SPI devices, UART, Ethernet, USB, eMMC / SD, CAN, display, audio

  PASS  — device present and driver bound
  FAIL  — device missing, or no driver bound
"""

from __future__ import annotations

import re
import shlex
from typing import List, Optional

from socc import dt
from socc.model import SoC, IRNode


_HEADER = """\
#!/usr/bin/env bash
# Auto-generated bring-up test script
# Source DTS : {dts_name}
# Generated  : socc generate tests
#
# Run on the target, booted with this device tree:
#   bash {script_hint}
# It only reads sysfs.  A driver built as a module has to be loaded first.

set -u
SYS=${{SYS:-/sys}}
PASS_COUNT=0; FAIL_COUNT=0

pass() {{ printf '\\033[0;32m[PASS]\\033[0m %s\\n' "$1"; PASS_COUNT=$((PASS_COUNT+1)); }}
fail() {{ printf '\\033[0;31m[FAIL]\\033[0m %s\\n' "$1"; FAIL_COUNT=$((FAIL_COUNT+1)); }}

# Print the sysfs device in directory pattern $1 that belongs to DTS node $2
find_device() {{
  local dev node
  for dev in $1; do
    [ -e "$dev/of_node" ] || continue
    node=$(readlink -f "$dev/of_node")
    if [ "${{node##*/devicetree/base}}" = "$2" ]; then echo "$dev"; return 0; fi
  done
  return 1
}}

check_device() {{  # <class> <node path>
  local dev
  if ! dev=$(find_device "$SYS/bus/*/devices/*" "$2"); then
    fail "$1 $2: no device was created for this node"
  elif [ -e "$dev/driver" ]; then
    pass "$1 $2: bound to $(basename "$(readlink -f "$dev/driver")")"
  else
    fail "$1 $2: device exists, but no driver is bound (see dmesg)"
  fi
}}

check_regulator() {{  # <name> <node path>
  if find_device "$SYS/class/regulator/*" "$2" >/dev/null; then
    pass "Regulator $1 registered"
  else
    fail "Regulator $1 ($2) not registered"
  fi
}}

if [ ! -d "$SYS/firmware/devicetree/base" ]; then
  echo "$SYS/firmware/devicetree/base not found: this kernel did not boot with a device tree" >&2
  exit 2
fi

printf '=== SoC Bring-Up Tests: %s ===\\n' {dts_quoted}
"""

_FOOTER = """
echo "=== Results: $PASS_COUNT passed, $FAIL_COUNT failed ==="
[ "$FAIL_COUNT" -eq 0 ]
"""

# Generic node names (DT specification 2.2.2, and those mainline uses)
_CLASSES = {
    "UART": ("serial", "uart"),
    "Ethernet": ("ethernet",),
    "USB": ("usb",),
    "MMC": ("mmc", "sdhci"),
    "CAN": ("can",),
    "Display": ("vop", "hdmi", "dsi", "dp", "edp", "lcd-controller", "display-subsystem"),
    "Audio": ("i2s", "sai", "spdif-tx", "spdif-rx", "sound", "analog-sound", "hdmi-sound"),
}


def _class_of(node: IRNode) -> Optional[str]:
    bus = dt.bus_of(node)
    if bus in ("i2c", "spi"):
        return bus.upper()
    base = node.name.split("@")[0]
    return next((name for name, bases in _CLASSES.items() if base in bases), None)


def generate_tests(soc: SoC, dts_name: str = "board.dts") -> str:
    """Return the full bash bring-up test script as a string."""
    checks: List[str] = []
    for node in soc.nodes.values():
        if "compatible" not in node.properties or not soc.is_enabled(node):
            continue
        kind = _class_of(node)
        if kind:
            checks.append(f"check_device {shlex.quote(kind)} {shlex.quote(node.path)}")
    for name, reg in soc.power_tree.nodes.items():
        node = dt.regulator_node(soc, name)
        if node is not None and soc.is_enabled(node):
            checks.append(f"check_regulator {shlex.quote(name)} {shlex.quote(node.path)}")

    header = _HEADER.format(
        dts_name=re.sub(r"[^\w.+-]", "_", dts_name),
        dts_quoted=shlex.quote(dts_name),
        script_hint="bring_up.sh",
    )
    return header + "\n".join(checks or ["echo 'No testable devices found.'"]) + "\n" + _FOOTER
