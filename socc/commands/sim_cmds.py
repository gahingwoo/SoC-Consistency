"""socc sim <subcommand> — simulation and live board commands."""

from __future__ import annotations

from types import SimpleNamespace

import click

from socc.commands._shared import (
    ALL_SOC_CHOICES, FuzzySoCType, build_registry, auto_detect_soc,
    build_sample_model, parse_dts_file, parse_dts_cached, Checker, Path, Optional,
)
from socc.commands._load import load_model


@click.group("sim")
def sim_group():
    """Simulation, live-board check, trace, and migration commands."""


# ── sim failure ───────────────────────────────────────────────────────────────

@sim_group.command("failure")
@click.argument("node_name")
@click.argument("dts_file", type=click.Path(exists=True))
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), metavar="SOC", default=None)
@click.option("--color/--no-color", default=None)
def sim_failure(node_name: str, dts_file: str, soc: Optional[str], color: Optional[bool]):
    """Simulate a hardware failure and compute FMEA blast radius.

    NODE_NAME is a label, node name, path or regulator-name. Exits with 1 for a
    FATAL or CRITICAL result and if the node does not exist.

    \b
    Examples:
        socc sim failure vcc_3v3_sys board.dts
        socc sim failure /spi@feb20000/pmic@0 board.dts
    """
    from socc.fmea import simulate_failure, render_fmea_report
    model = load_model(dts_file, soc)
    report = simulate_failure(model, node_name)
    click.echo(render_fmea_report(report, use_color=color))
    if report.severity in ("FATAL", "CRITICAL", "NOT_FOUND"):
        raise SystemExit(1)


# ── sim smoke ─────────────────────────────────────────────────────────────────

@sim_group.command("smoke")
@click.argument("dts_file", type=click.Path(exists=True))
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), metavar="SOC", default=None)
@click.option("--color/--no-color", default=None)
@click.option("-o", "--output", default=None, metavar="FILE")
def sim_smoke(dts_file: str, soc: Optional[str], color: Optional[bool], output: Optional[str]):
    """Find supply errors that can put a wrong voltage on hardware.

    Checks CPU/GPU/NPU voltages against the mainline boards of the SoC,
    1.8 V eMMC modes against their I/O supply, and references to disabled or
    missing supplies. Exits with 1 if there is an error.

    \b
    Examples:
        socc sim smoke board.dts
        socc sim smoke board.dts -o supply_report.txt
    """
    from socc.smoke import simulate_smoke as _sim_smoke, render_smoke_report
    # Never write ANSI colour codes into an -o FILE.
    use_color = (color if color is not None else True) and output is None
    model = load_model(dts_file, soc)
    sim = _sim_smoke(model, dts_path=dts_file)
    text = render_smoke_report(sim, use_color=use_color)
    if output:
        Path(output).write_text(text, encoding="utf-8")
        click.echo(f"Supply report written to: {output}")
    else:
        click.echo(text)
    if not sim.is_safe:
        raise SystemExit(1)


# ── sim shell ─────────────────────────────────────────────────────────────────

