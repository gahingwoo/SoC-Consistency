"""Top-level socc commands: check, fix, autofix, diff, smart-diff,
explain, version, rules, init, self-update."""

from __future__ import annotations

import json as _json
import re
import shlex
import sys
from collections import Counter
from contextlib import contextmanager

import click

from socc import __version__
from socc.commands._shared import (
    ALL_SOC_CHOICES, FuzzySoCType, build_registry, auto_detect_soc,
    detect_soc,
    severity_tag, echo, load_config, filter_by_severity, SAMPLE_CONFIG,
    build_sample_model, parse_dts_file, parse_dts_cached, Checker, Path, Optional,
    input_options, load_board, untested_note,
    suggest_rule_codes,
)

# ── Granular exit-code mapping ────────────────────────────────────────────────
# 0 = clean   1 = info only   2 = warnings present   3 = errors present
_EXIT_CODES = {"error": 3, "warning": 2, "info": 1}


def _hint_for_missing(message: str, dts_file: str, include_paths) -> str:
    """Say how to go on after *message* of the parser or of a preprocessor; often empty."""
    command = f"  socc check {shlex.quote(dts_file)} --preprocess"
    given = "".join(f" --include {shlex.quote(directory)}" for directory in include_paths)
    skip = f"check the rest of the board and list what is missing:\n{command}{given} --skip-missing"
    if re.search(r"(?i:no such file)|file not found", message):  # clang, gcc, socc.cpp
        return ("socc looks for included files next to the board, in the kernel source tree that it is\n"
                "in, and in the directories that you name. To name a kernel source tree and the\n"
                "directory of the .dtsi file of the SoC:\n"
                f"{command} --include <linux> --include <linux>/arch/arm64/boot/dts/<vendor>\n"
                f"If that kernel does not have the file, {skip}")
    if re.search(r"Label or path .* not found", message):
        return ("The name is misspelled, or the board is written for another kernel, such as a patched\n"
                "or a vendor one. Then include the .dtsi files of that kernel (--include DIR), or\n"
                f"{skip}")
    return ""


def _compute_exit_code(violations: list, strict: bool = False) -> int:
    """Return the exit code for *violations* (0 = all clear).

    Default (non-strict): only errors produce a non-zero exit (exit 3).
    Warnings and info messages are printed but do not block CI.

    With strict=True: warnings also produce a non-zero exit (exit 2),
    errors exit 3; info-only findings still exit 0.
    """
    if not violations:
        return 0
    if strict:
        worst = max(_EXIT_CODES.get(v.severity, 0) for v in violations)
        # Info-only findings never block, even in strict mode (exit 0);
        # warnings → 2, errors → 3 (matches the README exit-code table).
        return worst if worst >= 2 else 0
    # Default: only errors are fatal
    has_error = any(_EXIT_CODES.get(v.severity, 0) >= 3 for v in violations)
    return 3 if has_error else 0


def _run_dt_validate(dts_file: str, use_color=None) -> None:
    """Run ``dt-validate`` (dt-schema) if installed and print its output.

    This is an *additive* check — socc's own violations are always shown
    first; dt-validate findings are appended as a second opinion.  If
    dt-validate is not on PATH the function silently skips.
    """
    import shutil
    import subprocess

    dtc = shutil.which("dtc")
    dtv = shutil.which("dt-validate")
    if not dtv:
        click.echo(
            click.style(
                "\n[socc --binding] dt-validate not found on PATH; "
                "install dtschema: pip install dtschema",
                fg="yellow",
            ),
            err=True,
        )
        return

    click.echo(
        click.style("\n[socc --binding] Running dt-validate …", fg="cyan"),
        err=True,
    )

    # Compile DTS to DTB first if dtc is available
    import tempfile, os
    dtb_path = None
    try:
        if dtc:
            with tempfile.NamedTemporaryFile(suffix=".dtb", delete=False) as tmp:
                dtb_path = tmp.name
            result = subprocess.run(
                ["dtc", "-I", "dts", "-O", "dtb", "-o", dtb_path, dts_file],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode != 0:
                click.echo(
                    click.style(
                        f"[socc --binding] dtc compilation failed:\n{result.stderr}",
                        fg="red",
                    ),
                    err=True,
                )
                return
            validate_target = dtb_path
        else:
            validate_target = dts_file

        result = subprocess.run(
            ["dt-validate", validate_target],
            capture_output=True, text=True, timeout=60,
        )
        output = (result.stdout + result.stderr).strip()
        if not output:
            click.echo(
                click.style("[socc --binding] dt-validate: no findings.", fg="green"),
                err=True,
            )
        else:
            click.echo(
                click.style("[socc --binding] dt-validate findings:", fg="yellow"),
                err=True,
            )
            click.echo(output, err=True)
    except subprocess.TimeoutExpired:
        click.echo(
            click.style("[socc --binding] dt-validate timed out.", fg="red"),
            err=True,
        )
    except Exception as exc:
        click.echo(
            click.style(f"[socc --binding] dt-validate error: {exc}", fg="red"),
            err=True,
        )
    finally:
        if dtb_path and os.path.exists(dtb_path):
            os.unlink(dtb_path)


# ── check ──────────────────────────────────────────────────────────────────

@click.command()
@click.argument("dts_file", type=click.Path(exists=True), required=False)
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), default=None,
              metavar="SOC",
              help="Target SoC name (use 'auto' for filename-based auto-detection).")
@click.option("--format", "output_format",
              type=click.Choice(["text", "json", "sarif", "annotations"]),
              default=None,
              help="Output format (text, json, sarif, or annotations for GitHub Actions).")
@click.option("--min-severity", type=click.Choice(["error", "warning", "info"]),
              default=None, help="Minimum severity level to report.")
@click.option("--ignore-rule", multiple=True, metavar="CODE",
              help="Suppress a rule code (can be repeated).")
@click.option("--skip-rules", multiple=True, hidden=True,
              help="[Deprecated] Use --ignore-rule instead.")
@click.option("--color/--no-color", default=None,
              help="Force colored output on or off (default: auto-detect TTY).")
@click.option("--demo", is_flag=True,
              help="Run in demo mode using built-in sample data.")
@click.option("--netlist", "netlist_csv", type=click.Path(exists=True), default=None,
              metavar="CSV",
              help="Path to an EDA pin-assignment CSV for netlist cross-checking.")
@click.option("--constraints", "constraints_file",
              type=click.Path(exists=True, dir_okay=False), default=None, metavar="YAML",
              help="Board specification for rules that compare the DTS with external "
                   "limits (PD-002, PD-004, CK-103, PIN-202, BUS-40x, MEM-30x, IRQ-50x); "
                   "see docs/rules.md.")
