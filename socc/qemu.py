"""QEMU launch script and machine generator.

Usage:
    socc generate qemu board.dts [--output launch.sh] [--format cmd|machine-c]

``--format cmd`` starts QEMU's generic ``virt`` machine with the CPU type, core
count and RAM size of the board.  QEMU cannot move the peripherals of ``virt``,
so this runs an arm64 kernel and user space, not the drivers of the board: the
guest uses the device tree that QEMU generates, not the one of the board.

``--format machine-c`` writes the source of a QEMU machine with the CPUs, RAM,
interrupt controller and console UART at the addresses of the board.

Extracted from the device tree: CPU type and count, /memory, the GIC and its
regions, and the console UART from /chosen/stdout-path.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from socc import dt
from socc.model import SoC


# ── CPU mapping ───────────────────────────────────────────────────────────────

# CPU types that the virt machine accepts: virt_get_valid_cpu_types() in
# hw/arm/virt.c, QEMU 11.1
_QEMU_CPUS = ("cortex-a7", "cortex-a15", "cortex-a35", "cortex-a53", "cortex-a55",
              "cortex-a57", "cortex-a72", "cortex-a76", "cortex-a710", "neoverse-n1",
              "neoverse-v1", "neoverse-n2")
_CPUS_32BIT = ("cortex-a7", "cortex-a15")

_UART_MODELS: Dict[str, str] = {
    "arm,pl011":        "pl011",
    "snps,dw-apb-uart": "16550a",
    "ns16550a":         "16550a",
    "ns16550":          "16550a",
}


# ── Data structures ───────────────────────────────────────────────────────────


@dataclass
class QEMUMachineSpec:
    soc_name: str
    cpu_model: str            # e.g. "cortex-a76"
    num_cores: int
    ram_base: int
    ram_size_mb: int
    gic_base: Optional[int]
    gic_dist_size: int = 0x10000
    gic_version: int = 3
    gic_cpu_base: Optional[int] = None  # redistributors (v3) or CPU interface (v2)
    uart_base: Optional[int] = None
    uart_irq: Optional[int] = None   # GIC SPI number
    uart_model: str = "pl011"        # "" if QEMU code for it is not generated
    uart_regshift: int = 0
    extra_notes: List[str] = field(default_factory=list)


# ── DTS extraction helpers ────────────────────────────────────────────────────


def _detect_cpu(model: SoC, notes: List[str]) -> Tuple[str, int]:
    """Return (qemu_cpu_model, num_cores)."""
    cpus = [n for n in model.nodes.values()
            if dt.flatten(n.properties.get("device_type")) == ["cpu"] and model.is_enabled(n)]
    if not cpus:
        notes.append("No CPU nodes in the device tree: using one core of type max.")
        return "max", 1
    types = list(dict.fromkeys(c for n in cpus for c in dt.compatibles(n)[:1]))
    name = types[0].split(",")[-1]
    if len(types) > 1:
        notes.append(f"The board has {', '.join(types)}; QEMU gives all cores one type.")
    if name not in _QEMU_CPUS:
        notes.append(f"QEMU has no model of {types[0]}: using the type max.")
        name = "max"
    return name, len(cpus)


def _detect_memory(model: SoC, notes: List[str]) -> Tuple[int, int]:
    """Return (ram_base, ram_size_bytes)."""
    banks = [r for n in model.nodes.values()
             if n.name.split("@")[0] == "memory" and model.is_enabled(n)
             for r in dt.regions(n) if r[1] > 0]
    if banks:
        if len(banks) > 1:
            notes.append(f"The board has {len(banks)} memory banks; they are joined into one.")
        return min(b[0] for b in banks), sum(b[1] for b in banks)
    notes.append("The device tree has no memory size (the boot loader adds it): "
                 "2 GiB is an assumption.")
    return 0x40000000, 2 << 30


def _detect_gic(model: SoC) -> Optional[Tuple[int, List[Tuple[int, int]]]]:
    """Return (version, regions) of the root interrupt controller."""
    for node in model.nodes.values():
        compat = dt.compatibles(node)
        regions = dt.regions(node)
        if dt.is_gic(node) and "#interrupt-cells" in node.properties and len(regions) > 1:
            # arm,gic.yaml: distributor, CPU interface; arm,gic-v3.yaml:
            # distributor, redistributors
            return (3 if "arm,gic-v3" in compat else 2), regions
    return None


def _detect_uart(model: SoC, notes: List[str]) -> Dict[str, Any]:
    node, _ = dt.console(model)
    if node is None or not dt.regions(node):
        notes.append("The device tree names no console UART (/chosen/stdout-path).")
        return {"uart_model": ""}
    uart_model = next((_UART_MODELS[c] for c in dt.compatibles(node) if c in _UART_MODELS), "")
    if not uart_model:
        notes.append(f"The console {node.path} is a {dt.compatibles(node)[0]}, for which no "
                     "code is generated.")
    # snps-dw-apb-uart.yaml: reg-shift; 0 if absent
    shift = dt.flatten(node.properties.get("reg-shift"))
    irq = next((n - 32 for n in map(dt.gic_number, dt.interrupts(model, node))
                if n is not None and n >= 32), None)
    return {"uart_base": dt.regions(node)[0][0], "uart_irq": irq, "uart_model": uart_model,
            "uart_regshift": shift[0] if shift else 0}


# ── Main API ──────────────────────────────────────────────────────────────────


def build_qemu_spec(soc: SoC) -> QEMUMachineSpec:
    """Extract all QEMU-relevant parameters from the SoC model."""
    notes: List[str] = []
    cpu_model, num_cores = _detect_cpu(soc, notes)
    ram_base, ram_bytes = _detect_memory(soc, notes)
    gic = _detect_gic(soc)
    if gic is None:
        notes.append("No GIC found in the device tree: the addresses of the virt machine are used.")
        gic = (3, [(0x08000000, 0x10000), (0x080a0000, 0xf60000)])
    uart = _detect_uart(soc, notes)
    return QEMUMachineSpec(
        soc_name=soc.name,
        cpu_model=cpu_model,
        num_cores=num_cores,
        ram_base=ram_base,
        ram_size_mb=max(ram_bytes >> 20, 1),
        gic_version=gic[0],
        gic_base=gic[1][0][0],
        gic_dist_size=gic[1][0][1],
        gic_cpu_base=gic[1][1][0],
        # they go into comments of a shell script or C source
        extra_notes=[re.sub(r"[^\x20-\x7e]", " ", n).replace("*/", "* /") for n in notes],
        **uart,
    )


# ── Renderers ─────────────────────────────────────────────────────────────────


def render_qemu_command(spec: QEMUMachineSpec, kernel: str = "Image",
                        dtb: str = "", initrd: str = "") -> str:
    """Render a shell script that starts the virt machine."""
    arm32 = spec.cpu_model in _CPUS_32BIT
    qemu = "qemu-system-arm" if arm32 else "qemu-system-aarch64"
    name = re.sub(r"[^\w.+-]", "_", spec.soc_name)
    lines = [
        "#!/usr/bin/env bash",
        f"# QEMU launch script generated by socc generate qemu for {name}",
        "#",
        "# This is QEMU's generic 'virt' machine with the CPU type, core count and RAM size",
        "# of the board. The peripherals are those of 'virt', not those of the board, and the",
        "# guest gets the device tree that QEMU generates for them. Use it for the kernel core",
        "# and user space, not for board drivers.",
        "#",
        "# KERNEL needs CONFIG_VIRTIO_BLK, CONFIG_VIRTIO_NET and CONFIG_SERIAL_AMBA_PL011.",
        "",
    ]
    lines += [f"# Note: {note}" for note in spec.extra_notes]
    lines += [
        "",
        "set -eu",
        f"KERNEL=${{KERNEL:-{shlex.quote(kernel)}}}",
        "ROOTFS=${ROOTFS:-rootfs.ext4}",
    ]
    if dtb:
        lines += ["# A device tree for the virt machine; the DTB of the board does not work here",
                  f"DTB=${{DTB:-{shlex.quote(dtb)}}}"]
    lines += [
        "",
        f"exec {qemu} \\",
        f"    -machine virt{'' if arm32 else ',gic-version=3'} \\",
        f"    -cpu {spec.cpu_model} \\",
        f"    -smp {spec.num_cores} \\",
        f"    -m {spec.ram_size_mb}M \\",
        "    -nographic \\",
        '    -drive "file=$ROOTFS,format=raw,if=virtio" \\',
        "    -netdev user,id=net0,hostfwd=tcp:127.0.0.1:2222-:22 \\",
        "    -device virtio-net-pci,netdev=net0 \\",
        '    -kernel "$KERNEL" \\',
    ]
    if dtb:
        lines.append('    -dtb "$DTB" \\')
    lines += [
        '    -append "root=/dev/vda rw rootwait console=ttyAMA0 earlycon" \\',
        '    "$@"',
        "",
        "# Leave QEMU with Ctrl-A X. For gdb add: -S -gdb tcp:127.0.0.1:1234",
    ]
    return "\n".join(lines) + "\n"


def render_qemu_machine_c(spec: QEMUMachineSpec) -> str:
    """Render a QEMU machine source file (QEMU 11.1 API)."""
    lower = re.sub(r"\W", "_", spec.soc_name).lower()
    upper = lower.upper()
    v3 = spec.gic_version == 3
    irq = spec.uart_irq if spec.uart_irq is not None else 0
    # num-irq is a multiple of 32; arm,gic-v3 allows 1020 interrupts in all
    spis = min(max(224, (irq // 32 + 1) * 32), 960)
    cpu_base = (spec.gic_cpu_base if spec.gic_cpu_base is not None
                else (spec.gic_base or 0) + spec.gic_dist_size)
    notes = "".join(f"\n * - {note}" for note in spec.extra_notes)
    notes = f"\n *\n * Notes:{notes}" if notes else ""

    if v3:
        gic = f"""\
    redist_region_count = qlist_new();
    qlist_append_int(redist_region_count, smp_cpus);
    qdev_prop_set_array(s->gic, "redist-region-count", redist_region_count);
