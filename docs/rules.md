# Rules Reference

socc ships two categories of rules:

- **Registry rules** — loaded through the rule registry and run by `socc check`.
  These perform cross-domain constraint checking against the full SoC model.
- **Diagnostic module rules** — run by dedicated subcommands (`check-memory`,
  `check-deps`, `check-bounds`, `check-irq`).  Each module uses a focused
  algorithm (sweep-line, DFS, etc.) rather than the generic rule framework.

Run `socc rules` to list all active registry rules with their current
descriptions.

### Boards that are not in mainline

Several rules compare a board with the mainline boards of its SoC.  A vendor kernel
(BSP) has its own `.dtsi`, bindings and drivers, so there the comparison says nothing.
socc recognises such a tree by at least four SoC blocks of the SoC's vendor whose
compatible strings no mainline board uses (`socc/rules/_vendor_tree.py`); chips on I2C, SPI,
SPMI and MDIO do not count.  A mainline kernel much newer than the one socc was built from
looks the same.  In such a tree

- COMP-101, SEC-202 and GEN-401 do not apply, nor do PD-005 on Rockchip, ML-002 on
  Amlogic, AW-301 on Allwinner, and DMA-001, PIN-201 and SEC-201 on all but Rockchip;
- PIN-301, THM-002 and THM-005 compare the board with itself: is every other bus of
  this kind given pins, does any zone have a critical trip or a cooling device;
- PD-011 and AW-202 report a supply only if its whole range is outside that of mainline,
  THM-001 has a higher limit, BUS-404 on Rockchip accepts two chips at one address if
  no other device depends on either, and PIN-201 (on Rockchip) and PIN-203 accept parts of which one is fitted
  (two touch controllers on one bus with the same interrupt and reset line).

`socc check` says so in a note, which is part of the JSON, SARIF and annotations reports and of
a report written with `-o`; `socc.api` returns it as `note`.  A SoC without data is treated in
the same way by SEC-202, PIN-301, THM-002, THM-005, DMA-001 and SEC-201.

`socc check --skip-missing` reads a board whose tree lacks labels, files or macros.  Its
report begins with SE-002, which lists them.

---

## Quick Reference — Registry Rules