@click.option("--watch", is_flag=True,
              help="Re-run whenever the DTS file changes (Ctrl-C to quit).")
@click.option("--no-cache", is_flag=True, default=False,
              help="Skip the parse cache and always re-parse from disk.")
@click.option("--rules-dir", "rules_dirs", multiple=True,
              type=click.Path(exists=True, file_okay=False),
              metavar="DIR",
              help="Load additional rule plugins from DIR (can be repeated).")
@click.option("--since", "git_since", default=None, metavar="REF",
              help="Only check DTS files changed since this git ref (e.g. HEAD~1, main).")
@click.option("--strict", is_flag=True, default=False,
              help="Exit non-zero for warnings (default: only errors produce a non-zero exit).")
@click.option("--binding", "dt_binding", is_flag=True, default=False,
              help="Also run dt-validate (dt-schema) if available; merge findings.")
@click.option("--preprocess", "do_preprocess", is_flag=True, default=False,
              help=("Run cpp (DTS) or decompile (DTB) before parsing to expand "
                    "#include / #define / dt-bindings macros."))
@click.option("--no-preprocess", "no_preprocess", is_flag=True, default=False,
              help="Never preprocess; fail immediately on unprocessed or binary input.")
@click.option("--yes", "-y", "do_yes", is_flag=True, default=False,
              help=("Assume yes to the interactive preprocessing prompt "
                    "(useful in scripts; equivalent to --preprocess for raw input)."))
@click.option("--include", "include_paths", multiple=True, metavar="DIR",
              help=("Add DIR to the cpp include search path (can be repeated). "
                    "A kernel source tree is enough for its headers: --include /path/to/linux"))
@click.option("--skip-missing", is_flag=True, default=False,
              help=("Leave out &label blocks whose label, and #include files that, the "
                    "source tree does not have, and check the rest. The report then says "
                    "that it is incomplete (SE-002)."))
@click.option("-o", "--output", "output_path", default=None, metavar="PATH",
              type=click.Path(dir_okay=False, writable=True),
              help="Write the report to PATH instead of stdout "
                   "(status messages stay on stderr).")
