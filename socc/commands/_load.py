"""Load a device tree for the sim, audit, generate, socdef and viz commands."""

from __future__ import annotations

from typing import Optional

from socc.commands._shared import load_board

_HOW_TO_PREPROCESS = """\
{file} contains #include, #define or macros. Preprocess it first, or pass the .dtb:
  cpp -P -nostdinc -undef -D__DTS__ -x assembler-with-cpp -I <linux>/include {file} > board.dts"""


def load_model(dts_file: str, soc: Optional[str] = None):
    """:func:`load_board` for a command that has no ``--preprocess`` option."""
    return load_board(dts_file, soc, raw_source_hint=_HOW_TO_PREPROCESS.format(file=dts_file))