| Code       | Sev | Subsystem   | Description                                               |
|------------|-----|-------------|-----------------------------------------------------------|
| PD-001     | E   | Power       | `*-supply` references a regulator that does not exist     |
| PD-010     | E   | Power       | `power-domains` references a domain that does not exist   |
| PD-011     | E   | Power       | CPU/GPU/NPU supply differs from all mainline boards       |
| PD-012     | E   | Power       | Regulator minimum voltage above its maximum               |
| PD-002     | E   | Power       | Regulator not listed in the `--constraints` file          |
| PD-003     | E   | Power       | Circular dependency in regulator supply chain             |
| PD-004     | W   | Power       | <a id="pd-004"></a>Regulator output voltage outside allowed range            |
| PD-005     | W   | Power       | <a id="pd-005"></a>Regulator feeds more nodes than on any mainline board     |
| PD-006     | I   | Power       | <a id="pd-006"></a>Rail without a user that Linux switches off, or that is named after a peripheral |
| PD-007     | W   | Power       | IO rail fed by a core rail, or core rail without input    |
| PD-008     | W   | Power       | PMIC channel current over-committed                       |
| PD-009     | E   | Power       | <a id="pd-009"></a>`power-domain-names` and `power-domains` differ in length |
| CK-101     | E   | Clock       | Cycle detected in clock tree                              |
| CK-102     | W   | Clock       | <a id="ck-102"></a>Clock consumer references unknown provider                |
| CK-103     | W   | Clock       | Clock frequency outside SoC specification                 |
| CK-104     | I   | Clock       | <a id="ck-104"></a>Clock provider has no consumers                           |
| CK-105     | E   | Clock       | Clock divider value is invalid                            |
| CK-106     | W   | Clock       | Two devices assign different rates to one clock           |
| CK-107     | W   | Clock       | <a id="ck-107"></a>Device without any clock, or `assigned-clocks` without rates |
| PIN-201    | E   | GPIO        | GPIO pin claimed by more than one device                  |
| PIN-202    | E   | GPIO        | GPIO voltage domain mismatch                              |
| PIN-203    | E   | GPIO        | Pad selected by two enabled devices                       |
| PIN-204    | E   | GPIO        | Pinctrl group names a pad that does not exist (Rockchip)  |
| PIN-301    | E   | GPIO        | Bus controller enabled without `pinctrl-0` binding        |
| MEM-301    | E   | Memory      | Memory region address or size overlap                     |
| MEM-302    | W   | Memory      | <a id="mem-302"></a>Memory timing constraint violated                         |
| MEM-303    | W   | Memory      | <a id="mem-303"></a>Memory capacity allocation exceeds physical RAM           |
| MM-006     | E   | Memory      | <a id="mm-006"></a>Unit address of a node differs from its `reg`             |
| BUS-401    | E   | Bus         | <a id="bus-401"></a>Register windows of two enabled devices overlap           |
| BUS-402    | W   | Bus         | <a id="bus-402"></a>Bus clock frequency mismatch between nodes                |
| BUS-403    | W   | Bus         | <a id="bus-403"></a>Slave response timeout too high                           |
| BUS-404    | E   | Bus         | Two enabled devices share an I2C address                  |
| IRQ-501    | E   | Interrupt   | Interrupt line assigned to more than one device           |
| IRQ-502    | W   | Interrupt   | <a id="irq-502"></a>Interrupt priority inverted for critical device           |
| THM-001    | E   | Thermal     | On-die trip above every mainline board, or at Tj_MAX      |
| THM-002    | E   | Thermal     | On-die thermal zone has no `critical` trip point          |
| THM-003    | W   | Thermal     | Passive zone not polled, sensor has no interrupt          |
| THM-004    | E   | Thermal     | <a id="thm-004"></a>Thermal zone without `thermal-sensors`                    |
| BW-101     | W   | Bandwidth   | <a id="bw-101"></a>Sum of high-BW peripheral budgets saturates DDR           |
| BW-102     | I   | Bandwidth   | <a id="bw-102"></a>No node for DRAM frequency or bus priorities              |
| SEC-201    | E   | Security    | DMA master may access secure memory carveout              |
| SEC-202    | W   | Security    | Security block enabled that mainline reserves             |
| SEC-203    | I   | Security    | <a id="sec-203"></a>Debug/trace components enabled (one finding per board)    |
| NET-601    | E   | Netlist     | DTS pinmux assignment differs from EDA netlist            |
| NET-602    | W   | Netlist     | Netlist pin has no matching DTS pinctrl entry             |
| COMP-101   | W   | Compat      | Deprecated vendor BSP compatible string                   |
| GEN-401    | I   | General     | <a id="gen-401"></a>Device node without registers or any reference            |
| GEN-402    | W   | General     | <a id="gen-402"></a>Property uses a label or macro that nothing defines       |
| GEN-403    | E   | General     | `status` with a value that Linux does not know            |
| REF-101    | E   | References  | Entry with a cell too few or too many for its provider    |
| REF-102    | W   | References  | Enabled device uses a disabled regulator, clock, PHY, ... |
| REF-103    | W   | References  | `clock-names` and the like name an entry that is missing  |
| REF-104    | E   | References  | `pwm-fan`, `adc-keys`, ... without the PWM, channel or GPIO |
| PWR-101    | W   | Power mgmt  | `regulator-always-on` on non-critical peripheral rail     |
| PWR-102    | W   | Power mgmt  | RK8xx PMIC node missing `wakeup-source`                   |
| AW-001     | E   | Allwinner   | <a id="aw-001"></a>AXP PMIC supply missing                                   |
| AW-002     | W   | Allwinner   | AXP output or CPU supply outside its range                |
| AW-003     | E   | Allwinner   | <a id="aw-003"></a>Circular dependency in Allwinner power tree               |
| AW-101     | E   | Allwinner   | <a id="aw-101"></a>CCU clock provider missing                                |
| AW-102     | W   | Allwinner   | `assigned-clock-rates` that cannot take effect            |
| AW-103     | W   | Allwinner   | Always-on device without a clock of the R_CCU             |
| AW-201     | E   | Allwinner   | <a id="aw-201"></a>`pio` pinctrl node missing                                |
| AW-202     | E   | Allwinner   | GPIO bank supply above every mainline board               |
| AW-203     | W   | Allwinner   | Device selects pads of another function                   |
| AW-301     | E   | Allwinner   | <a id="aw-301"></a>Two devices use the same IOMMU master ID                  |
| ML-001     | E   | Amlogic     | Device in AO domain uses EE supply                        |
| ML-002     | E   | Amlogic     | <a id="ml-002"></a>`vddao` supply missing                                    |
| ML-003     | E   | Amlogic     | <a id="ml-003"></a>Circular dependency in Amlogic power tree                 |
| ML-101     | E   | Amlogic     | <a id="ml-101"></a>Peripheral missing CLKC / AO CLKC clock reference         |
| ML-102     | W   | Amlogic     | `assigned-clock-rates` that cannot take effect            |
| ML-103     | E   | Amlogic     | AO domain device references main CLKC                     |
| ML-201     | E   | Amlogic     | `periphs-pinctrl` or `aobus-pinctrl` node missing         |
| ML-202     | E   | Amlogic     | Pad supply above every mainline board                     |
| ML-203     | E   | Amlogic     | GPIOAO pin configured via `periphs-pinctrl`               |
| ML-301     | E   | Amlogic     | <a id="ml-301"></a>Secure monitor node missing, but needed by eFuse          |
| QC-001     | E   | Qualcomm    | <a id="qc-001"></a>RPMh power domain provider missing                        |
| QC-002     | W   | Qualcomm    | <a id="qc-002"></a>SPMI PMIC bus node missing                                |
| QC-003     | E   | Qualcomm    | CX / MX not offered by a power domain provider            |
| QC-101     | E   | Qualcomm    | GCC clock controller missing                              |
| QC-102     | W   | Qualcomm    | CPU or GPU OPP above every mainline board                 |
| QC-103     | W   | Qualcomm    | Remote processor without `firmware-name`                  |
| QC-201     | E   | Qualcomm    | <a id="qc-201"></a>TLMM GPIO controller missing                              |
| QC-202     | E   | Qualcomm    | TLMM supply above every mainline board                    |
| QC-203     | I   | Qualcomm    | `stdout-path` names no enabled UART, or no UART at all    |
| IMX-001    | E   | NXP i.MX   | CPU OPP above every mainline board (i.MX 8MP: 1800 MHz)   |
| IMX-002    | E   | NXP i.MX   | DRAM supply enabled before SoC core supply                |
| IMX-101    | E   | NXP i.MX   | Clock controller (CCM or SCMI) missing                    |
| IMX-102    | W   | NXP i.MX   | Reference oscillator of the clock controller missing      |
| IMX-201    | W   | NXP i.MX   | No PMIC, adjustable `cpu-supply` or SCMI power control    |
| IMX-202    | E   | NXP i.MX   | No regulator for VDD_SOC or VDD_ARM                       |
| IMX-301    | E   | NXP i.MX   | Pin controller (IOMUXC or SCMI) missing                   |
| IMX-302    | E   | NXP i.MX   | GPIO line that the bank does not have                     |
| DMA-001    | W   | IOMMU      | Device not attached to the IOMMU, unlike on mainline      |
| DMA-002    | E   | IOMMU      | <a id="dma-002"></a>`iommus` refers to an IOMMU that does not exist           |
| THM-005    | W   | Thermal    | On-die zone has a passive trip but no cooling device      |
| THM-006    | E   | Thermal    | CPU zone without trips, unlike other zones of the SoC     |
| SE-002     | W   | Suppression | <a id="se-002"></a>`--skip-missing`: labels and files that the tree lacks, so the check is incomplete |
| SE-001     | I   | Suppression | <a id="se-001"></a>A `socc-expect` comment names a finding that did not occur |

**Severity key:** E = error, W = warning, I = info

---

## Quick Reference — Diagnostic Module Rules

These rules are reported by the dedicated diagnostic subcommands.

### `socc check-memory`

| Code   | Sev | Description                                        |
|--------|-----|----------------------------------------------------|
| MM-001 | E   | Two nodes map identical MMIO windows               |
| MM-002 | E   | One MMIO region fully contains another             |
| MM-003 | E   | Two MMIO regions partially overlap                 |
| MM-004 | W   | `reg` entry has zero size                          |
| MM-005 | W   | Single mapping larger than 512 MiB                 |
| MM-007 | E   | Window outside the `ranges` of its bus             |

### `socc check-deps`

| Code    | Sev | Description                                                |
|---------|-----|------------------------------------------------------------|
| DG-CP01 | E   | Cycle detected in power supply dependency graph            |
| DG-CK01 | E   | Cycle detected in clock parent chain                       |
| DG-OP01 | E   | `*-supply` refers to a node that does not exist            |
| DG-OK01 | E   | `clocks` refers to a node that does not exist              |
| DG-FP01 | W   | Rail with more consumers than `--fan-out-limit`            |
| DG-FK01 | W   | Clock with more consumers than `--fan-out-limit`           |