def check(dts_file, soc, output_format, min_severity, ignore_rule,
          skip_rules, color, demo, netlist_csv, constraints_file, watch, no_cache,
          rules_dirs, git_since, strict, dt_binding,
          do_preprocess, no_preprocess, do_yes, include_paths, skip_missing, output_path):
    """Check a device tree for SoC consistency violations.

    DTS_FILE is a .dtb, preprocessed source, or with --preprocess the source
    as it is in the kernel.

    \b
    Examples:
        socc check board.dtb
        socc check linux/arch/arm64/boot/dts/rockchip/rk3588-rock-5b.dts --preprocess
        socc check my-board.dts --preprocess --include linux

    \b
    Exit codes:
      0  No errors (with --strict: no warnings either).
      1  The file could not be read, or a rule failed.
      2  Warnings, with --strict only. Also wrong options.
      3  Errors.
    """
    import os, time, hashlib

    cfg = load_config()
    resolved_soc           = soc or cfg.get("default_soc", "auto")
    resolved_format        = output_format or cfg.get("format", "text")
    resolved_min_severity  = min_severity or cfg.get("min_severity", "info")
    try:  # an unknown name would leave out the rules of its vendor
        resolved_soc       = FuzzySoCType(ALL_SOC_CHOICES).convert(resolved_soc, None, None)
    except click.BadParameter as exc:
        raise click.ClickException(f"default_soc in .socc.yaml: {exc.message}")
    ignored                = set(cfg.get("ignore_rules", [])) | set(ignore_rule) | set(skip_rules)
    use_color              = color if color is not None else None

    # ── load project-level .socc_ignore ──────────────────────────────────────
    from socc.suppress import SuppressFilter
    suppress = SuppressFilter.load(Path(dts_file).parent if dts_file else Path("."))

    # ── git --since filter ────────────────────────────────────────────────────
    if git_since and dts_file:
        changed = _git_changed_files(git_since)
        abs_dts = str(Path(dts_file).resolve())
        if changed is not None and abs_dts not in changed:
            click.echo(
                click.style(f"[socc] No changes to {dts_file} since {git_since!r}. Skipped.",
                            fg="cyan"),
            )
            return

    def _run_once() -> int:
        """Execute one check pass.  Returns the exit code."""
        missing = None
        notes = []
        registry = build_registry(extra_rules_dirs=list(rules_dirs) if rules_dirs else None)

        # ── warn about unknown --ignore-rule codes ────────────────────────
        for bad in ignored:
            known_codes = {r.code for r in registry.list_all_rules()}
            if bad not in known_codes:
                suggestion = suggest_rule_codes(bad, registry)
                click.echo(
                    click.style(f"Warning: unknown rule code {bad!r}. ", fg="yellow")
                    + suggestion,
                    err=True,
                )

        from socc.preprocess import is_dtb
        # Like all other commands, decompile a .dtb without being asked
        preprocessed = do_preprocess or bool(
            dts_file and not demo and not no_preprocess and is_dtb(dts_file))
        if demo:
            echo("Running in demo mode...", color=use_color)
            model    = build_sample_model("rk3588")
            soc_name = "rk3588"
            sf       = None
            source_text = None
        else:
            if not dts_file:
                click.echo("Error: specify a device-tree file or use --demo", err=True)
                return 1
            from socc.preprocess import UnpreprocessedDTSError as _UnprepError

            def _parse(preprocess_flag: bool):
                nonlocal missing
                if skip_missing and not is_dtb(dts_file):
                    from socc.preprocess import parse_without_missing
                    model, missing = parse_without_missing(
                        dts_file, include_paths, preprocess_flag)
                    return model
                return (
                    parse_dts_file(dts_file, soc_name, preprocess=preprocess_flag,
                                   include_dirs=list(include_paths))
                    if (no_cache or preprocess_flag)
                    else parse_dts_cached(dts_file, soc_name)
                )

            try:
                echo(f"Loading device tree: {dts_file}", color=use_color)
                if resolved_soc == "auto":
                    soc_name = auto_detect_soc(Path(dts_file).name)
                else:
                    soc_name = resolved_soc
                sf    = str(Path(dts_file).resolve())
                source_text = Path(dts_file).read_text(errors="replace")

                try:
                    model = _parse(preprocessed)
                except _UnprepError as _exc:
                    # ── decide whether to prompt or fail ─────────────────────
                    if no_preprocess:
                        click.echo(str(_exc), err=True)
                        return 1

                    import sys as _sys
                    _is_tty = _sys.stdin.isatty() and _sys.stderr.isatty()

                    if not do_yes and not _is_tty:
                        # Non-interactive / CI: fail with actionable hint.
                        raise

                    # Interactive TTY (or --yes): optionally prompt then retry.
                    if not do_yes:
                        fname = Path(dts_file).name
                        click.echo(
                            click.style(
                                f"{fname} appears to require preprocessing.",
                                fg="yellow",
                            ),
                            err=True,
                        )
                        if not include_paths:
                            click.echo(
                                click.style(
                                    "Note: no --include given. If the board is not inside a kernel\n"
                                    "  source tree, name one: --include /path/to/linux",
                                    fg="yellow",
                                ),
                                err=True,
                            )
                        if not click.confirm(
                            "Run preprocessor now?", default=False, err=True
                        ):
                            click.echo(
                                click.style(
                                    "Tip: run with --preprocess to skip this prompt.",
                                    fg="cyan",
                                ),
                                err=True,
                            )
                            return 1

                    echo("Preprocessing…", color=use_color)
                    model = _parse(True)
                    preprocessed = True

                if resolved_soc == "auto":
                    soc_name = model.name = detect_soc(model, Path(dts_file).name)
                echo(f"Loaded device tree (SoC: {soc_name})", color=use_color)
                from socc.rules._vendor_tree import vendor_note
                # e.g. THM-001 uses built-in, unverified limits for an unknown SoC
                notes = [note for note in (vendor_note(model), untested_note(
                    soc_name, "the SoC is not known, so only the common rules ran")) if note]
                for note in notes:
                    click.echo(f"Note: {note}", err=True)
            except FileNotFoundError:
                click.echo(f"Error: file not found: {dts_file!r}", err=True)
                return 1
            except Exception as e:
                from socc.preprocess import UnpreprocessedDTSError
                if isinstance(e, UnpreprocessedDTSError):
                    click.echo(str(e), err=True)
                else:
                    click.echo(f"Error: failed to parse device tree: {e}", err=True)
                hint = "" if skip_missing else _hint_for_missing(str(e), dts_file, include_paths)
                if hint:
                    click.echo(hint, err=True)
                return 1

        extra_metadata: dict = {}
        if netlist_csv:
            try:
                from socc.netlist.parser import parse_netlist_csv
                netlist_pins = parse_netlist_csv(netlist_csv)
                extra_metadata["netlist_pins"] = netlist_pins
                echo(f"Loaded netlist: {netlist_csv} ({len(netlist_pins)} pins)",
                     color=use_color)
            except Exception as e:
                click.echo(f"Warning: could not load netlist CSV: {e}", err=True)

        if constraints_file:
            from socc.constraints import load_constraints
            try:
                extra_metadata["constraints"] = load_constraints(constraints_file)
            except ValueError as e:
                click.echo(f"Error: --constraints: {e}", err=True)
                return 1

        # ── try violation result cache (content-hash keyed) ───────────────
        # The key covers the active rule set plus every option that can
        # change the produced violations (--netlist, --preprocess,
        # --include), so different option sets never share cache entries.
        key_parts = [",".join(sorted(r.code for r in registry.list_all_rules()))]
        if netlist_csv:
            try:
                netlist_digest = hashlib.sha1(
                    Path(netlist_csv).read_bytes()
                ).hexdigest()  # noqa: S324
            except OSError:
                netlist_digest = "unreadable"
            key_parts.append(f"netlist={Path(netlist_csv).resolve()}:{netlist_digest}")
        if constraints_file:
            key_parts.append("constraints=" + hashlib.sha1(  # noqa: S324
                Path(constraints_file).read_bytes()).hexdigest())
        key_parts.append(f"preprocess={bool(do_preprocess)}")
        for rules_dir in rules_dirs:
            for plugin in sorted(Path(rules_dir).glob("*.py")):
                key_parts.append(hashlib.sha1(plugin.read_bytes()).hexdigest())  # noqa: S324
        if include_paths:
            key_parts.append("include=" + ",".join(include_paths))
        rules_hash = hashlib.sha1(
            "\x00".join(key_parts).encode()
        ).hexdigest()[:12]  # noqa: S324

        violations = None
        # The key covers the given file only, so a result that also depends on
        # included files (--preprocess) is not cached.
        use_cache = not no_cache and sf and not preprocessed and not missing
        if use_cache:
            from socc.cache import get_cached_violations, set_cached_violations
            violations = get_cached_violations(sf, soc_name, rules_hash)
            if violations is not None:
                echo(
                    click.style(
                        f"[cache] {len(violations)} violation(s) (content unchanged, "
                        f"skipped rule engine)",
                        fg="cyan"),
                    color=use_color,
                )

        if violations is None:
            checker    = Checker(registry)
            violations = checker.check(model, soc_name, extra_metadata=extra_metadata,
                                       source_file=sf)
            if use_cache and not registry.failed_rules:
                from socc.cache import set_cached_violations
                set_cached_violations(sf, soc_name, rules_hash, violations)
        else:
            checker = Checker(registry)

        if ignored:
            violations = [v for v in violations if v.code not in ignored]

        # ── apply .socc_ignore + inline socc-ignore comments ─────────────
        # Suppression runs BEFORE severity filtering so that expected-but-
        # filtered violations don't create spurious SE-001 findings, and
        # injected SE-001 findings are themselves severity-filtered.
        if source_text is not None and model.nodes and not is_dtb(dts_file):
            from socc.places import set_lines
            set_lines(violations, model, source_text, sf, bool(preprocessed))
        violations = suppress.apply(violations, source_text)
        violations = filter_by_severity(violations, resolved_min_severity)
        if missing:  # after the filters: no option may turn this into a clean pass
            if output_path or resolved_format != "text":  # the text report says it at its top
                click.echo(f"Note: {missing.note()}", err=True)
            violations = [missing.violation(), *violations]
            violations[0].source_file = sf

        report = checker.generate_report(
            violations, resolved_format,
            color=use_color if output_path is None else False,
            # on a terminal the note is above the report already
            note=" ".join(note[0].upper() + note[1:] for note in notes
                          if output_path or resolved_format != "text"),
        )
        if output_path:
            Path(output_path).write_text(report + ("\n" if not report.endswith("\n") else ""))
            echo(f"Report written to: {output_path}", color=use_color)
        else:
            click.echo(report)

        # ── optional dt-schema/dt-validate pass ───────────────────────────
        if dt_binding and not demo and dts_file:
            _run_dt_validate(dts_file, use_color=use_color)

        exit_code = _compute_exit_code(violations, strict=strict)
        if registry.failed_rules and exit_code == 0:
            click.echo(
                f"Error: the check is incomplete, these rules failed: "
                f"{', '.join(registry.failed_rules)}", err=True)
            return 1
        return exit_code

    if watch:
        if not dts_file:
            click.echo("Error: --watch requires a DTS file argument.", err=True)
            raise SystemExit(1)
        last_mtime = None
        click.echo(click.style(f"Watching {dts_file} — press Ctrl-C to quit.",
                               fg="cyan", bold=True))
        try:
            while True:
                try:
                    mtime = os.stat(dts_file).st_mtime
                except OSError:
                    time.sleep(0.5)
                    continue
                if mtime != last_mtime:
                    first_run = last_mtime is None
                    last_mtime = mtime
                    if not first_run:  # no banner on the very first run
                        click.echo("\n" + click.style(
                            f"[socc watch] {dts_file} changed — re-checking...",
                            fg="cyan", bold=True))
                    _run_once()
                time.sleep(0.5)
        except KeyboardInterrupt:
            click.echo(click.style("\n[socc watch] stopped.", fg="cyan"))
        return

    exit_code = _run_once()
    if exit_code:
        raise SystemExit(exit_code)


