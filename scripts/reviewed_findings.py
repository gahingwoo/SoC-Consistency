"""Why socc reports something on a mainline board: findings that somebody looked up.

scripts/gen_expected.py writes every finding on the mainline boards to
tests/mainline_expected.json and lists there, as "unreviewed", those without an entry
here.  Read such a finding in the kernel source.  If the board is wrong, add an entry
with the reason; if the rule is wrong, correct the rule.
"""

# socc check: (boards, code, node name), both as shell patterns
# A unit address must equal the first reg address (DT specification 2.2.1).
CHECK = [
    # ── errors: mistakes in the mainline sources themselves ──
    # meson-gx.dtsi: scp-sram@0 { reg = <0x13000 0x400>; }, scp-sram@200 { reg = <0x13400 0x400>; }
    ("meson-gx[blm]*", "MM-006", "scp-sram@0"),
    ("meson-gx[blm]*", "MM-006", "scp-sram@200"),
    # &sn, &eth_mac and &bid get a new reg but keep the names from meson-gx.dtsi
    ("meson-gxl-s905w-jethome-jethub-j80.dts", "MM-006", "sn@14"),
    ("meson-gxl-s905w-jethome-jethub-j80.dts", "MM-006", "eth-mac@34"),
    ("meson-gxl-s905w-jethome-jethub-j80.dts", "MM-006", "bid@46"),
    # &i2c0 { status = "okay"; } without pins, unlike i2c1, i2c2 and i2c3
    ("meson-g12b-bananapi-cm4-mnt-reform2.dts", "PIN-301", "i2c@1f000"),
    # &pwm_ij { status = "okay"; } without pwm_j_pins of meson-s4.dtsi, unlike pwm_ef
    ("meson-s4-*.dts", "PIN-301", "pwm@60000"),
    # ethernet-phy@1 { reg = <7>; } and, on orangepi-plus, { reg = <0>; }
    ("sun50i-a64-nanopi-a64.dts", "MM-006", "ethernet-phy@1"),
    ("sun8i-h3-nanopi-m1-plus.dts", "MM-006", "ethernet-phy@1"),
    ("sun8i-h3-orangepi-plus.dts", "MM-006", "ethernet-phy@1"),
    # &uart0 { status = "okay"; } without uart0_ph_pins, which other H616 boards set
    ("sun50i-h618-longanpi-3h.dts", "PIN-301", "serial@5000000"),
    # imx8mm-venice-gw700x.dtsi: fan-controller@0 { reg = <0x0a>; }
    ("imx8mm-venice-gw7[123]xx-0x.dts", "MM-006", "fan-controller@0"),
    ("imx8mm-venice-gw75xx-0x.dts", "MM-006", "fan-controller@0"),
    # imx95.dtsi, efuse@47510000: mac-address@0 { reg = <0x0514 0x6>; } and so on
    ("imx95-*", "MM-006", "mac-address@0"),
    ("imx95-*", "MM-006", "mac-address@1"),
    ("imx95-*", "MM-006", "mac-address@2"),
    # imx8mp-venice-gw702x.dtsi: fan-controller@0 { reg = <0x0a>; }
    ("imx8mp-venice-gw7[1235]xx-2x.dts", "MM-006", "fan-controller@0"),
    ("imx8mp-venice-gw82xx-2x.dts", "MM-006", "fan-controller@0"),
    # imx8mp-hummingboard-pulse-common.dtsi: &uart3 { status = "okay"; } without pins,
    # which imx8mp-hummingboard-iiot.dts sets
    ("imx8mp-hummingboard-mate.dts", "PIN-301", "serial@30880000"),
    ("imx8mp-hummingboard-p*.dts", "PIN-301", "serial@30880000"),
    ("imx8mp-hummingboard-ripple.dts", "PIN-301", "serial@30880000"),
    # kodiak.dtsi: xbl-uefi-res@80880000 { reg = <0x0 0x80884000 0x0 0x10000>; }
    ("qc[ms]6490-*", "MM-006", "xbl-uefi-res@80880000"),
    ("sm7325-*", "MM-006", "xbl-uefi-res@80880000"),
    # &blsp2_uart2 { status = "okay"; } without blsp2_uart2_2pins_default of
    # msm8996.dtsi, which the other boards set
    ("msm8996-mtp.dts", "PIN-301", "serial@75b0000"),
    ("msm8996-sony-xperia-tone-*.dts", "PIN-301", "serial@75b0000"),
    # msm8998-oneplus-common.dtsi moves eight regions and keeps their old names
    *(("msm8998-oneplus-*.dts", "MM-006", f"memory@{old}") for old in (
        "8cc00000", "93c00000", "94100000", "94300000", "95200000", "95210000",
        "95600000", "95700000")),
    # sm8150-sony-xperia-kumano.dtsi, &sdhc_2: no pins, unlike sm8150.dtsi for
    # sdc2_on in sa8155p-adp.dts
    ("sm8150-sony-xperia-kumano-*.dts", "PIN-301", "mmc@8804000"),
    # sm8350-sony-xperia-sagami.dtsi: &spi14 { status = "okay"; }, no pins anywhere
    ("sm8350-sony-xperia-sagami-*.dts", "PIN-301", "spi@880000"),
    # qcm6490-particle-tachyon.dts moves four regions and keeps their old names
    ("qcm6490-particle-tachyon.dts", "MM-006", "adsp@86100000"),
    ("qcm6490-particle-tachyon.dts", "MM-006", "cdsp@88900000"),
    ("qcm6490-particle-tachyon.dts", "MM-006", "ipa-fw@8b300000"),
    ("qcm6490-particle-tachyon.dts", "MM-006", "ipa-gsi@8b310000"),
    # sm8250-xiaomi-pipa.dts: xbl-aop@80700000 { reg = <0x0 0x80600000 ...>; }
    ("sm8250-xiaomi-pipa.dts", "MM-006", "xbl-aop@80700000"),
    # pm7250b.dtsi: channel@2 { reg = <ADC5_CHG_TEMP>; } (6), on the boards that include it
    ("*", "MM-006", "channel@2"),
    # Two enabled devices select one pad.  rk3368-evb-act8846.dts: GPIO3_B0 is in
    # rmii_pins and in pwm0_pin
    ("rk3368-evb-act8846.dts", "PIN-203", "pwm@ff680000"),
    # &uart2, the console, and &sdmmc use GPIO2_A5 and GPIO2_A6
    ("rk3368-orion-r68-meta.dts", "PIN-203", "serial@ff690000"),
    # rk356x-base.dtsi gives &spdif and &pdm default pins on pads of i2s1m0, which
    # the boards use as well
    ("rk3566-box-demo.dts", "PIN-203", "spdif@fe460000"),
    ("rk3568-9tripod-x3568-v4.dts", "PIN-203", "*"),
    ("rk3568-graperain-g3568-v2.dts", "PIN-203", "*"),
    # bt_enable_h, bt_host_wake_l and bt_wake_l are pads of uart0 and i2c1
    ("rk3566-roc-pc.dts", "PIN-203", "bluetooth"),
    # rk3368-lion.dtsi: &uart3 { status = "okay"; } without pins, which rk3368.dtsi leaves
    # to the board
    ("rk3368-lion-haikou.dts", "PIN-301", "serial@ff1b0000"),
    # ── warnings ──
    # vdc_5v has regulator-max-microvolt = <500000> in sdm845-db845c.dts, a zero short
    ("[!r]*", "PD-007", "lt9611-vdd18-regulator"),
    # core regulators without vin-supply on boards whose other regulators have one
    ("[!r]*", "PD-007", "bridge-1p2-regulator"),
    ("[!r]*", "PD-007", "vdd-cpux-regulator"),
    # OPP table, but no cpu-supply that names the fan53555 on the board:
    # imx8mm-prt8mm.dts and imx8mq-nitrogen.dts
    ("*", "IMX-201", "soc"),
    # GPIO-switched rails of one peripheral that are regulator-always-on
    ("[!r]*", "PWR-101", "reg-usdhc2-vmmc"),
    # A comment in imx8mm-tx8m-1610-moduline-mini-111.dts gives the reason: the rail
    # also feeds a modem that has no node.
    ("[!r]*", "PWR-101", "regulator-3v3-communication"),
    ("[!r]*", "PWR-101", "regulator-ab2-ana-pwr"),
    ("[!r]*", "PWR-101", "regulator-audio-1v8"),
    ("[!r]*", "PWR-101", "regulator-audio-pwr"),
    ("[!r]*", "PWR-101", "regulator-camera"),
    ("[!r]*", "PWR-101", "regulator-ethphy"),
    ("[!r]*", "PWR-101", "regulator-fec-phy"),
    ("[!r]*", "PWR-101", "regulator-hdmi-5v"),
    ("[!r]*", "PWR-101", "regulator-sd-3v3"),
    ("[!r]*", "PWR-101", "regulator-tflash-vdd"),
    ("[!r]*", "PWR-101", "regulator-usbhub-pwr-1v8"),
    ("[!r]*", "PWR-101", "regulator-vcc-5v"),
    ("[!r]*", "PWR-101", "regulator-wifi-1v8"),
    ("[!r]*", "PWR-101", "regulator-wifi-bt"),
    ("[!r]*", "PWR-101", "regulator-wifi-en"),
    # PMIC outputs named avdd-csi, vcc-wifi-1, vcc-phy, vcc-eth-mmc and vbat-wifi-a.  A comment in
    # sun50i-a64-bananapi-m64.dts says that vcc-phy (dc1sw) also feeds pads.
    ("[!r]*", "PWR-101", "aldo1"),
    ("[!r]*", "PWR-101", "cldo2"),
    ("[!r]*", "PWR-101", "dc1sw"),
    ("[!r]*", "PWR-101", "dcdce"),
    ("[!r]*", "PWR-101", "dldo1"),
    # rk817 and rk818 of meson-g12b-odroid-go-ultra.dts, without wakeup-source
    ("[!r]*", "PWR-102", "pmic@1c"),
    ("[!r]*", "PWR-102", "pmic@20"),
    # Rockchip
    ("rk*", "PD-007", "regulator-vdd-arm"),
    ("rk*", "PD-007", "regulator-vdd-center"),
    ("rk*", "PD-007", "regulator-vdd-core"),
    ("rk*", "PD-007", "regulator-vdd-log"),
    ("rk*", "PD-007", "regulator@40"),
    ("rk*", "PD-007", "regulator@41"),
    # rails that a GPIO switches and the board keeps on; reviewed as a class
    ("rk*", "PWR-101", "regulator-*"),
    ("rk*", "PWR-101", "vcc5v0-host"),
    ("rk*", "PWR-102", "pmic@1b"),  # rk808 of three rk3368 boards
]