### `socc check-bounds`

| Code    | Sev | Description                                            |
|---------|-----|--------------------------------------------------------|
| BND-001 | E   | <a id="bnd-001"></a>GPIO pin index exceeds physical bank size              |
| BND-002 | E   | <a id="bnd-002"></a>DMA channel number exceeds controller capacity         |
| BND-003 | E   | <a id="bnd-003"></a>PWM channel index exceeds controller capacity          |

### `socc check-irq`

| Code    | Sev      | Description                                                     |
|---------|----------|-----------------------------------------------------------------|
| IRQ-C01 | critical | Two unrelated active nodes claim the same interrupt line; a warning for external chips on one edge-triggered pin |
| IRQ-C02 | E        | Device bound to architecturally reserved PPI (SGI/FIQ/timer)   |
| IRQ-C03 | E        | `interrupt-parent` points to a missing or disabled controller   |
| IRQ-C04 | W / E    | Controller without `#interrupt-cells` / `interrupts` does not fit it |

---

## Severity Levels

| Level    | Meaning                                                               |
|----------|-----------------------------------------------------------------------|
| critical | Hardware-level conflict. System will hang or corrupt state at runtime.|
| error    | Device or subsystem will not function. Must be fixed before shipping. |
| warning  | May cause instability, performance degradation, or silent failure.    |
| info     | Informational. No immediate action required but worth reviewing.      |

---

## Detailed Reference

### Rules with unverified numbers

Most limits come from the mainline boards (see each rule) or from your
`--constraints` file.  The numbers below come from neither, and nothing in mainline
Linux confirms them.  Take such a finding as a hint and check the datasheet.

| Rule | Unverified part |
|------|-----------------|
| AW-102, ML-102 | frequency limits of I2C, SPI and MMC controllers; the comparison of `assigned-clock-rates` with `assigned-clocks` is verified |
| BUS-403 | 500 ns as the longest latency |
| BW-101 | bandwidth of every device and the DDR limits |
| IMX-002 | the order DRAM before VDD_SOC, attributed to NXP AN13486; that a DRAM rail must not be fed by VDD_SOC follows from the tree |
| MEM-302, MEM-303 | DRAM timings, SRAM size and the SRAM / DRAM ratio |
| PD-008 | the current per consumer, unless `consumer_current_ma` gives it |
| THM-001 | Tj_MAX of SoCs without `max_trip` in their data file |

---

### External limits (`--constraints`)

Some rules compare the device tree with values it does not contain. Pass them
in a YAML file: `socc check board.dts --constraints limits.yaml`. A rule whose
section is missing does nothing; an unknown section or a value that is not a
number is an error. PD-002 reports every regulator that `regulators` does not
list, so either list them all or add `--ignore-rule PD-002`.

```yaml
regulators:                 # PD-002 (must be listed), PD-004 (limits in V), PD-008 (mA)
  vdd_npu_s0: {min_voltage: 0.55, max_voltage: 0.95, max_current_ma: 6000}
consumer_current_ma: {npu@fdab0000: 2000}                   # PD-008
clocks:                     # CK-103 (Hz)
  clk_cpu: {min_freq: 24.0e6, max_freq: 2.4e9}
gpio_voltage: {gpio1_*: 3.3}        # PIN-202, with
device_voltage: {touchscreen: 1.8}
bus_slaves: {uart0: {base: 0xfeb50000, size: 0x100}}        # BUS-401
memory: {ddr0: {start: 0x0, size: 0x40000000}}              # MEM-301
interrupt_allocation: {uart0: {irq: 333}}                   # IRQ-501
```

Regulators and clocks go by their label, `regulator-name` or `clock-output-names`; a
compiled `.dtb` has no labels.

BUS-402/403, MEM-302/303 and IRQ-502 take their sections the same way; the
format is in the docstring of each rule. On Rockchip boards BUS-401, MEM-301,
IRQ-501 and CK-105 also check the device tree itself.

---

### Power Domain (PD-xxx)

#### <a id="pd-001"></a>PD-001 — Power supply not found

**Severity**: error | **Applies to**: all SoCs but Allwinner, which has AW-001

A `*-supply` property references a regulator that does not exist in the device
tree, or a node that is no regulator. `power-domains` references are checked by PD-010.

**Fix**: define the regulator, or correct the phandle reference.

---

#### <a id="pd-010"></a>PD-010 — Power domain not found

**Severity**: error | **Applies to**: all SoCs

`power-domains` references an undefined label, a node that is not a power
domain controller, or a domain index the controller does not define.

**Fix**: use a domain defined under the SoC power controller.

---

#### <a id="pd-011"></a>PD-011 — Core supply outside mainline range

**Severity**: error | **Applies to**: RK3588, RK3576

The voltage range of a regulator feeding the CPU, GPU or NPU is outside the
range used by every mainline board of the same SoC. The range is generated by
`scripts/gen_rockchip_data.py`; it is not a datasheet limit.

**Fix**: check the schematic, and correct the regulator if it is wrong.

---

#### <a id="pd-012"></a>PD-012 — Inverted regulator voltage range

**Severity**: error | **Applies to**: all SoCs

`regulator-min-microvolt` is above `regulator-max-microvolt`.

**Fix**: swap or correct the two values.

---

#### <a id="pd-002"></a>PD-002 — Regulator not in the constraints file

**Severity**: error | **Applies to**: Rockchip, only with `--constraints`

The `regulators` section of the file given with `--constraints` does not list a
regulator of the device tree.

**Fix**: add the regulator to that file, or remove the node.

---

#### <a id="pd-003"></a>PD-003 — Regulator circular dependency

**Severity**: error | **Applies to**: all SoCs

The regulator supply chain contains a cycle (A supplies B which supplies A), or
a regulator names itself as its input.  Allwinner and Amlogic boards get the same
finding as AW-003 and ML-003.
The kernel regulator framework cannot resolve boot order and will deadlock.

**Fix**: break the cycle; ensure the supply graph is a directed acyclic graph.

---

#### <a id="pd-007"></a>PD-007 — IO supply before core supply

**Severity**: warning | **Applies to**: all SoCs

- An IO rail (1.5 V or more) names as its input a regulator that delivers at most
  1.25 V.  It can come up neither before the core rail nor at its voltage.
- A core rail (1.25 V or less) with a node of its own names no input, neither
  `vin-supply` nor `pwm-supply` nor `ctrl-supply`, on a board that describes
  inputs.  Outputs of a PMIC are not reported.