# ── rules ──────────────────────────────────────────────────────────────────

@click.command()
def rules():
    """List all available rules (all vendors)."""
    registry = build_registry()
    all_rules = sorted(registry.list_all_rules(), key=lambda r: r.code)
    use_color = None
    click.echo("=" * 100)
    click.echo("SoC-Consistency Available Rules")
    click.echo("=" * 100)
    click.echo()
    for rule in all_rules:
        sym = severity_tag(rule.severity, use_color)
        click.echo(f"{sym} [{rule.code}] {rule.name}")
        click.echo(f"  Description: {rule.description}")
        click.echo()


# ── version ─────────────────────────────────────────────────────────────────

@click.command()
def version():
    """Show version information."""
    click.echo(f"socc version {__version__}")
    click.echo("SoC-Consistency Device Tree Checker")
    click.echo("Supported vendors: Rockchip, Allwinner, Amlogic, Qualcomm, NXP, "
               "TI, MediaTek, NVIDIA, Broadcom, CIX")


# ── findings, as ``socc check`` reports them ─────────────────────────────────

def _check_board(path: str, model, preprocessed: bool = False) -> list:
    """Check *model* and drop what .socc.yaml, .socc_ignore or a comment in the
    source suppresses.  Exits 1 if a rule crashed."""
    from socc.places import set_lines
    from socc.preprocess import detect_unpreprocessed, is_dtb
    from socc.suppress import SuppressFilter

    registry = build_registry()
    violations = Checker(registry).check(model, model.name, source_file=str(Path(path).resolve()))
    if registry.failed_rules:
        click.echo("Error: the check is incomplete, these rules failed: "
                   f"{', '.join(registry.failed_rules)}", err=True)
        raise SystemExit(1)
    ignored = set(load_config().get("ignore_rules", []))
    source = None if is_dtb(path) else Path(path).read_text(encoding="utf-8", errors="replace")
    if source is not None:
        set_lines(violations, model, source, path,
                  preprocessed or detect_unpreprocessed(source) is not None)
    return SuppressFilter.load(Path(path).parent).apply(
        [v for v in violations if v.code not in ignored], source)


# ── fix ─────────────────────────────────────────────────────────────────────

@click.command()
@click.argument("dts_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), metavar="SOC", default=None,
              help="Target SoC (default: auto-detect from the file name or the board).")
@click.option("--color/--no-color", default=None,
              help="Force colored output on or off.")
@click.option("-o", "--output", "output_path", default=None, metavar="PATH",
              help="Write a unified-diff patch of the automatic fixes to PATH.")
@input_options
def fix(dts_file: str, soc: Optional[str], color: Optional[bool],
        output_path: Optional[str], do_preprocess: bool, include_paths: tuple):
    """Show automatic fixes, and advice for the other findings.

    An automatic fix is one that follows from the text alone: a misspelled
    status or a compatible string given twice.  Voltages, supplies, pins and
    clock rates are never changed; for those, the advice of each finding of
    'socc check' is listed.
    """
    from socc.autofix import generate_fixes_from_dts, render_patch_summary
    from socc.preprocess import is_dtb

    model = load_board(dts_file, soc, do_preprocess, include_paths)
    if is_dtb(dts_file):
        if output_path:
            click.echo("Error: a patch needs DTS source, not a compiled DTB.", err=True)
            raise SystemExit(1)
        click.echo("[INFO] Compiled DTB: no automatic fixes, advice only.")
    else:
        patch_set = generate_fixes_from_dts(dts_file)
        click.echo(render_patch_summary(patch_set, use_color=color is not False))
        if output_path and patch_set.fixes:
            from socc.autofix import write_text
            write_text(output_path, patch_set.as_unified_patch())
            click.echo(f"Wrote patch with {len(patch_set.fixes)} fix(es) to {output_path}",
                       err=True)
        elif output_path:
            click.echo(f"No automatic fixes; {output_path} was not written.", err=True)

    advice = [v for v in _check_board(dts_file, model) if v.suggestion]
    if not advice:
        click.echo("No findings that need a manual fix.")
        return
    click.echo(f"\n{len(advice)} finding(s) to look at by hand:\n")
    for v in advice:
        click.echo(f"{severity_tag(v.severity, color)} [{v.code}] {v.message}")
        if v.location:
            click.echo(f"  at {v.location}")
        for line in v.suggestion.splitlines():
            click.echo(f"  Advice: {line}" if color is False
                       else click.style(f"  Advice: {line}", fg="cyan"))
        click.echo()


# ── autofix ─────────────────────────────────────────────────────────────────

@click.command()
@click.argument("dts_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--apply/--no-apply", default=False,
              help="Apply fixes to the file in-place (default: preview only)")
@click.option("--generate-patch", is_flag=True,
              help="Write a .patch file (does NOT modify the DTS)")
@click.option("-o", "--output", default=None,
              help="Patch output path; implies --generate-patch (default: auto-named)")
@click.option("--color/--no-color", default=True)
def autofix(dts_file: str, apply: bool, generate_patch: bool,
            output: Optional[str], color: bool):
    """Fix a misspelled status or a repeated compatible string.

    Voltages, supplies, pins and clock rates are never changed.  Works on
    source with or without #include lines.

    \b
    Preview only (default):
      socc autofix board.dts

    \b
    Apply in-place:
      socc autofix board.dts --apply

    \b
    Generate a patch for git apply:
      socc autofix board.dts --generate-patch -o 0001-socc-fix.patch
    """
    from socc.autofix import (
        apply_fixes_to_file, generate_fixes_from_dts, render_patch_summary, write_text,
    )
    generate_patch = generate_patch or output is not None
    if apply and generate_patch:
        raise click.UsageError("--apply and --generate-patch exclude each other.")
    try:
        patch_set = generate_fixes_from_dts(dts_file)
    except ValueError as exc:
        click.echo(f"Error: {exc}", err=True)
        raise SystemExit(1)
    click.echo(render_patch_summary(patch_set, use_color=color))
    if not patch_set.fixes:
        return
    if generate_patch:
        out = output or f"0001-socc-autofix-{Path(dts_file).stem}.patch"
        write_text(out, patch_set.as_unified_patch())
        click.echo(f"\n[SUCCESS] Patch written to {out}")
        click.echo(f"          Apply with: git apply {out}")
    elif apply:
        n = apply_fixes_to_file(dts_file, patch_set.fixes)
        click.echo(f"\n[SUCCESS] Applied {n} fix(es) to {dts_file}")
    else:
        click.echo("\n[INFO] Preview only. Use --apply or --generate-patch to modify the file.")


