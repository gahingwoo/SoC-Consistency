"""SoC consistency checking engine."""

import json
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote

import click

from socc.model import SoC, Violation
from socc import __version__

from socc.rules import RuleRegistry, CheckContext

_RULES_URL = "https://github.com/gahingwoo/SoC-Consistency/blob/main/docs/rules.md"

# ── Rule-code prefix → human-readable subsystem name ─────────────────────────
_DOMAIN_MAP: Dict[str, str] = {
    # common rule packs
    "PD":   "Power",
    "PWR":  "Power",
    "CK":   "Clock",
    "PIN":  "GPIO",
    "MEM":  "Memory",
    "MM":   "Memory",
    "COMP": "Compatibility",
    "GEN":  "Generic",
    "DMA":  "DMA",
    "BND":  "Bounds",
    "IRQ":  "IRQ",
    "DG":   "DepGraph",
    "THM":  "Thermal",
    "BW":   "Bandwidth",
    "SEC":  "Security",
    "NET":  "Netlist",
    "KNL":  "Kernel",
    "BOM":  "BOM",
    "OVL":  "Overlay",
    "BUS":  "Bus",
    "AMP":  "AMP",
    "MTX":  "Matrix",
    # vendor rule packs
    "AW":   "Allwinner",
    "ML":   "Amlogic",
    "QC":   "Qualcomm",
    "IMX":  "NXP",
}


def _rule_domain(code: str) -> str:
    """Infer a human-readable subsystem name from a rule code prefix."""
    prefix = code.split("-")[0].upper()
    return _DOMAIN_MAP.get(prefix, "Other")


def _artifact_uri(source_file: str) -> str:
    """Path relative to the working directory, as GitHub code scanning needs."""
    path = Path(source_file).resolve()
    try:
        return quote(path.relative_to(Path.cwd().resolve()).as_posix())
    except ValueError:
        return path.as_uri()


