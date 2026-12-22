"""Record docs/demo.cast, the source of docs/demo.gif, from real socc output.

Usage: python scripts/make_demo.py && agg --font-size 15 docs/demo.cast docs/demo.gif

Runs the example of the README: a ROCK 5B whose UART3 is put on the pads of the
console.  Only the typing is simulated.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from mainline_tree import ensure_tree  # noqa: E402

BOARD = """\
#include "linux/arch/arm64/boot/dts/rockchip/rk3588-rock-5b.dts"

&uart3 {
	pinctrl-0 = <&uart2m0_xfer>;	/* the pads of the console */
	status = "okay";
};
"""
COMMANDS = [
    ("cat board.dts", 1.5),
    ("socc check board.dts --preprocess --include linux/include --min-severity error", 6.0),
]
PROMPT = "\x1b[1;32m$\x1b[0m "


def main() -> None:
    now = 0.0
    events = []

    def emit(text: str, pause: float) -> None:
        nonlocal now
        events.append([round(now, 3), "o", text.replace("\n", "\r\n")])
        now += pause

    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "board.dts").write_text(BOARD)
        (Path(tmp) / "linux").symlink_to(ensure_tree())
        for command, pause in COMMANDS:
            emit(PROMPT, 0.6)
            for char in command:
                emit(char, 0.035)
            emit("\n", 0.3)
            argv = command.split()
            if argv[0] == "socc":
                argv = [sys.executable, "-m", "socc", *argv[1:], "--color"]
            result = subprocess.run(argv, cwd=tmp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env={**os.environ, "PYTHONPATH": str(ROOT)})
            emit(result.stdout.decode(), pause)
    emit(PROMPT, 3.0)
    emit("", 0)
    header = {"version": 2, "width": 110, "height": 40, "env": {"TERM": "xterm-256color"}}
    lines = [json.dumps(row) for row in [header, *events]]
    (ROOT / "docs" / "demo.cast").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
