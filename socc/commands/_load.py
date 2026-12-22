"""Load a device tree for the sim, audit, generate, socdef and viz commands."""

from __future__ import annotations

from typing import Optional

import click

from socc.commands._shared import input_options, load_board
from socc.preprocess import HOW_TO_PREPROCESS

_META = "socc.input_options"


def takes_source(group: click.Group, *names: str) -> None:
    """Give these commands ``--preprocess`` and ``--include``; :func:`load_model` reads them."""
    def store(ctx, param, value):
        ctx.meta.setdefault(_META, {})[param.name] = value

    for name in names:
        options = input_options(click.Command(None)).params
        for option in options:
            option.expose_value = False
            option.callback = store
        # before --help, which click adds by itself
        group.commands[name].params += options


def source_options() -> dict:
    """What the options that :func:`takes_source` added say, as arguments for
    :func:`~socc.parser.parse_dts_file` and the like."""
    context = click.get_current_context(silent=True)
    given = context.meta.get(_META, {}) if context else {}
    return {"preprocess": given.get("do_preprocess", False),
            "include_dirs": list(given.get("include_paths", ()))}


def load_model(dts_file: str, soc: Optional[str] = None):
    """:func:`load_board` with the options that :func:`takes_source` added."""
    options = source_options()
    return load_board(
        dts_file, soc, options["preprocess"], options["include_dirs"],
        raw_source_hint=f"{dts_file} contains #include, #define or macros. Preprocess it first, "
                        f"or pass the .dtb.\n{HOW_TO_PREPROCESS}")