**Fix**: check the schematic, then add or correct the input supply.

---

#### <a id="pd-008"></a>PD-008 — PMIC channel over-committed

**Severity**: warning | **Applies to**: all SoCs, only with `--constraints`

The load on a regulator exceeds `max_current_ma` of the `--constraints` file.  The
load of each consumer comes from `consumer_current_ma` in the same file; without that
section it is a rough guess, and the message says so.

**Fix**: balance loads across PMIC channels, or select a PMIC with a higher
current rating on the affected channel.

---

### Clock Tree (CK-xxx)

#### <a id="ck-101"></a>CK-101 — Clock tree cycle

**Severity**: error | **Applies to**: all SoCs

A clock provider is listed as its own ancestor.  The clock framework cannot
initialise such a tree.

---

#### <a id="ck-105"></a>CK-105 — Invalid clock divider

**Severity**: error | **Applies to**: Rockchip

A `clock-div` or `assigned-clock-rates` value implies a divider of zero,
negative, or a non-power-of-two where the hardware requires it.

---

#### <a id="ck-103"></a>CK-103 — Clock frequency out of range

**Severity**: warning | **Applies to**: Rockchip, only with `--constraints`

A `clock-frequency` in the tree is outside the limits that `clocks` in the file gives.

#### <a id="ck-106"></a>CK-106 — Contention on a clock

**Severity**: warning | **Applies to**: Rockchip

Two enabled devices assign different rates to one clock with `assigned-clock-rates`;
the one that probes last wins.  A rate set by the clock controller itself or by a node
around the device comes first by design and is not compared.

---

### GPIO / Pin-Mux (PIN-xxx)

#### <a id="pin-201"></a>PIN-201 — Duplicate pin definition

**Severity**: error | **Applies to**: all SoCs

Two enabled devices name the same GPIO in a `gpios` or `*-gpios` property.  Not
reported: regulators that share an enable line (`rk3588-rock-5b-plus.dts`), the
two halves of one USB hub, and the Wi-Fi enable line that Rockchip's kernel names in
`sdio-pwrseq` and again in `wireless-wlan`.  Pads in `pinctrl-N` groups are checked by
PIN-203.

Boards of other vendors share lines on purpose more often, always with one function: the
reset of two speaker amplifiers (`sm8450-sony-xperia-nagara.dtsi`) or of a PCIe controller
and its port (`imx8mm-evkb.dts`).  There the rule reports a line that has two functions, such
as `enable-gpios` of one device and `reset-gpios` of another, or two devices of different
kinds in different places; and nothing in a vendor tree.  No mainline board has either.

---

#### <a id="pin-203"></a>PIN-203 — Pad conflict

**Severity**: error | **Applies to**: all SoCs

The pinctrl groups of two enabled devices select the same pad.  Linux gives a pad to
one device only (`pin_request()` in `drivers/pinctrl/pinmux.c`), so the other one fails
to probe.  Pads on which the same groups of the same devices collide are one finding.

| Vendor | Pads are read from |
|--------|--------------------|
| Rockchip | `rockchip,pins` |
| i.MX | `fsl,pins` |
| TI | `pinctrl-single,pins` |
| MediaTek, S32G, CIX, Amlogic A4 and later | `pinmux` |
| MediaTek MT7622 and later routers, Amlogic, Allwinner, Qualcomm, BCM2712 | `function` with `pins` or `groups` |
| Broadcom BCM2711, BCM2837 | `brcm,pins` with `brcm,function` |
| NVIDIA | `nvidia,pins` with `nvidia,function` |
| Layerscape LX2160A | `pinctrl-single,bits` |

Except on Rockchip only the `default` and `init` states count, which Linux selects before
it probes a device.  Not reported:

- a pad that all devices use as a GPIO, where the driver allows that (Qualcomm,
  Allwinner, BCM2712);
- two chips on one I2C bus with the same group, of which one is fitted
  (`mt8183-kukui-jacuzzi-burnet.dts`);
- equal settings behind SCMI (i.MX 95), which does not claim pads;
- on RK3588, PMIC_SLEEP4 to 6 of the shared `pmic-pins` group reused as GPIOs, because
  that group muxes all six outputs and the RK806 has three inputs.

**Fix**: move one device to another pad, or disable the unused device.

---

#### <a id="pin-204"></a>PIN-204 — Pad does not exist

**Severity**: error | **Applies to**: Rockchip

A `rockchip,pins` entry names a bank the SoC does not have, a pin above 31, or
contains an unexpanded macro.

**Fix**: correct the entry, or run the C preprocessor first.

---

#### <a id="bus-404"></a>BUS-404 — Duplicate I2C address

**Severity**: error | **Applies to**: all SoCs

Two enabled devices on one I2C bus have the same `reg` address.

**Fix**: correct the address, or disable the device that is not fitted.

---

#### <a id="pin-202"></a>PIN-202 — Voltage domain mismatch

**Severity**: error | **Applies to**: Rockchip, with `--constraints`

The IO supply voltage for a pin group is incompatible with the signal voltage
of the connected peripheral.

---

#### <a id="pin-301"></a>PIN-301 — Phantom peripheral

**Severity**: error | **Applies to**: all SoCs

A bus controller (I2C, SPI, UART, PWM, CAN, SD/MMC) is enabled
(`status = "okay"`) but has no `pinctrl-0` binding.  The driver probes
and creates the `/dev` entry, but reaches its devices only if the boot loader has
set up the pads.

Not reported: nodes without `compatible` or registers (`i2c-gpio`, `spi-gpio`), controllers inside a PMIC on SPMI, the eMMC of a Rockchip SoC
(`non-removable`; the boot loader has used its pads), and UARTs that no mainline board of
the SoC gives pins (`uarts_without_pins`, generated from mainline): the boot
loader has already set up the pads of these consoles.  Nor are controllers that need no
pins (`controllers_without_pins`): a kind that has none on any mainline board, such as an
eMMC controller with pads of its own, and one that the dtsi enables and a mainline board
leaves as it is.  The rule does not apply to NVIDIA Tegra, where one pinmux state or the
boot loader sets all pads, and to NXP Layerscape, where the reset configuration does.

---

### Memory Map (MEM-xxx)

#### <a id="mem-301"></a>MEM-301 — Addressing error

**Severity**: error | **Applies to**: Rockchip; others with `--constraints` (see also `analyze memory`)

Two `memory` nodes declare overlapping or identical address ranges.  One
driver will corrupt the other's register space at `ioremap()` time.

---

### Interrupt (IRQ-xxx)

