"""Shared state, SoC name lists, and utility helpers for all command modules."""

from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import Optional

import click

from socc.rules import RuleRegistry
from socc.engine import Checker
from socc.rules.rockchip import register_rockchip_rules
from socc.rules.rockchip.clock_rules import CK101ClockTreeCycleDetected
from socc.rules.rockchip.power_rules import PD001SupplyNotFound, PD003RegulatorCircularDependency
from socc.rules.allwinner import register_allwinner_rules, ALLWINNER_SOC_NAMES
from socc.rules.amlogic import register_amlogic_rules, AMLOGIC_SOC_NAMES
from socc.rules.qualcomm import register_qualcomm_rules, QUALCOMM_SOC_NAMES
from socc.rules.nxp import register_all_nxp_rules, NXP_SOC_NAMES
from socc.rules.common import register_common_rules
from socc.rules._mainline import OTHER_SOC_NAMES, compatible_vendors, soc_of_compatible
from socc.parser import build_sample_model, parse_dts_file
from socc.config import load_config, filter_by_severity, SAMPLE_CONFIG

# ── SoC name lists ─────────────────────────────────────────────────────────

ROCKCHIP_SOCS = ["rk3588", "rk3576", "rk3568", "rk3566", "rk3399", "rk3328", "rk3528", "rk3308",
                 "px30", "rk3326", "rk3368", "rk3562"]
ALLWINNER_SOCS = sorted(ALLWINNER_SOC_NAMES)
AMLOGIC_SOCS = sorted(AMLOGIC_SOC_NAMES)
QUALCOMM_SOCS = sorted(QUALCOMM_SOC_NAMES)
NXP_SOCS = sorted(NXP_SOC_NAMES)
ALL_SOC_CHOICES = (ROCKCHIP_SOCS + ALLWINNER_SOCS + AMLOGIC_SOCS + QUALCOMM_SOCS + NXP_SOCS
                   + OTHER_SOC_NAMES + ["auto"])

# Convenience re-exports used in command modules
__all__ = [
    "ROCKCHIP_SOCS", "ALLWINNER_SOCS", "AMLOGIC_SOCS", "QUALCOMM_SOCS", "NXP_SOCS",
    "ALL_SOC_CHOICES", "FuzzySoCType", "build_registry", "auto_detect_soc", "detect_soc", "detect_soc_from_model",
    "severity_tag", "echo", "load_config", "filter_by_severity", "SAMPLE_CONFIG",
    "build_sample_model", "parse_dts_file", "parse_dts_cached",
    "input_options", "load_board", "note_untested", "untested_note",
    "Checker", "Path", "Optional", "click",
]


# ── Fuzzy SoC name parameter type ────────────────────────────────────────────

class FuzzySoCType(click.ParamType):
    """Click parameter type that accepts SoC names with fuzzy-match suggestions.

    If the user types an unrecognised name, the error message lists the closest
    matches (via :func:`difflib.get_close_matches`) instead of dumping the full
    ~50-item list of valid choices.
    """

    name = "SOC"

    def __init__(self, choices: list):
        self._choices = choices

    def convert(self, value, param, ctx):
        if value in self._choices:
            return value
        # Case-insensitive check
        low = value.lower()
        for c in self._choices:
            if c.lower() == low:
                return c
        # Fuzzy suggestions
        suggestions = difflib.get_close_matches(low, self._choices, n=4, cutoff=0.5)
        if suggestions:
            hint = "  Did you mean: " + ", ".join(
                click.style(s, fg="yellow", bold=True) for s in suggestions
            ) + "?"
        else:
            hint = f"  Run 'socc check --help' to see all supported SoC names."
        self.fail(
            f"Unknown SoC {value!r}.\n{hint}",
            param,
            ctx,
        )