@sim_group.command("shell")
@click.argument("dts_file", type=click.Path(exists=True), required=False)
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), metavar="SOC", default=None)
@click.option("--demo", is_flag=True, help="Use built-in sample model.")
def sim_shell(dts_file: Optional[str], soc: Optional[str], demo: bool):
    """Interactive power/clock state machine simulator.

    \b
    Shell commands: status, tree, turn_off <rail>, turn_on <rail>,
                    affected <rail>, check, help, quit
    With IPython installed they are run as sim.do("turn_off <rail>").
    """
    from socc.simulator.shell import PowerSimulator
    if demo:
        model = build_sample_model("rk3588")
        soc_name = "rk3588"
    else:
        if not dts_file:
            click.echo("Error: specify a DTS file or use --demo", err=True)
            raise SystemExit(1)
        model = load_model(dts_file, soc)
        soc_name = model.name

    banner = (
        f"\n[socc shell] SoC model loaded: {soc_name!r}\n"
        "  model   → full SoC model        power   → power tree\n"
        "  clock   → clock tree            devices → IRNode dict\n"
        "  pins    → pinmux_config dict    check() → re-run rules\n"
        "  sim.do('turn_off <rail>')       → simulator command, see sim.do('help')\n"
        "\nType quit() or Ctrl-D to exit.\n"
    )

    simulator = PowerSimulator(model, soc_name)

    # Try IPython first; fall back to PowerSimulator REPL
    try:
        import IPython  # noqa: F401
        ns = {
            "model":   model,
            "soc":     soc_name,
            "power":   model.power_tree,
            "clock":   model.clock_tree,
            "devices": model.devices,
            "pins":    model.pinmux_config,
            "sim":     SimpleNamespace(do=lambda line: simulator.do(line) and None),
            "check":   lambda: Checker(build_registry()).check(model, soc_name),
        }
        IPython.start_ipython(argv=[], user_ns=ns, banner1=banner, display_banner=True)
    except ImportError:
        click.echo(banner)
        click.echo(click.style(
            "[INFO] Install IPython for an enhanced shell: pip install ipython",
            fg="cyan"))
        simulator.run()


# ── sim live-check ────────────────────────────────────────────────────────────

@sim_group.command("live-check")
@click.argument("target")
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), metavar="SOC", default="auto", show_default=True)
@click.option("--format", "output_format", type=click.Choice(["text", "json", "sarif"]),
              default="text", show_default=True)
@click.option("--min-severity", type=click.Choice(["error", "warning", "info"]),
              default="warning", show_default=True)
@click.option("--save-dts", default=None, metavar="FILE")
@click.option("--color/--no-color", default=None)
def sim_live_check(target: str, soc: str, output_format: str,
                   min_severity: str, save_dts: Optional[str], color: Optional[bool]):
    """Connect to a live board via SSH and run consistency checks.

    TARGET is user@host or user@host:port.

    \b
    Example:
        socc sim live-check root@192.168.1.50 --min-severity warning
    """
    from socc.live.connector import extract_live_dts
    from socc.commands._shared import filter_by_severity, Checker
    use_color = color
    # Status goes to stderr, so that --format json stays valid
    click.echo(f"Connecting to {target} ...", err=True)
    try:
        model, dts_path = extract_live_dts(target, soc_name=soc)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        raise SystemExit(1)
    soc_name = model.name
    click.echo(f"Extracted live FDT from {target}  (SoC: {soc_name})", err=True)
    click.echo(f"Temporary DTS: {dts_path}", err=True)
    if save_dts:
        import shutil
        shutil.copy2(dts_path, save_dts)
        click.echo(f"DTS saved to: {save_dts}", err=True)
    checker = Checker(build_registry())
    violations = checker.check(model, soc_name)
    violations = filter_by_severity(violations, min_severity)
    report = checker.generate_report(violations, output_format, color=use_color)
    click.echo(report)
    if any(v.severity == "error" for v in violations):
        raise SystemExit(1)


# ── sim live-probe ────────────────────────────────────────────────────────────

@sim_group.command("live-probe")
@click.argument("dts_file", type=click.Path(exists=True))
@click.option("--svd", required=True, type=click.Path(exists=True),
              help="CMSIS-SVD XML file for the SoC")
@click.option("--simulate/--no-simulate", default=True, show_default=True,
              help="Use boot-default register values instead of live JTAG")