# ── diff ─────────────────────────────────────────────────────────────────────

@click.command()
@click.argument("before_dts", type=click.Path(exists=True, dir_okay=False))
@click.argument("after_dts", type=click.Path(exists=True, dir_okay=False))
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), default=None,
              metavar="SOC",
              help="Target SoC (default: auto-detect from the file name or the board).")
@click.option("--color/--no-color", default=None,
              help="Force colored output on or off.")
@click.option("--format", "output_format",
              type=click.Choice(["text", "json", "annotations"]),
              default="text", help="Output format.")
@click.option("--ci", is_flag=True,
              help="CI mode: also exit non-zero for regressions at warning level.")
@input_options
def diff(before_dts: str, after_dts: str, soc: Optional[str],
         color: Optional[bool], output_format: str, ci: bool,
         do_preprocess: bool, include_paths: tuple):
    """Show violations introduced between two DTS versions (regressions only).

    \b
    Exit codes:
      0  No regressions.
      1  A file could not be read or checked.
      2  Regressions at warning level (--ci only).
      3  Regressions at error level.
    """
    use_color = color
    # Rules name a node by its label, which a DTB does not have.  To compare a
    # source with a DTB, compile the source first.
    from socc.preprocess import is_dtb
    mixed = is_dtb(before_dts) != is_dtb(after_dts)

    def _run(path: str) -> list:
        if not mixed or is_dtb(path):
            return _check_board(path, load_board(path, soc, do_preprocess, include_paths), do_preprocess)
        with _compiled(path, do_preprocess, include_paths) as dtb:
            return _check_board(path, load_board(dtb, soc))

    # Counted, not just compared: a second finding with the same text is new.
    known = Counter((v.code, v.location, v.message) for v in _run(before_dts))
    regressions = []
    for v in _run(after_dts):
        key = (v.code, v.location, v.message)
        if known[key]:
            known[key] -= 1
        else:
            regressions.append(v)

    if output_format == "json":
        data = [{"code": v.code, "severity": v.severity, "message": v.message,
                 "location": v.location, "suggestion": v.suggestion} for v in regressions]
        click.echo(_json.dumps(data, indent=2))
    elif output_format == "annotations":
        click.echo(Checker(build_registry())._generate_annotations_report(regressions))
    else:
        if not regressions:
            if use_color is not False:
                click.echo(click.style("No regressions detected.", fg="green", bold=True))
            else:
                click.echo("No regressions detected.")
        else:
            click.echo(f"Regressions introduced ({len(regressions)} new violation(s)):\n")
            for v in regressions:
                tag = severity_tag(v.severity, use_color)
                loc = f"  at {v.location}" if v.location else ""
                click.echo(f"  {tag} [{v.code}] {v.message}{loc}")
                if v.suggestion:
                    click.echo(f"       Fix: {v.suggestion.splitlines()[0]}")
                click.echo()

    # ── exit code ─────────────────────────────────────────────────────────
    exit_code = _compute_exit_code(regressions, strict=ci)
    if exit_code:
        raise SystemExit(exit_code)


@contextmanager
def _compiled(dts_file: str, do_preprocess: bool, include_paths: tuple):
    """Compile *dts_file* with dtc into a temporary DTB of the same name."""
    import shutil
    import subprocess
    import tempfile
    from socc.preprocess import preprocess_file

    if shutil.which("dtc") is None:
        click.echo("Error: comparing a .dts with a .dtb needs dtc on PATH.", err=True)
        raise SystemExit(1)
    try:
        text = (preprocess_file(dts_file, list(include_paths)) if do_preprocess
                else Path(dts_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        click.echo(f"Error: {exc}", err=True)
        raise SystemExit(1)
    with tempfile.TemporaryDirectory(prefix="socc-") as tmp:
        dtb = str(Path(tmp) / f"{Path(dts_file).stem}.dtb")
        result = subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", dtb, "-"],
                                input=text.encode(), capture_output=True)
        if result.returncode != 0:
            click.echo(f"Error: dtc cannot compile {dts_file}:\n"
                       f"{result.stderr.decode(errors='replace').strip()}", err=True)
            raise SystemExit(1)
        yield dtb


# ── semantic diff filter ─────────────────────────────────────────────────────
# Properties that actually affect hardware behaviour — used by --semantic.
_HW_CRITICAL_PROPS = frozenset({
    "compatible", "reg", "status", "clocks", "clock-frequency",
    "assigned-clocks", "assigned-clock-rates", "assigned-clock-parents",
    "interrupts", "interrupt-parent", "interrupts-extended",
    "interrupt-map",
    "resets", "power-domains", "phys", "pwms",
    "bus-width", "max-link-speed", "num-lanes",
    "gpio", "gpios",
    "dmas", "dma-channels",
    "iommus", "ranges", "dma-ranges", "opp-hz",
    "pins", "function", "rockchip,pins", "fsl,pins",
    "regulator-always-on", "regulator-boot-on",
})
# Wildcard suffixes (matched with str.endswith)
_HW_SUFFIX = ("-supply", "-microvolt", "-microamp", "-ohms", "-gpio", "-gpios")
# Wildcard prefixes (matched with str.startswith)
_HW_PREFIX = ("pinctrl-",)


def _is_hw_critical(prop: Optional[str]) -> bool:
    """Return True if *prop* is hardware-relevant."""
    if prop is None:
        return False
    if prop in _HW_CRITICAL_PROPS:
        return True
    for s in _HW_SUFFIX:
        if prop.endswith(s):
            return True
    for p in _HW_PREFIX:
        if prop.startswith(p):
            return True
    return False


def _apply_semantic_filter(report):
    """Return a copy of *report* with only hardware-relevant changes: those of
    a hardware-relevant property, and nodes added or removed that have one."""
    from socc.smartdiff import SmartDiffReport

    return SmartDiffReport(
        path_a=report.path_a, path_b=report.path_b,
        entries=[e for e in report.entries
                 if any(map(_is_hw_critical, e.contains if e.prop is None else [e.prop]))])


# ── smart-diff ───────────────────────────────────────────────────────────────

@click.command("smart-diff")
@click.argument("file_a", type=click.Path(exists=True))
@click.argument("file_b", type=click.Path(exists=True))
@click.option("--format", "output_format", default="text",
              type=click.Choice(["text", "markdown", "json"]))
@click.option("--color/--no-color", default=True)
@click.option("-o", "--output", default=None)
@click.option("--semantic", is_flag=True, default=False,
              help="Only report changes of hardware-relevant properties (compatible, reg, "
                   "status, clocks, supplies, GPIOs, ...) and nodes that have one.")
@input_options
def smart_diff(file_a: str, file_b: str, output_format: str,
               color: bool, output: Optional[str], semantic: bool,
               do_preprocess: bool, include_paths: tuple):
    """Semantic diff of two device tree files (.dts or .dtb).

    Ignores labels, comments, phandle numbers and the order of nodes, and
    merges &label overrides first, so a .dts can be compared with a .dtb.

    \b
    Exit codes:
      0  No differences.
      1  Differences found, or a file could not be read.
    """
    from socc.smartdiff import smart_diff as _smart_diff
    from socc.smartdiff import render_diff_text, render_diff_markdown, render_diff_json
    try:
        report = _smart_diff(file_a, file_b, do_preprocess, list(include_paths))
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        raise SystemExit(1)

    if semantic:
        report = _apply_semantic_filter(report)

    if output_format == "markdown":
        text = render_diff_markdown(report)
    elif output_format == "json":
        text = render_diff_json(report)
    else:
        text = render_diff_text(report, use_color=color and output is None)

    if output:
        Path(output).write_text(text)
        click.echo(f"[INFO] Diff report written to {output}")
    else:
        click.echo(text)

    if report.total > 0:
        raise SystemExit(1)


# ── explain ──────────────────────────────────────────────────────────────────

@click.command()
@click.argument("node_or_name", required=False)
@click.argument("dts_file", type=click.Path(exists=True, dir_okay=False), required=False)
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), metavar="SOC", default=None,
              help="SoC name (informational).")