def build_registry(extra_rules_dirs: Optional[list] = None) -> RuleRegistry:
    """Build and return a fully populated rule registry (all vendors).

    Args:
        extra_rules_dirs: Optional list of directory paths.  Each directory is
            scanned for ``*.py`` files; every module found is imported and its
            ``register(registry)`` function (if present) is called.  This is the
            plugin hook for custom / company-internal rule sets.
    """
    registry = RuleRegistry()
    register_common_rules(registry)
    for soc in ROCKCHIP_SOCS:
        register_rockchip_rules(registry, soc)
    for soc in ALLWINNER_SOCS:
        register_allwinner_rules(registry, soc)
    for soc in AMLOGIC_SOCS:
        register_amlogic_rules(registry, soc)
    for soc in QUALCOMM_SOCS:
        register_qualcomm_rules(registry, soc)
    for soc in NXP_SOCS:
        register_all_nxp_rules(registry, soc)
    # Not specific to Rockchip
    for soc in ALLWINNER_SOCS + AMLOGIC_SOCS + QUALCOMM_SOCS + NXP_SOCS + OTHER_SOC_NAMES:
        registry.register(CK101ClockTreeCycleDetected(), soc)
    for soc in OTHER_SOC_NAMES:
        registry.register(PD001SupplyNotFound(), soc)
        registry.register(PD003RegulatorCircularDependency(), soc)

    # ── load plugin rules from extra directories ──────────────────────────────
    if extra_rules_dirs:
        import importlib.util
        import sys as _sys
        for raw_dir in extra_rules_dirs:
            rules_path = Path(raw_dir)
            if not rules_path.is_dir():
                click.echo(
                    click.style(f"Warning: --rules-dir {raw_dir!r} is not a directory.",
                                fg="yellow"),
                    err=True,
                )
                continue
            for py_file in sorted(rules_path.glob("*.py")):
                mod_name = f"_socc_plugin_{py_file.stem}"
                spec = importlib.util.spec_from_file_location(mod_name, py_file)
                if spec is None or spec.loader is None:
                    continue
                mod = importlib.util.module_from_spec(spec)
                _sys.modules[mod_name] = mod
                try:
                    spec.loader.exec_module(mod)  # type: ignore[union-attr]
                except Exception as e:
                    click.echo(
                        click.style(f"Warning: could not load plugin {py_file}: {e}",
                                    fg="yellow"),
                        err=True,
                    )
                    continue
                if hasattr(mod, "register"):
                    try:
                        mod.register(registry)
                    except Exception as e:
                        click.echo(
                            click.style(
                                f"Warning: plugin {py_file}.register() failed: {e}",
                                fg="yellow"),
                            err=True,
                        )
    return registry


# Other names of SoCs that share a dtsi (qcom/*.dtsi) with a supported one
_QUALCOMM_ALIASES = {
    "apq8096": "msm8996",   # apq8096-db820c.dts
    "lemans": "qcs9100",    # lemans-evk.dts and qcs9100-ride.dts include lemans.dtsi
    "sa8775p": "qcs9100",
    "qrb5165": "sm8250",    # qrb5165-rb5.dts
    "sa8155p": "sm8150",    # sa8155p.dtsi
    "sa8295p": "sc8280xp",  # sa8295p-adp.dts and sa8540p-ride.dts include sa8540p.dtsi
    "sa8540p": "sc8280xp",
    "sm7125": "sc7180",     # sm7125.dtsi
    "sm7325": "sc7280",     # sm7325.dtsi includes kodiak.dtsi
}


def _word(name: str, text: str) -> bool:
    """True if *text* has *name* at the start of a word ("d1-" is not in "board1-")."""
    return re.search(rf"(?<![a-z0-9]){name}", text) is not None