"""
    else:
        gic = ""
    if spec.uart_base is None or not spec.uart_model:
        uart = "    /* No console UART: see the notes at the top of the file. */"
    elif spec.uart_model == "pl011":
        uart = f"""\
    pl011_create({upper}_UART0_BASE,
                 qdev_get_gpio_in(s->gic, {upper}_UART0_IRQ), serial_hd(0));"""
    else:
        uart = f"""\
    serial_mm_init(sysmem, {upper}_UART0_BASE, {upper}_UART0_REGSHIFT,
                   qdev_get_gpio_in(s->gic, {upper}_UART0_IRQ), 115200,
                   serial_hd(0), DEVICE_LITTLE_ENDIAN);"""

    return f"""\
/*
 * QEMU machine — {spec.soc_name}
 * Generated by socc generate qemu --format machine-c.
 *
 * CPUs, RAM, interrupt controller and console UART only; everything else
 * reads as unassigned memory. Written for the API of QEMU 11.1.
 *
 * To build: copy this file to hw/arm/ of the QEMU source tree, add
 *   arm_common_ss.add(files('<this file>'))
 * to hw/arm/meson.build, and rebuild QEMU.{notes}
 */

#include "qemu/osdep.h"
#include "qemu/units.h"
#include "qapi/error.h"
#include "qobject/qlist.h"
#include "system/address-spaces.h"
#include "system/system.h"
#include "hw/arm/bsa.h"
#include "hw/arm/boot.h"
#include "hw/arm/machines-qom.h"
#include "hw/char/pl011.h"
#include "hw/char/serial-mm.h"
#include "hw/core/boards.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/sysbus.h"
#include "hw/intc/arm_gic.h"
#include "hw/intc/arm_gicv3_common.h"
#include "target/arm/cpu.h"
#include "target/arm/cpu-qom.h"

