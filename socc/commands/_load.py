"""Load a device tree for the sim, audit, generate and viz commands."""

from __future__ import annotations

from typing import Optional

import click

from socc.commands._shared import Path, auto_detect_soc, detect_soc_from_model, parse_dts_file
from socc.preprocess import UnpreprocessedDTSError


def load_model(dts_file: str, soc: Optional[str] = None):
    """Parse a .dts or .dtb and return the model, named after its SoC.

    The SoC comes from *soc*, else from the file name, else from the root
    ``compatible``; without the last step a file called board.dts would lose
    every check that needs SoC data.
    """
    name = soc if soc and soc != "auto" else auto_detect_soc(Path(dts_file).name)
    try:
        # These commands have no --preprocess, so a .dtb is always decompiled.
        model = parse_dts_file(dts_file, name, preprocess=dts_file.lower().endswith(".dtb"))
    except UnpreprocessedDTSError:
        click.echo(
            f"Error: {dts_file} contains #include, #define or macros. Preprocess it first, or "
            f"pass the .dtb:\n"
            f"  cpp -P -nostdinc -undef -D__DTS__ -x assembler-with-cpp -I <linux>/include "
            f"{dts_file} > board.dts", err=True)
        raise SystemExit(1)
    except Exception as exc:
        click.echo(f"Error: {dts_file}: {exc}", err=True)
        raise SystemExit(1)
    if name == "unknown":
        model.name = detect_soc_from_model(model)
    return model