def auto_detect_soc(filename: str) -> str:
    """Infer SoC family from a DTS filename (lower-cased)."""
    fn = filename.lower()

    for chip in ["rk3588", "rk3576", "rk3568", "rk3566", "rk3399", "rk3328"]:
        if chip in fn:
            return chip

    if "sun50i-h616" in fn or "h616" in fn or "h618" in fn:
        return "sun50i-h616"
    if "sun50i-h64" in fn:  # sun50i-h64-remix-mini-pc.dts includes sun50i-a64.dtsi
        return "sun50i-a64"
    if "sun50i-h6" in fn or _word("h6(?![a-z0-9])", fn):
        return "sun50i-h6"
    if _word("a64(?![a-z0-9])", fn):  # not in k3-am642-tqma64xxl-mbax4xxl.dts (TI)
        return "sun50i-a64"
    # H5 and H2+ first: sun50i-h5-libretech-all-h3-cc.dts, sun8i-h2-plus-libretech-all-h3-cc.dts
    if "sun50i-h5" in fn or _word("h5-", fn):
        return "sun50i-h5"
    if "sun8i-h2" in fn or "h2-plus" in fn:
        return "sun8i-h2-plus"
    if "sun8i-h3" in fn or _word("h3-", fn) or "-h3." in fn:
        return "sun8i-h3"
    if "sun50i-a100" in fn:
        return "sun50i-a100"
    if "sun50i-a133" in fn:  # sun50i-a133-*.dts include sun50i-a100.dtsi
        return "sun50i-a133"
    if "sun20i-d1" in fn or _word("d1-", fn):
        return "sun20i-d1"
    if "sun55i-a527" in fn or "a527" in fn or "t527" in fn:
        return "sun55i-a527"
    if "sun55i-a733" in fn or "a733" in fn:
        return "sun55i-a733"
    if "h313" in fn or "sun50i-h700" in fn:  # both include sun50i-h616.dtsi
        return "sun50i-h616"
    if "sun55i-a523" in fn or "a523" in fn or "sun55i-h728" in fn:  # sun55i-h728-x96qpro+.dts
        return "sun55i-a523"

    for chip in ["sdm845", "sm8150", "sm8250", "sm8350", "sm8450", "sc7180", "sc7280", "sc8280xp",
                 "qcs6490", "qcs9100", "msm8996", "msm8998"]:
        if chip in fn:
            return chip
    for alias, chip in _QUALCOMM_ALIASES.items():
        if alias in fn:
            return chip

    # The family name is unambiguous, the chip name is not: "s905d" is GXL, but
    # meson-sm1-s905d3-libretech-cc.dts is SM1.
    for family in ["gxbb", "gxl", "gxm", "g12a", "g12b", "sm1", "axg"]:
        if f"meson-{family}" in fn:
            return f"meson-{family}"
    if "qcm6490" in fn:  # QCS6490 boards declare "qcom,qcm6490", both use kodiak.dtsi
        return "qcs6490"

    # meson-s4-s905y4-khadas-vim1s.dts, amlogic-a5-a113x2-av400.dts
    match = re.search(r"(?:meson|amlogic)-(a1|a4|a5|a9|c3|s4|s6|s7|s7d|t7)(?![a-z0-9])", fn)
    if match:
        return f"amlogic-{match.group(1)}"
    if "a113x2" in fn:  # not AXG
        return "amlogic-a5"
    if "gxbb" in fn or "s905." in fn or "s905-" in fn:
        return "meson-gxbb"
    # S905X2 and later are other families (amlogic-s7d-s905x5m-bm202.dts)
    if "gxl" in fn or re.search(r"s905[xdw](?!\d)", fn):
        return "meson-gxl"
    if "gxm" in fn or "s912" in fn:
        return "meson-gxm"
    if "g12b" in fn or "s922x" in fn or ("a311d2" not in fn and "a311d" in fn):
        return "meson-g12b"
    if "g12a" in fn or "s905x2" in fn or "s905d2" in fn:
        return "meson-g12a"
    if _word("sm1(?![a-z0-9])", fn) or "s905x3" in fn or "s905d3" in fn or "odroid-c4" in fn:
        return "meson-sm1"
    if "axg" in fn or "a113d" in fn or "a113x" in fn:
        return "meson-axg"
    if _word("t7(?![a-z0-9])", fn) or "a311d2" in fn:  # not in mt7986
        return "amlogic-t7"

    for chip in ["rk3528", "rk3308", "px30", "rk3326", "rk3368", "rk3562"]:
        if chip in fn:
            return chip
    if "rk3318" in fn:  # rk3318-a95x-z2.dts includes rk3328.dtsi
        return "rk3328"
    if "rk3582" in fn:  # rk3582-radxa-e52c.dts includes rk3588s.dtsi
        return "rk3588"

    for chip in ["imx8mp", "imx8mq", "imx8mm", "imx8mn", "imx8ulp", "imx93", "imx95"]:
        if re.search(rf"{chip}(?!\d)", fn):  # imx952-evk.dts includes imx952.dtsi, not imx95.dtsi
            return chip
    if "imx8m" in fn:
        return "imx8mp"

    # A whole word that is a SoC name: k3-am625-sk.dts, fsl-ls1028a-rdb.dts
    for word in re.split(r"[-_.+]", fn):
        for vendor in ("fsl", "nxp", "qcom", "brcm", "cix", "mediatek", "nvidia", "ti"):
            soc = soc_of_compatible(f"{vendor},{word}")
            if soc:
                return soc

    return "unknown"


def detect_soc_from_model(model) -> str:
    """Infer the SoC from the root ``compatible`` when the file name is silent.

    Without this a board saved as e.g. ``board.dts`` would skip every vendor
    rule and still be reported as clean.
    """
    root = model.nodes.get("/")
    compatible = root.properties.get("compatible", []) if root is not None else []
    # The SoC comes last ("radxa,rock-5b", "rockchip,rk3588"); board names may
    # contain another vendor's chip name.
    for compat in reversed(compatible if isinstance(compatible, list) else [compatible]):
        named = soc_of_compatible(str(compat))
        if named:
            return named
        vendor, _, name = str(compat).rpartition(",")
        # "amlogic,a4" alone is too short to be recognised
        soc = auto_detect_soc(f"amlogic-{name}" if vendor == "amlogic" else name)
        if soc != "unknown":
            return soc
    return "unknown"


# Vendor of the root compatible -> how the names of its SoCs start in socc
_SOC_PREFIXES = {
    "rockchip": ("rk", "px30"), "allwinner": ("sun",), "amlogic": ("meson", "amlogic"),
    "fsl": ("imx",), "qcom": ("qc", "sc", "sdm", "sm", "msm"),
}


