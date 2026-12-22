"""socc analyze <subcommand> — static analysis commands."""

from __future__ import annotations

import click

from socc.commands._shared import (
    ALL_SOC_CHOICES, FuzzySoCType, input_options, load_board,
    Path, Optional,
)


@click.group("analyze")
def analyze_group():
    """Static analysis: memory map, dependency graph, bounds, IRQ, GC."""


def _note_untested(model) -> None:
    """Say so on stderr if nobody has compared the findings with real boards of the SoC."""
    from socc.api import ANALYZE_TESTED_SOCS
    from socc.rules._vendor_tree import is_vendor_tree
    soc_name = model.name
    if soc_name not in ANALYZE_TESTED_SOCS:
        click.echo("Note: " + ("the SoC is not known" if soc_name == "unknown" else
                               f"this analysis was not tested on mainline boards with {soc_name}")
                   + "; a finding may be a mistake of socc.", err=True)
    if is_vendor_tree(model):
        # rga@fdb60000 and iommu@fdb60f00 in rk3588s.dtsi of Rockchip's kernel, dvb-demux and
        # smartcard in the .dtsi files of Amlogic's
        click.echo("Note: This device tree is written for a vendor kernel, or for a mainline kernel "
                   "newer than the one socc knows. The .dtsi files of vendor kernels often describe "
                   "one block with several nodes, so an overlap or a shared line of nodes that the "
                   "board file does not mention is usually intended.", err=True)


# ── analyze memory ────────────────────────────────────────────────────────────

@analyze_group.command("memory")
@click.argument("dts_file", type=click.Path(exists=True))
@click.option("--color/--no-color", default=True)
@click.option("-o", "--output", default=None)
@input_options
def analyze_memory(dts_file: str, color: bool, output: Optional[str],
                   do_preprocess: bool, include_paths: tuple):
    """Scan the CPU address map for overlapping or invalid regions.

    Accepts DTS source or a DTB.  Addresses are translated through
    ranges; only enabled nodes are compared.  Exits with 1 on an overlap.
    A note on stderr says if it was not tested on boards of the SoC.

    \b
    Error classes: MM-001 through MM-005 (duplicate, containment,
    partial overlap, zero-size, suspiciously large region),
    MM-007 (outside the ranges of the bus).
    """
    from socc.memmap import check_memory as _check_memory, render_memmap_report
    soc_model = load_board(dts_file, None, do_preprocess, include_paths)
    _note_untested(soc_model)
    report = _check_memory(soc_model)
    text = render_memmap_report(report, use_color=color and output is None)
    if output:
        Path(output).write_text(text)
        click.echo(f"[INFO] Memory map report written to {output}")
    else:
        click.echo(text)
    if not report.pass_result:
        raise SystemExit(1)


# ── analyze deps ──────────────────────────────────────────────────────────────

@analyze_group.command("deps")
@click.argument("dts_file", type=click.Path(exists=True))
@click.option("--fan-out-limit", default=None, type=int, metavar="N",
              help="Also warn when a rail or clock has more than N consumers.")
@click.option("--color/--no-color", default=True)
@click.option("-o", "--output", default=None)
@input_options
def analyze_deps(dts_file: str, fan_out_limit: Optional[int],
                 color: bool, output: Optional[str],
                 do_preprocess: bool, include_paths: tuple):
    """Detect cycles and dangling references in the power/clock graph.

    \b
    Checks: DG-CP01/DG-CK01 (cycle), DG-OP01/DG-OK01 (reference to a node
            that does not exist), DG-FP01/DG-FK01 (--fan-out-limit).
    """
    from socc.depgraph import check_deps as _check_deps, render_dep_report
    soc_model = load_board(dts_file, None, do_preprocess, include_paths)
    report = _check_deps(soc_model, fan_out_limit=fan_out_limit)
    text = render_dep_report(report, use_color=color and output is None)
    if output:
        Path(output).write_text(text)
        click.echo(f"[INFO] Dependency report written to {output}")
    else:
        click.echo(text)
    if not report.pass_result:
        raise SystemExit(1)


# ── analyze bounds ────────────────────────────────────────────────────────────