#define {upper}_RAM_BASE        0x{spec.ram_base:x}ULL
#define {upper}_GIC_DIST_BASE   0x{spec.gic_base or 0:x}ULL
#define {upper}_{'GIC_REDIST_BASE' if v3 else 'GIC_CPU_BASE   '} 0x{cpu_base:x}ULL
#define {upper}_NUM_SPIS        {spis}
#define {upper}_UART0_BASE      0x{spec.uart_base or 0:x}ULL
#define {upper}_UART0_IRQ       {irq}  /* GIC SPI number */
#define {upper}_UART0_REGSHIFT  {spec.uart_regshift}

#define TYPE_{upper}_MACHINE MACHINE_TYPE_NAME("{lower}")
OBJECT_DECLARE_SIMPLE_TYPE({upper}MachineState, {upper}_MACHINE)

struct {upper}MachineState {{
    MachineState parent;
    ARMCPU      *cpus[{spec.num_cores}];
    DeviceState *gic;
}};

static void {lower}_create_gic({upper}MachineState *s, unsigned smp_cpus)
{{
    /* Generic timer outputs of the CPU, in the order of GTIMER_* */
    static const int timer_irqs[] = {{
        ARCH_TIMER_NS_EL1_IRQ, ARCH_TIMER_VIRT_IRQ,
        ARCH_TIMER_NS_EL2_IRQ, ARCH_TIMER_S_EL1_IRQ,
    }};
    static const int outputs[] = {{
        ARM_CPU_IRQ, ARM_CPU_FIQ, ARM_CPU_VIRQ, ARM_CPU_VFIQ,
    }};
    SysBusDevice *gicbusdev;
{'    QList *redist_region_count;' + chr(10) if v3 else ''}    unsigned i, n;

    s->gic = qdev_new({'gicv3_class_name' if v3 else 'gic_class_name'}());
    qdev_prop_set_uint32(s->gic, "revision", {spec.gic_version});
    qdev_prop_set_uint32(s->gic, "num-cpu", smp_cpus);
    /* 32 SGIs and PPIs, then the SPIs */
    qdev_prop_set_uint32(s->gic, "num-irq", {upper}_NUM_SPIS + 32);
{gic}
    gicbusdev = SYS_BUS_DEVICE(s->gic);
    sysbus_realize_and_unref(gicbusdev, &error_fatal);
    sysbus_mmio_map(gicbusdev, 0, {upper}_GIC_DIST_BASE);
    sysbus_mmio_map(gicbusdev, 1, {upper}_{'GIC_REDIST_BASE' if v3 else 'GIC_CPU_BASE'});

    for (i = 0; i < smp_cpus; i++) {{
        DeviceState *cpudev = DEVICE(s->cpus[i]);
        int intidbase = {upper}_NUM_SPIS + i * GIC_INTERNAL;

        /* ARCH_TIMER_*_IRQ are interrupt IDs, so they include the 16 SGIs */
        for (n = 0; n < ARRAY_SIZE(timer_irqs); n++) {{
            qdev_connect_gpio_out(cpudev, n,
                qdev_get_gpio_in(s->gic, intidbase + timer_irqs[n]));
        }}
        for (n = 0; n < ARRAY_SIZE(outputs); n++) {{
            sysbus_connect_irq(gicbusdev, i + n * smp_cpus,
                               qdev_get_gpio_in(cpudev, outputs[n]));
        }}
    }}
}}