#### <a id="irq-501"></a>IRQ-501 — Duplicate interrupt

**Severity**: error | **Applies to**: Rockchip; others with `--constraints` (see also `analyze irq`)

Two device nodes share the same interrupt number.  The kernel returns
`-EBUSY` on the second registration, or both handlers fire on every
interrupt.

---

### Thermal (THM-xxx)

#### <a id="thm-001"></a>THM-001 — Trip temperature too high

**Severity**: error | **Applies to**: all SoCs

A trip of a zone that reads an on-die sensor is above the highest such trip on
the mainline boards of the SoC (`max_trip` in its data file, generated from
mainline).  This is what mainline uses, not a datasheet limit.  SoCs without
that value are compared with a built-in, unverified Tj_MAX table.  Zones that
read a PMIC or a board thermistor are not compared.  Of the sensors behind SCMI
firmware (i.MX95), only those that the SoC dtsi uses count as on-die.

#### <a id="thm-002"></a>THM-002 — Missing critical trip point

**Severity**: error | **Applies to**: all SoCs

A thermal zone that reads an on-die sensor defines trip points but none is of
type `critical`, so it never triggers a shutdown.  Zones whose trips are all
`hot` only notify and are not reported, nor are zones of a PMIC or a board
thermistor, zones that have no critical trip in the SoC dtsi itself
(`zones_without_critical`, generated from mainline; e.g. all zones of QCS9100) or on any
board that gives them trips (`tj-thermal` of Tegra234, which runs a fan),
and zones that an overlay extends.

---

#### <a id="thm-003"></a>THM-003 — Passive zone not polled

**Severity**: warning | **Applies to**: all SoCs

`polling-delay-passive = <0>` relies on the interrupt of the sensor.  Reported if a
sensor of the zone has none.

#### <a id="thm-005"></a>THM-005 — Passive trip without cooling device

**Severity**: warning | **Applies to**: all SoCs

Not reported: zones of a PMIC or a board thermistor, where the trip only notifies,
and trips that the SoC dtsi itself leaves without a cooling device
(`zones_without_cooling` in the data file), such as those of H616 and QCS9100.  A trip
added by the board, or a zone that lost the `cooling-maps` of the dtsi, is reported.

---

#### <a id="thm-006"></a>THM-006 — CPU zone without trips

**Severity**: error | **Applies to**: all SoCs

The zone of a CPU has a sensor but no trips, so Linux reads the temperature and does nothing
about it (`thermal_of_trips_init()` in `drivers/thermal/thermal_of.c`).  Reported only if
another on-die zone of the tree has a critical trip and no other zone covers the same CPU;
`sun50i-a100.dtsi` and `tegra264.dtsi` have no trips at all.

---

### References (REF-xxx) and `status`

These rules look at `<&provider cells...>`.  What Linux does with them is taken from the
mainline drivers; the functions are named in `socc/rules/common/reference_rules.py`.

#### <a id="ref-101"></a>REF-101 — Wrong number of cells

**Severity**: error | **Applies to**: all SoCs

An entry of `clocks`, `resets`, `power-domains`, `dmas`, `phys`, `pwms`, `iommus`, `*-gpios`,
`interrupts-extended` and so on has more or fewer cells than `#clock-cells` and the like of
its provider ask for, or the provider has no such property.  Linux then takes the next phandle
for an argument, or an argument for a phandle.  `interrupts` must be a multiple of
`#interrupt-cells`.  `<0>` is an empty entry and valid.

In a compiled tree a missing cell shows where the next entry begins in the middle.  It cannot
be told from the numbers if the misread phandle happens to be a provider too.

---

#### <a id="ref-102"></a>REF-102 — Disabled provider

**Severity**: warning, error or info | **Applies to**: all SoCs

An enabled device uses a regulator, clock, reset, power domain, PHY, PWM, GPIO, interrupt
controller, ADC, mailbox, NVMEM cell, `mmc-pwrseq`, backlight or sound component whose node or
parent is disabled, or a thermal zone reads a disabled on-die sensor.  Linux never registers
the resource, and a driver that asks for it does not probe, even where the resource is
optional.  One finding per provider lists all its users.

- **error** if the kernel asks for it in any case: `vmmc-supply` and `vqmmc-supply` of an MMC
  host, `mmc-pwrseq`, `vin-supply` and the GPIO of a fixed regulator, a single power domain,
  the PWM of `pwm-fan` or `pwm-backlight`, the channel of `adc-keys`, the interrupt of an I2C
  or SPI device;
- **warning** for all others, as the driver may not use the property;
- **info** for a USB controller if only the port of its PHY is disabled: Linux goes on and
  leaves the PHY as it is.

Not reported, because a device works without them or can: `iommus`, `dmas`, `cooling-device`,
`phy-handle`, a clock next to others that work, and clocks made by a PHY.  Nor devices that only
disabled ones refer to, and `status = "fail-needs-probe"`.

---

#### <a id="ref-103"></a>REF-103 — Name without entry

**Severity**: warning | **Applies to**: all SoCs

`clock-names`, `reset-names`, `phy-names`, `dma-names`, `pwm-names`, `mbox-names`,
`io-channel-names` or `nvmem-cell-names` has more names than `clocks` and so on have entries, for
example after `/delete-property/ clocks`.  A driver finds an entry by the position of its name.
`power-domain-names` is checked by PD-009.

---

#### <a id="ref-104"></a>REF-104 — Generic device without its resource

**Severity**: error | **Applies to**: all SoCs

`pwm-backlight`, `pwm-beeper`, `pwm-clock`, `pwm-fan`, `pwm-regulator` and `pwm-vibrator` need
`pwms`; `adc-keys`, `current-sense-shunt`, `generic-adc-thermal` and `voltage-divider` need
`io-channels`; `gpio-ir-receiver` needs `gpios` and `gpio-mux` needs `mux-gpios`.  Without it
the driver stops with an error.

---

#### <a id="gen-403"></a>GEN-403 — Unknown status

**Severity**: error, warning or info | **Applies to**: all SoCs

`status` is not `okay`, `ok`, `disabled`, `reserved`, `fail` or `fail-...`.  Linux takes any
other string as disabled.  An error if the word means on (`"enabled"`), info if it means off
(`"disable"`, common in vendor kernels), otherwise a warning.  `socc autofix` corrects it
(AF-S001).

---

### Bandwidth (BW-xxx)

The bandwidth per device and the DDR limits of BW-101 are rough guesses that neither
mainline nor a datasheet confirms.  Take a finding as a hint, not as a measurement.

---

### IOMMU and Security (DMA-xxx, SEC-xxx)

