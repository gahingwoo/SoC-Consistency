# socc.bbclass — SoC-Consistency hardware constraint gate
#
# Inherit it in the recipe that builds the device tree, i.e. in a .bbappend of your
# kernel (recipes-kernel/linux/linux-%.bbappend) or U-Boot recipe:
#   inherit socc
#
# Required variable:
#   SOCC_DTS_FILE     — path to the board DTS, e.g.
#                       "${S}/arch/arm64/boot/dts/rockchip/my-board.dts"
#
# Optional variables:
#   SOCC_SOC          — force SoC name (default: auto-detect from the device tree)
#   SOCC_SEVERITY     — minimum severity to fail: "warning"|"error" (default: "error")
#   SOCC_PREPROCESS   — "1" (default) runs the C preprocessor first, which a raw
#                       .dts with #include and macros needs; "0" for a finished one
#   SOCC_INCLUDE_DIRS — directories for #include besides that of the DTS
#                       (default: those of the kernel tree in ${S})
#   SOCC_EXTRA_ARGS   — extra arguments forwarded to `socc check`
#   SOCC_SKIP         — set to "1" to skip the check (not recommended in CI)
#
# Behaviour:
#   A new task `do_socc_check` is injected BEFORE `do_configure`.
#   If violations are found at or above SOCC_SEVERITY, BitBake reports
#   a fatal error with the full socc output and halts the build.  The build also
#   stops if the file cannot be checked at all.
#
# SPDX-License-Identifier: MIT

SOCC_DTS_FILE     ??= ""
SOCC_SOC          ??= "auto"
SOCC_SEVERITY     ??= "error"
SOCC_PREPROCESS   ??= "1"
SOCC_INCLUDE_DIRS ??= "${S}/include ${S}/scripts/dtc/include-prefixes"
SOCC_EXTRA_ARGS   ??= ""
SOCC_SKIP         ??= "0"

# BitBake hides programs of the build host, so take the one this layer builds
DEPENDS:append = " socc-native"
SOCC_BIN ??= "${STAGING_BINDIR_NATIVE}/socc"

python do_socc_check() {
    import os
    import subprocess

    if d.getVar('SOCC_SKIP') == "1":
        bb.warn("meta-socc: SOCC_SKIP=1, skipping hardware constraint check!")
        return

    dts_file = d.getVar('SOCC_DTS_FILE')
    if not dts_file:
        bb.warn("meta-socc: SOCC_DTS_FILE not set — cannot run hardware check. "
                "Set SOCC_DTS_FILE to the path of your board .dts file.")
        return
    if not os.path.exists(dts_file):
        bb.fatal("meta-socc: DTS file not found: %s" % dts_file)

    severity = d.getVar('SOCC_SEVERITY')
    if severity not in ("warning", "error"):
        bb.fatal("meta-socc: SOCC_SEVERITY must be \"warning\" or \"error\", not \"%s\"" % severity)

    cmd = [d.getVar('SOCC_BIN'), "check", dts_file,
           "--soc", d.getVar('SOCC_SOC'),
           "--min-severity", severity,
           "--no-cache", "--no-color"]
    if severity == "warning":
        cmd.append("--strict")  # without it only errors give an exit code
    if d.getVar('SOCC_PREPROCESS') == "1":
        cmd.append("--preprocess")
        for directory in (d.getVar('SOCC_INCLUDE_DIRS') or "").split():
            if os.path.isdir(directory):
                cmd += ["--include", directory]
    cmd += (d.getVar('SOCC_EXTRA_ARGS') or "").split()

    bb.note("meta-socc: Running hardware constraint check: %s" % " ".join(cmd))
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        bb.fatal("meta-socc: %s not found; is socc-native built?" % cmd[0])
    except subprocess.TimeoutExpired:
        bb.fatal("meta-socc: socc check timed out after 120s.")

    if result.returncode in (2, 3) and result.stdout.strip():
        bb.fatal(
            "\n"
            "╔══════════════════════════════════════════════════════════════╗\n"
            "║  meta-socc: HARDWARE CONSTRAINT FAILED — BUILD ABORTED      ║\n"
            "║  Fix the DTS violations below before re-running BitBake.    ║\n"
            "╚══════════════════════════════════════════════════════════════╝\n"
            "\n%s\n"
            "ERROR: meta-socc hardware constraint check failed.\n"
            "       Halting build to save compute time and prevent hardware damage.\n"
            "       DTS: %s\n"
            % (result.stdout + result.stderr, dts_file)
        )
    elif result.returncode != 0:
        bb.fatal("meta-socc: %s could not be checked (exit code %d):\n%s"
                 % (dts_file, result.returncode, result.stderr or result.stdout))
    bb.note("meta-socc: Hardware constraint check PASSED. Build continues.")
    if result.stdout.strip():
        bb.note("meta-socc output:\n%s" % result.stdout)
}

# After do_patch, as the DTS may come with the kernel source or a patch, and after the
# task that installs socc-native for this recipe.
addtask do_socc_check after do_patch do_prepare_recipe_sysroot before do_configure
# A changed DTS runs the task again.  With [nostamp] do_configure and everything after it
# would run in every build.
do_socc_check[file-checksums] += "${@socc_checksum_file(d)}"
do_socc_check[doc] = "Run SoC-Consistency hardware constraint validation on the board DTS"

def socc_checksum_file(d):
    """The DTS, unless it comes with the source that do_unpack already tracks."""
    path = d.getVar('SOCC_DTS_FILE') or ""
    if not path or path.startswith(d.getVar('TMPDIR')):
        return ""
    return "%s:%s" % (path, os.path.exists(path))