@click.option("--list", "list_kb", is_flag=True, default=False,
              help="List all known compatible strings with their mainline binding.")
@input_options
def explain(node_or_name: Optional[str], dts_file: Optional[str],
            soc: Optional[str], list_kb: bool, do_preprocess: bool, include_paths: tuple):
    """Explain a DTS node, a rule code or a compatible string.

    For a node it shows what the board file says about it (registers,
    interrupts, clocks, supplies, who refers to it) and which binding of
    mainline Linux describes the hardware.

    \b
    Examples:
        socc explain BND-001                        # a rule
        socc explain uart2 board.dts                # a node: label, name or path
        socc explain rockchip,rk3588-i2c            # a compatible string
        socc explain --list                         # all known compatible strings
    """
    import re as _re
    from socc.explain import (
        ANALYZER_CODES, explain_node, find_binding, find_nodes, list_knowledge_base,
        render_binding, render_explain,
    )

    if list_kb:
        click.echo(list_knowledge_base())
        return
    if node_or_name is None:
        raise click.UsageError("Name a rule code, a node or a compatible string, or use --list.")

    # ── DTS-node mode ────────────────────────────────────────────────────────
    if dts_file is not None:
        model = load_board(dts_file, soc, do_preprocess, include_paths)
        nodes = find_nodes(node_or_name, model)
        if len(nodes) == 1:
            click.echo(render_explain(explain_node(nodes[0], model)))
            return
        if nodes:
            click.echo(f"{node_or_name!r} matches {len(nodes)} nodes; name one of them:", err=True)
            for node in nodes[:20]:
                click.echo(f"  {node.path}", err=True)
            if len(nodes) > 20:
                click.echo(f"  ... and {len(nodes) - 20} more", err=True)
        else:
            click.echo(f"No node matching {node_or_name!r} found in {dts_file}.", err=True)
        raise SystemExit(1)

    # ── Rule-code mode: argument looks like "BW-101" or "IRQ-C01" ────────────
    code = node_or_name.upper()
    if _re.fullmatch(r"[A-Z]{2,5}-[A-Z]{0,2}\d+", code):
        registry = build_registry()
        rule = next((r for r in registry.list_all_rules() if r.code == code), None)
        if rule is not None:
            click.echo(f"{rule.code}  [{rule.severity.upper()}]  {rule.name}")
            click.echo(f"  {rule.description}")
            click.echo("  Reported by: socc check")
            return
        if code in ANALYZER_CODES:
            command, meaning = ANALYZER_CODES[code]
            click.echo(f"{code}\n  {meaning}\n  Reported by: {command}")
            return
        known = [r.code for r in registry.list_all_rules()] + list(ANALYZER_CODES)
        import difflib
        near = difflib.get_close_matches(code, known, n=3, cutoff=0.5)
        click.echo(f"Error: there is no rule {code!r}."
                   + (f" Did you mean: {', '.join(near)}?" if near else ""), err=True)
        click.echo("Try 'socc rules' to list the rules of 'socc check'.", err=True)
        raise SystemExit(1)

    # ── Compatible string ────────────────────────────────────────────────────
    binding = find_binding([node_or_name])
    if binding is not None:
        click.echo(render_binding(binding))
        return
    click.echo(f"Error: {node_or_name!r} is neither a rule code nor a compatible string known "
               "to socc. To explain a node, also give the DTS file.", err=True)
    raise SystemExit(1)


# ── init ─────────────────────────────────────────────────────────────────────

@click.command("init")
@click.option("--output", default=".socc.yaml", show_default=True,
              help="Destination path for the config file.")
@click.option("--force", is_flag=True, help="Overwrite an existing config file.")
def init_cmd(output: str, force: bool):
    """Create a .socc.yaml config file with commented defaults."""
    dest = Path(output)
    if dest.exists() and not force:
        click.echo(f"Error: {output} already exists. Use --force to overwrite.", err=True)
        raise SystemExit(1)
    dest.write_text(SAMPLE_CONFIG)
    click.echo(f"Created {output}")


# ── self-update ──────────────────────────────────────────────────────────────

@click.command("self-update")
@click.option("--check-only", is_flag=True,
              help="Only check for a newer version; do not install.")