#### <a id="dma-001"></a>DMA-001 — Device not attached to the IOMMU

**Severity**: warning | **Applies to**: SoCs with an IOMMU

`iommu_masters` in the data file lists the devices that have `iommus` or `iommu-map`
on every mainline board of the SoC.  An enabled one without them is reported.  On
Rockchip, which has one IOMMU per device, an enabled IOMMU that nobody uses is
reported.  SoCs without data are judged by the compatible of the device.

#### <a id="sec-201"></a>SEC-201 — DMA access to secure carveout

**Severity**: error or warning | **Applies to**: all ARM SoCs with TrustZone

Error: the `memory-region` of a DMA master is an OP-TEE or TF-A carveout.
Warning: the tree has such a carveout and a device is not attached to the IOMMU
(DMA-001).  A SoC without an IOMMU is not reported: TrustZone does not need one.

**Fix**: use a memory region of its own, or restore `iommus`.

#### <a id="sec-202"></a>SEC-202 — Security block not meant for Linux

**Severity**: warning | **Applies to**: all SoCs

An enabled crypto engine, RNG, fuse block or CAAM job ring that neither the mainline dtsi
of the SoC nor a mainline board enables (`security_blocks` in the data file), e.g.
`jr@1000` on i.MX 8M Plus.  The ones Linux drives and chips on I2C or SPI are fine.

---

### Netlist Cross-Check (NET-xxx)

Requires `--netlist <csv>` on `socc check`.

#### <a id="net-601"></a>NET-601 — Pinmux netlist mismatch

**Severity**: error

A pin's function declared in the DTS differs from the net name in the EDA
schematic CSV export.

#### <a id="net-602"></a>NET-602 — Unclaimed netlist pin

**Severity**: warning

A pin present in the EDA netlist has no matching `pinctrl` entry in the DTS.
The pad may be left floating or in an unintended default state.

---

### Compatibility (COMP-xxx)

#### <a id="comp-101"></a>COMP-101 — Deprecated vendor BSP compatible string

**Severity**: warning | **Applies to**: all SoCs

A `compatible` string exists only in a vendor BSP kernel or was renamed
during mainline upstreaming.  The device will not be recognised by a mainline
kernel.

**Fix**: update to the mainline-upstream compatible string, or add it as a
second entry alongside the vendor string.

---

### Power Management (PWR-xxx)

#### <a id="pwr-101"></a>PWR-101 — Always-on peripheral rail

**Severity**: warning | **Applies to**: all SoCs

A rail that software can switch is `regulator-always-on` and feeds only peripherals.
Not reported: rails that also feed IO pads of the SoC (`vqmmc-supply`, supplies of the
pin controller or IO domains, a rail named `vcc-io`), rails with a
`regulator-state-mem` that decides about suspend, and PMIC outputs whose
`regulator-name` does not name a peripheral, as the tree does not list all their loads.

#### <a id="pwr-102"></a>PWR-102 — PMIC without `wakeup-source`

**Severity**: warning | **Applies to**: boards with a Rockchip RK801/805/808/809/816/817/818

Without it the PMIC interrupt (power key, RTC alarm) may not wake the board.  Mainline
never sets the property on other PMICs, so they are not reported.

---

### Allwinner (AW-xxx)

#### <a id="aw-002"></a>AW-002 — Regulator voltage out of range

**Severity**: warning | **Applies to**: all Allwinner SoCs

- An output of an AXP PMIC is set outside the range that output has in
  `drivers/regulator/axp20x-regulator.c` (`socc/data/pmic/axp.yaml`, generated).
- The regulator of `cpu-supply` is outside the range used by the mainline boards of
  the SoC (`supply_ranges`).  This is what mainline uses, not a datasheet limit.

**Fix**: check the schematic, then correct the regulator.

#### <a id="aw-102"></a>AW-102 — Clock rates that cannot take effect

**Severity**: warning | **Applies to**: all Allwinner SoCs

`assigned-clock-rates` has more entries than `assigned-clocks`, or two enabled devices
assign different rates to one clock.  Rates of I2C, SPI and MMC controllers are also
compared with built-in limits, which are unverified.

#### <a id="aw-103"></a>AW-103 — Always-on device without a clock of the R_CCU

**Severity**: warning | **Applies to**: all Allwinner SoCs

A device in the address block of the R_CCU takes its bus clock from the main CCU, or a
pin controller, RSB or IR receiver there has no clock.  No mainline board does that.

#### <a id="aw-203"></a>AW-203 — Pads of another function

**Severity**: warning | **Applies to**: all Allwinner SoCs

The pin groups in `pinctrl-0` of a device have more than one `function`, e.g. the pads
of `mmc0` on a UART.  On all mainline boards they have one.

#### <a id="aw-202"></a>AW-202 — GPIO bank supply too high

**Severity**: error | **Applies to**: A64, H5, H6, H616, H618, A523, A527, D1

A `vcc-p?-supply` regulator may exceed the highest IO bank voltage used by the
mainline boards of the SoC (`max_io_bank_supply`, generated from mainline).  No
bank is fixed to 1.8V: mainline boards run PC and PG at 1.8V or at 3.3V.  No
mainline H3 board describes these supplies, so H3 is not checked.

**Fix**: check the schematic, then correct the regulator or the reference.

---

### Amlogic (ML-xxx)

#### <a id="ml-201"></a>ML-201 — Pin controller missing

**Severity**: error | **Applies to**: all Amlogic SoCs

GXBB, GXL, GXM, AXG, G12A, G12B and SM1 need an enabled `*-periphs-pinctrl` and
an enabled `*-aobus-pinctrl` node; other SoCs need any Amlogic pin controller.

#### <a id="ml-202"></a>ML-202 — GPIO bank supply too high

**Severity**: error | **Applies to**: all Amlogic SoCs

A supply of a pin controller or bank may not exceed the highest `vqmmc-supply` of the
mainline boards (`max_vqmmc_supply`).  No bank is fixed to 1.8V: GPIOC runs at 3.3V too.

#### <a id="ml-001"></a>ML-001 — AO/EE domain mismatch

**Severity**: error | **Applies to**: all Amlogic SoCs

A device on the bus of the AO clock controller takes a supply from a rail whose
`regulator-name` is that of an EE rail (`VCC_3V3`, `VCC_1V8`, `VDDEE`, `VDDCPU*`,
`VDDGPU`).  The ADC, the only such device with a supply in mainline, uses
`VDDAO_1V8` or `VDDIO_AO1V8` on every board.

#### <a id="ml-102"></a>ML-102 — Clock rates that cannot take effect

