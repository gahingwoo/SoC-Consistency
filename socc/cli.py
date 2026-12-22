"""Command-line interface — entry point only.

All command logic lives in socc/commands/*.  This module assembles the
click group hierarchy and registers backward-compatible flat aliases so
existing scripts continue to work unchanged.
"""

import io
import re
import sys

import click

from socc import __version__
from socc.parser import DTSSyntaxError
from socc.preprocess import UnpreprocessedDTSError

# ── top-level commands ────────────────────────────────────────────────────────
from socc.commands.core import (
    check, rules, version, fix, autofix, diff, smart_diff, explain,
    init_cmd, self_update, bootstrap, install_hook, decompile,
)
from socc.commands.board_cmds import board

# ── command groups ────────────────────────────────────────────────────────────
from socc.commands.audit_cmds    import audit_group
from socc.commands.analyze_cmds  import analyze_group
from socc.commands.generate_cmds import generate_group
from socc.commands.viz_cmds      import viz_group
from socc.commands.sim_cmds      import sim_group
from socc.commands.socdef_cmds   import socdef_group


# ── main group ────────────────────────────────────────────────────────────────

class _InputErrors(click.Group):
    """Reports a file that cannot be read or written as an error message."""

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (DTSSyntaxError, UnpreprocessedDTSError) as exc:
            raise click.ClickException(str(exc)) from exc
        except OSError as exc:
            if exc.filename is None:  # a closed pipe; click handles it
                raise
            raise click.ClickException(f"{exc.filename}: {exc.strerror}") from exc


@click.group(cls=_InputErrors)
@click.version_option(version=__version__, prog_name="socc")
def cli():
    """socc — SoC device-tree consistency checker.

    \b
    Quick start:
        socc check board.dtb
        socc check board.dts --preprocess --include path/to/linux
        socc check --demo            # a built-in sample
        socc explain PIN-203         # what a finding means

    \b
    Command groups:
        audit     DTS bindings, BOM, kernel config, AMP, matrix
        analyze   Memory map, dependency graph, bounds, IRQ, GC
        generate  QEMU scripts, C headers, diagrams, reports
        viz       Topology graph, BGA pinmap, power sequence
        sim       FMEA, smoke, shell, live-check, trace, migrate
        socdef    Vendor .socdef constraint files
    """


# ── register top-level commands ───────────────────────────────────────────────

cli.add_command(check)
cli.add_command(rules)
cli.add_command(version)
cli.add_command(fix)
cli.add_command(autofix)
cli.add_command(diff)
cli.add_command(smart_diff)
cli.add_command(explain)
cli.add_command(init_cmd,     name="init")
cli.add_command(self_update)
cli.add_command(bootstrap)
cli.add_command(install_hook, name="install-hook")
cli.add_command(decompile)
cli.add_command(board)

# ── register command groups ───────────────────────────────────────────────────

cli.add_command(audit_group)
cli.add_command(analyze_group)
cli.add_command(generate_group)
cli.add_command(viz_group)
cli.add_command(sim_group)
cli.add_command(socdef_group)


# ── backward-compatible flat aliases (hidden) ─────────────────────────────────

def _alias(group, old_name: str, cmd_name: str):
    cmd = group.commands[cmd_name]
    aliased = click.command(old_name, hidden=True, help=cmd.help)(cmd.callback)
    aliased.params = cmd.params
    cli.add_command(aliased, name=old_name)


# Note: "audit" cannot be aliased — it conflicts with the audit group name.
# Old: socc audit board.dts  → New: socc audit bindings board.dts
_alias(audit_group,    "audit-bom",      "bom")
_alias(audit_group,    "audit-kernel",   "kernel")
_alias(audit_group,    "amp-audit",      "amp")
_alias(audit_group,    "matrix-audit",   "matrix")
_alias(audit_group,    "cross-check",    "cross-check")
_alias(audit_group,    "overlay-check",  "overlay")
_alias(audit_group,    "crosscheck",     "netlist")

_alias(analyze_group,  "check-memory",   "memory")
_alias(analyze_group,  "check-deps",     "deps")
_alias(analyze_group,  "check-bounds",   "bounds")
_alias(analyze_group,  "check-irq",      "irq")
_alias(analyze_group,  "gc",             "gc")

_alias(generate_group, "generate-qemu",       "qemu")
_alias(generate_group, "generate-tests",      "tests")
_alias(generate_group, "generate-saleae",     "saleae")
_alias(generate_group, "export-headers",      "headers")
_alias(generate_group, "generate-diagram",    "diagram")
_alias(generate_group, "generate-compliance", "compliance")
_alias(generate_group, "generate-report",     "report")

_alias(viz_group,      "topology",   "topology")
_alias(viz_group,      "pinmap",     "pinmap")
_alias(viz_group,      "power-seq",  "power-seq")

_alias(sim_group,      "simulate-smoke",  "smoke")
_alias(sim_group,      "shell",           "shell")
_alias(sim_group,      "live-check",      "live-check")
_alias(sim_group,      "live-probe",      "live-probe")
_alias(sim_group,      "trace",           "trace")
_alias(sim_group,      "migrate",         "migrate")

_alias(socdef_group,   "validate-socdef", "validate")
_alias(socdef_group,   "check-socdef",    "check")
_alias(socdef_group,   "init-socdef",     "init")


@cli.command("simulate", hidden=True)
@click.argument("action", type=click.Choice(["failure"]))
@click.argument("node_name")
@click.argument("dts_file", type=click.Path(exists=True))
@click.option("--soc", default=None)
@click.option("--color/--no-color", default=None)
def _simulate_alias(action, node_name, dts_file, soc, color):
    """[Deprecated] Use 'socc sim failure' instead."""
    click.get_current_context().invoke(
        sim_group.commands["failure"], node_name=node_name, dts_file=dts_file, soc=soc, color=color)


# ── entry point ───────────────────────────────────────────────────────────────

class _Terminal(io.TextIOWrapper):
    """Shows control characters instead of sending them to the terminal.

    Strings and comments of a device tree can hold any byte, and an escape
    sequence can retitle the window, move the cursor over a finding or fill the
    clipboard.  Only colours pass.
    """

    _CONTROL = re.compile(r"(\x1b\[[0-9;]*m)|[\x00-\x08\x0b-\x1f\x7f-\x9f]")

    def write(self, text):
        super().write(self._CONTROL.sub(
            lambda m: m.group(1) or f"\\x{ord(m.group()):02x}", text))
        return len(text)


def _guard_terminal():
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if sys.platform != "win32" and isinstance(stream, io.TextIOWrapper) and stream.isatty():
            setattr(sys, name, _Terminal(
                stream.buffer, encoding=stream.encoding, errors=stream.errors, line_buffering=True))


def main():
    """CLI main entry point."""
    _guard_terminal()
    cli()


if __name__ == "__main__":
    main()