def self_update(check_only: bool):
    """Upgrade socc to the latest version from PyPI."""
    import json, urllib.request, subprocess
    pypi_url = "https://pypi.org/pypi/soc-consistency/json"
    click.echo(f"Current version : {__version__}")
    click.echo(f"Checking PyPI   : {pypi_url}")
    try:
        req = urllib.request.Request(pypi_url, headers={"User-Agent": f"socc/{__version__}"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        latest = data["info"]["version"]
    except Exception as e:
        click.echo(f"Could not reach PyPI: {e}", err=True)
        raise SystemExit(1)
    click.echo(f"Latest version  : {latest}")

    def _ver(v):
        """Tolerantly parse a version string into a comparable numeric tuple.

        Extracts the leading digits of each dotted segment, so pre-release
        strings like "2.0.0rc1" parse as (2, 0, 0) — a pre-release of a
        higher version compares higher than the current stable.
        """
        import re as _re
        parts = []
        for seg in str(v).split(".")[:3]:
            m = _re.match(r"\d+", seg)
            parts.append(int(m.group(0)) if m else 0)
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts)

    if _ver(latest) <= _ver(__version__):
        click.echo(click.style("Already up-to-date.", fg="green", bold=True))
        return
    click.echo(click.style(f"\nNew version available: {latest}", fg="yellow", bold=True))
    if check_only:
        click.echo("Run 'socc self-update' (without --check-only) to install.")
        return
    click.echo(f"Installing socc {latest} ...\n")
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--upgrade", "soc-consistency"],
        check=False)
    if result.returncode == 0:
        click.echo(click.style(f"\nUpgraded to socc {latest} successfully.", fg="green", bold=True))
        click.echo("Restart the terminal for the new version to take effect.")
    else:
        click.echo("pip upgrade failed.  Try manually:", err=True)
        click.echo("  pip install --upgrade soc-consistency", err=True)
        raise SystemExit(1)


# ── bootstrap ────────────────────────────────────────────────────────────────

@click.command("bootstrap")
@click.option("--from-mainline", "src_dir",
              type=click.Path(exists=True, file_okay=False),
              required=True,
              metavar="DIR",
              help="Linux mainline DTS directory to scan (e.g. arch/arm64/boot/dts/rockchip/).")
@click.option("--soc", default=None, metavar="NAME",
              help="Name of the chip's .dtsi without extension, e.g. rk3588 or sun50i-a64 "
                   "(may be omitted if DIR has a single .dtsi).")
@click.option("-o", "--output-dir", default=None, metavar="DIR",
              help="Output directory for the generated YAML (default: socc/data/soc/<vendor>/; existing files are kept).")
@click.option("--verbose", is_flag=True, help="Print extraction details.")
def bootstrap(src_dir: str, soc: Optional[str], output_dir: Optional[str], verbose: bool):
    """Write a SoC data stub from a Linux mainline .dtsi file.

    Records the clock, GPIO and interrupt controllers of the chip with their
    addresses.  It is a starting point for adding a SoC to socc; the rules do
    not read the file by themselves.

    \b
    Example:
        socc bootstrap --from-mainline ./linux/arch/arm64/boot/dts/rockchip/ --soc rk3588 -o ./out
    """
    from socc.bootstrap import bootstrap_from_directory
    try:
        out = bootstrap_from_directory(
            src_dir, soc, output_dir=output_dir, verbose=verbose
        )
    except (ValueError, SyntaxError, OSError) as e:
        click.echo(click.style(f"Error: {e}", fg="red"), err=True)
        raise SystemExit(1)
    click.echo(click.style(f"[bootstrap] YAML stub written to: {out}", fg="green", bold=True))
    click.echo("To use it, add the chip to a rule pack; see docs/development.md.")


# ── install-hook ──────────────────────────────────────────────────────────────

_HOOK_MARKER = "installed by 'socc install-hook'"

# {files} prints the paths to check, one per line, relative to the repository.
_HOOK_SCRIPT = """\
#!/bin/sh
# socc {name} hook — installed by 'socc install-hook'
# Checks the working-tree copy of the board files (.dts) in the {what}.
if ! command -v socc >/dev/null 2>&1; then
    echo "[socc] {name} hook: socc is not on PATH; use --no-verify to skip the check." >&2
    exit 1
fi

FILES=$({files})
if printf '%s\\n' "$FILES" | grep -q '\\.dtsi$'; then
    echo "[socc] A .dtsi is not checked on its own; run 'socc check' on a board that includes it."
fi

# Header directories of a kernel tree, for source that still needs cpp
set --
for d in include scripts/dtc/include-prefixes; do
    [ -d "$d" ] && set -- "$@" --include "$d"
done

FAILED=0
set -f
IFS='
'
for f in $(printf '%s\\n' "$FILES" | grep '\\.dts$' | sort -u); do
    [ -f "$f" ] || continue
    echo "[socc] Checking $f"
    socc check "$f" --yes --no-color --min-severity warning "$@" || FAILED=1
done

if [ "$FAILED" -ne 0 ]; then
    echo ""
    echo "[socc] {verb} blocked: fix the errors above, or use --no-verify to skip."
    exit 1
fi
"""

_HOOKS = {
    "pre-commit": _HOOK_SCRIPT.format(
        name="pre-commit", what="commit", verb="Commit",
        files="git -c core.quotePath=off diff --cached --name-only --diff-filter=ACMR"),
    # git passes "<local ref> <local sha> <remote ref> <remote sha>" lines on
    # stdin and the remote name as $1; an all-zero sha means "does not exist".
    "pre-push": _HOOK_SCRIPT.format(
        name="pre-push", what="commits being pushed", verb="Push",
        files="""while read -r _ new _ old; do
    case $new in (*[!0]*) ;; (*) continue ;; esac
    case $old in
        (*[!0]*) git -c core.quotePath=off diff --name-only --diff-filter=ACMR "$old" "$new" ;;
        (*) git -c core.quotePath=off log --name-only --diff-filter=ACMR --format= "$new" \\
               --not --remotes="$1" ;;
    esac
done"""),
}


@click.command("install-hook")
@click.option("--hook", "hook_name",
              type=click.Choice(["pre-commit", "pre-push"]),
              default="pre-commit", show_default=True,
              help="Which git hook to install.")
@click.option("--force", is_flag=True,
              help="Overwrite an existing hook file.")
@click.option("--uninstall", is_flag=True,
              help="Remove the hook, if socc installed it.")