static void {lower}_machine_init(MachineState *machine)
{{
    static struct arm_boot_info boot_info;
    {upper}MachineState *s = {upper}_MACHINE(machine);
    MemoryRegion *sysmem = get_system_memory();
    unsigned n;

    for (n = 0; n < machine->smp.cpus; n++) {{
        Object *cpuobj = object_new(machine->cpu_type);
        if (object_property_find(cpuobj, "has_el3")) {{
            object_property_set_bool(cpuobj, "has_el3", false, &error_fatal);
        }}
        qdev_realize(DEVICE(cpuobj), NULL, &error_fatal);
        s->cpus[n] = ARM_CPU(cpuobj);
    }}

    memory_region_add_subregion(sysmem, {upper}_RAM_BASE, machine->ram);
    {lower}_create_gic(s, machine->smp.cpus);

{uart}

    boot_info.ram_size = machine->ram_size;
    boot_info.board_id = -1;
    boot_info.loader_start = {upper}_RAM_BASE;
    boot_info.psci_conduit = QEMU_PSCI_CONDUIT_SMC;
    arm_load_kernel(s->cpus[0], machine, &boot_info);
}}

static void {lower}_machine_class_init(ObjectClass *oc, const void *data)
{{
    MachineClass *mc = MACHINE_CLASS(oc);

    mc->desc             = "{spec.soc_name} (generated by socc)";
    mc->init             = {lower}_machine_init;
    mc->default_cpus     = {spec.num_cores};
    mc->min_cpus         = 1;
    mc->max_cpus         = {spec.num_cores};
    mc->default_ram_size = {spec.ram_size_mb}ULL * MiB;
    mc->default_ram_id   = "{lower}.ram";
    mc->default_cpu_type = ARM_CPU_TYPE_NAME("{spec.cpu_model}");
}}

static const TypeInfo {lower}_machine_typeinfo = {{
    .name          = TYPE_{upper}_MACHINE,
    .parent        = TYPE_MACHINE,
    .instance_size = sizeof({upper}MachineState),
    .class_init    = {lower}_machine_class_init,
    .interfaces    = {'arm' if spec.cpu_model in _CPUS_32BIT else 'aarch64'}_machine_interfaces,
}};

static void {lower}_machine_register_types(void)
{{
    type_register_static(&{lower}_machine_typeinfo);
}}
type_init({lower}_machine_register_types)
"""
