"""Thermal management validation rules (THM series).

These rules verify that the thermal zones, trip points, and cooling-device
bindings described in a Device Tree are physically safe and correctly linked.

Rules
─────
THM-001  Trip of an on-die sensor above what mainline uses, or at Tj_MAX
THM-002  On-die thermal zone has no critical trip point (no last resort shutdown)
THM-003  Passive zone is not polled and its sensor has no interrupt
THM-005  On-die zone has a passive trip but nothing to cool with
THM-006  CPU zone has no trips at all
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterator, List, Optional, Tuple

from socc.model import SoC, ThermalTrip, ThermalZone, Violation
from socc.rules._mainline import mainline_data
from socc.rules._vendor_tree import is_like_mainline, is_vendor_tree
from socc.rules._scmi import SENSOR, is_scmi_protocol
from socc.rules.base import BaseRule, CheckContext


# ── Known Tj_MAX database (millicelsius) ──────────────────────────────────────
# Unverified; used only for SoCs without `max_trip` in their data file.
# Rule uses _default for unrecognised SoCs.
_TJ_MAX_MC: Dict[str, int] = {
    # Rockchip
    "rk3588":       125_000,
    "rk3588s":      125_000,
    "rk3576":       125_000,
    "rk3568":       125_000,
    "rk3566":       125_000,
    "rk3399":       125_000,
    "rk3328":       125_000,
    "rk3528":       125_000,
    # NXP i.MX8M family
    "imx8mp":       105_000,
    "imx8mq":       105_000,
    "imx8mm":       105_000,
    "imx8mn":       105_000,
    "imx8ulp":      105_000,
    "imx93":        105_000,
    # Allwinner
    "sun50i-h616":  110_000,
    "sun50i-h618":  110_000,
    "sun50i-h6":    110_000,
    "sun50i-a64":   125_000,
    "sun8i-h3":     125_000,
    # Amlogic
    "meson-g12b":   125_000,
    "meson-g12a":   125_000,
    "meson-sm1":    125_000,
    "meson-gxbb":   125_000,
    "meson-gxl":    125_000,
    # Qualcomm
    "sdm845":       125_000,
    "sm8250":       125_000,
    "sm8350":       125_000,
    "sm8450":       125_000,
    "sc7180":       125_000,
    "sc7280":       125_000,
    # Fallback
    "_default":     125_000,
}

# The highest on-die trip of any SoC in socc/data/soc: gpu0-thermal of imx8qm.dtsi and
# cpu-thermal of imx8qxp.dtsi.  For SoCs of which mainline has no trip or socc no data.
_HIGHEST_TRIP_MC = 127_000


def _tj_max(soc_name: str, default: Optional[int] = _TJ_MAX_MC["_default"]) -> Optional[int]:
    """Return the Tj_MAX (millicelsius) for *soc_name*, else *default*."""
    # Try exact match, then prefix match
    if soc_name in _TJ_MAX_MC:
        return _TJ_MAX_MC[soc_name]
    for key, val in _TJ_MAX_MC.items():
        if key != "_default" and soc_name.startswith(key):
            return val
    return default


def _sensors(model: SoC, zone_name: str) -> list:
    """(node, specifier) a zone reads; the node is None if it does not resolve."""
    zone = model.nodes.get(f"/thermal-zones/{zone_name}")
    if zone is None:
        return []
    return [(sensor, args) for _, sensor, args in model.phandle_args(
        zone.properties.get("thermal-sensors", []), "#thermal-sensor-cells")]


def _sensor_has_interrupt(model: SoC, zone_name: str) -> bool:
    """True if every sensor of the zone has an interrupt.

    thermal-zones.yaml: a delay of 0 "disables the polling timers ... and assumes
    that the thermal sensors in this zone support interrupts".  That holds for
    cpu0-thermal in sun50i-a64.dtsi (thermal-sensor@1c25000) and quiet-thermal in
    qcm6490-fairphone-fp5.dts (adc-tm@3400).
    """
    sensors = _sensors(model, zone_name)
    return bool(sensors) and all(
        sensor is not None and {"interrupts", "interrupts-extended"} & set(sensor.properties)
        for sensor, _ in sensors)


def sensor_is_on_die(model: SoC, zone_name: str, data: Dict[str, Any]) -> bool:
    """False if the zone reads a sensor of another chip or a board thermistor.

    Basis: sm8250.dtsi, cpu0-thermal reads <&tsens0 1>, a register block of the
    SoC.  pm8150.dtsi, pm8150-thermal reads a temp-alarm@2400 below spmi@c440000,
    and sc7180-trogdor-coachz.dtsi, skin-temp-thermal an ADC input of the PMIC.
    sm7225-fairphone-fp4.dts uses "generic-adc-thermal" nodes, which have
    io-channels.  The junction limit of the SoC says nothing about those.
    A sensor behind SCMI firmware does not tell where it is.  The SoC dtsi only
    uses its own (`scmi_soc_sensors` in *data*, the data file): imx95.dtsi has 0
    and 1, and imx95-19x19-evk.dts adds 2 to 4 for the PF09 and PF53 PMICs.
    An unresolved sensor counts as on-die, so that the zone is still checked.
    """
    for sensor, args in _sensors(model, zone_name):
        if sensor is None:
            continue
        if "io-channels" in sensor.properties:
            return False
        if (is_scmi_protocol(sensor, SENSOR) and "scmi_soc_sensors" in data
                and args[:1] and args[0] not in data["scmi_soc_sensors"]):
            return False
        while sensor is not None:
            if re.match(r"(i2c|spi|spmi)(@|-?\d|$)", sensor.name):
                return False
            sensor = sensor.parent
    return True


def on_die_trips(model: SoC, data: Dict[str, Any]) -> Iterator[Tuple[ThermalZone, ThermalTrip]]:
    """Trips of all zones that read an on-die sensor.

    Shared with scripts/gen_soc_data.py so that the limit and the check always
    look at the same trips.
    """
    for zone_name, zone in model.thermal_zones.items():
        if sensor_is_on_die(model, zone_name, data):
            for trip in zone.trips:
                yield zone, trip


def uncooled_trips(model: SoC, data: Dict[str, Any]) -> Dict[str, List[str]]:
    """{on-die zone: its passive trips} of the zones without a cooling device.

    Shared with scripts/gen_soc_data.py, which applies it to the SoC dtsi.
    """
    trips: Dict[str, List[str]] = {}
    for zone, trip in on_die_trips(model, data):
        if trip.trip_type == "passive" and not zone.cooling_devices:
            trips.setdefault(zone.name, []).append(trip.name)
    return trips


def _another_zone_protects(model: SoC, data: Dict[str, Any], trip_type: str) -> bool:
    """True if some on-die zone has a critical trip or a cooled passive one.

    Used where mainline does not tell which zones the SoC .dtsi leaves without: there a
    sensor of a secondary block, such as aoss0-thermal in sm8550.dtsi or fman-thermal in
    fsl-ls1043a.dtsi, is a choice of the SoC if the CPU zone does the job.
    """
    return any(trip.trip_type == trip_type and (trip_type == "critical" or zone.cooling_devices)
               for zone, trip in on_die_trips(model, data))


def _is_unprotected_cpu(model: SoC, zone_name: str) -> bool:
    """True for a zone of a CPU if no zone of the same CPU has a critical trip.

    Other zones do not stand in for cpu-thermal in imx8mp.dtsi or cpu0-thermal in
    imx8qm.dtsi.  Not meant are cpuss0-thermal in sm8550.dtsi, the logic around the CPUs,
    and cpub_idle_zone next to cpub_thermal_zone in sun60iw2p1.dtsi of Allwinner's kernel.
    """
    cpu = re.match(r"cpu(?!ss|llc)[a-z0-9]*", zone_name)
    return cpu is not None and not any(
        zone.critical_trip and re.split("[-_]", name)[0] == cpu.group()
        for name, zone in model.thermal_zones.items())


# ─────────────────────────────────────────────────────────────────────────────


class THM001CriticalTripOverTjMax(BaseRule):
    """THM-001: On-die trip temperature too high.

    The limit is the highest trip that any mainline board of the SoC uses for an
    on-die sensor (`max_trip` in the data file), e.g. 110 °C critical in
    sun50i-h616.dtsi and 115 °C in sun50i-h6.dtsi.  SoCs without that value are
    compared with the Tj_MAX table above, and a SoC that is not in it with the highest
    trip of any SoC (the 125 °C critical trip of mt7986a.dtsi is what its maker chose).
    """

    code = "THM-001"
    name = "Critical Trip Temp Exceeds Tj_MAX"
    description = (
        "A trip point of an on-die sensor is above every trip that mainline "
        "boards of the SoC use, or at the SoC's maximum junction temperature "
        "(Tj_MAX) where mainline gives no value."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if not model.thermal_zones:
            return violations

        data = mainline_data(context.soc_name)
        used = data.get("max_trip")
        if used:
            limit = used["millicelsius"]
            if is_vendor_tree(model):
                # Its maker may know better than the mainline boards: 110 °C on the
                # BCM2711 in Raspberry Pi's kernel, 90 °C in mainline.  260 °C in
                # axg_s400.dts of Khadas is above any SoC.
                limit = max(limit, _TJ_MAX_MC["_default"])
            for zone, trip in on_die_trips(model, data):
                if trip.temperature > limit:
                    violations.append(self._create_violation(
                        message=(
                            f"Thermal zone '{zone.name}': trip '{trip.name}' temperature "
                            f"{trip.temperature / 1000:g}°C is above {used['millicelsius'] / 1000:g}°C, the "
                            f"highest on-die trip on {used['boards']} mainline "
                            f"{context.soc_name} board(s)."
                        ),
                        impact="The trip may fire too late to protect the SoC.",
                        suggestion="Check the junction limit in the datasheet and lower the trip.",
                        location=f"/thermal-zones/{zone.name}/trips/{trip.name}",
                        affected_nodes=[zone.name],
                    ))
            return violations

        if model.nodes and _tj_max(context.soc_name, None) is None:
            for zone, trip in on_die_trips(model, data):
                # Firmware does not tell whether its sensor is on the die: imx95-19x19-evk.dts
                # has 155 °C for its PMICs
                if trip.temperature > _HIGHEST_TRIP_MC and not any(
                        sensor is not None and is_scmi_protocol(sensor, SENSOR)
                        for sensor, _ in _sensors(model, zone.name)):
                    violations.append(self._create_violation(
                        message=(
                            f"Thermal zone '{zone.name}': trip '{trip.name}' temperature "
                            f"{trip.temperature / 1000:g}°C is above {_HIGHEST_TRIP_MC / 1000:g}°C, the "
                            f"highest on-die trip of any SoC in mainline."
                        ),
                        impact="The trip may fire too late to protect the SoC.",
                        suggestion="Check the junction limit in the datasheet and lower the trip.",
                        location=f"/thermal-zones/{zone.name}/trips/{trip.name}",
                        affected_nodes=[zone.name],
                    ))
            return violations
        tj_max = _tj_max(context.soc_name)

        for zone, trip in on_die_trips(model, data):
            zone_name = zone.name
            if trip.temperature >= tj_max:
                violations.append(self._create_violation(
                    message=(
                        f"Thermal zone '{zone_name}': trip '{trip.name}' "
                        f"temperature {trip.temperature // 1000}°C ≥ "
                        f"Tj_MAX {tj_max // 1000}°C for {context.soc_name}."
                    ),
                    impact=(
                        "The trip may fire too late to protect the SoC.  The limit is an "
                        "assumed value, not from a datasheet."
                    ),
                    suggestion=(
                        f"Set temperature ≤ {(tj_max - 5_000) // 1000}°C "
                        f"({tj_max - 5_000} in DTS millicelsius units)."
                    ),
                    location=f"/thermal-zones/{zone_name}/trips/{trip.name}",
                    affected_nodes=[zone_name],
                ))
        return violations


class THM002MissingCriticalTrip(BaseRule):
    """THM-002: Thermal zone lacks a critical trip point.

    An on-die zone without a *critical* trip never triggers the shutdown of
    Linux.  Not reported: zones that read another chip or a board thermistor
    (sc7180-trogdor-coachz.dtsi, skin-temp-thermal), and zones whose trips are
    all "hot", which only notify (sdm845.dtsi, aoss0-thermal and others next to
    cpu0-thermal, which has the critical trip).

    Nor are zones that have no critical trip in the SoC dtsi itself
    (`zones_without_critical` in the data file): lemans.dtsi has none in any zone,
    sm8450.dtsi has "passive" trips without cooling device in aoss0-thermal, and
    msm8996.dtsi has critical trips in the CPU zones but not in gpu-top-thermal.
    The same goes for zones that the dtsi leaves without trips and no mainline board
    gives a critical one: tj-thermal of tegra234.dtsi only runs a fan
    (tegra234-p3701-0000.dtsi).
    An overlay may add trips to a zone of the base tree
    (imx93-phyboard-nash-pwm-fan.dtso).
    """

    code = "THM-002"
    name = "Thermal Zone Missing Critical Trip"
    description = (
        "A thermal zone defines trips but none of them is of type 'critical'. "
        "Without a critical trip, there is no hardware-enforced last-resort "
        "shutdown path."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        data = mainline_data(context.soc_name)
        designed = (not is_like_mainline(model, context.soc_name)
                    and _another_zone_protects(model, data, "critical"))
        for zone_name, zone in model.thermal_zones.items():
            if not zone.trips:
                continue  # empty zone — THM-003 may catch it
            if (zone_name in data.get("zones_without_critical", ())
                    or designed and not _is_unprotected_cpu(model, zone_name)):
                continue
            if model.is_partial and not zone.has_sensor:
                continue
            has_critical = any(t.trip_type == "critical" for t in zone.trips)
            only_notifies = all(t.trip_type == "hot" for t in zone.trips)
            if not has_critical and not only_notifies and sensor_is_on_die(model, zone_name, data):
                max_temp = zone.max_trip_temp
                highest = data.get("max_trip", {}).get("millicelsius")  # what THM-001 accepts
                proposed = (f"<{highest}>;  // the highest of its mainline boards" if highest
                            else "<...>;  // millidegrees Celsius")
                violations.append(self._create_violation(
                    message=(
                        f"Thermal zone '{zone_name}' has {len(zone.trips)} trip(s) "
                        f"(max {max_temp // 1000}°C) but no 'critical' trip point."
                    ),
                    impact=(
                        "Without a critical trip, the kernel cannot trigger an "
                        "emergency shutdown when the SoC gets too hot."
                    ),
                    suggestion=(
                        "Add a critical trip point below the junction limit in the "
                        "datasheet:\n"
                        "  cpu_crit: cpu_crit {\n"
                        f"      temperature = {proposed}\n"
                        "      hysteresis = <0>;\n"
                        "      type = \"critical\";\n"
                        "  };"
                    ),
                    location=f"/thermal-zones/{zone_name}",
                    affected_nodes=[zone_name],
                ))
        return violations


class THM003PassiveZeroPollingDelay(BaseRule):
    """THM-003: Passive zone is not polled and its sensor has no interrupt.

    polling-delay-passive = 0 turns off the timer that samples the temperature
    while the zone is throttled.  That is fine if the sensor has an interrupt.
    """

    code = "THM-003"
    name = "Passive Zone Zero Polling Delay"
    description = (
        "A thermal zone with a passive trip has polling-delay-passive = 0, but its "
        "sensor has no interrupt, so nothing samples the temperature while throttling."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        for zone_name, zone in model.thermal_zones.items():
            has_passive = any(t.trip_type == "passive" for t in zone.trips)
            if (has_passive and zone.polling_delay_passive == 0
                    and not _sensor_has_interrupt(model, zone_name)):
                violations.append(self._create_violation(
                    message=(
                        f"Thermal zone '{zone_name}' has passive trip(s) but "
                        f"polling-delay-passive = 0, and its sensor has no interrupt."
                    ),
                    impact=(
                        "Nothing samples the temperature while the zone is throttled; "
                        "Linux reacts late or not at all."
                    ),
                    suggestion=(
                        "Set polling-delay-passive to a non-zero value, e.g. "
                        "250 ms:\n"
                        "  polling-delay-passive = <250>;"
                    ),
                    location=f"/thermal-zones/{zone_name}",
                    affected_nodes=[zone_name],
                ))
        return violations


class THM004MissingThermalSensor(BaseRule):
    """THM-004: Thermal zone references no thermal-sensors.

    Every thermal zone must have at least one ``thermal-sensors`` phandle that
    points to a temperature sensor node.  Without a sensor the kernel thermal
    driver cannot read temperature and the zone is effectively disabled —
    all trip points become unreachable.
    """

    code = "THM-004"
    name = "Thermal Zone Missing Sensor Binding"
    description = (
        "A thermal zone does not reference any temperature sensor via "
        "``thermal-sensors``.  The zone cannot monitor temperature and all "
        "its trip points are permanently inactive."
    )
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        for zone_name, zone in model.thermal_zones.items():
            if not getattr(zone, "has_sensor", True):
                if model.is_partial:
                    continue  # imx93-phyboard-nash-pwm-fan.dtso extends a zone of the base
                violations.append(self._create_violation(
                    message=(
                        f"Thermal zone '{zone_name}' has no 'thermal-sensors' "
                        "binding — temperature monitoring is inactive."
                    ),
                    impact=(
                        "The kernel thermal framework cannot read temperature "
                        "for this zone.  Throttling and shutdown trip points "
                        "will never fire."
                    ),
                    suggestion=(
                        "Name the sensor that the zone reads:\n"
                        "  thermal-sensors = <&label_of_the_sensor channel>;"
                    ),
                    location=f"/thermal-zones/{zone_name}",
                    affected_nodes=[zone_name],
                ))
        return violations


class THM005MissingCoolingDevice(BaseRule):
    """THM-005: Passive thermal zone has no cooling-device binding.

    A thermal zone with a *passive* trip point must declare at least one
    ``cooling-device`` reference (typically a DVFS-capable CPU or GPU node).
    Without it the kernel cannot perform frequency scaling and the passive
    trip becomes a no-op.

    Not reported: zones of a PMIC or a board thermistor, whose passive trips
    mainline uses as a notification (pm6150.dtsi, pm6150-thermal), and, as in
    THM-002, trips that the SoC dtsi itself leaves without a cooling device
    (`zones_without_cooling` in the data file).  A board does not cause those:
    lemans.dtsi has them in 44 zones, sun50i-h616.dtsi in cpu-thermal, and the
    CPUs of sdm845.dtsi are throttled by hardware (lmh@17d70800).
    A trip that a board adds, or a zone that loses the cooling-maps of the dtsi,
    is reported.
    """

    code = "THM-005"
    name = "Passive Zone Missing Cooling Device"
    description = (
        "A thermal zone has a passive trip point but no ``cooling-device`` "
        "entry in its ``cooling-maps``.  CPU/GPU frequency scaling cannot be "
        "triggered and the passive trip has no effect."
    )
    severity = "warning"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        violations: List[Violation] = []
        if model.is_partial:
            return violations  # cooling-maps may be in the base tree
        data = mainline_data(context.soc_name)
        known = data.get("zones_without_cooling", {})
        if (not is_like_mainline(model, context.soc_name)
                and _another_zone_protects(model, data, "passive")):
            return violations
        for zone_name, trips in uncooled_trips(model, data).items():
            if not set(trips) <= set(known.get(zone_name, ())):
                violations.append(self._create_violation(
                    message=(
                        f"Thermal zone '{zone_name}' has a passive trip but "
                        "no cooling-device bindings in cooling-maps."
                    ),
                    impact=(
                        "Nothing is throttled at the passive trip; the zone may go on "
                        "heating up to its critical trip."
                    ),
                    suggestion=(
                        "Map the passive trip to a device that can slow down or cool, "
                        "such as the CPUs, the GPU or a fan:\n"
                        "  cooling-maps {\n"
                        "      map0 {\n"
                        "          trip = <&label_of_the_trip>;\n"
                        "          cooling-device = <&cpu0 THERMAL_NO_LIMIT THERMAL_NO_LIMIT>;\n"
                        "      };\n"
                        "  };"
                    ),
                    location=f"/thermal-zones/{zone_name}",
                    affected_nodes=[zone_name],
                ))
        return violations


# ── Registration ──────────────────────────────────────────────────────────────


class THM006CpuZoneWithoutTrips(BaseRule):
    """THM-006: a CPU zone has no trips, though other zones have a critical one.

    thermal_of_trips_init() in drivers/thermal/thermal_of.c takes a zone without trips as it
    is; Linux then reads its temperature and does nothing about it.  THM-002 looks at zones
    with trips only.

    Only told from the tree itself: sun50i-a100.dtsi and tegra264.dtsi have no trips in any
    zone, and other zones than those of a CPU often got theirs later (gpu0-thermal of
    sun50i-a64.dtsi has none in v6.1).
    """

    code = "THM-006"
    name = "CPU Thermal Zone Without Trips"
    description = "The thermal zone of a CPU has no trips, so Linux does not react to its temperature."
    severity = "error"

    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        data = mainline_data(context.soc_name)
        if model.is_partial or not _another_zone_protects(model, data, "critical"):
            return []
        return [self._create_violation(
            message=f"Thermal zone '{name}' has no trips, but other zones of the SoC have critical ones.",
            impact="Linux neither slows this CPU down nor shuts the board down when it gets too hot.",
            suggestion="Restore the trips of the SoC .dtsi, or add them as in the other zones.",
            location=f"/thermal-zones/{name}",
            affected_nodes=[name],
        ) for name, zone in model.thermal_zones.items()
            if not zone.trips and zone.has_sensor
            and _is_unprotected_cpu(model, name) and sensor_is_on_die(model, name, data)]


def register_thermal_rules(registry, soc_name: str = "common") -> None:
    """Register all THM rules into *registry*."""
    registry.register(THM001CriticalTripOverTjMax(), soc_name)
    registry.register(THM002MissingCriticalTrip(), soc_name)
    registry.register(THM003PassiveZeroPollingDelay(), soc_name)
    registry.register(THM004MissingThermalSensor(), soc_name)
    registry.register(THM005MissingCoolingDevice(), soc_name)
    registry.register(THM006CpuZoneWithoutTrips(), soc_name)


__all__ = [
    "THM001CriticalTripOverTjMax",
    "THM002MissingCriticalTrip",
    "THM003PassiveZeroPollingDelay",
    "THM004MissingThermalSensor",
    "THM005MissingCoolingDevice",
    "THM006CpuZoneWithoutTrips",
    "register_thermal_rules",
    "_TJ_MAX_MC",
    "_tj_max",
]