# socc analyze memory and irq: (boards, code, node names)
ANALYZE = [
    # imx8mp.dtsi: gpt6 has GIC_SPI 51 like gpt5.  Every other GPT has its own
    # line, and NXP's MIMX8ML8_cm7.h says GPT6_IRQn = 46.
    ("imx8mp-*", "IRQ-C01", ["timer@306e0000", "timer@306f0000"]),
    # Chips with open-drain outputs on one pin, declared IRQ_TYPE_EDGE_FALLING:
    # the edge of the second is lost while the first holds the line low.
    ("imx8mp-beacon-kit.dts", "IRQ-C01", ["gpio@20", "hdmi@3d", "gpio@20", "gpio@21"]),
    ("imx8m[mn]-tqma8mq?l-mba8mx.dts", "IRQ-C01", ["gpio@23", "gpio@27"]),
    ("imx8mq-tqma8mq-mba8mx.dts", "IRQ-C01", ["gpio@23", "gpio@25"]),
    ("imx8mp-hummingboard-iiot.dts", "IRQ-C01", ["light-sensor@44", "accelerometer@53"]),
    # The modem region 0x86000000 + 0x8c00000 of sc7180-idp.dts covers the
    # ipa_fw_mem region of sc7180.dtsi.
    ("sc7180-idp.dts", "MM-002", ["memory@86000000", "memory@8b700000"]),
    # kodiak.dtsi: display-controller@ae01000 { reg = <0 0x0ae01000 0 0x8f030>; } reaches
    # 0x30 bytes into displayport-controller@ae90000; all other SoCs have 0x8f000.
    # These boards enable DisplayPort.
    *((board, "MM-003", ["display-controller@ae01000", "displayport-controller@ae90000"])
      for board in ("qcm6490-fairphone-fp5.dts", "qcm6490-particle-tachyon.dts",
                    "qcs6490-rb3gen2.dts", "qcs6490-thundercomm-*", "sc7280-herobrine-*")),
    # imx95-19x19-evk-sof.dts: the window of the audio firmware, 0x80000000 + 0x6100000, is
    # the one in the example of sound/fsl,imx95-cm7-sof.yaml, so its place in RAM is
    # intended.  But of these 97 MiB only the first 16 (m7_reserved) and what follows them
    # (adma_res) are in /reserved-memory; Linux may use the 81 MiB between.
    ("imx95-19x19-evk-sof.dts", "MM-002", ["memory@80000000", "cm7-cpu@80000000"]),
    ("imx95-19x19-evk-sof.dts", "MM-002", ["cm7-cpu@80000000", "memory@80000000"]),
    # msm8998-sony-xperia-yoshino.dtsi enlarges hyp_mem from 0x600000 to 0x3700000,
    # over three regions of msm8998.dtsi
    *(("msm8998-sony-xperia-yoshino-*", "MM-002", ["memory@85800000", region])
      for region in ("memory@85e00000", "smem-mem@86000000", "memory@86200000")),
]