def detect_soc(model, filename: str) -> str:
    """The SoC by the root ``compatible``; the file name is only a second choice.

    A file may have any name (a ROCK 5B in nas-h6-v2.dts is no Allwinner H6), so
    the SoC must be one of the vendor that the root compatible names.
    """
    by_name = auto_detect_soc(filename)
    for soc in (detect_soc_from_model(model), by_name):
        if (any(model.is_built_on(vendor) for vendor in compatible_vendors(soc))
                or any(model.is_built_on(vendor) and soc.startswith(prefixes)
                       for vendor, prefixes in _SOC_PREFIXES.items())):
            return soc
    # an overlay or a fragment often names no SoC
    root = model.nodes.get("/")
    return "unknown" if root is not None and "compatible" in root.properties else by_name


def severity_tag(severity: str, color: Optional[bool]) -> str:
    """Return a colored severity tag for terminal output."""
    tags = {
        "error":   ("[E]", "red",    True),
        "warning": ("[W]", "yellow", False),
        "info":    ("[I]", "cyan",   False),
    }
    label, fg, bold = tags.get(severity, ("[?]", "white", False))
    if color is False:
        return label
    return click.style(label, fg=fg, bold=bold)


def echo(msg: str, color: Optional[bool] = None) -> None:
    """Print a status message to stderr (keeps stdout clean for machine-readable formats)."""
    click.echo(msg, err=True)


# ── Cached DTS parsing ───────────────────────────────────────────────────────

def parse_dts_cached(dts_file: str, soc_name: str):
    """Parse *dts_file* and cache the result.  Returns the :class:`~socc.model.SoC` model.

    On a cache hit the parse step is skipped entirely; on a miss the result is
    serialised to ``~/.cache/socc/`` for future calls.  Cache misses are
    transparent — failures never propagate to the caller.
    """
    from socc.cache import get_cached_model, set_cached_model
    model = get_cached_model(dts_file, soc_name)
    if model is not None:
        return model
    model = parse_dts_file(dts_file, soc_name)
    set_cached_model(dts_file, soc_name, model)
    return model


# ── Loading a board for a command ────────────────────────────────────────────

def input_options(command):
    """Add the options of ``socc check`` for source that still needs cpp."""
    command = click.option(
        "--include", "include_paths", multiple=True, metavar="DIR",
        help="Add DIR, or the headers of the kernel source tree DIR, to the include search path "
             "(can be repeated).")(command)
    return click.option(
        "--preprocess", "do_preprocess", is_flag=True,
        help="Run cpp first, for source with #include or macros. "
             "A .dtb is always decompiled.")(command)


def load_board(dts_file: str, soc: Optional[str] = None,
               do_preprocess: bool = False, include_paths=(),
               raw_source_hint: Optional[str] = None):
    """Parse a .dts or .dtb for a command; exit 1 with a message if that fails.

    Without *soc* it is detected, see :func:`detect_soc`.  *raw_source_hint* replaces the message about source that
    still needs cpp, which names ``--preprocess``.
    """
    from socc.preprocess import UnpreprocessedDTSError, is_dtb
    given = soc if soc and soc != "auto" else None
    binary = is_dtb(dts_file) or dts_file.lower().endswith(".dtb")
    try:
        model = parse_dts_file(
            dts_file, given or "unknown", include_dirs=list(include_paths),
            preprocess=do_preprocess or binary)
    except Exception as exc:
        message = f"failed to parse {dts_file}: {exc}"
        if raw_source_hint and isinstance(exc, UnpreprocessedDTSError) and not binary:
            message = raw_source_hint
        click.echo(f"Error: {message}", err=True)
        raise SystemExit(1)
    if given is None:
        model.name = detect_soc(model, Path(dts_file).name)
    return model


def untested_note(soc_name: str, unknown: str = "the SoC is not known to socc") -> str:
    """Say that findings on this SoC are less reliable; empty if they are not."""
    from socc.api import TESTED_SOCS
    if soc_name in TESTED_SOCS:
        return ""
    return ((unknown if soc_name == "unknown" else
             f"socc was not tested on mainline boards with {soc_name}")
            + "; a finding may be a mistake of socc.")


def note_untested(soc_name: str, unknown: str = "the SoC is not known to socc") -> None:
    """Print untested_note() on stderr."""
    note = untested_note(soc_name, unknown)
    if note:
        click.echo(f"Note: {note}", err=True)


# ── Rule-code fuzzy matcher ──────────────────────────────────────────────────

def suggest_rule_codes(bad_code: str, registry) -> str:
    """Return a human-readable 'did you mean' string for an unknown rule code."""
    known = [r.code for r in registry.list_all_rules()]
    matches = difflib.get_close_matches(bad_code.upper(), known, n=3, cutoff=0.5)
    if matches:
        return "Did you mean: " + ", ".join(matches) + "?"
    return f"Run 'socc rules' to see all valid rule codes."
