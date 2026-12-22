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
    # Pads of two devices; pinctrl refuses them to the one that probes last.
    # imx8mp-kontron-osm-s.dtsi: gpio1grp, selected by &gpio1, has GPIO1_IO00 and
    # GPIO1_IO01, which the resets of the PHYs need (ethphy1grp and ethphy0grp)
    ("imx8mp-kontron-bl-osm-s.dts", "PIN-203", "ethernet-phy@*"),
    ("imx8mp-kontron-smarc-eval-carrier.dts", "PIN-203", "ethernet-phy@*"),
    # imx8mm-innocomm-wb15.dtsi: usdhc2-gpio-grp of the SD card has SD2_RESET_B, the
    # enable pin of regulator-vsd-3v3
    ("imx8mm-innocomm-wb15-evk.dts", "PIN-203", "*"),
    # &pwm1 and the ADC both select SPDIF_EXT_CLK
    ("imx8mn-dimonoff-gateway-evk.dts", "PIN-203", "*"),
    # imx8mn-var-som.dtsi enables &sai5 and a CAN controller, whose pads the board uses for
    # its interrupts, keys and rotary encoder
    ("imx8mn-rve-gateway.dts", "PIN-203", "*"),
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
    # ── errors on the boards of gen_soc_data.CHECK_SOCS ──
    # cpu@1 { reg = <0x100>; }, numbered instead of named after reg
    *(("bcm2712-*", "MM-006", f"cpu@{n}") for n in (1, 2, 3)),
    *(("mt6779-*", "MM-006", f"cpu@{n}") for n in range(1, 8)),
    *(("tegra186-*", "MM-006", f"cpu@{n}") for n in (2, 3, 4, 5)),
    # imx8qxp-ss-vpu.dtsi gives &vpu_core0 and &vpu_core1 another reg (0x2d040000)
    ("imx8qxp-*", "MM-006", "vpu-core@2d0[89]0000"),
    ("imx8dx-*", "MM-006", "vpu-core@2d0[89]0000"),
    ("imx8dxp-*", "MM-006", "vpu-core@2d0[89]0000"),
    # partition@1 { reg = <0x800000 0x800000>; }
    ("imx91-11x11-frdm-s.dts", "MM-006", "partition@[1234]"),
    # frame@b120000 { reg = <0x0b121000 0x1000>, ... }
    *((f"ipq{n}-*", "MM-006", "frame@b120000") for n in ("5018", "5332", "6018", "8074", "9574")),
    # ipq5332-rdp-common.dtsi enables &qpic_nand on GPIO 8 to 13, these boards also
    # the eMMC, which needs the same pads
    *((f"ipq5332-rdp{n}.dts", "PIN-203", "spi@79b0000") for n in ("441", "468", "474")),
    # channel@131 { reg = <ADC5_AMUX_THM1_100K_PU>; } (0x83): decimal unit address
    ("ipq8074-hk01.dts", "MM-006", "channel@*"),
    ("qcs404-*", "MM-006", "channel@*"),
    # base2@208 { reg = <0x209 2>; }
    ("qcs404-*", "MM-006", "base2@208"),
    # serdes0_qsgmii_link: phy@1 { reg = <2>; }
    ("k3-j7200-common-proc-board.dts", "MM-006", "phy@1"),
    # icssg1_mem: memories@b100000 { reg = <0x0 0x2000>, ... }
    ("k3-j721e-*", "MM-006", "memories@b100000"),
    # ls1046mdio1: mdio@1 { reg = <0x20>; }
    ("fsl-ls1046a-qds.dts", "MM-006", "mdio@1"),
    # msm8916-modem-qdsp6.dtsi: dai@20 { reg = <TERTIARY_MI2S_TX>; } (21; 20 is RX)
    ("msm89[1-3]*", "MM-006", "dai@20"),
    ("msm8216-*", "MM-006", "dai@20"),
    # dai@20 { reg = <SECONDARY_MI2S_RX>; } (18)
    ("qrb4210-rb2.dts", "MM-006", "dai@20"),
    # msm8916-motorola-common.dtsi: rmi4-f11@11 { reg = <11>; }, 0x11 on other boards
    ("msm8916-motorola-*", "MM-006", "rmi4-f11@11"),
    # &blsp_uart2 { status = "okay"; } without pins, unlike the other MSM8916 boards
    ("msm8916-wiko-chuppito.dts", "PIN-301", "serial@78b0000"),
    # The same: &uart0, &spi0 and &epwm0
    ("mt6795-evb.dts", "PIN-301", "serial@11002000"),
    ("mt8183-evb.dts", "PIN-301", "serial@11002000"),
    ("mt8183-pumpkin.dts", "PIN-301", "serial@11002000"),
    ("mt8195-cherry-*", "PIN-301", "serial@11001100"),
    ("mt7986a-acelink-ew-7886cax.dts", "PIN-301", "spi@1100a000"),
    ("k3-am625-tqma62xx-mba62xx.dts", "PIN-301", "pwm@230[01]0000"),
    # touchscreen-pins and sdio-pins both have GPIO102
    ("mt6795-sony-xperia-m5.dts", "PIN-203", "mmc@11250000"),
    # sysirq: interrupt-controller@10200620 { reg = <0 0x10220620 0 0x20>, ... }
    ("mt6797-*", "MM-006", "interrupt-controller@10200620"),
    # switch@0 { reg = <31>; }
    ("mt7986[ab]-rfb.dts", "MM-006", "switch@0"),
    # mt8186-corsola-starmie.dtsi: `/delete-node/ pp3300_disp_x;` lacks the &, so the
    # regulator of mt8186-corsola.dtsi stays and claims GPIO153 as well
    ("mt8186-corsola-starmie-*", "PIN-203", "en-regulator-pp6000-mipi-disp"),
    # ipa-gsi@8a3a0000 { reg = <0x0 0x8a310000 ...>; }
    ("sar2130p-*", "MM-006", "ipa-gsi@8a3a0000"),
    # gpu-speed-bin@41a0 { reg = <0x41a2 0x2>; }, hstx-trim@240 { reg = <0x243 0x1>; }
    ("sd[am]6*", "MM-006", "gpu-speed-bin@41a0"),
    ("sd[am]6*", "MM-006", "hstx-trim@240"),
    # talos.dtsi: hstx-trim@1f8 { reg = <0x1fb 0x1>; }
    ("qcs615-*", "MM-006", "hstx-trim@1f8"),
    ("talos-*", "MM-006", "hstx-trim@1f8"),
    # framebuffer@9d400000 { reg = <0 0x5c000000 ...>; }
    ("sm4250-oneplus-billie2.dts", "MM-006", "framebuffer@9d400000"),
    # channel@503 { reg = <ADC5_GEN3_DIE_TEMP(PMK8550VE_SID)>; } (0x803)
    ("sm8650-hdk.dts", "MM-006", "channel@503"),
    ("sm8650-qrd.dts", "MM-006", "channel@503"),
    ("sm8650-valve-deckard.dts", "MM-006", "channel@503"),
    # hamoa-pmics.dtsi, pmk8550_gpios: gpio@8800 { reg = <0xb800>; }
    *((f"{name}-*", "MM-006", "gpio@8800")
      for name in ("hamoa", "x1e*", "x1p*", "purwa")),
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
    # The same on the boards of gen_soc_data.CHECK_SOCS
    # Core regulators without vin-supply on boards whose other regulators have one
    ("*", "PD-007", "max77621@1b"), ("*", "PD-007", "regulator@1c"),
    ("*", "PD-007", "regulator-0v9"), ("*", "PD-007", "regulator-1-2"), ("*", "PD-007", "regulator-6"),
    ("*", "PD-007", "regulator-rtmr0-1p15"), ("*", "PD-007", "regulator-rtmr1-1p15"),
    ("*", "PD-007", "regulator-rtmr2-1p15"), ("*", "PD-007", "regulator-v0p9"),
    ("*", "PD-007", "regulator-vcc-1v2-hdmi"), ("*", "PD-007", "regulator-vdd-cdc-1v2-aud"),
    ("*", "PD-007", "regulator-vdd-cpu-fixed"), ("*", "PD-007", "regulator-vdd-gpu"),
    ("*", "PD-007", "regulator-vsys-io-1v2"), ("*", "PD-007", "regulator@40"),
    ("*", "PD-007", "regulator@43"), ("*", "PD-007", "regulator@60"),
    # qcs8550-rb5gen2.dts: pcie_upd_3p3 has vin-supply = <&pcie_upd_1p05>
    ("*", "PD-007", "regulator-pcie-upd-3p3"),
    # Switchable rails of a peripheral that are regulator-always-on
    ("*", "PWR-101", "dcdc1"), ("*", "PWR-101", "ldo5"), ("*", "PWR-101", "regulator-3"),
    ("*", "PWR-101", "regulator-4"), ("*", "PWR-101", "regulator-audio-pwr"),
    ("*", "PWR-101", "regulator-fec-phy"), ("*", "PWR-101", "regulator-modem-vbat"),
    ("*", "PWR-101", "regulator-sdcard-en"), ("*", "PWR-101", "regulator-usb-host-vbus"),
    ("*", "PWR-101", "regulator-usbh-vbus"), ("*", "PWR-101", "regulator-vdd-3v3"),
    ("*", "PWR-101", "regulator-vdd-3v3-lp0"), ("*", "PWR-101", "regulator-vdd-3v3-sys"),
    ("*", "PWR-101", "regulator-vdd-5v0-sys"), ("*", "PWR-101", "regulator-vselect"),
    ("*", "PWR-101", "regulator-wcn-3p3"),
    # polling-delay-passive = <0> with sensors that have no interrupt:
    # mt8395-kontron-3-5-sbc-i1200.dts and nord-ride.dts
    ("*", "THM-003", "cpu-thermal"), ("*", "THM-003", "pcb-bottom-thermal"),
    ("*", "THM-003", "pcb-top-thermal"), ("*", "THM-003", "sdram0-thermal"),
    ("*", "THM-003", "sdram1-thermal"), ("*", "THM-003", "ufs-thermal"),
    # ── references ──
    # sdx75.dtsi: interconnects = <&system_noc MASTER_SDCC_1 &mc_virt SLAVE_EBI1>, ... without
    # the tags that #interconnect-cells = <2> needs; every other node of the file has them
    ("sdx75-idp.dts", "REF-101", "mmc@8804000"),
    # Enabled, but what it needs is not:
    # imx8mm-tqma8mqml.dtsi leaves reg_usdhc2_vqmmc to the board, as imx8mm-tqma8mqml-mba8mx.dts
    # shows; the board enables &usdhc2 only
    ("imx8mm-phg.dts", "REF-102", "mmc@30b50000"),
    # msm8998-clamshell.dtsi: &mmcc { status = "disabled"; }, the board: &venus { status = "okay"; }
    ("msm8998-lenovo-miix-630.dts", "REF-102", "video-codec@cc00000"),
    # The board disables vreg_lvs1a_1p8, which feeds cam_vio_vreg of msm8998-sony-xperia-yoshino.dtsi
    ("msm8998-sony-xperia-yoshino-lilac.dts", "REF-102", "cam-vio-vreg"),
    # rk3566-bigtreetech-cb2.dtsi, pwm-fan: pwms = <&pwm7 0 50000 0>, and nothing enables &pwm7
    ("rk3566-bigtreetech-*.dts", "REF-102", "pwm-fan"),
    # adc-keys-0 { io-channels = <&saradc 1>; }, and nothing enables &saradc
    ("rk3588-firefly-itx-3588j.dts", "REF-102", "adc-keys-0"),
    # &usb_1_qmpphy { status = "disabled"; } but still in phys of &usb_1_dwc3 (sm8150.dtsi)
    ("sa8155p-adp.dts", "REF-102", "usb@a600000"),
    # &usb_host0_xhci is enabled with u2phy0_host, of which the board enables the port only,
    # not the PHY itself (&usb2phy0)
    ("rk3566-box-demo.dts", "REF-102", "usb@fd000000"),
    # &usb_2_hsphy uses the repeater in smb2370_l_e2.  The board enables the repeater, but not
    # the PMIC around it, which smb2370.dtsi disables
    ("glymur-lenovo-yoga-slim7x.dts", "REF-102", "phy@88e0000"),
    # &dsi0 { status = "okay"; }, and nothing enables &mipi_tx0
    ("mt6795-sony-xperia-m5.dts", "REF-102", "dsi@1401b000"),
    # &wifi { status = "okay"; }: its reset line is one of the watchdog, which stays disabled
    ("mt7986[ab]-rfb.dts", "REF-102", "wifi@18000000"),
    # Sound cards with a part that is disabled: &i2s0_8ch in rk3566-lubancat-1.dts,
    # rk3566-radxa-cm3-io.dts and rk3568-lubancat-2.dts, &i2s2 in rk3399-orangepi.dts, &sai6 in
    # rk3576-khadas-edge-2l.dts, &i2s0_8ch in rk3588s-evb1-v10.dts
    *((board, "REF-102", "simple-audio-card,cpu") for board in (
        "rk3566-lubancat-1.dts", "rk3566-radxa-cm3-io.dts", "rk3568-lubancat-2.dts", "rk3399-orangepi.dts",
        "rk3576-khadas-edge-2l.dts", "rk3588s-evb1-v10.dts")),
    # The boards disable the wm8904 codec and &sai5 of imx8mn-var-som.dtsi, but not the card
    ("imx8mn-rve-gateway.dts", "REF-102", "simple-audio-card,codec"),
    ("imx8mn-dimonoff-gateway-evk.dts", "REF-102", "simple-audio-card,*"),
    # dai-link-4 of the card reads &hdmi_tx, which the board does not enable
    ("meson-gxm-rbox-pro.dts", "REF-102", "codec-0"),
    # The card has links to &lpass_codec, which only other boards enable
    ("apq8016-schneider-hmibsc.dts", "REF-102", "codec"),
    # sc7280-idp.dtsi, dai-link@1: sound-dai = <&mdss_dp>; the boards leave DisplayPort off
    ("sc7280-*.dts", "REF-102", "codec"),
    # &tsadc or &tmu is disabled, so Linux has no thermal zones: rk3588-base.dtsi and others
    # leave it to the board, fsl-ls1028a-tqmls1028a.dtsi switches it off
    ("fsl-ls1028a-tqmls1028a-*.dts", "REF-102", "ddr-thermal"),
    *((board, "REF-102", "cpu-thermal") for board in (
        "rk3368-lion-haikou.dts", "rk3368-orion-r68-meta.dts", "rk3399-evb.dts", "rk3566-tinker-board-3*.dts")),
    *((board, "REF-102", "package-thermal") for board in (
        "rk3588-evb2-v10.dts", "rk3588-firefly-itx-3588j.dts", "rk3588s-radxa-cm5-io.dts")),
    # Fewer clocks than clock-names: "armpll" of cpu@1 to cpu@3 in mt8365.dtsi and of cpu@3 in
    # mt8516.dtsi and mt8167.dtsi, "enet_out" of &fec1 in imx8mm-tx8m-1610.dtsi
    ("mt8365-evk.dts", "REF-103", "cpu@[123]"),
    ("mt8516-pumpkin.dts", "REF-103", "cpu@3"),
    ("mt8167-pumpkin.dts", "REF-103", "cpu@3"),
    ("imx8mm-tx8m-1610-*.dts", "REF-103", "ethernet@30be0000"),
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
    # sdm630-sony-xperia-nile.dtsi does the same with qhee_code of sdm630.dtsi
    *(("sdm630-sony-xperia-*", rule, ["qhee-code@85800000", region]) for rule, region in (
        ("MM-002", "memory@85e00000"), ("MM-002", "smem-mem@86000000"), ("MM-003", "memory@86200000"))),
    # The framebuffer has 2160 lines, the memory reserved for it still 1920;
    # sdm630-sony-xperia-ganges-kirin.dts changes both
    ("sdm630-sony-xperia-nile-voyager.dts", "MM-002", ["splash@9d400000", "framebuffer@9d400000"]),
    # rmtfs_mem 0xf8b00000 + 0x280000 is in oem_vm_mem 0xf8400000 + 0x4800000 of sm8550.dtsi
    ("sm8550-sony-xperia-yodo-pdx234.dts", "MM-002", ["oem-vm-region@f8400000", "memory@f8b00000"]),
    # dsp_reserved, 0x92400000 + 0x2000000 in imx8qxp.dtsi, covers what the board reserves
    # for the virtio of the DSP.  imx8qm-var-som.dtsi with the same regions has 0x1000000.
    *(("imx8qxp-mek.dts", "MM-002", ["dsp@92400000", region]) for region in (
        "vdev0vring0@942f0000", "vdev0vring1@942f8000", "vdev0buffer@94300000")),
    # rtc: interrupts = <0 150 4>, "IRQ10_B".  SPI 150 is a context interrupt of the SMMU;
    # extirq in fsl-ls1088a.dtsi has external interrupt 10 on SPI 10.
    ("fsl-ls1088a-qds.dts", "IRQ-C01", ["rtc@51", "iommu@5000000"]),
    # 1 GiB of RAM from 0, although the registers begin at 0x3f000000 (bcm2837.dtsi).
    # bcm2711-rpi.dtsi has size 0, "Will be filled by the bootloader".
    *((f"bcm2837-rpi-{board}*", "MM-002", ["memory@0", "timer@7e003000"]) for board in ("2-b", "3-b", "cm3")),
    # lvts has 0x1000 bytes; mt8183, mt8188, mt8192 and mt8195.dtsi have 0xc00, up to svs
    ("mt8186-*", "MM-002", ["thermal-sensor@1100b000", "svs@1100bc00"]),
    # no entry for main_esm in the ranges of k3-am65.dtsi; j7200, j721e, j721s2 and j784s4
    # have one for theirs ("ESM")
    ("k3-am65*", "MM-007", ["esm@700000"]),
    # Edge-triggered outputs on one pin again.  gpio-davinci.c has no level interrupts, so
    # the K3 boards cannot do better with this wiring.
    ("k3-am642-hummingboard-t-*", "IRQ-C01", ["humidity-sensor@41", "light-sensor@44"]),
    ("k3-am642-hummingboard-t.dts", "IRQ-C01", ["humidity-sensor@41", "light-sensor@44"]),
    ("k3-j7200-common-proc-board.dts", "IRQ-C01", ["pmic@48", "pmic@4c"]),
    ("k3-j721e-common-proc-board.dts", "IRQ-C01", ["pmic@48", "pmic@4c"]),
    ("k3-j721e-sk.dts", "IRQ-C01", ["pmic@48", "pmic@4c"]),
    ("k3-j721s2-common-proc-board.dts", "IRQ-C01", ["pmic@48", "pmic@4c", "pmic@58"]),
    ("k3-am68-phyboard-izar.dts", "IRQ-C01", ["gpio@20", "gpio@22"]),
]