@click.option("--jtag-host", default="127.0.0.1", show_default=True)
@click.option("--jtag-port", default=4444, show_default=True, type=int)
@click.option("--color/--no-color", default=True)
@click.option("-o", "--output", default=None)
def sim_live_probe(dts_file: str, svd: str, simulate: bool, jtag_host: str,
                   jtag_port: int, color: bool, output: Optional[str]):
    """Compare enabled DTS devices with register values described by an SVD file.

    --no-simulate reads the registers through a running OpenOCD and exits with 1
    if an enable bit is 0. --simulate (default) reads no hardware: it lists the
    enable and pin-select bits that are 0 at reset, which drivers have to set.
    """
    from socc.live_probe import run_live_probe, render_probe_report
    soc = load_model(dts_file)
    try:
        report = run_live_probe(soc, svd_path=svd, dts_path=dts_file, simulate=simulate,
                                openocd_host=jtag_host, openocd_port=jtag_port)
    except Exception as exc:
        click.echo(f"Error: {exc}", err=True)
        raise SystemExit(1)
    text = render_probe_report(report, use_color=color and output is None)
    if output:
        Path(output).write_text(text, encoding="utf-8")
        click.echo(f"[INFO] Report written to {output}")
    else:
        click.echo(text)
    if report.mismatch_count > 0:
        raise SystemExit(1)


# ── sim trace ─────────────────────────────────────────────────────────────────

@sim_group.command("trace")
@click.argument("node_path")
@click.argument("base_dts", type=click.Path(exists=True))
@click.argument("overlays", type=click.Path(exists=True), nargs=-1)
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), metavar="SOC", default=None)
@click.option("--color/--no-color", default=None)
def sim_trace(node_path: str, base_dts: str, overlays: tuple,
              soc: Optional[str], color: Optional[bool]):
    """Trace how a DTS node's properties change across overlay layers.

    NODE_PATH is a path or a label. Exits with 1 if the node does not exist or
    an overlay cannot be applied.

    \b
    Examples:
        socc sim trace /soc/i2c@fe2b0000 base.dts
        socc sim trace /soc/i2c@fe2b0000 base.dts board.dts camera.dtbo
    """
    from socc.trace import trace_node, render_trace_report
    soc_name = load_model(base_dts, soc).name  # also reports an unreadable base
    report = trace_node(node_path=node_path, base_dts=base_dts,
                        overlays=list(overlays), soc_name=soc_name)
    click.echo(render_trace_report(report, use_color=color))
    if report.problems or not report.traces:
        raise SystemExit(1)


# ── sim migrate ───────────────────────────────────────────────────────────────

@sim_group.command("migrate")
@click.option("--from", "from_dts", type=click.Path(exists=True), required=True,
              metavar="OLD_DTS", help="Source board DTS (old SoC).")
@click.option("--to", "to_dts", type=click.Path(exists=True), default=None,
              metavar="NEW_BASE_DTS", help="Target SoC base DTS (optional).")
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), metavar="SOC", default=None,
              help="New target SoC name.")
@click.option("-o", "--output", default=None, metavar="FILE")
@click.option("--color/--no-color", default=None)
def sim_migrate(from_dts: str, to_dts: Optional[str], soc: Optional[str],
                output: Optional[str], color: Optional[bool]):
    """Assist in migrating a board DTS to a new target SoC.

    \b
    Examples:
        socc sim migrate --from rk3399_board.dts --to rk3588.dtsi
        socc sim migrate --from old_board.dts --soc rk3588
    """
    from socc.migrate import migrate_dts, render_migration_report
    old_soc_name = auto_detect_soc(Path(from_dts).name)
    new_soc_name = soc or (auto_detect_soc(Path(to_dts).name) if to_dts else "unknown")
    try:
        old_model = parse_dts_file(from_dts, old_soc_name)
    except Exception as exc:
        click.echo(f"Error parsing source DTS: {exc}", err=True)
        raise SystemExit(1)
    if to_dts:
        try:
            new_model = parse_dts_file(to_dts, new_soc_name)
        except Exception as exc:
            click.echo(f"Error parsing target DTS: {exc}", err=True)
            raise SystemExit(1)
    else:
        new_model = build_sample_model(new_soc_name)
    report = migrate_dts(old_model, new_model, old_dts=from_dts, new_base=to_dts or "")
    text = render_migration_report(report, use_color=color)
    if output:
        Path(output).write_text(text, encoding="utf-8")
        click.echo(f"Migration report written to: {output}")
    else:
        click.echo(text)
    if report.unmappable:
        raise SystemExit(1)