def _escape_data(text: str) -> str:
    """Escape as actions/toolkit does; a line break would start a new command."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


class Checker:
    """Orchestrates rule execution and report generation."""

    def __init__(self, registry: RuleRegistry):
        """Initialize the checker with a rule registry."""
        self.registry = registry

    def check(
        self,
        model: SoC,
        soc_name: str,
        extra_metadata: Optional[dict] = None,
        source_file: Optional[str] = None,
    ) -> List[Violation]:
        """Run all rules against *model* and return sorted violations.

        If *source_file* is provided every returned :class:`~socc.model.Violation`
        will have its ``source_file`` attribute set so that the caller can render
        Rust-style diagnostics.
        """
        metadata = dict(extra_metadata) if extra_metadata else {}
        context  = CheckContext(soc_name=soc_name, metadata=metadata)
        violations = self.registry.execute_all(model, soc_name, context)
        if source_file:
            for v in violations:
                if v.source_file is None:
                    v.source_file = source_file
        return violations

    def generate_report(
        self,
        violations: List[Violation],
        output_format: str = "text",
        color: Optional[bool] = None,
        source_file: Optional[str] = None,
        note: str = "",
    ) -> str:
        """Generate a formatted report for *violations*.

        Args:
            violations:    List of Violation objects.
            output_format: "text", "json", "sarif", or "annotations".
            color:         Force ANSI color on (True), off (False), or auto (None).
            source_file:   DTS source path, used for Rust-style diagnostics in
                           text format.
            note:          What the check left out, if anything.  Part of the report,
                           because "no findings" means less then.

        Returns:
            Formatted report string.
        """
        if output_format == "json":
            return self._generate_json_report(violations, note)
        elif output_format == "sarif":
            return self._generate_sarif_report(violations, note)
        elif output_format == "annotations":
            report = self._generate_annotations_report(violations)
            return "\n".join(filter(None, (f"::notice title=socc::{_escape_data(note)}" if note else "",
                                           report)))
        else:
            report = self._generate_text_report(violations, color=color)
            return f"Note: {note}\n\n{report}" if note else report

    # ------------------------------------------------------------------
    # Color helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _styled(text: str, color: Optional[bool], **kwargs) -> str:
        """Apply click.style unless color is explicitly disabled."""
        if color is False:
            return text
        return click.style(text, **kwargs)

    def _sev_label(self, severity: str, color: Optional[bool]) -> str:
        """Return a colored (or plain) severity label string."""
        _MAP = {
            "error":   ("[ERROR]  ", "red",    True),
            "warning": ("[WARNING]", "yellow", False),
            "info":    ("[INFO]   ", "cyan",   False),
        }
        label, fg, bold = _MAP.get(severity, ("[?]     ", "white", False))
        return self._styled(label, color, fg=fg, bold=bold)

    # ------------------------------------------------------------------

    def _generate_text_report(
        self, violations: List[Violation], color: Optional[bool] = None
    ) -> str:
        """Generate a plain-text (optionally colored) report."""
        if not violations:
            return self._styled(
                "All checks passed. No violations found.",
                color, fg="green", bold=True
            )

        lines = []
        lines.append("=" * 80)
        lines.append("SoC Consistency Check Report")
        lines.append("=" * 80)
        lines.append(f"\nFound {len(violations)} violation(s):\n")

        # group by severity
        errors   = [v for v in violations if v.severity == "error"]
        warnings = [v for v in violations if v.severity == "warning"]
        infos    = [v for v in violations if v.severity == "info"]

        def _section(header: str, items: list, fg: str) -> None:
            if not items:
                return
            lines.append(self._styled(header, color, fg=fg, bold=True))
            lines.append("-" * 80)
            for v in items:
                # ── Rust-style header ─────────────────────────────────────
                try:
                    from socc.diagnostics import render_diagnostic_header, render_source_snippet
                    lines.append(render_diagnostic_header(
                        v.code, v.message, color=color, severity=v.severity))
                except ImportError:
                    tag = self._sev_label(v.severity, color)
                    lines.append(f"{tag} [{v.code}] {v.message}")

                # ── location line ─────────────────────────────────────────
                if v.location:
                    loc = v.location + (f":{v.line}" if v.line else "")
                    lines.append(f"         Location : {loc}")

                # ── source snippet ────────────────────────────────────────
                sf = v.source_file
                if sf and v.line:
                    try:
                        from socc.diagnostics import render_source_snippet
                        snippet = render_source_snippet(
                            sf, v.line, color=color, severity=v.severity,
                            hint=v.suggestion.splitlines()[0] if v.suggestion else "",
                        )
                        if snippet:
                            lines.append(snippet)
                    except ImportError:
                        pass

                if v.impact:
                    lines.append(f"         Impact   : {v.impact}")
                if v.suggestion and not (v.source_file and v.line):
                    # Only print Fix separately when there is no snippet
                    # (snippet already shows the hint inline)
                    lines.append(f"         Fix      : {v.suggestion}")
                lines.append("")

        _section(f"\nErrors ({len(errors)}):", errors, "red")
        _section(f"\nWarnings ({len(warnings)}):", warnings, "yellow")
        _section(f"\nInfo ({len(infos)}):", infos, "cyan")

        lines.append("=" * 80)

        # ── per-subsystem breakdown ───────────────────────────────────────────
        domain_counts: Dict[str, int] = defaultdict(int)
        for v in violations:
            domain_counts[_rule_domain(v.code)] += 1
        if domain_counts:
            domain_parts = "  ".join(
                f"{d}:{n}"
                for d, n in sorted(domain_counts.items(), key=lambda x: -x[1])
            )
            breakdown = self._styled(f"[{domain_parts}]", color, fg="white", bold=False)
            lines.append(f"\n  Subsystems: {breakdown}")

        err_str  = self._styled(f"{len(errors)} error(s)",   color, fg="red",    bold=True)
        warn_str = self._styled(f"{len(warnings)} warning(s)", color, fg="yellow")
        info_str = self._styled(f"{len(infos)} info",         color, fg="cyan")
        lines.append(f"\nSummary: {err_str}, {warn_str}, {info_str}")
        lines.append("=" * 80)

        return "\n".join(lines)

    def _generate_json_report(self, violations: List[Violation], note: str = "") -> str:
        """Generate a JSON report."""
        report = {
            "summary": {
                "total": len(violations),
                "errors": len([v for v in violations if v.severity == "error"]),
                "warnings": len([v for v in violations if v.severity == "warning"]),
                "infos": len([v for v in violations if v.severity == "info"]),
            },
            "note": note,
            "violations": [v.to_dict() for v in violations],
        }
        return json.dumps(report, indent=2)

    def _generate_sarif_report(self, violations: List[Violation], note: str = "") -> str:
        """Generate a SARIF 2.1.0 report for GitHub Code Scanning."""
        _level = {"error": "error", "warning": "warning", "info": "note"}

        # collect unique rules for the driver
        rules_seen: dict = {}
        # docs/rules.md has an anchor for every rule of socc, not for those of --rules-dir
        documented = {rule.code for rule in self.registry.list_all_rules()
                      if type(rule).__module__.startswith("socc.")} | {"SE-001", "SE-002"}
        for v in violations:
            if v.code not in rules_seen:
                rules_seen[v.code] = {
                    "id": v.code,
                    "name": v.rule_name or v.code,
                    "shortDescription": {"text": v.message},
                }
                if v.code in documented:
                    rules_seen[v.code]["helpUri"] = f"{_RULES_URL}#{v.code.lower()}"

        results = []
        for v in violations:
            # Without a source file (demo) there is only the node to point at
            uri = _artifact_uri(v.source_file) if v.source_file else v.location or "unknown"
            result: dict = {
                "ruleId": v.code,
                "level": _level.get(v.severity, "note"),
                "message": {"text": v.message},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": uri},
                            **(
                                {"region": {"startLine": v.line}}
                                if v.line
                                else {}
                            ),
                        },
                        **(
                            {"logicalLocations": [{"fullyQualifiedName": v.location}]}
                            if v.location
                            else {}
                        ),
                    }
                ],
            }
            results.append(result)

        sarif = {
            "$schema": "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/master/Schemata/sarif-schema-2.1.0.json",
            "version": "2.1.0",
            "runs": [
                {
                    "tool": {
                        "driver": {
                            "name": "socc",
                            "version": __version__,
                            "informationUri": "https://github.com/gahingwoo/SoC-Consistency",
                            "rules": list(rules_seen.values()),
                        }
                    },
                    **({"invocations": [{
                        "executionSuccessful": True,
                        "toolExecutionNotifications": [
                            {"level": "note", "message": {"text": note}}],
                    }]} if note else {}),
                    "results": results,
                }
            ],
        }
        return json.dumps(sarif, indent=2)

    def _generate_annotations_report(self, violations: List[Violation]) -> str:
        """Generate GitHub Actions workflow-command annotations.

        Each line uses the ``::error`` / ``::warning`` / ``::notice`` syntax so
        that GitHub renders violations directly on the diff of a pull request
        without requiring a SARIF upload step.

        See: https://docs.github.com/en/actions/using-workflows/workflow-commands-for-github-actions
        """
        _level_map = {
            "error":   "error",
            "warning": "warning",
            "info":    "notice",
        }
        output_lines = []
        for v in violations:
            level = _level_map.get(v.severity, "notice")
            # Prefer source_file for the file attribute; fall back to location
            file_attr = v.source_file or v.location or "unknown"
            parts = [f"file={_escape_property(file_attr)}"]
            if v.line:
                parts.append(f"line={v.line}")
            parts.append("title=" + _escape_property(f"[{v.code}] {v.rule_name or 'socc'}"))
            attrs = ",".join(parts)
            output_lines.append(f"::{level} {attrs}::{_escape_data(v.message)}")
        return "\n".join(output_lines)