@analyze_group.command("bounds")
@click.argument("dts_file", type=click.Path(exists=True))
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), default=None, metavar="SOC",
              help="Target SoC (default: auto-detect from the file name or the board).")
@click.option("--format", "fmt", default="text", type=click.Choice(["text", "json"]),
              show_default=True)
@click.option("--color/--no-color", default=True)
@click.option("-o", "--output", default=None)
@input_options
def analyze_bounds(dts_file: str, soc: str, fmt: str, color: bool, output: str,
                   do_preprocess: bool, include_paths: tuple):
    """Detect copy-paste hardware bounds violations.

    Checks GPIO pin indices, DMA request lines and PWM channel indices of
    enabled nodes against the size of the controller they name.  The report
    lists the controllers whose size is not known.
    """
    from socc.bounds import check_bounds, render_bounds_text, render_bounds_json
    model = load_board(dts_file, soc, do_preprocess, include_paths)
    report = check_bounds(model)
    text = (render_bounds_json(report) if fmt == "json"
            else render_bounds_text(report, use_color=color and output is None))
    if output:
        Path(output).write_text(text)
        click.echo(f"[INFO] Bounds report written to {output}")
    else:
        click.echo(text)
    if not report.pass_result:
        raise SystemExit(1)


# ── analyze irq ───────────────────────────────────────────────────────────────

@analyze_group.command("irq")
@click.argument("dts_file", type=click.Path(exists=True))
@click.option("--soc", default=None, help="SoC name (informational).")
@click.option("--format", "fmt", default="text", type=click.Choice(["text", "json"]),
              show_default=True)
@click.option("--color/--no-color", default=True)
@click.option("-o", "--output", default=None)
@input_options
def analyze_irq(dts_file: str, soc: str, fmt: str, color: bool, output: str,
                do_preprocess: bool, include_paths: tuple):
    """Detect IRQ collisions, reserved-PPI use, and routing mismatches.

    Accepts DTS source or a DTB.  Lines that are shared by design are
    listed with the reason.  Exits with 1 on a CRITICAL or ERROR finding.
    A note on stderr says if it was not tested on boards of the SoC.

    \b
    Checks: IRQ-C01 (collision), IRQ-C02 (reserved PPI),
            IRQ-C03 (missing controller), IRQ-C04 (interrupt cells).
    """
    from socc.irqcheck import check_irq, render_irq_text, render_irq_json
    model = load_board(dts_file, soc, do_preprocess, include_paths)
    _note_untested(model)
    report = check_irq(model)
    text = (render_irq_json(report) if fmt == "json"
            else render_irq_text(report, use_color=color and output is None))
    if output:
        Path(output).write_text(text)
        click.echo(f"[INFO] IRQ report written to {output}")
    else:
        click.echo(text)
    if not report.pass_result:
        raise SystemExit(1)


# ── analyze gc ────────────────────────────────────────────────────────────────

@analyze_group.command("gc")
@click.argument("dts_file", type=click.Path(exists=True))
@click.option("--soc", default=None, help="SoC name (informational).")
@click.option("--format", "fmt", default="text", type=click.Choice(["text", "json"]),
              show_default=True)
@click.option("--threshold", default=None, type=click.IntRange(min=1), metavar="N",
              help="Exit 1 if there are at least N such nodes (default: always exit 0).")
@click.option("--color/--no-color", default=True)
@click.option("-o", "--output", default=None)
@input_options
def analyze_gc(dts_file: str, soc: str, fmt: str, threshold: Optional[int],
               color: bool, output: str, do_preprocess: bool, include_paths: tuple):
    """List disabled DTS nodes that nothing in use refers to.

    They only cost DTB size.  Most boards have some: a SoC .dtsi describes
    every controller and the board enables those it uses.  Keep a node that a
    bootloader or an overlay enables.
    """
    from socc.gc import run_gc, render_gc_text, render_gc_json
    model = load_board(dts_file, soc, do_preprocess, include_paths)
    report = run_gc(model)
    text = (render_gc_json(report) if fmt == "json"
            else render_gc_text(report, use_color=color and output is None))
    if output:
        Path(output).write_text(text)
        click.echo(f"[INFO] GC report written to {output}")
    else:
        click.echo(text)
    if threshold is not None and report.zombie_count >= threshold:
        raise SystemExit(1)