# ── sim scenario ──────────────────────────────────────────────────────────────

@sim_group.command("scenario")
@click.argument("dts_file", type=click.Path(exists=True), required=False)
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), metavar="SOC", default=None,
              help="SoC name (auto-detected from filename if omitted).")
@click.option("--scenario",
              type=click.Choice(["boot", "suspend", "resume", "runtime_pm", "all"]),
              default="all", show_default=True,
              help="Which scenario to simulate.")
@click.option("--format", "output_format",
              type=click.Choice(["text", "json"]),
              default="text", show_default=True)
@click.option("--min-severity",
              type=click.Choice(["error", "warning", "info"]),
              default="warning", show_default=True)
@click.option("--timeline", is_flag=True, default=False,
              help="Include full event timeline in text output.")
@click.option("--demo", is_flag=True,
              help="Use built-in sample model (no DTS file needed).")
@click.option("--color/--no-color", default=None)
def sim_scenario(
    dts_file: Optional[str],
    soc: Optional[str],
    scenario: str,
    output_format: str,
    min_severity: str,
    timeline: bool,
    demo: bool,
    color: Optional[bool],
):
    """Behavioural simulation of power / clock / reset sequencing.

    Runs one or all scenario state machines and reports violations:

    \b
      PS-001  Enable delay below the window in the SoC data file (none
              shipped: mainline does not state such windows)
      PS-002  Rail is off in suspend while a wakeup source needs it
      PS-003  Regulator enabled although its parent never turns on
      CG-001  Rail cut in suspend stops a clock of an active device
      CG-002  Parent clock off while child clocks are in use (only for
              clock trees that are written out in the DTS)
      RS-001  Reset controller or other provider missing or disabled
      RS-002  Device without the 'resets' it has in mainline (rk3588)

    \b
    Examples:
        socc sim scenario board.dts --soc rk3588 --scenario suspend
        socc sim scenario --demo --scenario all --timeline
        socc sim scenario board.dts --format json --scenario boot
    """
    from socc.simulation.runner import ScenarioRunner, SCENARIOS
    from socc.simulation._constraints import load_sim_constraints, find_soc_yaml
    from socc.simulation._renderer import render_text, render_json

    use_color = color

    # ── Resolve model ─────────────────────────────────────────────────────────
    if demo:
        soc_name = soc or "rk3588"
        model = build_sample_model(soc_name)
    else:
        if not dts_file:
            click.echo(
                "Error: specify a DTS file or use --demo to use the built-in sample model.",
                err=True,
            )
            raise SystemExit(1)
        model = load_model(dts_file, soc)
        soc_name = model.name

    # ── Load constraints ──────────────────────────────────────────────────────
    yaml_path = find_soc_yaml(soc_name)
    constraints = load_sim_constraints(yaml_path) if yaml_path else {}

    # ── Run scenario(s) ───────────────────────────────────────────────────────
    runner = ScenarioRunner(model, constraints)

    if scenario == "all":
        results = runner.run_all()
    else:
        results = {scenario: runner.run(scenario)}

    # ── Render ────────────────────────────────────────────────────────────────
    src = dts_file if dts_file else "(demo)"
    header = f"Behavioral Simulation: {soc_name}  [{src}]\n"

    if output_format == "json":
        click.echo(render_json(results))
    else:
        click.echo(header)
        click.echo(render_text(
            results,
            min_severity=min_severity,
            show_timeline=timeline,
            use_color=use_color,
        ))

    # ── Exit code ─────────────────────────────────────────────────────────────
    any_error = any(not r.is_safe for r in results.values())
    if any_error:
        raise SystemExit(1)