**Severity**: warning | **Applies to**: all Amlogic SoCs

As AW-102.

#### <a id="ml-103"></a>ML-103 — AO domain clock crossing

**Severity**: error | **Applies to**: all Amlogic SoCs

The UARTs on the bus of the AO clock controller must reference `ao_clkc`.
Referencing the main `clkc` makes them lose their clock on suspend.  I2C and PWM
controllers on that bus run from the main `clkc` in mainline and are not checked.

#### <a id="ml-203"></a>ML-203 — AO device with pins of the other controller

**Severity**: error | **Applies to**: GXBB, GXL, GXM, AXG, G12A, G12B, SM1

A device on the AO bus, other than CEC, takes its `pinctrl-0` group from
`periphs-pinctrl`.  On all mainline boards these devices use `aobus-pinctrl`.

---

### Qualcomm (QC-xxx)

#### <a id="qc-101"></a>QC-101 — GCC missing

**Severity**: error | **Applies to**: all Qualcomm SoCs

The Global Clock Controller (GCC) is the primary clock provider on Qualcomm
SoCs.  Without the `gcc` node, every peripheral clock consumer fails to probe.
QC-001, QC-002, QC-003 and QC-101 do not apply to a SoC whose dtsi has no such block: the
IPQ router SoCs have no RPM power domains and no SPMI bus.

#### <a id="qc-003"></a>QC-003 — CX / MX not available

**Severity**: error | **Applies to**: all Qualcomm SoCs

CX and MX are domains of the RPM(h) power domain provider (`qcom,*-rpmhpd` or
`qcom,*-rpmpd`).  Reported if there is no such provider with
`#power-domain-cells` and no regulator named `cx` / `vdd_cx` / `vreg_cx` (or
`mx`) either.

#### <a id="qc-102"></a>QC-102 — Operating point above mainline

**Severity**: warning | **Applies to**: SoCs with `max_opp` in their data file

An `opp-hz` of the CPUs or the GPU is above the highest one on the mainline boards of
the SoC.  This is what mainline uses, not a datasheet limit.

#### <a id="qc-103"></a>QC-103 — Remote processor without firmware

**Severity**: warning | **Applies to**: all Qualcomm SoCs

An enabled remote processor (ADSP, CDSP, modem) has no `firmware-name` although every
mainline board that enables it has one (`remoteprocs_with_firmware`).

#### <a id="qc-203"></a>QC-203 — No debug console

**Severity**: info | **Applies to**: all Qualcomm SoCs

`stdout-path` names a UART that is not enabled or does not exist.  A board without
`stdout-path` is only reported if its tree has no UART at all.

#### <a id="qc-202"></a>QC-202 — TLMM supply too high

**Severity**: error | **Applies to**: all Qualcomm SoCs

A supply of the TLMM node may not exceed the highest `vqmmc-supply` of the mainline
boards (`max_vqmmc_supply`), the only pad voltage they state.  It is no datasheet limit.

---

### NXP i.MX (IMX-xxx)

#### <a id="imx-101"></a><a id="imx-301"></a>IMX-101 / IMX-301 — Clock or pin controller missing

**Severity**: error | **Applies to**: all i.MX SoCs

There is no enabled CCM / IOMUXC node, and no enabled SCMI clock protocol
(`protocol@14` with `#clock-cells`) / pin control protocol (`protocol@19`) that
offers the same through firmware, as on i.MX95.

#### <a id="imx-102"></a>IMX-102 — Reference oscillator missing

**Severity**: warning | **Applies to**: all i.MX SoCs

An oscillator that `clock-names` of the CCM lists (`osc_24m`; `osc_25m` and `osc_27m` on
i.MX 8MQ) is not an enabled `fixed-clock` of that frequency.  Without such names
(i.MX 8ULP, i.MX 95) any enabled 24 MHz `fixed-clock` is accepted.

#### <a id="imx-201"></a>IMX-201 — Nothing controls the core voltages

**Severity**: warning | **Applies to**: all i.MX SoCs

There is no enabled PMIC of any make (a chip with a `regulators` node), no
`cpu-supply` with an adjustable regulator, and no firmware that controls power or
performance through SCMI (i.MX 95, i.MX 8ULP) or the SCU (i.MX 8QM, 8QXP, 8DXL).

#### <a id="imx-202"></a>IMX-202 — Core rail missing

**Severity**: error | **Applies to**: all i.MX SoCs

On a board whose regulators are numbered `BUCKn`, as those of the PCA9450 and
BD718x7: no regulator is named after VDD_SOC, or none is named after VDD_ARM, no
CPU node has a `cpu-supply` and no CPU is in an SCMI performance domain.  Other
PMICs, such as the PFUZE100, do not tell which output feeds what.

#### <a id="imx-001"></a>IMX-001 — CPU operating point too fast

**Severity**: error | **Applies to**: i.MX 8M Mini, Nano, Plus and Quad

An `opp-hz` in the OPP table of the CPUs is above the highest one on the mainline boards
of the SoC (`max_opp`): 1800 MHz on i.MX 8M Plus and Mini, 1500 MHz on Nano and Quad.

#### <a id="imx-002"></a>IMX-002 — DRAM power sequencing

**Severity**: error | **Applies to**: all i.MX SoCs

The DRAM rail (`NVCC_DRAM`, `VCC_DRAM`, `VDD_DDR` in `regulator-name`) takes its input,
directly or not, from the SoC core rail (`VDD_SOC`), so it cannot be up before it.  That
the DRAM rail has to come first at all is attributed to NXP AN13486 and unverified.

#### <a id="imx-302"></a>IMX-302 — GPIO line out of range

**Severity**: error | **Applies to**: all i.MX SoCs, only with `--constraints`

An entry of `gpio_allocation` in the `--constraints` file, `{led: {bank: gpio3, pin: 40}}`,
names a line above 31.  GPIO specifiers in the device tree are checked by BND-001.

---

## Diagnostic Module Rules — Detailed Reference

### MM-xxx — MMIO Overlap Scanner (`socc check-memory`)

The scanner builds a sorted list of all `reg` windows from enabled nodes and
runs a sweep-line algorithm to detect every class of address-space collision.

Addresses are CPU addresses: each `reg` is translated through the `ranges` of
all buses above the node.  Windows that no `ranges` leads to (I2C, SPI, MDIO,
flash partitions, offsets inside a syscon) are counted, not compared, and so
are the windows of disabled nodes, which are often a second description of a
block that is in use.

