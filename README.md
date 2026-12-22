# socc — SoC Device-Tree Consistency Checker

[![PyPI](https://img.shields.io/pypi/v/soc-consistency)](https://pypi.org/project/soc-consistency/)
[![Python](https://img.shields.io/pypi/pyversions/soc-consistency)](https://pypi.org/project/soc-consistency/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

![socc demo](docs/demo.gif)

**socc** is a static-analysis and behavioural-simulation tool that catches
hardware-level bugs in Linux Device Tree Source (DTS) files — the kind that
pass `dtc` and `dt-schema` validation but still destroy your board at runtime.

If you have ever spent a week chasing a suspend-resume panic caused by a
wrong power-supply phandle, or a silent DMA hang caused by a copy-pasted
channel index that exceeded the controller's physical limit, socc is for you.

For example, this board is a ROCK 5B whose UART3 was put on the pads of the console.
`dtc` accepts it:

```dts
#include "linux/arch/arm64/boot/dts/rockchip/rk3588-rock-5b.dts"

&uart3 {
	pinctrl-0 = <&uart2m0_xfer>;	/* the pads of the console */
	status = "okay";
};
```

```text
$ socc check board.dts --preprocess --include linux/include --min-severity error
================================================================================
SoC Consistency Check Report
================================================================================

Found 2 violation(s):


Errors (2):
--------------------------------------------------------------------------------
error[PIN-203]: Pad GPIO0_B6 is selected by 2 enabled devices: /serial@feb50000 (group uart2m0-xfer), /serial@feb60000 (group uart2m0-xfer).
         Location : /serial@feb60000:3
  --> board.dts:3
    |
  1 | #include "linux/arch/arm64/boot/dts/rockchip/rk3588-rock-5b.dts"
  2 | 
  3 | &uart3 {
    | ~~~~~~~~
  4 | 	pinctrl-0 = <&uart2m0_xfer>;	/* the pads of the console */
  5 | 	status = "okay";
    |
    = hint: Use another pad for one of the devices, or disable the one that does not use GPIO0_B6.
         Impact   : Only one device can own a pad; pinctrl refuses it to the other.

error[PIN-203]: Pad GPIO0_B5 is selected by 2 enabled devices: /serial@feb50000 (group uart2m0-xfer), /serial@feb60000 (group uart2m0-xfer).
         Location : /serial@feb60000:3
  --> board.dts:3
    |
  1 | #include "linux/arch/arm64/boot/dts/rockchip/rk3588-rock-5b.dts"
  2 | 
  3 | &uart3 {
    | ~~~~~~~~
  4 | 	pinctrl-0 = <&uart2m0_xfer>;	/* the pads of the console */
  5 | 	status = "okay";
    |
    = hint: Use another pad for one of the devices, or disable the one that does not use GPIO0_B5.
         Impact   : Only one device can own a pad; pinctrl refuses it to the other.

================================================================================

  Subsystems: [GPIO:2]

Summary: 2 error(s), 0 warning(s), 0 info
================================================================================
```

---

## Table of Contents

- [Why socc?](#why-socc)
- [Installation](#installation)
- [Quick start](#quick-start)
- [Commands](#commands)
  - [Top-level](#top-level)
  - [socc audit — compatibility & BOM](#socc-audit--compatibility--bom)
  - [socc analyze — static analysis](#socc-analyze--static-analysis)
  - [socc generate — artifacts](#socc-generate--artifacts)
  - [socc viz — visualization](#socc-viz--visualization)
  - [socc sim — simulation & live-board](#socc-sim--simulation--live-board)
  - [socc socdef — constraint files](#socc-socdef--constraint-files)
- [Supported SoCs](#supported-socs)
- [CI / CD integration](#ci--cd-integration)
- [Use from Python](#use-from-python)
- [Changelog](#changelog)
- [Rules reference](#rules-reference)
- [Architecture](#architecture)
- [Contributing](#contributing)

---

## Why socc?

| Tool | What it checks |
|------|---------------|
| `dtc` | DTS syntax |
| `dt-schema` / `dtbs_check` | Property types and required fields per binding |
| **socc** | Whether the *system* is physically and electrically correct |

socc operates on the semantic level: it builds an in-memory model of your
power tree, clock tree, pin-mux table, and interrupt routing, then runs
cross-domain constraint rules that no schema can express.

**Real bugs socc catches:**

| Bug class | Example | Runtime effect |
|-----------|---------|---------------|
| Clock of the wrong domain | Amlogic AO UART on the main `clkc` | UART stops in suspend |
| Clock rate mismatch | SPI clock > PLL maximum | Bus hangs, data corruption |
| GPIO pin conflict | Two nodes mapped to same pad | Silent last-write-wins |
| MMIO region overlap | Two drivers ioremap same address | Kernel memory corruption |
| GPIO index out of bounds | `gpio1 pin 35` on a 32-pin bank | Kernel panic at driver probe |
| IRQ collision | Two devices share GIC SPI 45 | -EBUSY or interrupt storm |
| DMA channel out of bounds | Channel 48 on 32-channel DMA | Silent DMA failure |
| Power/clock cycle | Regulator A requires B requires A | Kernel deadlock at boot |
| Unused DTS nodes | 14 disabled camera nodes in BSP | Larger DTB |
| IO bank supply too high | 5 V rail as `vcc-pg-supply` (Allwinner) | Pads above the voltage of any mainline board |
| Power rail off too early | vcc_io cut before uart0 suspend callback | Kernel panic on suspend |
| Clock gated with active consumer | pclk_uart gated while UART TX in flight | Data corruption / hang |
| Missing reset property | spi@ node has no `resets` | Driver cannot recover from warm reset |

---

## Installation

```bash
pip install soc-consistency
```

Or install from source with development extras:

```bash
git clone https://github.com/gahingwoo/SoC-Consistency.git
cd SoC-Consistency
pip install -e ".[dev]"
```

**Requirements:** Python 3.8+, PyYAML, Click 8.0+. Neither `dtc` nor a C preprocessor is
needed, except that `socc diff` of a `.dts` with a `.dtb` needs `dtc`.

Three things need an extra package: `soc-consistency[viz]` for `socc viz topology`,
`[xlsx]` for `socc viz pinmap --format xlsx`, and `[shell]` for IPython in `socc sim shell`.

---

## Quick start

```bash
# A compiled tree, for example from the running board: /sys/firmware/fdt
socc check board.dtb

# A board in a kernel source tree, and one outside of it
socc check linux/arch/arm64/boot/dts/rockchip/rk3588-rock-5b.dts --preprocess
socc check board.dts --preprocess --include linux --include linux/arch/arm64/boot/dts/rockchip

# Source that went through cpp; the SoC is detected, or named with --soc
socc check board.dts --soc rk3588

# What a finding means
socc explain PIN-203

# Fix misspelled status / repeated compatible strings, list advice for the rest
socc fix board.dts --soc rk3588 -o board.patch

# Semantic diff between two DTS / DTB files
socc smart-diff vendor.dts mainline.dts

# ── analyze group ──────────────────────────────────────────────────────────
socc analyze gc board.dts                       # disabled nodes nothing refers to
socc analyze memory board.dts                   # MMIO overlap scan
socc analyze bounds board.dts                   # GPIO/DMA/PWM out-of-bounds
socc analyze irq board.dts                      # IRQ collision check
socc analyze deps board.dts                     # power/clock cycles, dangling references

# ── audit group ────────────────────────────────────────────────────────────
socc audit bindings board.dts                   # DTS binding audit
socc audit bom board.dts hardware.csv           # BOM cross-check
socc audit kernel board.dts --config /path/to/.config  # kernel config audit

# ── viz group ─────────────────────────────────────────────────────────────
socc viz topology board.dts --soc rk3588        # HTML topology graph
socc viz pinmap --soc rk3588                     # BGA pin heatmap
socc viz power-seq board.dts                    # power-rail sequencing chart

# ── sim group ─────────────────────────────────────────────────────────────
socc sim failure vcc_3v3 board.dts --soc rk3588 # FMEA blast radius
socc sim shell board.dts --soc rk3588           # interactive simulator
socc sim live-check root@192.168.1.1            # live-board SSH audit
socc sim scenario board.dts --soc rk3588        # behavioural power/clock/reset sim
socc sim scenario --demo --scenario all         # try without hardware
```

---

## Commands

### Top-level

| Command | Description |
|---------|-------------|
| `socc check` | Run all rules — output violations by severity |
| `socc fix` | Show automatic fixes (`-o` writes a patch) and the advice for all other findings |
| `socc autofix` | Fix a misspelled `status` or a repeated `compatible` string, in-place or as a patch |
| `socc diff` | Show violations introduced between two DTS versions |
| `socc smart-diff` | Semantic DTS/DTB diff (ignores labels/phandles/ordering) |
| `socc explain` | Explain a rule code, a node of a board, or a compatible string |
| `socc rules` | List all rules of `socc check` with IDs and descriptions |
| `socc decompile` | Decompile a `.dtb`, with GPIO banks and clock controllers named (Rockchip) |
| `socc install-hook` | Git hook that checks changed board files before a commit or push |
| `socc bootstrap` | Write a SoC data stub from a mainline `.dtsi` |
| `socc init` | Create a `.socc.yaml` config scaffold |
| `socc version` | Print version and supported vendors |
| `socc self-update` | Upgrade to the latest release from PyPI |

#### `socc check` options

```bash
socc check board.dts --soc rk3588 \
     --min-severity warning \
     --format json \
     -o report.json
```

| Option | Description |
|--------|-------------|
| `--soc` | Target SoC (`rk3588`, `sun50i-h616`, `imx8mp`, …) |
| `--min-severity` | Filter: `info` \| `warning` \| `error` |
| `--strict` | Exit non-zero for warnings too (default: only errors block CI) |
| `--format` | Output: `text` (default) \| `json` \| `sarif` \| `annotations` |
| `--preprocess` | Expand `#include` and macros, or decompile a `.dtb`, first |
| `--include DIR` | Where `--preprocess` looks for included files (can be repeated). For a kernel source tree, or a directory in one, its header directories are added; the tree that the board itself is in is found without the option |
| `--skip-missing` | Check a board for a patched or vendor kernel without the labels and files that this source tree lacks; the report lists them and says that it is incomplete |
| `--netlist` | Cross-check against a CSV netlist |
| `--constraints` | Compare with limits from a YAML file, see [docs/rules.md](docs/rules.md) |
| `--ignore-rule` | Suppress a rule code (can be repeated) |
| `-o` | Write output to file |

---

### socc board — what mainline Linux describes

```bash
socc board --update            # download the list of all arm64 boards (about 0.5 MB)
socc board radxa,rock-5b       # its features, and since which release each is described
socc board my-board.dtb        # the same, and how its bus chips differ from mainline's tree
```

The data is from [SBC Mainline](https://sbc-mainline.gahingwoo.com/). Only `--update`
uses the network, and it fetches the whole list: neither your device tree nor the
name of your board is sent.

### socc audit — compatibility & BOM

```
socc audit COMMAND [OPTIONS] ...
```

| Subcommand | Old flat name | Description |
|------------|--------------|-------------|
| `socc audit bindings` | `socc audit` | Search for compatible strings of vendor kernels and for names no mainline board uses |
| `socc audit bom` | `socc audit-bom` | Cross-check BOM CSV against DTS peripherals |
| `socc audit kernel` | `socc audit-kernel` | Validate DTS-enabled devices against kernel config |
| `socc audit amp` | `socc amp-audit` | AMP (Linux + RTOS) resource conflict detection |
| `socc audit matrix` | `socc matrix-audit` | Multi-SKU supply-chain variant matrix audit |
| `socc audit cross-check` | `socc cross-check` | Bootloader vs. kernel DTS skew detection |
| `socc audit overlay` | `socc overlay-check` | Validate a DT overlay against its base DTS |
| `socc audit netlist` | `socc crosscheck` | Cross-validate DTS pinctrl against PCB netlist |

---

### socc analyze — static analysis

```
socc analyze COMMAND [OPTIONS] DTS_FILE
```

| Subcommand | Old flat name | Description |
|------------|--------------|-------------|
| `socc analyze memory` | `socc check-memory` | Sweep-line MMIO overlap scanner |
| `socc analyze deps` | `socc check-deps` | Power/clock cycles and dangling references |
| `socc analyze bounds` | `socc check-bounds` | GPIO/DMA/PWM physical-bounds auditor |
| `socc analyze irq` | `socc check-irq` | IRQ collision and reserved-PPI checker |
| `socc analyze gc` | `socc gc` | Lists disabled nodes that nothing in use refers to |

These, and the `audit`, `generate`, `sim`, `viz` and `socdef` commands that read a board, take
a `.dtb` or preprocessed source.  For source with `#include` add `--preprocess` and
`--include`, as for `socc check`.  Only `audit matrix`, `audit overlay` and `sim trace` do
not have these options.

#### socc analyze gc

A SoC `.dtsi` describes every controller, and a board enables those it uses.
`gc` lists the disabled nodes that no enabled node refers to and estimates
their size in the DTB.  They are candidates for removal, not errors: keep a node
that a bootloader or an overlay enables.  The exit code is 0 unless
`--threshold N` is given.

```bash
socc analyze gc rk3588-rock-5b.dts
```

```text
SOCC DTS ZOMBIE-NODE GARBAGE COLLECTOR
  Alive nodes   : 705
  Zombie nodes  : 55
  Est. DTB savings: 20968 bytes (~20.5 KiB)
```

#### socc analyze bounds

Catches copy-paste GPIO/DMA/PWM index errors that compile fine but fail at
driver probe.  The size of a controller comes from its node (`gpio-ranges`,
`dma-requests`) or from the mainline driver; controllers of unknown size are
listed as not checked.

```bash
socc analyze bounds board.dts
```

```text
[FATAL] BND-001  /leds/user-led1
    Property  : gpios = ['&gpio4', 35, 0]
    🔥 Pin index 35 is out of range for gpio4 (valid: 0–31)
```

#### socc analyze irq

Detects two active devices on the same interrupt line that the device tree does
not relate, and lists the lines that are shared by design:

```bash
socc analyze irq board.dts
```

```text
[CRITICAL] IRQ-C01  GIC SPI IRQ 333
    Interrupt GIC SPI IRQ 333 is claimed by 2 enabled nodes, and the device tree does not relate them.
```

#### socc analyze memory

Translates every `reg` through `ranges` to a CPU address and reports enabled
nodes that collide:

| Rule | Description |
|------|-------------|
| `MM-001` | Identical window — duplicate node |
| `MM-002` | Full containment — one region inside another |
| `MM-003` | Partial overlap — silent memory corruption |
| `MM-004` | Zero-size region |
| `MM-005` | Suspiciously large region (> 512 MiB) |
| `MM-007` | Outside the `ranges` of its bus |

#### socc analyze deps

Builds directed power/clock graphs and runs DFS cycle detection:

| Rule | Description |
|------|-------------|
| `DG-CP01` | A regulator is, through `vin-supply`, its own source |
| `DG-CK01` | A single-output clock is, through its parents, its own source |
| `DG-OP01` | A `*-supply` property refers to a node that does not exist |
| `DG-OK01` | A `clocks` property refers to a node that does not exist |
| `DG-FP01` / `DG-FK01` | A rail / clock has more than N consumers (`--fan-out-limit N`) |

---

### socc generate — artifacts

```
socc generate COMMAND [OPTIONS] DTS_FILE
```

| Subcommand | Old flat name | Description |
|------------|--------------|-------------|
| `socc generate qemu` | `socc generate-qemu` | Script for QEMU's `virt` machine with the board's CPUs and RAM, or C source of a machine |
| `socc generate tests` | `socc generate-tests` | Bash script that checks on the board that devices and regulators have probed |
| `socc generate saleae` | `socc generate-saleae` | Logic-analyzer channel and setting list (JSON of socc's own, never loaded in Logic 2) |
| `socc generate headers` | `socc export-headers` | Bare-metal C peripheral address header |
| `socc generate diagram` | `socc generate-diagram` | Mermaid / PlantUML / ASCII topology diagram |
| `socc generate compliance` | `socc generate-compliance` | What marked nodes share with other devices, as input for ISO 26262 / IEC 61508 work |
| `socc generate report` | `socc generate-report` | Self-contained HTML architecture report |
| `socc generate ci` | — | GitHub Actions / GitLab CI workflow for automated DTS checking |
| `socc generate docs` | — | Markdown or HTML inventory of the enabled devices and regulators |

---

### socc viz — visualization

```
socc viz COMMAND [OPTIONS]
```

| Subcommand | Old flat name | Description |
|------------|--------------|-------------|
| `socc viz topology` | `socc topology` | Interactive HTML hardware topology graph |
| `socc viz pinmap` | `socc pinmap` | Pads a board uses (csv, xlsx; Rockchip, Allwinner, Qualcomm) or HTML BGA heatmap (rk3588, rk3568, imx8mp; ball positions unverified) |
| `socc viz power-seq` | `socc power-seq` | ASCII power-rail startup sequence chart |

---

### socc sim — simulation & live-board

```
socc sim COMMAND [OPTIONS]
```

| Subcommand | Old flat name | Description |
|------------|--------------|-------------|
| `socc sim failure` | `socc simulate failure` | FMEA blast-radius simulation |
| `socc sim smoke` | `socc simulate-smoke` | Supply errors: voltages above mainline boards, 1.8 V eMMC modes, disabled supplies |
| `socc sim shell` | `socc shell` | Interactive power/clock state-machine shell |
| `socc sim scenario` | *(new in v1.3.0)* | Behavioural simulation of power/clock/reset sequencing |
| `socc sim live-check` | `socc live-check` | SSH into a board and run consistency checks |
| `socc sim live-probe` | `socc live-probe` | Compare enabled devices with registers read through OpenOCD (needs an SVD file) |
| `socc sim trace` | `socc trace` | Trace how a node's properties change across overlays |
| `socc sim migrate` | `socc migrate` | Assist in porting a DTS to a new target SoC |

---

### socc socdef — constraint files

```
socc socdef COMMAND [OPTIONS]
```

| Subcommand | Old flat name | Description |
|------------|--------------|-------------|
| `socc socdef validate` | `socc validate-socdef` | Validate a `.socdef` file |
| `socc socdef check` | `socc check-socdef` | Check a DTS against a `.socdef` constraint file |
| `socc socdef init` | `socc init-socdef` | Generate a `.socdef` template for a new SoC |

---

## Supported SoCs

socc ships vendor-specific rule packs that know the hardware limits, domain
topology, and common pitfalls of each family.

| Vendor | SoC families | Notes |
|--------|-------------|-------|
| Rockchip | PX30, RK3308, RK3326, RK3328, RK3368, RK3399, RK3528, RK3562, RK3566, RK3568, RK3576, **RK3588**, RK3588S | GPIO banks, power domains, CRU |
| Allwinner | H2+, H3, H5, A64, A100, A133, H6, H616, H618, A523, A527, D1 | AXP PMIC supplies, IO bank voltages |
| Amlogic | GXBB, GXL, GXM, AXG, G12A, G12B, SM1, S4, S6, S7, S7D, A1, A4, A5, A9, C3, T7 | Clock and pin controllers, AO domain |
| NXP | i.MX8M Plus, i.MX8M Mini, i.MX8M Nano, i.MX8M Quad, i.MX8ULP, i.MX8QM/QP, i.MX8QXP/DXP/DX, i.MX8DXL, i.MX91, i.MX93, i.MX94, i.MX95, i.MX952 | CCM, IOMUXC (or SCMI / SCU firmware), power gating |
| Qualcomm | SC7180, SC7280, SC8280XP, SDM845, SM8150, SM8250, SM8350, SM8450, SM8550, SM8650, QCS6490, QCS8300, QCS9100, X1E80100, X1P42100, Glymur, Eliza, Nord, Shikra, SM4450, SM6115/SM4250, SM6150/QCS615, QCM2290, SDM630/636/660, SAR2130P, SDX75, QDU1000/QRU1000, QCS404, MSM8916, MSM8939, MSM8996, MSM8998, IPQ5018, IPQ5210, IPQ5332, IPQ5424, IPQ6018, IPQ8074, IPQ9574, IPQ9650 | GCC, TLMM, RPM / RPMh power domains |
| TI | AM62x, AM62A, AM62D, AM62L, AM62P, AM64x, AM65x, J7200, J721E, J721S2/AM68, J722S/AM67, J742S2, J784S4/AM69 | common rules |
| MediaTek | MT2712, MT6755, MT6779, MT6795, MT6797, MT7622, MT7981B, MT7986, MT7988A, MT8167, MT8173, MT8183, MT8186, MT8188 (Genio 510/700), MT8192, MT8195 (Genio 1200), MT8365, MT8516 | common rules |
| NVIDIA | Tegra132, Tegra186, Tegra194, Tegra210, Tegra234, Tegra264 | common rules |
| Broadcom | BCM2711, BCM2712, BCM2837 (Raspberry Pi 2 to 5) | common rules |
| CIX | Sky1 | common rules |
| NXP | Layerscape LS1012A, LS1028A, LS1043A, LS1046A, LS1088A, LS2080A, LS2088A/LS2081A, LX2160A; S32G2, S32G3, S32N79, S32V234 | common rules |
| Generic | any ARM/ARM64 | GIC, GPIO, DMA, PWM, IRQ rules |

Every mainline board with one of these SoCs is checked in the tests, from source and
compiled.  "Common rules" are those that need no vendor pack: supplies, power domains, pads
and I2C addresses used twice, register addresses, thermal zones, IOMMUs, GPIO numbers.

`--soc` also accepts `sun55i-a733` and `meson-sc2`, for which mainline has no board and
the data is unverified.

A new SoC needs a data file and, if its vendor has one, an entry in the rule pack.
`socc bootstrap` writes a stub of the file from a mainline `.dtsi`; see
[docs/development.md](docs/development.md#adding-a-new-soc).

---

## CI / CD integration

Drop socc into any pipeline:

```yaml
# GitHub Actions
- name: Check DTS consistency
  run: |
    pip install soc-consistency
    socc check board.dts --soc rk3588 --min-severity error --format sarif -o socc.sarif
```

`socc check` exits **0** on success, **3** when errors are present. By default, warnings do **not**
produce a non-zero exit — your pipeline won't fail just because a vendor BSP has
pre-existing style warnings.

Use `--strict` when you want warnings to block CI too:

```yaml
# GitHub Actions — strict mode
- name: Check DTS consistency
  run: |
    pip install soc-consistency
    socc check board.dts --soc rk3588 --strict --format sarif -o socc.sarif
```

| Exit code | Meaning (default) | Meaning (`--strict`) |
|-----------|-------------------|---------------------|
| `0` | Clean or warnings/info only | Clean |
| `1` | The file cannot be read, or a rule failed | The same |
| `2` | Wrong options | Warnings present, or wrong options |
| `3` | Errors present | Errors present |

A ready-made GitHub Actions workflow with [OIDC Trusted Publishing](https://docs.pypi.org/trusted-publishers/)
is included at [`.github/workflows/publish.yml`](.github/workflows/publish.yml).

---

## Use from Python

`socc.api.check_source()` checks a device tree held in memory. It runs no other program,
reads no configuration and writes no file.

```python
from pathlib import Path
from socc.api import SourceError, check_source

try:
    result = check_source(Path("board.dtb").read_bytes(), "board.dtb")
except SourceError as error:  # not a device tree, or something is missing
    print(error, error.missing_labels, error.missing_includes, error.missing_macros)
else:
    for finding in result["findings"]:
        print(finding["severity"], finding["code"], finding["message"])
```

| Parameter | Meaning |
|-----------|---------|
| `data` | Content of a `.dts` or `.dtb` file, as `bytes` |
| `filename` | Its name, for messages and to detect the SoC (default `board.dts`) |
| `soc` | A name that `--soc` accepts, or `auto` (default) |
| `include` | Function `(name, including_file, kind)` that returns `(path, text)` of an included file, or `None`; `kind` is `"` or `<`. Without it, source with `#include` is refused |
| `skip_missing` | As `--skip-missing` |

| Key of the result | Value |
|-------------------|-------|
| `findings` | List of dicts: `code`, `severity` (`error`, `warning`, `info`), `rule` (name), `message`, `impact`, `suggestion`, `location` (node), and `file`, `line`, `source` (text of the line), which are `None` if unknown |
| `summary` | Number of findings per severity |
| `failed_rules` | Codes of rules that crashed; if there are any, the result is incomplete |
| `soc`, `tested` | The SoC (`unknown` if not detected), and whether socc was tested on its mainline boards |
| `note` | What the check left out, as text for the user; often empty |
| `incomplete`, `missing_labels`, `missing_includes`, `missing_macros` | With `skip_missing`: whether something is missing, and the names |
| `missing` | The same as a list of dicts: `kind` (`include`, `block`, `reference`, `macro`), `name`, `file`, `line` |
| `vendor_tree`, `vendor_blocks` | Whether the tree is written for a vendor kernel, and the compatible strings that show it |
| `overlay` | Whether it is an overlay |
| `compatible`, `nodes` | `compatible` of the root node, and the number of nodes |
| `rules` | Number of rules that ran: `common`, and `soc` for those of the vendor |
| `socc`, `file` | Version of socc, and `filename` |

---

## Changelog

| Version | Highlights |
|---------|-----------|
| **v1.7.1** | `analyze memory` / `analyze irq` no longer fail on correct boards; every command tested on mainline boards; 24 more SoCs (i.MX 8M/93/95, SM8150–SM8450, SC7280, Allwinner H5/D1, Amlogic A1–T7 …); parser matches `dtc`; `.dtb` files without `dtc`; `socc board`; `fix` never changes voltages |
| **v1.7.0** | `socc check` verified on every mainline board of the supported Rockchip, Allwinner, Amlogic, i.MX 8M Plus and Qualcomm SoCs with a data file: no errors on the 64 RK3588/RK3576 boards (was 46–91 each); SoC addresses generated from mainline Linux; new rules PD-010/011/012, PIN-203/204, BUS-404; `check --constraints`; pinmap lists the pads a board uses; exit code 1 when a rule crashes |
| **v1.6.0** | Full-codebase audit: ~65 verified bug fixes. `&label {}` override parsing, cell-expression evaluation, boolean properties; real power-tree edges from `vin-supply`; revived dead vendor rules (QC/AW/ML/PIN packs); suspend simulation actually simulates (PS/CG checks live); 64-bit `reg` handling in memmap/AMP/headers/QEMU; `check -o` / `fix -o`; ssh & HTML injection fixes |
| **v1.5.0** | NXP i.MX clock/power/GPIO rules (IMX-101/102/201/202/301/302); Allwinner IOMMU `AW-301` + Amlogic security `ML-301`; BUS/IRQ/MEM/PD-009 checks promoted to all vendors; byte-array + `/delete-*/` parsing; buildable QEMU GICv3/PL011 codegen; fix duplicate `PD-007`→`PD-009` |
| **v1.4.5** | Interactive preprocessing prompt (TTY-only); `--no-preprocess`, `-y/--yes`, `--include DIR` |
| **v1.4.4** | Preprocess bridge: unpreprocessed DTS detection + `--preprocess` flag (cpp/dtc) |
| **v1.4.3** | Stabilization: JSON/SARIF output fixed (status → stderr); IRQ-C02 false positives eliminated (PPI 7 PMU, armv8-timer PPIs 13-15, GIC-v3 4-cell format); `__version__` sync |
| **v1.4.0** | 6 new rules (DMA-001/002, PD-007, THM-004/005, CK-107); `generate ci`, `generate docs`, `audit sku`, `check --binding` |
| **v1.3.1** | Fix SoC YAML data not bundled in wheel; path-traversal guard; renderer message fix |
| **v1.3.0** | Behavioural simulation engine (`socc sim scenario`) — PS/CG/RS violation codes |
| **v1.2.3** | Rule MM-006 (node-name/reg mismatch); `socc-expect` annotations; `socc decompile` |
| **v1.2.2** | `--strict` CI mode; `socc explain`; `smart-diff --semantic` |
| **v1.2.1** | Fix BW-101 false positive; CK-106 fixed-clock exemption |
| **v1.2.0** | Rust-style diagnostics; fuzzy SoC matching; watch mode; custom rule plugins |

Full release notes and upgrade guide: [docs/CHANGELOG.md](docs/CHANGELOG.md)

---

## Rules reference

Run `socc rules` to list all active rules.  The full reference is in
[docs/rules.md](docs/rules.md).

Quick overview by domain:

| Prefix | Domain |
|--------|--------|
| `PD-` | Power domain integrity |
| `CK-` | Clock tree consistency |
| `GP-` | GPIO pin-mux conflicts |
| `MM-` | MMIO address-map overlaps |
| `BND-` | Physical resource bounds |
| `IRQ-` | Interrupt routing |
| `DG-` | Dependency graph cycles |
| `THM-` | Thermal zone configuration |
| `BW-` | Bus bandwidth budget |
| `SEC-` | Security / TrustZone constraints |

---

## Architecture

```
socc/
├── commands/          CLI command packages (new in 1.1)
│   ├── core.py        Top-level commands: check, fix, rules, diff, …
│   ├── audit_cmds.py  socc audit  — bindings, bom, kernel, amp, …
│   ├── analyze_cmds.py socc analyze — memory, bounds, irq, deps, gc
│   ├── generate_cmds.py socc generate — qemu, headers, diagram, …
│   ├── viz_cmds.py    socc viz    — topology, pinmap, power-seq
│   ├── sim_cmds.py    socc sim    — failure, smoke, shell, live-check, …
│   ├── socdef_cmds.py socc socdef — validate, check, init
│   └── _shared.py     Shared helpers: SoC lists, registry, helpers
├── parser/            DTS → IR model (tokenizer + parser + mapper)
├── model/             Dataclasses: SoC, PowerTree, ClockTree, IRNode
├── rules/             Rule registry + vendor rule packs
│   ├── common/        GIC, GPIO, DMA, MMIO rules
│   └── rockchip/      Rockchip-specific power/clock/bus rules
├── engine/            Rule executor + violation aggregator
├── memmap.py          MMIO sweep-line overlap scanner
├── depgraph.py        Power/clock cycle detector (DFS)
├── smartdiff.py       Semantic DTS/DTB differ
├── gc.py              Zombie-node garbage collector
├── bounds.py          Physical resource bounds auditor
├── irqcheck.py        IRQ collision & routing checker
├── autofix.py         DTS patch generator
├── report.py          HTML report renderer
└── cli.py             Click group assembler + backward aliases
```

The IR model is intentionally decoupled from the parser: you can load a
SoC model from a DTS file, a YAML hardware description, or build one
programmatically for testing.

---

## Contributing

```bash
git clone https://github.com/gahingwoo/SoC-Consistency.git
cd SoC-Consistency
pip install -e ".[dev]"
pytest tests/ -q
```

Rule contributions are welcome.  Each rule is a single Python class
inheriting `BaseRule`; see [docs/development.md](docs/development.md)
for the five-minute guide.

---

## License

MIT — see [LICENSE](LICENSE).
