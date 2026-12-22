# meta-socc

A Yocto/OpenEmbedded layer that adds SoC-Consistency hardware constraint
validation as a mandatory pre-build gate in your BSP build pipeline.

## Why

Yocto builds take **3–5 hours** on a 64-core server.  A single DTS typo
(1.8V written as 3.3V, wrong pinmux, missing power domain) burns through
that time and then **destroys hardware on first boot**.

`meta-socc` intercepts the build at `do_configure` — before a single line
of kernel code is compiled — and aborts immediately with a human-readable
error report.

```
ERROR: meta-socc hardware constraint check failed.
       Halting build to save compute time and prevent hardware damage.

[FATAL] Node: /soc/i2c@fe2b0000
  Supply vcc_3v3 (3.3V) is connected to a 1.8V IO domain.
  This will permanently destroy the I2C IO cells.
  Fix: change vcc-supply = <&vcc_3v3> to <&vcc_1v8_pmu>
```

## Quick Start

### 1. Add the layer

```bash
# In your build directory
bitbake-layers add-layer /path/to/meta-socc
```

### 2. Inherit the class where the device tree is built

In a `.bbappend` for your kernel (or U-Boot) recipe, e.g.
`recipes-kernel/linux/linux-yocto_%.bbappend`:

```bitbake
inherit socc

# Path to the board DTS file (required); it may come with the kernel source
SOCC_DTS_FILE = "${S}/arch/arm64/boot/dts/rockchip/my-board.dts"

# SoC name — "auto" detects it from the device tree (optional)
SOCC_SOC = "rk3588"

# Minimum severity to fail the build: "warning" | "error"
SOCC_SEVERITY = "error"
```

`inherit` does not work in `conf/local.conf`.  Do not use `INHERIT += "socc"` there:
the check would run for every recipe.

### 3. Build as usual

```bash
bitbake core-image-minimal
```

If the DTS passes all checks, `do_socc_check` completes silently and the
build proceeds.  If violations are found, the build is aborted with a
detailed report.  It also stops if the DTS does not exist or cannot be read.

## Configuration Variables

| Variable         | Default  | Description |
|------------------|----------|-------------|
| `SOCC_DTS_FILE`  | *(none)* | **Required.** Path to the board `.dts` file |
| `SOCC_SOC`       | `auto`   | SoC name (`rk3588`, `imx8mp`, etc.) or `auto` |
| `SOCC_SEVERITY`  | `error`  | Minimum severity that fails the build, `error` or `warning` |
| `SOCC_PREPROCESS`| `1`      | Run the C preprocessor first, as `#include` and macros need it |
| `SOCC_INCLUDE_DIRS` | kernel tree in `${S}` | Directories for `#include`, separated by spaces |
| `SOCC_EXTRA_ARGS`| *(none)* | Extra flags forwarded to `socc check` |
| `SOCC_SKIP`      | `0`      | Set to `1` to skip the check (NOT recommended) |

## CI/CD Integration

```yaml
# GitHub Actions example
- name: Install socc
  run: pip install soc-consistency

- name: Check DTS before build
  run: socc check board.dts --soc rk3588 --min-severity warning
```

## Requirements

None on the build host: the class builds `socc-native` from the release on PyPI and uses
that.  `python3-click` and `python3-pyyaml` come from openembedded-core; on 4.2
(Mickledore) `python3-click` is in the `meta-python` layer.

To use another version, rename `recipes-core/socc/socc_<version>.bb` and set the sha256 of
its `.tar.gz` from <https://pypi.org/project/soc-consistency/#files>.

## Compatibility

| Yocto Release | Codename    | Status  |
|---------------|-------------|---------|
| 6.0           | Wrynose     | Layer, recipe and class parse with BitBake 2.18 |
| 5.2           | Walnascar   | Layer, recipe and class parse with BitBake 2.12 |
| 5.0           | Scarthgap   | Layer, recipe and class parse with BitBake 2.8 |
| 5.3, 5.1, 4.3, 4.2 | Whinlatter, Styhead, Nanbield, Mickledore | Listed in `layer.conf`, not tried |
| < 4.2         | —           | Not officially supported |

No release has been tested with a complete build.  The check itself runs in the tests of
this repository, without BitBake.