def install_hook(hook_name: str, force: bool, uninstall: bool):
    """Install (or remove) a git hook that runs socc on changed board files.

    \b
    Examples:
        socc install-hook                    # installs .git/hooks/pre-commit
        socc install-hook --hook pre-push    # installs .git/hooks/pre-push
        socc install-hook --uninstall        # removes the hook
    """
    import stat as _stat
    import subprocess

    # Resolve the hooks directory via git itself — this handles regular
    # repositories, worktrees, and submodules (where .git is a file).
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except Exception:
        result = None

    if result is None or result.returncode != 0 or not result.stdout.strip():
        click.echo("Error: not inside a git repository.", err=True)
        raise SystemExit(1)

    hooks_dir = Path(result.stdout.strip())
    if not hooks_dir.is_absolute():
        hooks_dir = Path.cwd() / hooks_dir
    hook_path = hooks_dir / hook_name

    if uninstall:
        if not hook_path.exists():
            click.echo(f"No hook found at {hook_path}.")
        elif _HOOK_MARKER not in hook_path.read_text(errors="replace"):
            click.echo(f"Error: {hook_path} was not installed by socc; left as it is.", err=True)
            raise SystemExit(1)
        else:
            hook_path.unlink()
            click.echo(click.style(f"Removed {hook_path}", fg="yellow"))
        return

    if hook_path.exists() and not force:
        click.echo(
            f"Error: {hook_path} already exists. Use --force to overwrite.",
            err=True,
        )
        raise SystemExit(1)

    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path.write_text(_HOOKS[hook_name], encoding="utf-8")
    # Make executable
    current = hook_path.stat().st_mode
    hook_path.chmod(current | _stat.S_IXUSR | _stat.S_IXGRP | _stat.S_IXOTH)

    action = "commit" if hook_name == "pre-commit" else "push"
    click.echo(click.style(f"[socc] Installed {hook_name} hook → {hook_path}", fg="green", bold=True))
    click.echo(f"Changed board files (.dts) will now be checked on every {action}.")
    click.echo(f"Use 'git {action} --no-verify' to bypass.")


# ── _git_changed_files (internal helper) ─────────────────────────────────────

def _git_changed_files(since_ref: str) -> Optional[set]:
    """Return a set of absolute paths changed since *since_ref*.

    Returns *None* if git is not available or the ref is invalid (so callers
    can fall back to running the full check).
    """
    import subprocess
    try:
        # No trailing HEAD: comparing against the working tree also picks
        # up uncommitted changes.
        result = subprocess.run(
            ["git", "diff", "--name-only", since_ref, "--"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if result.returncode != 0:
            return None
        repo_root_result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if repo_root_result.returncode != 0:
            return None
        repo_root = Path(repo_root_result.stdout.strip())
        changed = set()
        for line in result.stdout.splitlines():
            line = line.strip()
            if line:
                changed.add(str((repo_root / line).resolve()))
        return changed
    except Exception:
        return None


# ── decompile ────────────────────────────────────────────────────────────────

@click.command("decompile")
@click.argument("dtb_file", type=click.Path(exists=True))
@click.option("--soc", type=FuzzySoCType(ALL_SOC_CHOICES), default=None, metavar="SOC",
              help="Target SoC name — used to annotate known peripheral addresses.")
@click.option("-o", "--output", default=None, metavar="FILE",
              help="Write output to FILE (default: stdout).")
@click.option("--no-annotate", is_flag=True, default=False,
              help="Do not add comments; print the plain source.")
def decompile(dtb_file: str, soc: Optional[str], output: Optional[str],
              no_annotate: bool):
    """Decompile a binary .dtb to annotated .dts source.

    Prints what dtc prints, but does not need dtc, and adds comments from
    the SoC data files.

    \b
    Examples:
        socc decompile board.dtb --soc rk3588
        socc decompile board.dtb --soc rk3588 -o board_annotated.dts
        socc decompile board.dtb --no-annotate   # without comments
    """
    from socc.smartdiff import _decompile_dtb, DTBDecodeError

    from socc.preprocess import is_dtb

    p = Path(dtb_file)

    if is_dtb(dtb_file) or p.suffix.lower() == ".dtb":
        try:
            raw_dts = _decompile_dtb(dtb_file)
        except DTBDecodeError as exc:
            click.echo(f"[ERROR] {exc}", err=True)
            raise SystemExit(1)
    else:
        raw_dts = p.read_text(errors="replace")

    if no_annotate:
        _decompile_emit(raw_dts, output)
        return

    if soc and soc != "auto":
        soc_name = soc
    else:
        from socc.parser import dts_to_soc, parse_dts
        try:
            soc_name = detect_soc(dts_to_soc(parse_dts(raw_dts)), p.name)
        except SyntaxError:
            soc_name = auto_detect_soc(p.name)  # still worth printing
    addr_db = _peripheral_addresses(soc_name)
    if not addr_db:
        click.echo(f"Warning: no peripheral address data for SoC {soc_name!r}; "
                   "output is not annotated.", err=True)

    annotated = _annotate_dts(raw_dts, addr_db, soc_name)
    _decompile_emit(annotated, output)
    if output:
        click.echo(
            click.style(f"[socc] Annotated DTS written to {output}", fg="green"),
            err=True,
        )


def _peripheral_addresses(soc_name: str) -> dict:
    """Map base address -> comment, from the data generated from mainline Linux.

    Rockchip only: the other vendors have several GPIO banks at one base, so an
    address does not identify a bank.
    """
    from socc.rules.rockchip.power_rules import mainline_data

    data = mainline_data(soc_name)
    addr_db = {}
    for bank in data.get("gpio_banks") or []:
        pins = f" ({bank['pins']} pins)" if "pins" in bank else ""
        addr_db[bank["base"]] = f"GPIO{bank['bank']}{pins}"
    for cp in data.get("clock_providers") or []:
        addr_db[cp["base"]] = f"{cp['name'].upper()} - {cp['description']}"
    return addr_db


def _decompile_emit(text: str, output: Optional[str]) -> None:
    if output:
        Path(output).write_text(text)
    else:
        click.echo(text, nl=False)


def _annotate_dts(raw: str, addr_db: dict, soc_name: Optional[str]) -> str:
    """Add inline comments to decompiled DTS text."""
    import re

    # dtc prints "label: name@addr {" when the DTB has a __symbols__ node
    _NODE_ADDR  = re.compile(
        r'^(\s*(?:\w+:\s*)*)([A-Za-z0-9_,+/-]+)@([0-9a-fA-F]+)\s*\{')

    from socc import __version__
    soc_tag = f" for {soc_name}" if soc_name else ""
    banner = (
        "/*\n"
        f" * Decompiled by socc v{__version__}{soc_tag}\n"
        + (" * Peripheral addresses annotated from hardware constraint database.\n"
           if addr_db else "")
        + " * This file is auto-generated - review before use.\n"
        " */\n\n"
    )

    lines = raw.splitlines(keepends=True)
    out   = [banner]

    for line in lines:
        nm = _NODE_ADDR.match(line)
        if nm:
            addr_hex = nm.group(3)
            comment_parts = []
            try:
                addr_int = int(addr_hex, 16)
                if addr_int in addr_db:
                    comment_parts.append(addr_db[addr_int])
            except ValueError:
                pass

            if comment_parts:
                annotation = "  /* " + " | ".join(comment_parts) + " */"
                line = line[:nm.end(3)] + annotation + line[nm.end(3):]

        out.append(line)

    return "".join(out)
