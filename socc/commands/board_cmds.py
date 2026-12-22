"""``socc board``: what mainline Linux describes on a board."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import click

from socc import boards as B

_NO_DATA = f"""There is no board data on this computer yet.  Run

  socc board --update

to download the list of all boards from {B.SITE} (about 0.5 MB).
Your device tree and the board you look up stay on this computer."""

_KINDS = (
    ("missing", "In mainline, not in this device tree"),
    ("disabled", "Enabled in mainline, not in this device tree"),
    ("other", "Another chip at the same address"),
    ("extra", "In this device tree, not in mainline"),
)


def _read_model(path: str, include_dirs: Tuple[str, ...]):
    from socc.parser import dts_to_soc, parse_dts
    from socc.preprocess import detect_unpreprocessed, is_dtb, preprocess_file

    if is_dtb(path):
        text = preprocess_file(path)
    else:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        if detect_unpreprocessed(text):
            text = preprocess_file(path, include_dirs=list(include_dirs))
    model = dts_to_soc(parse_dts(text), "unknown")
    if "/" not in model.nodes:
        raise ValueError("there is no device tree in this file")
    return model


@click.command("board")
@click.argument("target", required=False)
@click.option("--update", is_flag=True,
              help="Download the current board data first. Nothing else uses the network.")
@click.option("--data", "data_file", type=click.Path(exists=True, dir_okay=False), default=None,
              help="Read this boards.json instead of the downloaded one.")
@click.option("--include", "include_dirs", multiple=True, metavar="DIR",
              help="Include directory for a .dts with #include.")
@click.option("--format", "output_format", type=click.Choice(["text", "json"]), default="text",
              show_default=True)
def board(target: Optional[str], update: bool, data_file: Optional[str],
          include_dirs: Tuple[str, ...], output_format: str) -> None:
    """Show what mainline Linux describes on a board, and since which release.

    TARGET is a .dts or .dtb file, a compatible string or a board name.  For a
    file, the chips on its buses are also compared with those in the mainline
    device tree of the same board.

    \b
    Examples:
        socc board --update
        socc board radxa,rock-5b
        socc board my-board.dtb
    """
    try:
        if update:
            data = B.download()
            click.echo(f"Downloaded data about {len(data['boards'])} boards.", err=True)
            if not target:
                return
        else:
            loaded = B.load(Path(data_file) if data_file else None)
            if loaded is None:
                raise B.BoardDataError(_NO_DATA)
            data = loaded
            if not data_file and B.age_days(data) > B.MAX_AGE_DAYS:
                click.echo(f"The board data is {B.age_days(data):.0f} days old; "
                           "'socc board --update' downloads the current one.", err=True)
    except B.BoardDataError as exc:
        raise click.ClickException(str(exc))
    if not target:
        raise click.UsageError("give a .dts or .dtb file, a compatible string or a board name")

    model = None
    if Path(target).is_file():
        try:
            model = _read_model(target, include_dirs)
        except (ValueError, SyntaxError, OSError) as exc:
            raise click.ClickException(f"cannot read {target}: {exc}")
        found = B.boards_of(data, model)
        if len(found) > 1:
            found = [b for b in found if b["id"] == Path(target).stem] or found
    else:
        found = B.find(data, target)
    if not found:
        raise click.ClickException(
            f"no arm64 board in Linux {data['sources']['latest_tag']} matches {target!r}")
    if len(found) > 1:
        shown = "\n".join(f"  {b['id']}  ({b['model']})" for b in found[:20])
        raise click.ClickException(f"{len(found)} boards match; name one of them:\n{shown}")

    differences = B.compare(found[0], model) if model is not None else None
    if output_format == "json":
        click.echo(json.dumps(_as_json(data, found[0], differences), indent=2))
    else:
        click.echo(_as_text(data, found[0], differences))


def _as_json(data: Dict[str, Any], entry: Dict[str, Any],
             differences: Optional[List[B.Difference]]) -> Dict[str, Any]:
    return {
        "id": entry["id"], "model": entry["model"], "url": B.url_of(entry), "dts": entry["dts"],
        "in_mainline_since": entry["first_tag"], "kernel": data["sources"]["latest_tag"],
        "generated": data["generated"], "features": entry["features"],
        "differences": None if differences is None else [d._asdict() for d in differences],
    }


def _as_text(data: Dict[str, Any], entry: Dict[str, Any],
             differences: Optional[List[B.Difference]]) -> str:
    tag = data["sources"]["latest_tag"]
    names = {f["id"]: f["name"] for f in data["features"].get(entry["soc_family"], [])}
    states = [(names.get(fid, fid), s) for fid, s in entry["features"].items() if s["level"] != "absent"]
    described = sum(s["level"] == "described" for _, s in states)
    lines = [
        click.style(entry["model"], bold=True), B.url_of(entry), "",
        f"In mainline since {entry['first_tag'] or 'an unknown release'}: {entry['dts']}",
        f"Linux {tag} describes {described} of the {len(states)} features its SoC has there:", "",
    ]
    width = max((len(name) for name, _ in states), default=0)
    for name, state in states:
        since = f" since {state['since']}" if state["since"] else ""
        lines.append(f"  {name:<{width}}  {B.LEVELS[state['level']]}{since}")
    lines += ["", "Described means that the device tree enables the hardware and a driver claims it.",
              "It does not mean that somebody tested it."]
    if differences is not None:
        lines += ["", click.style(f"Chips on the buses, compared with mainline {tag}", bold=True)]
        if not differences:
            lines.append("  No difference.")
        for kind, title in _KINDS:
            rows = [d for d in differences if d.kind == kind]
            if rows:
                lines.append(f"  {title}:")
                for d in rows:
                    chip = f"{d.mainline} in mainline, {d.yours} here" if kind == "other" else d.mainline or d.yours
                    lines.append(f"    {d.path}  {chip}")
    return "\n".join(lines)
