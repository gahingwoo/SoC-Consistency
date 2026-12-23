# Changelog

All notable changes to **soc-consistency** are documented here.
Releases follow [Semantic Versioning](https://semver.org/).

---

## [Unreleased]

### Changed

- The data is regenerated from new mainline releases once a week, not once a month, and goes to
  `main` without a pull request if all tests pass.

---

## [1.9.0] — 2026-12-23

`check` finds twice as many mistakes in a test with injected ones, and `analyze` is usable on the trees of
vendor kernels.

### Upgrade notes

- `check` can report errors on boards that passed, see the new rules below: seven of the
  1,234 mainline boards get one.
- `analyze irq`: external chips on one edge-triggered pin (IRQ-C01) are a warning, no longer
  critical, and do not change the exit code. Some boards do it on purpose, such as
  `imx8mp-hummingboard-iiot.dts`.

### Added

- Rules for mistakes that `check` never looked for, on all vendors. Of about 3,000 injected
  mistakes `check` now finds 77 %, before 39 %:
  - REF-101: an entry of `clocks`, `resets`, `*-gpios` and so on has too few or too many cells.
  - REF-102: an enabled device uses a disabled regulator, clock, reset, PHY, PWM, GPIO or the
    like. An error where Linux asks for the resource in any case, else a warning.
  - REF-103: `clock-names` and the like have more names than there are entries.
  - REF-104: `pwm-fan`, `pwm-backlight`, `adc-keys` and the like name no PWM, channel or GPIO.
  - GEN-403: a `status` that Linux does not know, such as `"enabled"`.
  - THM-006: a CPU thermal zone without trips.
- PIN-201 (one GPIO with two functions) runs for all vendors, not for Rockchip only.
- `audit matrix`, `audit overlay` and `sim trace` have `--preprocess` and `--include`, like
  the other commands that read a board.
- `autofix` also corrects `status = "on"`, `"off"`, `"true"`, `"false"`, `"yes"` and `"no"`.

### Fixed

- `audit overlay` saw no pad conflict if an overlay selects a pin group that the board itself
  does not use.
- `analyze memory` on a vendor kernel's tree leaves out overlaps with blocks that mainline does
  not have, and says how many. On 249 boards of such kernels 106 findings remain of 8,904.
- `analyze irq` does the same with lines that such blocks share: it lists them as "not judged"
  (JSON: `judged`). 7 of the 249 boards have findings, before 146.
- `~/.cache/socc` grew without limit. It now keeps the 256 entries used last.
- PIN-201 no longer reports `wireless-wlan` next to `sdio-pwrseq` in Rockchip's kernel.

---

## [1.8.0] — 2026-12-23

`check`, `analyze memory` and `analyze irq` now cover 92 more SoCs, tested on 1,234
mainline boards in all, and boards that are not in mainline can be checked too.

### Upgrade notes

- `check` can report errors on boards that passed: PIN-203, BUS-404, PD-010, PD-012,
  BND-001/002/003 and CK-101 now run for every supported SoC, and twelve rules that could
  not fire on real boards now work (AW-103, AW-203, CK-103, IMX-001, IMX-002, IMX-302,
  ML-001, NET-601, PD-008, QC-102, QC-103, QC-203).
- PIN-203 gives one finding for all pads that the same devices share, not one per pad.
- New warning GEN-402: a property uses a label or macro that nothing defines. It counts
  with `--strict`.
- On a vendor kernel's tree, or a SoC without data, rules that compare with mainline boards
  no longer apply. For a vendor tree the text, JSON, SARIF and annotations say so.
- Findings point to the last `&label { }` block of the checked file, also with
  `--preprocess`. A `socc-ignore` comment counts there and at the node.
- `audit bindings` also lists enabled nodes whose compatible strings no mainline board
  uses (JSON: `unknown`). They do not change the exit code.
- meta-socc: inherit the class in the kernel or U-Boot recipe, not in `local.conf`. The
  build now stops if the DTS does not exist.

### Fixed

- Security: a file called `@name.dts` or `-name.dts` could pass options to the C compiler
  with `--preprocess`, and so write files. Update before you check trees of others.
- Errors after `--preprocess` name the file and line of your source, not of the expanded
  text.
- Many false findings on boards of patched and vendor kernels, and advice that could break
  a board (PD-006, PWR-101, GEN-401).
- CK-106 reports devices that assign different rates to one clock, not every shared clock.
- A device tree with thousands of nodes or a long supply chain no longer takes minutes or
  hits the recursion limit, and one written in a single line no longer gives a huge report.
- `analyze irq` reads the interrupts of BCM2835 to BCM2837, and says what can go wrong when
  chips share an edge-triggered pin. `analyze memory` gives one finding, not dozens, for RAM
  that covers registers.
- `smart-diff` with a `.dtb` built with `dtc -@`: unused pin groups are no differences.
- `viz pinmap` works for i.MX 8M Plus and lists the pads of Allwinner and Qualcomm boards.
- `audit amp` gives the same report each time.
- meta-socc: the layer loads and builds socc from PyPI. No image was built with it yet.

### Added

- 92 SoCs: TI K3, MediaTek, NVIDIA Tegra, Broadcom (Raspberry Pi 2 to 5), CIX Sky1, NXP
  Layerscape and S32, and more from Allwinner, Amlogic, NXP i.MX and Qualcomm.
- `check --skip-missing` checks a board although its source tree lacks labels, files or
  macros, and says that the check is incomplete (SE-002).
- `--preprocess` and `--include` for the `audit`, `generate`, `viz`, `sim` and `socdef`
  commands that read a board, except `audit matrix`, `audit overlay` and `sim trace`.
- The headers of the kernel tree that a board is in are found without `--include`;
  otherwise `--include <linux>` is enough, also for the `.dtsi` of the SoC.
- `socc.api.check_source()`: `skip_missing`, and the keys `note`, `incomplete`, `missing*`,
  `vendor_tree` and `vendor_blocks`. It is now documented in the README.

### Changed

- Messages say what Linux does and what to check, and suggest commands that can be copied.
- docs/rules.md lists the rules whose numbers are not verified.
- The data is regenerated from new mainline releases once a month, in a pull request.

### Known limits

- On a vendor kernel's tree `analyze memory` can report many overlaps that the vendor means.
- A board for a mainline kernel much newer than socc's data can be taken for a vendor tree;
  the note then says what was left out.

---

## [1.7.1] — 2026-12-22

`analyze`, `sim`, `audit`, `generate`, `viz`, `fix` and `diff` are now tested on real
mainline boards too, as `check` was in 1.7.0. Most of them were wrong there.

### Upgrade notes

- The parser rejects what `dtc` rejects (`<-1>`, a missing comma, a duplicate node, a
  truncated file). Such files could pass before; now the command exits 1.
- `check` can report errors on boards that passed: PIN-301 also covers the SD/MMC
  controllers of Rockchip, Allwinner and Amlogic; PD-001 a regulator fed by something that
  is no regulator; PD-003, AW-003 and ML-003 a regulator that feeds itself; ML-103 and
  ML-203 work on real boards.
- `fix` and `autofix` no longer change voltages, supplies or clock rates.
- `analyze gc` exits 0 unless `--threshold` is given. `sim failure` exits 1 for an unknown
  node. `audit cross-check` also compares status, address and size, and
  `generate compliance` exits 1 if anything is shared or unknown.
- `generate headers` names macros after the DTS labels (`UART2_BASE`).
- An unknown `default_soc` in `.socc.yaml` is an error; other mistakes there give a warning.
- SARIF results name the source file; the node is the logical location.
- `sim scenario` prints OK / ERRORS instead of SAFE / UNSAFE.
- Python API: the voltage of a regulator is `None` if the device tree does not state it
  (was 3.3 V).

### Fixed

- **`analyze memory` and `analyze irq` failed on every mainline RK3588 / RK3576 board.**
  Addresses are now translated through `ranges`, and interrupt lines shared by design are
  listed with the reason. A `reg` that cannot be decoded is no longer a pass.
- `analyze gc`, `bounds` and `deps` gave false findings on mainline boards.
- `check` gives far fewer false warnings on Allwinner, Amlogic, i.MX and Qualcomm boards:
  81 on 540 mainline boards, where 1.7.0 gave 2,959 on 294 of them.
- The SoC is taken from the root `compatible`, not from the file name, and SoCs with
  similar names are told apart (H5/H3, i.MX952/i.MX95, TI AM64/Allwinner A64).
- COMP-101 suggested compatible strings that mainline does not have.
- `--preprocess` no longer turns `linux,code` into `1,code` on Linux hosts.
- `.dtb` files: values that `dtc` prints as text are read correctly, and regulators that
  share a node name are kept.
- Overlays are really applied in `audit overlay` and `sim trace`.
- The `audit`, `generate`, `sim` and `viz` commands report what the device tree says;
  invented timings, currents and default voltages are gone.
- The pre-push hook checks the pushed commits; it checked nothing before.
- Unreadable input or an output path that cannot be written is an error message, not a
  traceback. Control characters in a device tree no longer reach the terminal.

### Added

- 24 SoCs with data generated from mainline: Allwinner D1, H5; Amlogic A1, A4, A5, AXG, C3,
  GXM, S4, T7; i.MX 8M Mini, Nano, Quad, 8ULP, 93, 95; Qualcomm MSM8996, MSM8998, QCS9100,
  SC7280, SC8280XP, SM8150, SM8350, SM8450. `check` says so when a SoC is not covered.
- `socc board`: what mainline Linux describes on a board, and how your tree differs. Only
  `--update` uses the network.
- `socc.api.check_source()` checks a device tree held in memory.
- `--preprocess` and `--include` for `analyze`, `fix`, `diff`, `smart-diff` and `explain`.
- `analyze memory`: MM-007, an address outside the `ranges` of its bus.

### Changed

- The parser gives the same result as `dtc` on all mainline boards, evaluates `&&`, `||`,
  comparisons and `?:`, supports `/include/`, `/incbin/` and `/omit-if-no-ref/`, and is
  about 2.5 times as fast.
- `dtc` and a C preprocessor are no longer needed, except that `socc diff` of a `.dts` with
  a `.dtb` needs `dtc`. `check` reads a `.dtb` without `--preprocess`.
- PD-011 and similar rules compare with the mainline boards known at release time. A new
  board with a wider supply range can be reported although it is right; check the schematic.
- `dataclasses-json` is no longer a dependency.

---

## [1.7.0] — 2026-12-22

`socc check` is now tested against real boards: every mainline board of the SoCs
below, at a pinned Linux commit, from source and compiled to `.dtb`.

### Upgrade notes

- `socc check` exits 1 when a rule crashes; it used to report a pass.
- New rules can report errors on boards that passed before: PD-010, PD-011,
  PD-012, PIN-203, PIN-204, BUS-404, and BND-001/002/003, which now run in
  `check`.
- `socc viz pinmap` csv/xlsx: the column `Drive Strength mA` is now
  `Drive Strength`, because RK3588 boards give a level and not mA.
- AW-202 no longer treats Allwinner banks PC and PG as 1.8 V only. AW-202 and,
  for the non-Rockchip SoCs below, THM-001 compare with the highest value on the
  mainline boards of the SoC.

### Fixed

- **`socc check` reports no errors on the 64 mainline RK3588 / RK3576 boards**
  (previously 46 to 91 per board): DMA-002 resolves labels to nodes, power
  domains are modelled separately from supplies, BW-101 skips syscon nodes, and
  same-named DTS nodes are merged as `dtc` does.
- CRU and GPIO bank addresses of RK3588 and RK3576 are generated from mainline.
- The SoC is detected from the root `compatible` when the file name does not
  name it; such boards used to skip all vendor rules.
- SoC data lives only in `socc/data/soc`; the duplicate `data/soc` is gone.
  `socc bootstrap` writes there and no longer replaces an existing file unless
  `--output-dir` is given.
- Cached results are invalidated when rules, parser or data change.
- **False errors on the 294 mainline boards of A64, H3, H6, H616, A523/A527,
  GXBB, GXL, G12A, G12B, SM1, i.MX 8M Plus, SC7180, SDM845, SM8250 and QCS6490**:
  1,730 errors before, 103 now. Those 103 are inconsistencies in the mainline
  sources, mostly unit addresses that differ from `reg`.
- Addresses, compatibles, GPIO banks and CPU types of these SoCs are generated
  from mainline; many were wrong. A733 and SC2 have no mainline board and are
  marked unverified.
- SM1, H64, H700, H728 and QCM6490 boards are detected correctly.
- AW-201, ML-201, IMX-301 and QC-001 report a missing controller that a similar
  name used to hide.
- `.dtb` files decompiled by dtc 1.7.0 (Ubuntu 24.04): string lists were read as
  one string, which gave false BUS-401 and PIN-301 errors and hid others.
- `socc decompile` adds its address comments again (Rockchip) and says when it has
  no data for a SoC.
- `socc viz pinmap` creates the output directory for csv and xlsx.
- False warnings on mainline Rockchip boards: DMA-001, SEC-201, SEC-202, CK-107,
  PD-005, PD-007, PWR-101, PWR-102, GEN-401, CK-104, PD-006, MM-006 and PIN-301
  judge what the device tree says instead of names. The 64 RK3588 / RK3576
  boards went from about 5,300 warnings to 26, all PWR-101 for switchable rails
  that are kept always-on.
- Rules that never fired now work: THM-004, CK-101, CK-105, BUS-401, MEM-301 and
  IRQ-501 read the device tree; SEC-201 no longer crashes on `memory-region`.
- `socc check` exits 1 when a rule crashes instead of reporting a pass.
- RK3328 GPIO bank addresses were wrong; the addresses of all other supported
  Rockchip SoCs are generated too.

### Added

- `socc check --constraints YAML` supplies limits to PD-002, PD-004, CK-103,
  PIN-202, BUS-40x, MEM-30x and IRQ-50x.
- `socc viz pinmap board.dts` lists the pads a Rockchip board uses, with function,
  pull, drive strength and user. The page says that ball positions are unverified.
- PIN-204 (pad does not exist); BND-001 covers GPIO interrupts and `gpio-hog`.
- Rockchip rules run for PX30, RK3326, RK3368 and RK3562.
- PD-010 (power domain not found), PD-011 (CPU/GPU/NPU supply differs from all
  mainline boards), PD-012 (minimum above maximum voltage), PIN-203 (pad
  conflict), BUS-404 (duplicate I2C address); BND-001/002/003 run in `check`.

### Changed

- **`meta-socc` Yocto layer: BitBake 6.0 (Yocto 6.0 *wrynose*) compatibility.**
  `LAYERSERIES_COMPAT` in `meta-socc/conf/layer.conf` now covers
  `mickledore nanbield scarthgap styhead walnascar whinlatter wrynose`
  (Yocto 4.2 → 6.0), so the layer passes BitBake's compatibility gate on
  the `yocto-6.0.1` release instead of being rejected as "layer not
  compatible". No other changes were needed: the `socc.bbclass` gate and the
  recipe use only stable BitBake core APIs (`d.getVar`, `bb.utils.which`,
  `bb.warn`/`bb.note`/`bb.fatal`, `addtask`), which are unchanged in 6.0.
  socc itself is pure Python and does not depend on BitBake, so the tool is
  unaffected.

---

## [1.6.0] — 2026-07-03

A full-codebase audit release: ~65 verified bugs fixed across the parser,
analysis engines, rule packs, simulation engine, CLI, and generators.

### Added

- **Root-level `&label { ... };` override nodes are now parsed** — the
  standard form in board DTS files and overlay sources.  Overrides are merged
  into their labelled target (properties, children, and `/delete-*/`
  directives applied); unresolved overrides are kept for the overlay merger.
- **Parenthesized arithmetic in cell values** — `<(-40000)>`, `<(1 << 2)>`
  and friends now evaluate to integers instead of raising `SyntaxError`.
- **Boolean (valueless) properties** — `regulator-always-on;`,
  `interrupt-controller;` etc. now parse as `True` and are visible to rules.
- **`Regulator.always_on` / `Regulator.boot_on`** model fields, populated
  from DTS; `vin-supply` phandles now build real `parent` links and power-tree
  edges (FMEA blast radius, shell cascades, and PD/PS checks see a real tree).
- **`IRNode.parent` / `IRNode.children` / real hierarchical `path` /
  `source_line`** populated by the mapper; same-named nodes under different
  parents no longer overwrite each other.
- **`socc check -o FILE` and `socc fix -o FILE`** — write the report / a
  unified-diff patch to a file, as the README always documented.

### Fixed

- **Parser**: unclosed `<` arrays no longer hang the process; `/omit-if-no-ref/`
  is no longer misapplied as a delete directive; `/include/` no longer
  swallows the following node; files ending in `/` or `0` no longer crash;
  comma-separated phandle lists tokenize correctly.
- **Rules**: the entire Qualcomm pack crashed or matched nothing (QC-001/002/
  101/102/201/203); AW-002/AW-101/102/103, ML-101/102/103/202/203/301,
  PIN-201/202 were dead (reading attributes that never existed) — all now
  fire on violating input and stay quiet on correct input.  IMX-002 and
  PD-007 no longer report guaranteed false errors from default sequence
  order; COMP-101 self-referential "replace X with X" entries removed;
  PIN-301 treats absent `status` as enabled per the DT spec and skips bus
  slaves whose pinctrl lives on the parent controller.  Rule exceptions go
  to stderr (JSON/SARIF stdout stays machine-parseable); the registry now
  rejects cross-bucket (common vs vendor) rule-code collisions.
- **Analysis engines**: memmap handles multi-entry and 64-bit (2+2 cell)
  `reg` (no more crashes or phantom 4 GB regions); zero-size regions no
  longer report false containment; smart-diff no longer crashes on
  multi-cell changes and sees continuation lines / second entries; IRQ
  checks resolve `interrupt-parent = <&gic>` correctly and key collisions
  per interrupt domain; bounds checks every `*-gpios`/`dmas`/`pwms` entry,
  not just the first; `gc` no longer resolves `&gpio1` to `gpio10@...`;
  deep dependency graphs no longer hit the recursion limit.
- **Simulation**: suspend/runtime-pm scenarios actually simulate — PS-002/
  CG-001/CG-002 were dead code (every DTS reported SAFE); AMP audits no
  longer flood false AMP-001/AMP-004 (interrupt triples and 64-bit `reg`
  parsed correctly); RS-001 provider readiness derived from the model
  instead of a hardcoded list; FMEA reports NOT_FOUND for unknown nodes
  instead of "SAFE".
- **CLI**: `generate report` no longer crashes; `diff --ci` enforces strict
  exit codes; the violation cache keys on `--netlist`/`--preprocess`/
  `--include` and the socc version (no more cross-option poisoning);
  `--since` includes uncommitted changes; `install-hook` works in git
  worktrees; missing-file arguments produce clean usage errors instead of
  tracebacks; `--strict` with info-only findings exits 0 per the documented
  contract; `-o` files no longer contain ANSI color codes.
- **Generators / audits**: QEMU launch scripts are no longer truncated by
  mid-continuation comments; bring-up test scripts no longer abort under
  `set -u` exactly when a device is present; C headers emit correct 64-bit
  base addresses; HTML reports escape DTS-derived content (script-injection
  fix); ssh/scp targets are validated (`-oProxyCommand=` injection fix);
  BOM audits survive short rows, cp1252 encodings, and `40h`-style hex;
  compliance reports no longer render compatibles character-by-character;
  SKU audits detect order-significant property changes.

---

## [1.5.0] — 2026-06-14

### Added

- **NXP i.MX rule coverage tripled.** New clock, power, and GPIO/pinmux rule
  sets bring the i.MX family to parity with the other vendors:
  - `IMX-101` CCM clock controller missing
  - `IMX-102` 24 MHz reference oscillator missing
  - `IMX-201` companion PMIC (PCA9450 / BD718x7) missing
  - `IMX-202` VDD_ARM / VDD_SOC core rail missing
  - `IMX-301` IOMUXC pin controller missing
  - `IMX-302` GPIO pin index out of range (banks are 32 lines wide)

- **Bus / interrupt / memory checks now apply to every vendor.** The
  constraint-driven `BUS-4xx`, `IRQ-5xx`, and `MEM-3xx` rules — previously
  registered only for Rockchip — moved to the **common** rule set, so
  Allwinner, Amlogic, Qualcomm, NXP, and any future vendor inherit them with
  no duplication.

- **`PD-009` (power-domains / power-domain-names mismatch) promoted to common.**
  The genpd list-length check is vendor-agnostic; it now runs for every SoC
  instead of Rockchip only.

- **Allwinner IOMMU rule `AW-301`** — flags two masters bound to the same
  `<&iommu ID>` cell (a copy-paste collision that silently shares one
  translation context and defeats IOMMU isolation).  Complements the common
  `DMA-001` presence check rather than duplicating it.

- **Amlogic security rule `ML-301`** — flags an eFuse (or other SMC-backed
  peripheral) present without an `amlogic,meson-*-sm` Secure Monitor node, which
  leaves the driver with no firmware interface to probe against.

- **Device-tree byte arrays are now parsed.** Property values written as raw
  byte strings (`mac-address = [00 11 22 ff]`, `local-mac-address = [aabbcc]`)
  previously raised `SyntaxError`; the tokenizer now understands `[ … ]` and
  decodes them to integer lists.

- **`/delete-node/` and `/delete-property/` directives are recognised.** The
  parser records them (`deleted_nodes` / `deleted_properties`) and applies
  same-scope deletes instead of silently mis-skipping the following tokens.

- **`socc generate qemu` emits a buildable machine.** The generated C machine
  file now creates the CPUs, instantiates a GICv3 (with per-CPU IRQ/FIQ and
  timer-PPI wiring), and a PL011 UART routed to its GIC SPI line — replacing
  the previous `/* TODO */` stubs.

### Fixed

- **Duplicate rule code `PD-007`.** Two unrelated rules shared the code:
  the common *IO-before-Core sequencing* check and a Rockchip
  *power-domain-names count mismatch* check. The latter is renamed to
  **`PD-009`** (and moved to the common rule set, see above) so each code maps
  to exactly one rule (fixes ambiguous `socc explain PD-007` and duplicated
  findings on Rockchip targets).

### Changed

- **Shared DMA-master / IOMMU classifiers.** `iommu_rules` and `sec_rules`
  previously carried near-duplicate, drifting copies of the DMA-master and
  IOMMU-controller token sets. They now share
  `socc/rules/common/_classifiers.py`, so a newly recognised DMA-capable IP
  block is picked up by both the isolation and secure-memory rules at once.

---

## [1.4.5] — 2026-05-20

### Added

- **Interactive preprocessing prompt (TTY only).** When socc detects an
  unpreprocessed DTS and is running in an interactive terminal, it now asks:
  ```
  board.dts appears to require preprocessing.
  Run preprocessor now? [y/N]
  ```
  Default is **N** (safe).  In CI / non-interactive environments the tool
  still fails immediately with the full diagnostic — no prompt, fully
  deterministic behaviour preserved.

- **`--no-preprocess`** — Explicitly disables all prompting and preprocessing;
  fails on unpreprocessed or binary input.  Use in scripts to lock down
  behaviour.

- **`-y` / `--yes`** — Assumes *yes* to the preprocessing prompt without
  requiring an interactive terminal.  Intended for trusted scripts that know
  the input needs preprocessing but don't want an interactive session.

- **`--include DIR`** (repeatable) — Passes extra `-I<DIR>` flags to `cpp`
  during preprocessing.  Essential when the DTS references kernel dt-bindings
  headers:
  ```
  socc check board.dts --preprocess --include /linux/include
  ```

### Behaviour matrix

| Situation | `--preprocess` | `--no-preprocess` | `-y` / `--yes` | Result |
|---|---|---|---|---|
| Clean DTS | — | — | — | Parse normally |
| Raw DTS, TTY | — | — | — | Prompt `[y/N]` |
| Raw DTS, CI | — | — | — | Fail + hint |
| Raw DTS | ✓ | — | — | Preprocess silently |
| Raw DTS | — | ✓ | — | Fail immediately |
| Raw DTS, CI | — | — | ✓ | Preprocess silently |

---

## [1.4.4] — 2026-05-20

### Added

- **Unpreprocessed DTS detection (always-on).** If a DTS file contains CPP
  directives (`#include`, `#define`, `#ifdef`, …), DTS `/include/` syntax, or
  unexpanded dt-bindings macros (`IRQ_TYPE_LEVEL_HIGH`, `GPIO_ACTIVE_HIGH`, …),
  socc now immediately prints a clear diagnostic instead of silently
  mis-parsing the file:
  ```
  This DTS appears unpreprocessed in 'board.dts' — found #include directive at line 1.
  Run with --preprocess to let socc invoke cpp automatically, or preprocess manually:
    cpp -x assembler-with-cpp -P board.dts > preprocessed.dts
    socc check preprocessed.dts
  ```
  Detection is comment-aware; CPP tokens inside `/* */` or `//` comments are
  never flagged.

- **`--preprocess` flag for `socc check`.** Passes the input through an
  external tool before parsing — no manual preprocessing step required:
  - `.dtb` binary → decompiled via `dtc -I dtb -O dts`
  - `.dts` / `.dtsi` → expanded via `cpp -x assembler-with-cpp -P`
  If the required tool is absent a clear install hint is shown.
  `--preprocess` also bypasses the parse cache so the result is always fresh.

- **`socc/preprocess.py`** — new public module exposing `detect_unpreprocessed`,
  `preprocess_file`, `is_dtb`, and `UnpreprocessedDTSError` for programmatic use.

---

## [1.4.3] — 2026-05-20

### Fixed

- **JSON/SARIF output corruption.** Status messages (`Loading device tree`,
  `[cache] …`) were written to stdout, prepending non-JSON text before the
  report and making `--format json` / `--format sarif` unparseable by downstream
  tools (e.g. `jq`, CI SARIF parsers).  Status messages now always go to stderr.
  *(socc/commands/_shared.py)*

- **IRQ-C02 false positive — ARM PMU (PPI 7).** `pmu-a55` / `pmu-a76` nodes
  were incorrectly flagged as using a reserved PPI.  PPI 7 is the architecturally
  assigned PMU interrupt and is perfectly valid for performance-counter drivers.
  *(socc/irqcheck.py — `_RESERVED_PPI`)*

- **IRQ-C02 false positive — ARM architectural timer (PPIs 13/14/15).**
  `arm,armv8-timer` nodes were flagged; PPIs 13–15 are the correct ARM
  architectural timer lines by specification.  These nodes are now exempted from
  the reserved-PPI check.
  *(socc/irqcheck.py — IRQ-C02 stage)*

- **IRQ-C02 false positive — 4-cell GIC interrupt format (GIC-v3 / SMMU).**
  `arm,smmu-v3` and other GIC-v3 peripherals encode interrupts as 4-cell tuples
  `<type  number  flags  affinity>`.  The parser consumed them as 3-cell triplets,
  misaligning subsequent entries and generating phantom IRQ collisions.  The
  parser now auto-detects stride-4 when the array length is a multiple of 4 but
  not 3.
  *(socc/irqcheck.py — `_parse_interrupts`)*

- **`__version__` mismatch.** `socc/__init__.py` reported `1.4.1` while
  `pyproject.toml` declared `1.4.2`; `socc --version` showed the wrong string.
  Both files now agree on `1.4.3`.

---

## [1.4.2] — 2026-05-20

### Fixed

- **Credibility — CK-107 suggestion text.**
  Suggestion messages no longer contain fabricated clock IDs (`CLK_USB3`) or
  hardcoded rates (`500000000`) that are irrelevant to HDMI, DSI, or PCIe
  devices. Both suggestion variants now say "manual review required" and direct
  the user to the SoC TRM and upstream kernel DTS.

- **False positives — DMA-001 / SEC-201 DMA master detection.**
  Replaced the broad substring token set with a strict allowlist of IP blocks
  that perform DMA directly (GPU, video codecs, ISP, NPU, USB host, PCIe,
  GMAC/STMMAC). Removed `"hdmi"`, `"i2s"`, `"spdif"`, `"dma"`, `"pl330"`,
  `"axi-dmac"`, `"display"`, `"drm"` — all of which caused false positives.
  Added exclusions for:
  - `grf` / `syscon` compatibles (config register banks, not DMA devices)
  - `-connector` compatibles (connector stubs)
  - `pl330` / `axi-dmac` compatibles (DMA engine controllers, not clients)
  - devices with a `dmas` property (they use the DMA engine; IOMMU belongs
    to the engine, not the client)

  Result: DMA-001 violations reduced from 26 → 9 (all true positives: GPU ×1,
  USB ×4, AV1-VPU ×1, PCIe ×2, GMAC ×1).

- **False positives — PD-006 `OrphanedRegulator` / power-domain sub-nodes.**
  `power-domain@N` sub-nodes on RK3588 have `#power-domain-cells = <0x00>`
  (they accept no specifier; they ARE domains, not providers). The mapper now
  only registers a node as a power-domain provider when
  `#power-domain-cells >= 1`. Previously the presence check caused all 28
  sub-nodes to be registered as providers, generating 26 spurious PD-006
  violations.

### Added

- **`tests/test_regression_fp.py`** — focused regression test file (14 tests)
  locking down the most credibility-critical false-positive fixes:
  DMA-001 exclusions (GRF, I2S/SPDIF, pl330, connectors), CK-107 token safety
  (fusb302, usbdpphy, -phy suffix), CK-107 suggestion quality, CK-106
  provider:spec skipping, PD-006 power-domain@N exclusion, PD-007 severity.

---

## [1.4.1] — 2026-05-20

### Fixed

- **False positives — MM-006 `RegisterAddressNodeNameMismatch`.**
  Rewrote `_all_addrs_from_reg()` to correctly handle multi-region `reg` arrays
  and 2-cell `<addr size>` forms. Previously, `usb2phy@0`, `codec-sram@0`,
  `video-codec@fdc38000`, and both `pcie@fe180000`/`fe190000` were flagged as
  mismatches; all were false positives caused by only reading the first region
  and misinterpreting 2-cell arrays as 64-bit hi/lo pairs.

- **False positives — CK-106 `ClockSourceContention`.**
  CRU/SCMI/CCF-managed clocks stored in `provider:spec` format are now skipped.
  Linux CCF handles multi-consumer sharing via reference counting; flagging 4
  USB controllers sharing the same CRU output as "contention" was incorrect.

- **False positives — CK-107 `AssignedClockRatesMissing`.**
  Removed `"usb3"` token (matched `fusb302` USB-PD chip via substring `"usb3"`
  in `"fusb302"`) and `"dp"` token (matched `csidphy-grf`, `usbdpphy-grf`,
  `hdptxphy-grf` syscon nodes and `csi-dphy`/`hdptx-phy` PHY nodes).
  Added explicit exclusions for `syscon`, `-connector`, and `-phy` compatibles.

- **False positives — CK-104 `ClockProviderOrphaned`.**
  Added `_link_device_clocks()` pass in `DTSMapper.map()` to populate
  `ClockProvider.outputs` from `device_clocks`. Providers such as the SCMI
  `protocol@14` clock controller were incorrectly flagged as orphaned even
  though many devices consumed their clocks.

- **False positives — PD-006 `OrphanedRegulator`.**
  Power-domain controller detection now requires `#power-domain-cells` in the
  node's properties rather than matching by name pattern. Previously all 28
  `power-domain@N` sub-nodes of the RK3588 power controller were incorrectly
  registered as standalone regulators and immediately flagged as orphaned.
  `regulator-state-*` sub-nodes (operating-mode descriptors) are also excluded.

- **False positives — DMA-001 / SEC-201.**
  `display-subsystem` virtual bus aggregator nodes are now excluded from DMA
  master checks; they are not DMA devices themselves.

- **Severity — PD-007 `IOBeforeCoreSequence` downgraded to `warning`.**
  PMIC sub-regulators powered directly from VIN do not declare an explicit DTS
  parent — this is the normal PMIC pattern. Raising these to `error` produced
  noise on every PMIC-based board.

- **Polish — SARIF output `your-org` placeholder URLs replaced.**
  `helpUri` and `informationUri` now point to
  `https://github.com/gahingwoo/SoC-Consistency`.

- **Polish — SARIF `version` field was hardcoded `"0.2.0"`.**
  Now reads from `socc.__version__` dynamically.

---

## [1.4.0] — 2026-05-20

### New Rules

- **DMA-001 `MissingIommuBinding`** — Detects DMA-capable devices (GPU, USB3, PCIe, VPU, GMAC …)
  that lack an `iommus` property when an IOMMU controller is present. Silent DMA without
  memory isolation is a common security hole on RK3588/i.MX8MP boards.
- **DMA-002 `IommuPhandelUndefined`** — Catches dangling `iommus = <&label>` references
  that do not resolve to any known IOMMU/SMMU controller node.
- **PD-007 `PowerDomainNamesMismatch`** — Flags devices where the number of entries in
  `power-domains` and `power-domain-names` disagrees. `of_pm_find_power_domain_dev()`
  silently returns NULL for unmatched entries, causing probe failure (ENODEV).
- **THM-004 `MissingThermalSensor`** — Thermal zone without a `thermal-sensors` binding;
  the kernel thermal driver cannot read temperature and the zone is inactive.
- **THM-005 `MissingCoolingDevice`** — Passive thermal zone with no `cooling-maps` entry;
  frequency scaling is never triggered and the zone reaches critical temp with no
  intermediate cooling step.
- **CK-107 `AssignedClockRatesMissing`** — USB3, PCIe, MIPI-DSI, HDMI, and other
  rate-critical devices that have `assigned-clocks` but are missing `assigned-clock-rates`
  will boot at the wrong frequency, causing silent malfunction.

### New Commands

- **`socc generate ci`** — Writes ready-to-use GitHub Actions (`.github/workflows/socc-check.yml`)
  or GitLab CI (`.gitlab-ci.yml`) configuration that gates every DTS PR through `socc check`.
  Options: `--platform github|gitlab|both`, `--strict`, `--soc`, `--dts-glob`.
- **`socc generate docs`** — Generates a structured Markdown or HTML peripheral inventory
  from a DTS file — base addresses, clocks, voltage rails, IRQs, GPIO assignments — for
  sharing with hardware teams. Options: `--format markdown|html`.
- **`socc audit sku`** — Multi-SKU DTS comparison: loads two or more board-variant DTS files,
  reports conflicting property values and nodes present in some SKUs but absent in others.
  Exits non-zero if any divergences are found. Options: `--format table|json`.
- **`socc check --binding`** — Invokes `dt-validate` (dtschema) if installed and appends its
  findings after socc's own violations, giving a combined socc + upstream binding audit in a
  single command.

---

## [1.3.1] — 2026-05-19

### Fixed

- **Critical — SoC YAML data not bundled in wheel distribution.**
  All 26 SoC constraint YAML files are now copied into `socc/data/soc/` and
  included via `package-data`.  Previously, `pyproject.toml` referenced a
  non-existent Python package named `data`, causing setuptools to silently
  omit every `.yaml` file from the wheel.  Users who installed from PyPI
  received an empty constraint set for all simulation runs.

- **Security — Path traversal in `find_soc_yaml()` and `_load_bga_data()`.**
  Both functions now validate the `soc_name` / `soc_lower` argument against
  `^[a-zA-Z0-9][a-zA-Z0-9_\-]*$` before constructing file paths, preventing
  a malicious `--soc ../../etc/passwd`-style argument from traversing outside
  the data directory (OWASP A01).

- **Data path resolution for installed packages.**
  `find_soc_yaml()` and `pinmap._load_bga_data()` now check the
  package-internal `socc/data/soc/` tree first (works for `pip install`),
  then fall back to the project-root `data/soc/` tree (works for editable /
  development installs).  The previous implementation only checked the project
  root, so wheel installs always fell back to an empty constraint set.

- **Renderer — misleading "No violations" message.**
  `render_text()` previously printed `"No {min_severity}-level violations
  found."` even though the severity filter is inclusive (e.g.
  `min_severity=warning` also includes errors).  Changed to the unambiguous
  `"No violations found."`.

### Notes

- The PS-003 check in `PowerStateMachine.simulate_boot()` is now documented
  with a clarifying comment: because `_topo_order()` always processes parent
  regulators before children, the check is unreachable in a well-formed power
  tree traversal.  It remains in place as a guard for callers that manipulate
  `states` externally before calling `simulate_boot()`.

---

## [1.3.0] — 2026-05-19

### Added — Behavioural simulation (`socc sim scenario`)

v1.3.0 introduces a full behavioural simulation engine that models the three
state machines a Linux kernel runs at every boot, suspend, and resume cycle:
**power rail sequencing**, **clock gate/ungate cascades**, and **reset
deassertion ordering**.

Static rules can only see what the DTS _says_. The simulation asks what
actually _happens_ at runtime.

```bash
socc sim scenario board.dts --soc rk3588
socc sim scenario board.dts --soc rk3588 --scenario suspend --timeline
socc sim scenario board.dts --soc rk3588 --format json
socc sim scenario --demo --scenario all
```

#### Scenarios

| Scenario | Description |
|----------|-------------|
| `boot` | Power-on and full device probe sequence |
| `suspend` | Linux PM suspend (s2idle / deep) |
| `resume` | Resume from suspend back to active |
| `runtime_pm` | Runtime PM autosuspend + wake cycle |
| `all` | Run all four in sequence (default) |

#### Violation codes

| Code | Severity | Scenario | Description |
|------|----------|----------|-------------|
| `PS-001` | warning | boot | Supply does not meet required stability window before consumer probes |
| `PS-002` | error | suspend | Supply disabled before consumer finishes suspend callback |
| `PS-003` | error | boot / resume | Child regulator enabled before parent is fully stable |
| `CG-001` | error | suspend | Clock gated while consumer device still active |
| `CG-002` | error | suspend | Parent clock disabled while child clock has active consumers |
| `RS-001` | error | boot | Device reset deasserted before required clock provider is ready |
| `RS-002` | warning | boot | Device missing required `resets` property |

#### Constraint-driven tuning

Timing requirements and ordering rules are read from the SoC YAML file
(`simulation_constraints` section).  The shipped rk3588 constraints cover
`power_sequencing`, `clock_gating`, `reset_dependencies`, and
`required_resets_patterns`.  Any custom SoC YAML can include the same section.

---

## [1.2.3] — 2026-05-18

### Added

#### Rule MM-006 — Register Address / Node-Name Mismatch

Catches copy-paste errors where the `@hex` suffix in a node name disagrees
with the first value of the `reg` property.  `dtc` compiles such files
without warnings; the kernel maps the driver to the wrong MMIO window.

```dts
/* BAD */
i2c@fe2b0000 { reg = <0xfe2c0000 0x1000>; /* MM-006 */ };
```

Both 32-bit and 64-bit cell pairs are handled.

#### Deliberate-violation annotations — `socc-expect`

Complements the existing `socc-ignore`.  An expected violation that does not
fire produces `info[SE-001]` so stale annotations are surfaced immediately:

```dts
/* socc-expect: MM-006 -- fly-wire on board rev B */
i2c@fe2b0000 { reg = <0xfe2c0000 0x1000>; };
```

#### Binary DTB decompiler — `socc decompile`

Annotates `dtc` decompile output with human-readable peripheral names from
the SoC database.  Accepts `.dtb` or `.dts` input:

```bash
socc decompile board.dtb --soc rk3588
socc decompile board.dtb --soc rk3588 -o board_annotated.dts
```

---

## [1.2.2] — 2026-05-18

### Added

#### `socc check --strict`

By default `socc check` exits 0 for warnings (only errors produce exit 3).
`--strict` restores full granular exit-code behaviour so CI can be configured
to treat warnings as failures.

#### Offline rule lookup — `socc explain CODE`

```bash
socc explain BW-101
```

Renders with `rich` when installed, falls back to plain text.

#### `socc smart-diff --semantic`

Filters the diff output to hardware-relevant property changes only —
clock frequencies, `reg`, supply rails, interrupt lines, pin-control settings,
etc.  Node ordering, labels, phandle renumbering, and non-critical metadata
are silently dropped.

---

## [1.2.1] — 2026-05-17

### Fixed

- **BW-101** — False positive on pinctrl subnodes no longer fires.
- **CK-106** — Fixed-clock nodes are now correctly exempted from clock-tree
  consistency checks.

---

## [1.2.0] — 2026-05-17

### Added

- **Rust-style diagnostics** — violation output now includes a source-code
  snippet and caret underline pointing to the exact DTS line.
- **Fuzzy SoC name matching** — typos in `--soc` produce helpful suggestions
  (`Did you mean: rk3588, rk3588s, rk3576?`).
- **Granular exit codes** — `socc check` and `socc diff` return 0 / 1 / 2 / 3
  for clean / info / warning / error respectively.
- **Subsystem breakdown** — summary line includes per-domain violation counts.
- **Watch mode** (`--watch`) — re-runs on file change.
- **GitHub Actions annotations** (`--format annotations`).
- **`socc diff --ci`** — exits non-zero on any regression.
- **Parse cache** in `~/.cache/socc/`.
- **IPython shell** — `socc sim shell` launches IPython when installed.
- **`socc bootstrap`** — generate a working SoC constraint stub from mainline
  `.dtsi` files in under two seconds.
- **`socc viz pinmap --format xlsx`** — Excel / CSV pin-assignment matrix
  (requires `openpyxl`, `pip install socc[xlsx]`).
- **Inline `socc-ignore` suppression comments** in DTS source.
- **`.socc_ignore` project-level exclusion file**.
- **Result cache** — skips rule engine when DTS content is unchanged.
- **Custom rule plugin directory** (`--rules-dir`).
- **`socc check --since REF`** — git-aware incremental check.
- **`socc install-hook`** — one-command git pre-commit integration.

---

## Upgrading from pre-1.1

All flat command names continue to work as hidden aliases.

| Pre-1.1 command | 1.1+ equivalent |
|-----------------|----------------|
| `socc gc` | `socc analyze gc` |
| `socc check-memory` | `socc analyze memory` |
| `socc check-bounds` | `socc analyze bounds` |
| `socc check-irq` | `socc analyze irq` |
| `socc check-deps` | `socc analyze deps` |
| `socc audit` | `socc audit bindings` |
| `socc audit-bom` | `socc audit bom` |
| `socc amp-audit` | `socc audit amp` |
| `socc cross-check` | `socc audit cross-check` |
| `socc generate-qemu` | `socc generate qemu` |
| `socc generate-diagram` | `socc generate diagram` |
| `socc export-headers` | `socc generate headers` |
| `socc topology` | `socc viz topology` |
| `socc pinmap` | `socc viz pinmap` |
| `socc power-seq` | `socc viz power-seq` |
| `socc shell` | `socc sim shell` |
| `socc live-check` | `socc sim live-check` |
| `socc simulate-smoke` | `socc sim smoke` |
| `socc simulate failure NODE DTS` | `socc sim failure NODE DTS` |
| `socc migrate` | `socc sim migrate` |
| `socc validate-socdef` | `socc socdef validate` |
| `socc check-socdef` | `socc socdef check` |