These overlaps are part of the design and are not reported: a node inside its
parent; the window of a `simple-bus`; a region of `/reserved-memory` in
`/memory`, and a device in memory reserved for it; a `syscon` with another
syscon, with a few registers, or with an additional `reg` entry of another
device; a few registers that a clock, reset or interrupt provider, or an
additional `reg` entry, has in a larger block; a block that covers a node it
refers to (a GMU and its clock controller); a clock controller in another one that is a
`syscon`, or at the start of an additional `reg` entry; and a window that the mainline
`.dtsi` of the SoC gives to two devices under one `reg-names` entry, or twice to one device
(`shared_windows` in the SoC data, generated by `scripts/gen_soc_data.py`; the "hd" block of
the two HDMI controllers of BCM2711).  Two nodes whose first windows start at the same
address are always reported.  If RAM covers several devices, that is one finding.

MM-005 leaves out an additional `reg` entry that lies at a multiple of its size and is
covered by a `ranges` entry: the memory-mapped flash of the TI K3 SoCs.  MM-007 leaves out
the registers of `ti,sci-intr`, which only the firmware uses, and the PCI address in the
`reg` of an MSI controller (BCM2712).

`analyze memory` and `analyze irq` print a note if they were not tested on mainline boards
of the SoC (`ANALYZE_TESTED_SOCS` in `socc.api`).

| Code   | Description                                                                  |
|--------|------------------------------------------------------------------------------|
| MM-001 | Two nodes declare exactly the same base address and size (duplicate node).   |
| MM-002 | One region's window entirely contains another (one driver shadows the other).|
| MM-003 | Two regions share some but not all addresses (partial overlap).              |
| MM-004 | A `reg` entry has size 0; `ioremap()` will return NULL.                      |
| MM-005 | A single mapping exceeds 512 MiB (likely a copy-paste size error).           |
| MM-007 | No `ranges` entry of a bus covers the address, so the CPU cannot reach it.   |

---

### DG-xxx — Dependency Graph Analyzer (`socc check-deps`)

Builds directed graphs of the power tree and clock tree, then runs DFS cycle
detection and orphan-node checks.

| Code    | Description                                                              |
|---------|--------------------------------------------------------------------------|
| DG-CP01 | A regulator is, through `vin-supply`, its own source.                    |
| DG-CK01 | The same for clocks with one output (`#clock-cells = <0>`). A loop       |
|         | through a clock controller proves nothing and is not reported.           |
| DG-OP01 | A `*-supply` property refers to a node that does not exist.              |
| DG-OK01 | A `clocks` property refers to a node that does not exist.                |
| DG-FP01 | A regulator has more consumers than `--fan-out-limit` (off by default).  |
| DG-FK01 | A clock has more consumers than `--fan-out-limit` (off by default).      |

---

### BND-xxx — Physical Bounds Auditor (`socc analyze bounds` and `socc check`)

Checks GPIO pin indices, DMA channel numbers, and PWM channel indices against
the size of the controller they name.

| Code    | Description                                                              |
|---------|--------------------------------------------------------------------------|
| BND-001 | `gpios` pin index exceeds the physical bank size (e.g., pin 35 on a     |
|         | 32-pin bank). The request fails at probe.                                |
| BND-002 | DMA request line the controller does not have.                           |
| BND-003 | PWM channel the controller does not have.                                |

**Where the size comes from:**

| Controller | GPIO pins | DMA request lines | PWM channels |
|------------|-----------|-------------------|--------------|
| Rockchip   | 32 per bank | 32 (`arm,pl330`) | 1 per node |
| Allwinner  | pads per bank, generated from `drivers/pinctrl/sunxi` | `dma-requests` | `drivers/pwm/pwm-sun4i.c` |
| Amlogic, i.MX | `gpio-ranges` | `dma-requests` | `pwm-meson.c`, `pwm-imx27.c` |
| Qualcomm   | `gpio-ranges`; with UFS reset: `.ngpios` in `drivers/pinctrl/qcom` | `dma-requests` | not checked |
| TI         | `ti,ngpio` | `dma-requests` | not checked |
| Others     | `ngpios` or `gpio-ranges`; not checked on Tegra186 and later | `dma-requests` | not checked |

Chips on an I2C or SPI bus and controllers that state no size are listed as
"not checked".

---

### IRQ-Cxx — IRQ Collision Checker (`socc check-irq`)

Builds a map of all interrupt assignments from enabled nodes and checks for
conflicts and routing errors.  Each interrupt controller is a domain of its own;
the controller is found through inherited `interrupt-parent`,
`interrupts-extended` and `interrupt-map`.

Lines that are shared by design are listed separately, with the reason: a device
and its IOMMU or its child; children of one device; on SoCs without a data file,
devices joined by a graph; registers in the same 1 KiB block; a device type that has no line of its
own in this SoC; two devices that the mainline `.dtsi` of the SoC puts on one line
(`shared_interrupts` in the SoC data, generated by `scripts/gen_soc_data.py`; it counts as a
fact if a second, independent `.dtsi` of the vendor has it too, or if the devices differ);
private interrupts of different CPUs; and active-low level
interrupts of external chips, whose open-drain outputs can be wired together.
The checker cannot see whether the last ones really are: compare them with the
schematic.  Chips on one edge-triggered pin are a warning, as the board may mean it: Linux
accepts that if all drivers allow sharing, but while one chip holds the line, another one
makes no edge and its interrupt can be lost.  Some GPIO controllers, such as those of TI K3,
have no level interrupts, so the wiring itself is the problem there.  On Rockchip boards, a chip whose own `pinctrl-0` selects another pin than
the shared one is critical.  In the tree of a vendor kernel, a line of a block that no mainline
board has is listed as "not judged".  Sharing in a `.dtsi` that looks like a mistake there (one of several
timers of `imx8mp.dtsi`, two pairs of serial engines of `hamoa.dtsi`) is still reported, and the message says that the board
file is not the cause.

| Code    | Description                                                                   |
|---------|-------------------------------------------------------------------------------|
| IRQ-C01 | Two active nodes claim the same line and nothing in the tree relates them.    |
|         | Results in `-EBUSY` or an interrupt storm at runtime.                         |
| IRQ-C02 | A driver is bound to a PPI in the reserved range (SGI 0–7, PPI 13–15).       |
|         | These lines are architecturally reserved for SGIs, FIQs, and timer IRQs.     |
| IRQ-C03 | `interrupt-parent` points to a node that is missing or has `status = "disabled"`.|
| IRQ-C04 | An interrupt controller node is missing the `#interrupt-cells` property, or  |
|         | the cells of `interrupts` do not fit its controller, such as a private        |
|         | interrupt above 15 on a GIC (error).                                          |
