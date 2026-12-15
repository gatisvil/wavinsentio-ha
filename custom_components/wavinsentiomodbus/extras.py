"""Extra Sentio registers (Wavin "Sentio Modbus Manual", address space 3.2 - 3.4) read/written with pymodbus.

The bundled WavinSentioModbus library only covers part of the register map. This module covers the rest
of it. Every register is *probed once at start-up*: an entity is only created when the unit answers with a
valid value, so a unit without cooling, DHW, ventilation, ... never gets those entities.

Reads are batched into blocks of contiguous registers (max 32, as the manual allows). When a block is
rejected (e.g. one register in it does not exist on this firmware) the registers are read one by one.
Status registers are polled every minute, settings and names every ten minutes.
"""
from __future__ import annotations

import inspect
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Every Modbus transaction on the (single, synchronous) pymodbus client goes through this lock:
# the library's own coordinators, the climate writes and the extra reads all run in executor threads.
MODBUS_LOCK = threading.RLock()

EXTRAS_UPDATE_INTERVAL = timedelta(seconds=60)
SLOW_EVERY = 10  # settings / names: every 10th refresh (10 minutes)
MAX_BLOCK = 32  # manual: at most 32 registers per request

HEATING_STATES = {1: "Idle", 2: "Heating", 3: "Cooling", 4: "Blocked heating", 5: "Blocked cooling"}
DHW_STATES = {1: "Idle", 2: "Heating", 3: "Bypass", 4: "Blocked heating", 5: "Blocked bypass"}
VENT_STATES = {
    0: "Stopped", 1: "Unoccupied", 2: "Economy", 3: "Comfort", 4: "Boost",
    5: "Blocked stopped", 6: "Blocked unoccupied", 7: "Blocked economy", 8: "Blocked comfort",
    9: "Blocked boost", 10: "Failure", 11: "Maintenance",
}
BLOCKING_SOURCES = {
    0: "None", 1: "Unknown", 2: "Contact", 3: "Floor temperature", 4: "Low energy", 5: "Air temperature",
    6: "Dew point", 7: "Outdoor temperature", 8: "Fault", 9: "Fault (HTCO)", 10: "Periodic activation",
    11: "BMS", 12: "Deadband", 13: "Drying", 14: "Heating/cooling mode", 15: "Insufficient demand",
    16: "Cooldown period", 17: "H/C source not released", 18: "Room mode", 19: "System initializing",
    20: "System shutting down", 21: "No output", 22: "First open activation", 23: "Room without temperature",
    24: "H/C water supply elements blocked",
}
HC_MODE = {0: "Heating", 1: "Cooling"}
MODBUS_MODE = {0: "Disabled", 1: "Read only", 2: "Read/write", 3: "Write with password"}
BMS_OVERRIDE = {0: "Automatic", 1: "Heating", 2: "Cooling", 3: "External switch"}
LOAD_STATES = {0: "Not used", **HEATING_STATES}
TANK_STATES = {0: "Off", 1: "Idle", 2: "Heating", 3: "Cleaning", 4: "Blocked heating", 5: "Blocked cleaning", 6: "Failure"}
SOURCE_STATES = {1: "Idle", 2: "Heating prepare", 3: "Heating active", 4: "Heating terminate", 5: "Cooling prepare",
                 6: "Cooling active", 7: "Cooling terminate", 8: "Blocked heating", 9: "Blocked cooling", 10: "Failure"}
DHW_MODES = {0: "Schedule", 1: "Schedule (adaptive)", 2: "Eco", 3: "Comfort"}
TANK_MODES = {0: "Schedule", 2: "Eco"}
ACCESS_LEVELS = {8: "Locked (read only)", 16: "Hotel", 32: "Unlocked"}
CALEFA_ACCESS = {16: "User", 32: "Installer"}
DEHUM_DRYING = {0: "Not available", 1: "Idle", 2: "Drying", 3: "Blocked drying"}
ROOM_DRYING = {0: "Not used", 1: "Idle", 2: "Drying", 3: "Blocked drying"}
ROOM_VENT = {0: "Not used", 1: "Stopped", 2: "Unoccupied", 3: "Economy", 4: "Comfort", 5: "Boost", 6: "Blocked"}
PUMP = {1: "Idle", 2: "On"}
CIRCULATION = {0: "Disabled", 1: "Idle", 2: "On"}
BOOST_PUMP_STATE = {0: "Idle", 1: "On"}
BOOST_PUMP_MODE = {0: "Off", 1: "Low", 2: "High"}
MODE_OVERRIDE = {0: "None", 1: "Temporary", 2: "Vacation/away", 3: "Adjust"}
ROOM_MODE = {0: "Schedule", 1: "Manual"}
ROOM_PRESET = {0: "Eco", 1: "Comfort", 2: "Extra comfort"}
ROOM_TYPE = {0: "Normal", 1: "Dummy (no thermostat)"}
UPDATE_MODE = {0: "Not from mobile app", 1: "Enabled", 2: "Disabled"}
DEVICE_TYPE = {1: "CCU-208", 2: "DHW-201 (Calefa)"}
PARITY = {0: "None", 1: "Odd", 2: "Even"}
STOP_BITS = {0: "1", 1: "2"}
HEAT_CURVE = {0: "Manual", 1: "Calculated", 2: "Underfloor", 3: "Radiators"}
RETURN_LIMITER = {0: "Off", 1: "Minimum", 2: "Maximum"}
ALLOW_IN_MODE = {0: "Cooling", 1: "Heating", 2: "Both"}
SENSOR_PRIORITY = {0: "Upper sensor", 1: "Lower sensor"}
CHARGE_MODE = {0: "Consumer only", 1: "Demand triggered"}
VENT_LEVEL = {0: "Stopped", 1: "Unoccupied", 2: "Economy"}
HEAT_EXCHANGE = {0: "Always on", 1: "Automatic"}
DEHUM_TYPE = {0: "Generic", 1: "P300/S300", 2: "PC300/SC300"}
ASSOCIATION = {
    0: "None", 68: "Calefa ITC", 73: "ITC 1", 74: "ITC 2", 77: "HCC 1", 78: "HCC 2", 79: "HCC 3",
    81: "H/C source", 610: "Ventilation 1", 611: "Ventilation 2",
    650: "Dehumidifier 1", 651: "Dehumidifier 2", 652: "Dehumidifier 3", 653: "Dehumidifier 4",
}
PERIPHERAL_TYPES = {
    0x0: "DHW-201", 0x4: "LCD-200", 0x5: "RT-201", 0x6: "RT-250", 0x7: "RS-211", 0x8: "RS-251",
    0x9: "RT-250IR", 0xA: "EU-208-A", 0xB: "EU-206-VFR", 0xC: "ET-250", 0xD: "ET-210", 0xE: "VH-250",
    0x11E0: "CCU-208",
}

MODBUS_MODE_RW = 2
INVALID_FP = 0x7FFF  # "327.67": writing it disables an override / stops demand


@dataclass(frozen=True)
class Reg:
    """Description of one register of the Sentio Modbus map (address of object index 0)."""

    key: str
    scope: str  # location | room | outdoor | dhw | tank | itc | hcc | boiler | buffer | vent | dehum
    kind: str  # ir (input register) | hr (holding register) | di (discrete input)
    addr: int
    dtype: str  # u1 | u2 | u4 | ts | fp100 | fp10 | d2 | str
    platform: str  # sensor | binary_sensor | switch | number | select | button
    name: str
    device_class: str | None = None
    unit: str | None = None
    states: dict[int, str] | None = None
    category: str | None = None  # "diagnostic" | "config"
    enabled: bool = True
    normal_only: bool = False  # room registers that do not exist for DUMMY rooms
    vmin: float = 0
    vmax: float = 100
    step: float = 0.5
    icon: str | None = None
    measurement: bool = False
    hide_if: tuple = ()  # do not create the entity when the probed value is one of these
    slow: bool | None = None  # None: settings / names are slow, the rest is fast
    press: Any = None  # button: raw value to write ("now" = current local time)
    requires: str | None = None  # button: key of a register that must be present

    @property
    def count(self) -> int:
        return {"u4": 2, "ts": 2, "str": 16}.get(self.dtype, 1)

    @property
    def is_slow(self) -> bool:
        if self.slow is not None:
            return self.slow
        return self.category == "config" or self.dtype == "str"


C = "°C"
T = dict(device_class="temperature", unit=C, measurement=True)
CFG = dict(category="config", enabled=False)
DIAG = dict(category="diagnostic")
PROBLEM = dict(device_class="problem", category="diagnostic")


def _temp_cfg(key, scope, addr, name, vmin=0, vmax=100, step=0.5, **kw) -> Reg:
    return Reg(key, scope, "hr", addr, "fp100", "number", name, unit=C, vmin=vmin, vmax=vmax, step=step, **{**CFG, **kw})


def _problems(scope: str, base: int, items: list[tuple[str, str]], **kw) -> list[Reg]:
    return [Reg(f"{scope}_{k}", scope, "di", base + i, "u1", "binary_sensor", n, **{**PROBLEM, **kw}) for i, (k, n) in enumerate(items)]


REGS: list[Reg] = [
    # ================================================================ location (CCU)
    Reg("hc_mode", "location", "ir", 20, "u1", "sensor", "Heating/cooling mode", states=HC_MODE, icon="mdi:sun-snowflake-variant"),
    Reg("hc_source_state", "location", "ir", 8101, "u2", "sensor", "Heat/cool source state", states=HEATING_STATES, icon="mdi:radiator"),
    Reg("device_type", "location", "ir", 10, "u1", "sensor", "Device type", states=DEVICE_TYPE, enabled=False, slow=True, **DIAG),
    Reg("hw_version", "location", "ir", 11, "u1", "sensor", "Hardware version", enabled=False, slow=True, icon="mdi:chip", **DIAG),
    Reg("map_major", "location", "ir", 1, "u1", "sensor", "Modbus map version (major)", enabled=False, slow=True, icon="mdi:numeric", **DIAG),
    Reg("map_minor", "location", "ir", 2, "u1", "sensor", "Modbus map version (minor)", enabled=False, slow=True, icon="mdi:numeric", **DIAG),
    Reg("modbus_mode", "location", "hr", 5, "u1", "sensor", "Modbus access mode", states=MODBUS_MODE, slow=True, icon="mdi:lock-check", **DIAG),
    Reg("modbus_address", "location", "hr", 3, "u1", "sensor", "Modbus slave address", enabled=False, slow=True, icon="mdi:identifier", **DIAG),
    Reg("modbus_baudrate", "location", "hr", 4, "u2", "sensor", "Modbus RS-485 baud rate", unit="Bd", enabled=False, slow=True, icon="mdi:speedometer", **DIAG),
    Reg("modbus_parity", "location", "hr", 7, "u1", "sensor", "Modbus RS-485 parity", states=PARITY, enabled=False, slow=True, **DIAG),
    Reg("modbus_stopbits", "location", "hr", 8, "u1", "sensor", "Modbus RS-485 stop bits", states=STOP_BITS, enabled=False, slow=True, **DIAG),
    Reg("location_name", "location", "hr", 10, "str", "sensor", "Location name", enabled=False, icon="mdi:home", **DIAG),
    Reg("clock", "location", "hr", 28, "ts", "sensor", "Clock", device_class="timestamp", slow=False, icon="mdi:clock-outline", **DIAG),
    Reg("clock_sync", "location", "hr", 28, "ts", "button", "Synchronize clock", press="now", requires="clock", category="config", icon="mdi:clock-check-outline"),
    Reg("dst", "location", "hr", 30, "u1", "switch", "Daylight saving time", category="config", icon="mdi:sun-clock"),
    Reg("timezone", "location", "hr", 35, "u2", "sensor", "Timezone number", enabled=False, slow=True, icon="mdi:earth", **DIAG),
    Reg("update_mode", "location", "hr", 33, "u1", "select", "Firmware update mode", states=UPDATE_MODE, icon="mdi:update", **CFG),
    Reg("standby", "location", "hr", 26, "u1", "switch", "Standby", icon="mdi:power-standby"),
    Reg("vacation", "location", "hr", 27, "u1", "switch", "Vacation", icon="mdi:beach"),
    Reg("bms_override", "location", "hr", 34, "u1", "select", "Heating/cooling mode override", states=BMS_OVERRIDE, icon="mdi:sun-snowflake-variant", **CFG),
    _temp_cfg("heat_max_outdoor", "location", 32, "Heating max outdoor temperature", -40, 50),
    _temp_cfg("cool_min_outdoor", "location", 31, "Cooling min outdoor temperature", -40, 50),
    _temp_cfg("cool_to_heat_outdoor", "location", 36, "Cooling to heating changeover temperature", -40, 50),
    _temp_cfg("heat_to_cool_outdoor", "location", 37, "Heating to cooling changeover temperature", -40, 50),
    Reg("warning", "location", "di", 1, "u1", "binary_sensor", "Warning", **PROBLEM),
    Reg("error", "location", "di", 2, "u1", "binary_sensor", "Error", **PROBLEM),
    *[Reg(f"thermistor_t{i}", "location", "ir", 12800 + i, "fp100", "sensor", f"Thermistor input T{i}", **T) for i in range(1, 6)],
    # ---------------------------------------------------------------- H/C source (part of the CCU)
    Reg("source_warning", "location", "di", 8101, "u1", "binary_sensor", "H/C source warning", **PROBLEM),
    Reg("source_error", "location", "di", 8102, "u1", "binary_sensor", "H/C source error", **PROBLEM),
    Reg("source_failure", "location", "di", 8103, "u1", "binary_sensor", "H/C source general failure", **PROBLEM),
    # ---------------------------------------------------------------- boiler / heat pump (keys kept from 0.3.x)
    Reg("boiler_state", "location", "ir", 8201, "u1", "sensor", "Boiler/heat pump state", states=SOURCE_STATES, icon="mdi:heat-pump"),
    Reg("boiler_blocking", "location", "ir", 8202, "u1", "sensor", "Boiler/heat pump blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("boiler_inlet", "location", "ir", 8203, "fp100", "sensor", "Boiler/heat pump inlet temperature", **T),
    Reg("boiler_requested", "location", "ir", 8204, "fp100", "sensor", "Boiler/heat pump requested temperature", **T),
    *_problems("boiler", 8201, [("warning", "Boiler/heat pump warning"), ("error", "Boiler/heat pump error"),
                                ("inlet_fail", "Boiler/heat pump inlet sensor failure"), ("failure", "Boiler/heat pump general failure")]),
    Reg("boiler_min_runtime", "location", "hr", 8217, "u2", "number", "Boiler/heat pump minimum runtime", unit="min", vmin=0, vmax=240, step=1, **CFG),
    Reg("boiler_min_cycle", "location", "hr", 8218, "u2", "number", "Boiler/heat pump minimum cycle delay", unit="min", vmin=0, vmax=240, step=1, **CFG),
    Reg("boiler_start_delay", "location", "hr", 8219, "u2", "number", "Boiler/heat pump demand start delay", unit="min", vmin=0, vmax=240, step=1, **CFG),
    Reg("boiler_stop_delay", "location", "hr", 8220, "u2", "number", "Boiler/heat pump demand stop delay", unit="min", vmin=0, vmax=240, step=1, **CFG),
    # ---------------------------------------------------------------- buffer tank (keys kept from 0.3.x)
    Reg("buffer_state", "location", "ir", 8301, "u1", "sensor", "Buffer tank state", states=SOURCE_STATES, icon="mdi:storage-tank"),
    Reg("buffer_blocking", "location", "ir", 8302, "u1", "sensor", "Buffer tank blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("buffer_inlet", "location", "ir", 8303, "fp100", "sensor", "Buffer tank inlet temperature", **T),
    Reg("buffer_upper", "location", "ir", 8304, "fp100", "sensor", "Buffer tank upper temperature", **T),
    Reg("buffer_lower", "location", "ir", 8305, "fp100", "sensor", "Buffer tank lower temperature", **T),
    *_problems("buffer", 8301, [("warning", "Buffer tank warning"), ("error", "Buffer tank error"),
                                ("inlet_fail", "Buffer tank inlet sensor failure"), ("priority_fail", "Buffer tank priority sensor failure"),
                                ("upper_fail", "Buffer tank upper sensor failure"), ("lower_fail", "Buffer tank lower sensor failure")]),
    Reg("buffer_start_diff", "location", "hr", 8317, "fp100", "number", "Buffer tank start charging difference", unit="K", vmin=0, vmax=30, step=0.5, **CFG),
    Reg("buffer_stop_diff", "location", "hr", 8318, "fp100", "number", "Buffer tank stop charging difference", unit="K", vmin=0, vmax=30, step=0.5, **CFG),
    Reg("buffer_sensor_priority", "location", "hr", 8319, "u1", "select", "Buffer tank sensor priority", states=SENSOR_PRIORITY, **CFG),
    Reg("buffer_flow_balancing", "location", "hr", 8320, "u1", "switch", "Buffer tank flow balancing", **CFG),
    Reg("buffer_charge_mode", "location", "hr", 8321, "u1", "select", "Buffer tank charge mode", states=CHARGE_MODE, **CFG),
    Reg("buffer_charge_delay", "location", "hr", 8322, "u1", "number", "Buffer tank charge evaluation delay", unit="min", vmin=0, vmax=240, step=1, **CFG),
    # ================================================================ outdoor zone
    Reg("outdoor_filtered", "outdoor", "ir", 3302, "fp100", "sensor", "Outdoor temperature (filtered)", **T),
    Reg("outdoor_geometric", "outdoor", "ir", 3303, "fp100", "sensor", "Outdoor temperature (geometric)", enabled=False, **T),
    Reg("outdoor_override", "outdoor", "hr", 3317, "fp100", "number", "Outdoor temperature BMS override", unit=C, vmin=-50, vmax=60, step=0.1,
        category="config", enabled=False, slow=False, icon="mdi:thermometer-alert"),
    Reg("outdoor_override_clear", "outdoor", "hr", 3317, "fp100", "button", "Clear outdoor temperature override", press=INVALID_FP,
        requires="outdoor_override_present", category="config", enabled=False, icon="mdi:thermometer-off"),
    Reg("outdoor_warning", "outdoor", "di", 3301, "u1", "binary_sensor", "Outdoor sensor warning", **PROBLEM),
    Reg("outdoor_error", "outdoor", "di", 3302, "u1", "binary_sensor", "Outdoor sensor error", **PROBLEM),
    Reg("outdoor_battery", "outdoor", "di", 3303, "u1", "binary_sensor", "Outdoor sensor low battery", device_class="battery", category="diagnostic"),
    Reg("outdoor_lost", "outdoor", "di", 3304, "u1", "binary_sensor", "Outdoor sensor lost", **PROBLEM),
    # ================================================================ rooms (address = index * 100 + base)
    Reg("room_state", "room", "ir", 102, "u1", "sensor", "Heating state", states=HEATING_STATES, icon="mdi:radiator"),
    Reg("room_blocking", "room", "ir", 103, "u1", "sensor", "Blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("room_assoc_radiators", "room", "ir", 111, "u1", "sensor", "Radiators supplied by", states=ASSOCIATION, enabled=False, slow=True, icon="mdi:link-variant", **DIAG),
    Reg("room_assoc_ufh", "room", "ir", 112, "u1", "sensor", "Underfloor heating supplied by", states=ASSOCIATION, enabled=False, slow=True, icon="mdi:link-variant", **DIAG),
    Reg("room_assoc_drying", "room", "ir", 114, "u1", "sensor", "Drying by", states=ASSOCIATION, enabled=False, slow=True, icon="mdi:link-variant", **DIAG),
    Reg("room_assoc_integration", "room", "ir", 115, "u1", "sensor", "Thermal integration by", states=ASSOCIATION, enabled=False, slow=True, icon="mdi:link-variant", **DIAG),
    Reg("room_assoc_vent", "room", "ir", 116, "u1", "sensor", "Ventilation by", states=ASSOCIATION, enabled=False, slow=True, icon="mdi:link-variant", **DIAG),
    Reg("room_heat_source", "room", "ir", 128, "u1", "sensor", "Heating source", states=ASSOCIATION, enabled=False, slow=True, icon="mdi:link-variant", **DIAG),
    Reg("room_type", "room", "ir", 127, "u1", "sensor", "Room type", states=ROOM_TYPE, enabled=False, slow=True, **DIAG),
    Reg("room_radiator_state", "room", "ir", 117, "u1", "sensor", "Radiator state", states=LOAD_STATES, icon="mdi:radiator", **DIAG),
    Reg("room_floor_state", "room", "ir", 118, "u1", "sensor", "Underfloor heating state", states=LOAD_STATES, icon="mdi:heating-coil", **DIAG),
    Reg("room_drying_state", "room", "ir", 119, "u1", "sensor", "Drying state", states=ROOM_DRYING, hide_if=(0,), icon="mdi:water-percent", **DIAG),
    Reg("room_integration_state", "room", "ir", 120, "u1", "sensor", "Thermal integration state", states=LOAD_STATES, hide_if=(0,), icon="mdi:thermometer-lines", **DIAG),
    Reg("room_vent_state", "room", "ir", 121, "u1", "sensor", "Ventilation state", states=ROOM_VENT, hide_if=(0,), icon="mdi:fan", **DIAG),
    Reg("room_blocking_radiators", "room", "ir", 122, "u1", "sensor", "Radiators blocked by", states=BLOCKING_SOURCES, enabled=False, icon="mdi:cancel", **DIAG),
    Reg("room_blocking_ufh", "room", "ir", 123, "u1", "sensor", "Underfloor heating blocked by", states=BLOCKING_SOURCES, enabled=False, icon="mdi:cancel", **DIAG),
    Reg("room_blocking_drying", "room", "ir", 124, "u1", "sensor", "Drying blocked by", states=BLOCKING_SOURCES, enabled=False, icon="mdi:cancel", **DIAG),
    Reg("room_blocking_integration", "room", "ir", 125, "u1", "sensor", "Thermal integration blocked by", states=BLOCKING_SOURCES, enabled=False, icon="mdi:cancel", **DIAG),
    Reg("room_blocking_vent", "room", "ir", 126, "u1", "sensor", "Ventilation blocked by", states=BLOCKING_SOURCES, enabled=False, icon="mdi:cancel", **DIAG),
    Reg("room_mode", "room", "hr", 117, "u1", "select", "Room mode", states=ROOM_MODE, slow=False, icon="mdi:calendar-clock"),
    Reg("room_mode_override", "room", "hr", 118, "u1", "sensor", "Mode override", states=MODE_OVERRIDE, icon="mdi:timer-cog-outline", **DIAG),
    Reg("room_override_clear", "room", "hr", 118, "u1", "button", "Cancel override", press=0, requires="room_mode_override", icon="mdi:timer-off-outline"),
    Reg("room_preset", "room", "hr", 135, "u1", "select", "Temperature preset", states=ROOM_PRESET, slow=False, icon="mdi:thermometer-lines"),
    Reg("room_warning", "room", "di", 101, "u1", "binary_sensor", "Warning", **PROBLEM),
    Reg("room_error", "room", "di", 102, "u1", "binary_sensor", "Error", **PROBLEM),
    Reg("room_battery", "room", "di", 103, "u1", "binary_sensor", "Low battery", device_class="battery", category="diagnostic", normal_only=True),
    Reg("room_lost", "room", "di", 104, "u1", "binary_sensor", "Thermostat lost", normal_only=True, **PROBLEM),
    Reg("room_standby_temp", "room", "hr", 121, "fp100", "number", "Standby temperature", unit=C, category="config", vmin=4, vmax=40),
    Reg("room_vacation_temp", "room", "hr", 122, "fp100", "number", "Vacation temperature", unit=C, category="config", vmin=4, vmax=40),
    Reg("room_excl_vacation", "room", "hr", 123, "u1", "switch", "Exclude from vacation", category="config", icon="mdi:beach"),
    Reg("room_adaptive", "room", "hr", 124, "u1", "switch", "Adaptive mode", category="config", normal_only=True, icon="mdi:brain"),
    Reg("room_access", "room", "hr", 120, "u1", "select", "User interface access level", states=ACCESS_LEVELS, normal_only=True, icon="mdi:lock", **CFG),
    Reg("room_integration_offset", "room", "hr", 125, "fp100", "number", "Thermal integration heating offset", unit="K", vmin=0, vmax=10, step=0.1, **CFG),
    Reg("room_integration_hyst", "room", "hr", 126, "fp100", "number", "Thermal integration hysteresis", unit="K", vmin=0, vmax=10, step=0.1, **CFG),
    Reg("room_hum_heating", "room", "hr", 127, "fp100", "number", "Humidity threshold heating", unit="%", vmin=0, vmax=100, step=1, **CFG),
    Reg("room_hum_cooling", "room", "hr", 128, "fp100", "number", "Humidity threshold cooling", unit="%", vmin=0, vmax=100, step=1, **CFG),
    Reg("room_hum_hyst", "room", "hr", 129, "fp100", "number", "Humidity hysteresis", unit="%", vmin=0, vmax=50, step=1, **CFG),
    Reg("room_drying_water_offset", "room", "hr", 130, "fp100", "number", "Drying cooling water offset", unit="K", vmin=-20, vmax=20, step=0.1, **CFG),
    Reg("room_drying_water_hyst", "room", "hr", 131, "fp100", "number", "Drying cooling water offset hysteresis", unit="K", vmin=0, vmax=10, step=0.1, **CFG),
    Reg("room_dew_threshold", "room", "hr", 132, "fp100", "number", "Dew point cooling threshold", unit="K", vmin=-10, vmax=10, step=0.1, **CFG),
    Reg("room_dew_hyst", "room", "hr", 133, "fp100", "number", "Dew point cooling threshold hysteresis", unit="K", vmin=0, vmax=10, step=0.1, **CFG),
    Reg("room_hum_alarm", "room", "hr", 134, "fp100", "number", "Humidity high alarm limit", unit="%", vmin=0, vmax=100, step=1, **CFG),
    # ================================================================ DHW controller (Calefa DHW-201)
    Reg("dhw_state", "dhw", "ir", 6502, "u1", "sensor", "State", states=DHW_STATES, icon="mdi:water-boiler"),
    Reg("dhw_blocking", "dhw", "ir", 6503, "u1", "sensor", "Blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("dhw_desired", "dhw", "ir", 6501, "fp100", "sensor", "Desired temperature", **T),
    Reg("dhw_circ", "dhw", "ir", 6504, "u1", "sensor", "Circulation state", states=CIRCULATION, icon="mdi:pump"),
    Reg("dhw_measured", "dhw", "ir", 6505, "fp100", "sensor", "Temperature", **T),
    Reg("dhw_inlet", "dhw", "ir", 6506, "fp100", "sensor", "Source inlet temperature", **T),
    Reg("dhw_return", "dhw", "ir", 6507, "fp100", "sensor", "Source return temperature", **T),
    Reg("dhw_pressure", "dhw", "ir", 6508, "fp100", "sensor", "Pressure", device_class="pressure", unit="bar", measurement=True),
    Reg("dhw_cold", "dhw", "ir", 6509, "fp100", "sensor", "Cold water temperature", **T),
    Reg("dhw_flow", "dhw", "ir", 6510, "d2", "sensor", "Cold water flow", unit="L/h", measurement=True, icon="mdi:water-pump"),
    Reg("dhw_valve", "dhw", "ir", 6511, "fp100", "sensor", "Valve position", unit="%", measurement=True),
    Reg("dhw_boost_pump", "dhw", "ir", 6512, "u1", "sensor", "Boost pump state", states=BOOST_PUMP_STATE, icon="mdi:pump"),
    Reg("dhw_mode", "dhw", "hr", 6517, "u1", "select", "Mode", states=DHW_MODES, category="config", slow=False, icon="mdi:water-boiler"),
    Reg("dhw_access", "dhw", "hr", 6518, "u1", "select", "Display access level", states=CALEFA_ACCESS, icon="mdi:lock", **CFG),
    Reg("dhw_block", "dhw", "hr", 6519, "u1", "switch", "Block heating and bypass", slow=False, icon="mdi:water-off"),
    Reg("dhw_power_limit", "dhw", "hr", 6520, "u2", "number", "Power consumption limit", vmin=0, vmax=65534, step=1, **CFG),
    Reg("dhw_setpoint", "dhw", "hr", 6521, "fp100", "number", "Temperature setpoint", unit=C, category="config", vmin=10, vmax=80),
    _temp_cfg("dhw_bypass_temp", "dhw", 6522, "Bypass temperature", 10, 80),
    Reg("dhw_circ_present", "dhw", "hr", 6523, "u1", "switch", "Circulation pump present", icon="mdi:pump", **CFG),
    _temp_cfg("dhw_circ_inlet", "dhw", 6524, "Circulation inlet temperature", 10, 80),
    Reg("dhw_excl_vacation", "dhw", "hr", 6525, "u1", "switch", "Exclude from vacation", icon="mdi:beach", **CFG),
    Reg("dhw_excl_standby", "dhw", "hr", 6526, "u1", "switch", "Exclude from standby", icon="mdi:power-standby", **CFG),
    Reg("dhw_boost_mode", "dhw", "hr", 6527, "u1", "select", "Boost pump mode", states=BOOST_PUMP_MODE, icon="mdi:pump", **CFG),
    *_problems("dhw", 6501, [("warning", "Warning"), ("error", "Error"), ("low_energy", "Retentive low energy"), ("temp_high", "Temperature too high"),
                             ("motor", "Motor failure"), ("dhi", "Source inlet sensor failure"), ("dho", "Source return sensor failure"),
                             ("dhw_sensor", "Hot water sensor failure"), ("dcw", "Cold water sensor failure"), ("press_high", "Pressure high"),
                             ("press_low", "Pressure low"), ("press_critical", "Pressure critically low"), ("flow_sensor", "Flow sensor failure")]),
    # ================================================================ DHW tank
    Reg("tank_measured", "tank", "ir", 6601, "fp100", "sensor", "Temperature", **T),
    Reg("tank_desired", "tank", "ir", 6602, "fp100", "sensor", "Desired temperature", **T),
    Reg("tank_state", "tank", "ir", 6603, "u1", "sensor", "State", states=TANK_STATES, icon="mdi:water-boiler"),
    Reg("tank_blocking", "tank", "ir", 6604, "u1", "sensor", "Blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("tank_circ", "tank", "ir", 6605, "u1", "sensor", "Circulation state", states=CIRCULATION, icon="mdi:pump"),
    Reg("tank_circ_return", "tank", "ir", 6606, "fp100", "sensor", "Circulation return temperature", **T),
    Reg("tank_inlet", "tank", "ir", 6607, "fp100", "sensor", "Source inlet temperature", **T),
    Reg("tank_return", "tank", "ir", 6608, "fp100", "sensor", "Source return temperature", **T),
    Reg("tank_mode", "tank", "hr", 6617, "u1", "select", "Mode", states=TANK_MODES, category="config", slow=False, icon="mdi:water-boiler"),
    Reg("tank_circ_cooldown", "tank", "hr", 6618, "u2", "number", "Circulation cooldown time", unit="min", vmin=0, vmax=1440, step=1, **CFG),
    Reg("tank_circ_stop_diff", "tank", "hr", 6619, "fp100", "number", "Circulation stop temperature difference", unit="K", vmin=0, vmax=30, **CFG),
    _temp_cfg("tank_return_limit", "tank", 6620, "Source return temperature limit", 10, 90),
    Reg("tank_setpoint", "tank", "hr", 6621, "fp100", "number", "Temperature setpoint", unit=C, category="config", vmin=10, vmax=90),
    _temp_cfg("tank_vacation_temp", "tank", 6622, "Vacation temperature", 5, 90),
    _temp_cfg("tank_cleaning_temp", "tank", 6623, "Cleaning (legionella) temperature", 40, 90),
    _temp_cfg("tank_standby_temp", "tank", 6624, "Standby temperature", 5, 90),
    Reg("tank_excl_vacation", "tank", "hr", 6625, "u1", "switch", "Exclude from vacation", icon="mdi:beach", **CFG),
    Reg("tank_excl_standby", "tank", "hr", 6626, "u1", "switch", "Exclude from standby", icon="mdi:power-standby", **CFG),
    *_problems("tank", 6601, [("warning", "Warning"), ("error", "Error"), ("cleaning_fail", "Cleaning process failed"),
                              ("tank_sensor", "Tank sensor failure"), ("circ_sensor", "Circulation return sensor failure"),
                              ("return_sensor", "Source return sensor failure"), ("inlet_sensor", "Source inlet sensor failure"),
                              ("inlet_low", "Source inlet temperature too low"), ("battery", "Peripheral low battery"),
                              ("unreachable", "Peripheral unreachable")]),
    # ================================================================ Sentio ITC (mixing circuit)
    Reg("itc_blocking", "itc", "ir", 7302, "u1", "sensor", "Blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("itc_pump_demand", "itc", "ir", 7303, "u1", "sensor", "Pump demand", states=PUMP, icon="mdi:pump"),
    Reg("itc_servo", "itc", "ir", 7309, "fp100", "sensor", "Servo position", unit="%", measurement=True, icon="mdi:valve"),
    Reg("itc_room_desired", "itc", "ir", 7310, "fp100", "sensor", "Desired room temperature by consumers", **T),
    *_problems("itc", 7301, [("warning", "Warning"), ("error", "Error"), ("inlet_fail", "Inlet sensor failure"), ("servo_fail", "Servo failure"),
                             ("return_fail", "Return sensor failure"), ("outdoor_fail", "Outdoor sensor failure"),
                             ("htco", "High temperature cut-off active"), ("frost", "Frost protection active")]),
    Reg("itc_p", "itc", "hr", 7317, "fp10", "number", "Regulator P value", vmin=0, vmax=100, step=0.1, **CFG),
    Reg("itc_i", "itc", "hr", 7318, "u2", "number", "Regulator I value", vmin=0, vmax=10000, step=1, **CFG),
    Reg("itc_hyst", "itc", "hr", 7319, "fp100", "number", "Regulator hysteresis", unit="K", vmin=0, vmax=20, step=0.1, **CFG),
    Reg("itc_curve_type", "itc", "hr", 7320, "u1", "select", "Heat curve type", states=HEAT_CURVE, icon="mdi:chart-bell-curve-cumulative", **CFG),
    Reg("itc_curve_slope", "itc", "hr", 7321, "fp10", "number", "Heat curve manual slope", vmin=0, vmax=10, step=0.1, **CFG),
    Reg("itc_curve_shift", "itc", "hr", 7322, "fp100", "number", "Heat curve parallel displacement", unit="K", vmin=-20, vmax=20, step=0.5, **CFG),
    _temp_cfg("itc_curve_min", "itc", 7323, "Heat curve minimum inlet temperature", 5, 90),
    _temp_cfg("itc_curve_max", "itc", 7324, "Heat curve maximum inlet temperature", 5, 90),
    Reg("itc_curve_gain", "itc", "hr", 7325, "fp10", "number", "Heat curve gain", vmin=0, vmax=100, step=0.1, **CFG),
    Reg("itc_return_limiter", "itc", "hr", 7326, "u1", "select", "Return temperature limiter", states=RETURN_LIMITER, **CFG),
    _temp_cfg("itc_return_max", "itc", 7327, "Return temperature maximum", 5, 90),
    Reg("itc_return_max_gain", "itc", "hr", 7328, "fp10", "number", "Return temperature maximum limiter gain", vmin=0, vmax=100, step=0.1, **CFG),
    Reg("itc_return_priority", "itc", "hr", 7329, "u1", "switch", "Return limiter priority over minimum inlet", **CFG),
    _temp_cfg("itc_return_min", "itc", 7330, "Return temperature minimum", 5, 90),
    Reg("itc_return_min_gain", "itc", "hr", 7331, "fp10", "number", "Return temperature minimum limiter gain", vmin=0, vmax=100, step=0.1, **CFG),
    Reg("itc_boost", "itc", "hr", 7332, "u1", "switch", "Optimization boost", icon="mdi:rocket-launch", **CFG),
    Reg("itc_boost_flow", "itc", "hr", 7333, "u1", "number", "Optimization boost flow", vmin=0, vmax=254, step=1, **CFG),
    Reg("itc_ramping", "itc", "hr", 7334, "u1", "switch", "Optimization ramping", **CFG),
    Reg("itc_ramping_time", "itc", "hr", 7335, "u1", "number", "Optimization ramping time", vmin=0, vmax=254, step=1, **CFG),
    Reg("itc_frost_mode", "itc", "hr", 7336, "u1", "switch", "Frost protection", icon="mdi:snowflake-alert", **CFG),
    _temp_cfg("itc_frost_temp", "itc", 7337, "Frost protection temperature", -10, 20),
    Reg("itc_htco_mode", "itc", "hr", 7338, "u1", "switch", "High temperature cut-off", icon="mdi:thermometer-high", **CFG),
    _temp_cfg("itc_htco_temp", "itc", 7339, "High temperature cut-off temperature", 20, 95),
    Reg("itc_cool_p", "itc", "hr", 7340, "fp10", "number", "Cooling regulator P value", vmin=0, vmax=100, step=0.1, **CFG),
    Reg("itc_cool_i", "itc", "hr", 7341, "u2", "number", "Cooling regulator I value", vmin=0, vmax=10000, step=1, **CFG),
    Reg("itc_cool_hyst", "itc", "hr", 7342, "fp100", "number", "Cooling regulator hysteresis", unit="K", vmin=0, vmax=20, step=0.1, **CFG),
    _temp_cfg("itc_cool_min", "itc", 7343, "Cooling minimum inlet temperature", 5, 30),
    _temp_cfg("itc_cool_max", "itc", 7344, "Cooling maximum inlet temperature", 5, 30),
    # ================================================================ HCC (heating/cooling circuit)
    Reg("hcc_state", "hcc", "ir", 7701, "u1", "sensor", "State", states=HEATING_STATES, icon="mdi:radiator"),
    Reg("hcc_blocking", "hcc", "ir", 7702, "u1", "sensor", "Blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("hcc_pump_demand", "hcc", "ir", 7703, "u1", "sensor", "Pump demand", states=PUMP, icon="mdi:pump"),
    Reg("hcc_pump_state", "hcc", "ir", 7704, "u1", "sensor", "Pump state", states=PUMP, icon="mdi:pump"),
    Reg("hcc_measured", "hcc", "ir", 7705, "fp100", "sensor", "Measured temperature", **T),
    Reg("hcc_desired", "hcc", "ir", 7706, "fp100", "sensor", "Desired inlet temperature", **T),
    Reg("hcc_room_desired", "hcc", "ir", 7708, "fp100", "sensor", "Desired room temperature by consumers", **T),
    *_problems("hcc", 7701, [("warning", "Warning"), ("error", "Error"), ("inlet_fail", "Inlet sensor failure"), ("htco", "High temperature cut-off active")]),
    Reg("hcc_curve_type", "hcc", "hr", 7717, "u1", "select", "Heat curve type", states=HEAT_CURVE, icon="mdi:chart-bell-curve-cumulative", **CFG),
    Reg("hcc_curve_slope", "hcc", "hr", 7718, "fp10", "number", "Heat curve manual slope", vmin=0, vmax=10, step=0.1, **CFG),
    Reg("hcc_curve_shift", "hcc", "hr", 7719, "fp100", "number", "Heat curve parallel displacement", unit="K", vmin=-20, vmax=20, step=0.5, **CFG),
    _temp_cfg("hcc_curve_min", "hcc", 7720, "Heat curve minimum inlet temperature", 5, 90),
    _temp_cfg("hcc_curve_max", "hcc", 7721, "Heat curve maximum inlet temperature", 5, 90),
    Reg("hcc_curve_gain", "hcc", "hr", 7722, "fp10", "number", "Heat curve gain", vmin=0, vmax=100, step=0.1, **CFG),
    Reg("hcc_htco_mode", "hcc", "hr", 7723, "u1", "switch", "High temperature cut-off", icon="mdi:thermometer-high", **CFG),
    _temp_cfg("hcc_htco_temp", "hcc", 7724, "High temperature cut-off temperature", 20, 95),
    # ================================================================ ventilation
    Reg("vent_model", "vent", "ir", 61001, "str", "sensor", "Device model", enabled=False, icon="mdi:information-outline", **DIAG),
    Reg("vent_warning_code", "vent", "ir", 61017, "u4", "sensor", "Device warning code", hide_if=(0,), enabled=False, **DIAG),
    Reg("vent_error_code", "vent", "ir", 61019, "u4", "sensor", "Device error code", hide_if=(0,), enabled=False, **DIAG),
    Reg("vent_features", "vent", "ir", 61021, "u4", "sensor", "Device feature bits", enabled=False, slow=True, **DIAG),
    Reg("vent_state", "vent", "ir", 61023, "u1", "sensor", "State", states=VENT_STATES, icon="mdi:fan"),
    Reg("vent_blocking", "vent", "ir", 61024, "u1", "sensor", "Blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("vent_rpm", "vent", "ir", 61025, "u2", "sensor", "Supply fan speed", unit="rpm", measurement=True, icon="mdi:fan"),
    Reg("vent_exhaust_rpm", "vent", "ir", 61026, "u2", "sensor", "Exhaust fan speed", unit="rpm", measurement=True, icon="mdi:fan"),
    Reg("vent_pct", "vent", "ir", 61027, "fp100", "sensor", "Supply fan setpoint", unit="%", measurement=True, icon="mdi:fan"),
    Reg("vent_exhaust_pct", "vent", "ir", 61028, "fp100", "sensor", "Exhaust fan setpoint", unit="%", measurement=True, icon="mdi:fan"),
    Reg("vent_supply_flow", "vent", "ir", 61029, "u2", "sensor", "Supply volume flow setpoint", unit="m³/h", measurement=True, icon="mdi:weather-windy"),
    Reg("vent_exhaust_flow", "vent", "ir", 61030, "u2", "sensor", "Exhaust volume flow setpoint", unit="m³/h", measurement=True, icon="mdi:weather-windy"),
    Reg("vent_intake", "vent", "ir", 61031, "fp100", "sensor", "Intake air temperature", **T),
    Reg("vent_supply", "vent", "ir", 61032, "fp100", "sensor", "Supply air temperature", **T),
    Reg("vent_extract", "vent", "ir", 61033, "fp100", "sensor", "Extract air temperature", **T),
    Reg("vent_exhaust", "vent", "ir", 61034, "fp100", "sensor", "Exhaust air temperature", **T),
    Reg("vent_bypass", "vent", "ir", 61035, "fp100", "sensor", "Heat recovery bypass position", unit="%", measurement=True, icon="mdi:valve"),
    Reg("vent_free_cooling", "vent", "ir", 61036, "u1", "binary_sensor", "Free cooling", icon="mdi:snowflake"),
    Reg("vent_filter_changed", "vent", "ir", 61037, "ts", "sensor", "Air filter last change", device_class="timestamp", slow=True, icon="mdi:air-filter", **DIAG),
    *_problems("vent", 61001, [("warning", "Warning"), ("error", "Error"), ("filter", "Air filter lifetime expired"),
                               ("filter_year", "Air filter older than a year"), ("dev_warning", "Device specific warning"),
                               ("fault", "Device fault"), ("comm", "Communication error"), ("incompatible", "Not compatible"),
                               ("dev_error", "Device specific error")]),
    Reg("vent_filter_lifetime", "vent", "hr", 61017, "u4", "number", "Air filter lifetime", unit="min", vmin=0, vmax=1000000, step=1, **CFG),
    Reg("vent_filter_used", "vent", "hr", 61019, "u4", "sensor", "Air filter lifetime used", unit="min", icon="mdi:air-filter", category="diagnostic"),
    Reg("vent_filter_reset", "vent", "hr", 61019, "u4", "button", "Reset air filter timer", press=0, requires="vent_filter_used", category="config", icon="mdi:air-filter"),
    *[Reg(f"vent_{fan}_lvl_{lvl.lower()}", "vent", "hr", 61021 + fi * 4 + li, "fp100", "number", f"{fan.capitalize()} fan level {lvl.lower()} %",
          unit="%", vmin=0, vmax=100, step=1, icon="mdi:fan", **CFG)
      for fi, fan in enumerate(("exhaust", "supply")) for li, lvl in enumerate(("Unoccupied", "Eco", "Comfort", "Boost"))],
    *[Reg(f"vent_{fan}_flow_{lvl.lower()}", "vent", "hr", 61029 + fi * 4 + li, "u2", "number", f"{fan.capitalize()} fan level {lvl.lower()} flow",
          unit="m³/h", vmin=0, vmax=2000, step=1, icon="mdi:fan", **CFG)
      for fi, fan in enumerate(("exhaust", "supply")) for li, lvl in enumerate(("Unoccupied", "Eco", "Comfort", "Boost"))],
    Reg("vent_allow_stopped", "vent", "hr", 61037, "u1", "switch", "Allow stopped level", **CFG),
    Reg("vent_allow_unoccupied", "vent", "hr", 61038, "u1", "switch", "Allow unoccupied level", **CFG),
    Reg("vent_standby_level", "vent", "hr", 61039, "u1", "select", "Standby mode level", states=VENT_LEVEL, **CFG),
    Reg("vent_vacation_level", "vent", "hr", 61040, "u1", "select", "Vacation mode level", states=VENT_LEVEL, **CFG),
    Reg("vent_heat_exchange", "vent", "hr", 61041, "u1", "select", "Heat exchange mode", states=HEAT_EXCHANGE, **CFG),
    # ================================================================ dehumidifier
    Reg("dehum_type", "dehum", "ir", 65001, "u1", "sensor", "Type", states=DEHUM_TYPE, enabled=False, slow=True, **DIAG),
    Reg("dehum_drying", "dehum", "ir", 65003, "u1", "sensor", "Drying status", states=DEHUM_DRYING, icon="mdi:air-humidifier-off"),
    Reg("dehum_drying_blocking", "dehum", "ir", 65004, "u1", "sensor", "Drying blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("dehum_thermal", "dehum", "ir", 65005, "u1", "sensor", "Thermal integration status", states=LOAD_STATES, icon="mdi:thermometer-lines"),
    Reg("dehum_thermal_blocking", "dehum", "ir", 65006, "u1", "sensor", "Thermal integration blocked by", states=BLOCKING_SOURCES, icon="mdi:cancel"),
    Reg("dehum_demand_condition", "dehum", "ir", 65007, "u1", "sensor", "Thermal integration demand condition", enabled=False, slow=True, **DIAG),
    Reg("dehum_filter_changed", "dehum", "ir", 65010, "ts", "sensor", "Air filter last change", device_class="timestamp", slow=True, icon="mdi:air-filter", **DIAG),
    Reg("dehum_supplier", "dehum", "ir", 65012, "u1", "sensor", "Water supplied by", states=ASSOCIATION, enabled=False, slow=True, **DIAG),
    *_problems("dehum", 65001, [("warning", "Warning"), ("error", "Error"), ("filter", "Air filter lifetime expired"),
                                ("filter_year", "Air filter older than a year"), ("hcw_supplier", "Water supplier not set"),
                                ("fault", "Device fault")]),
    Reg("dehum_filter_lifetime", "dehum", "hr", 65017, "u4", "number", "Air filter lifetime", unit="min", vmin=0, vmax=1000000, step=1, **CFG),
    Reg("dehum_filter_used", "dehum", "hr", 65019, "u4", "sensor", "Air filter lifetime used", unit="min", icon="mdi:air-filter", category="diagnostic"),
    Reg("dehum_filter_reset", "dehum", "hr", 65019, "u4", "button", "Reset air filter timer", press=0, requires="dehum_filter_used", category="config", icon="mdi:air-filter"),
    Reg("dehum_drying_mode", "dehum", "hr", 65021, "u1", "select", "Drying allowed in", states=ALLOW_IN_MODE, **CFG),
    _temp_cfg("dehum_drying_water", "dehum", 65022, "Drying cooling water temperature", 5, 30),
    Reg("dehum_thermal_mode", "dehum", "hr", 65023, "u1", "select", "Thermal integration allowed in", states=ALLOW_IN_MODE, **CFG),
    _temp_cfg("dehum_thermal_heat_water", "dehum", 65024, "Thermal integration heating water temperature", 15, 60),
    _temp_cfg("dehum_thermal_cool_water", "dehum", 65025, "Thermal integration cooling water temperature", 5, 30),
]

# scope -> (name register [holding, string], number of registers, max objects, label)
OBJECT_SCOPES: dict[str, tuple[int, int, int, str]] = {
    "dhw": (6501, 16, 1, "DHW controller"),
    "tank": (6601, 16, 1, "DHW tank"),
    "hcc": (7701, 16, 3, "Heating/cooling circuit"),
    "itc": (7301, 16, 2, "Sentio ITC"),
    "vent": (61001, 16, 2, "Ventilation"),
    "dehum": (65001, 16, 4, "Dehumidifier"),
}

PERIPHERAL_BASE = 51100  # peripheral N (1..64) at 51100 + N * 100
PERIPHERAL_SLOTS = 64
CCU_TYPE = 0x11E0


@dataclass
class Active:
    """A register that answered during the probe, for one object index."""

    reg: Reg
    index: int
    address: int
    obj_name: str

    @property
    def uid(self) -> str:
        return f"{self.reg.key}:{self.index}"


@dataclass
class Peripheral:
    """A wireless / wired peripheral (thermostat, sensor, extension module, ...), identified by serial number."""

    sn: int
    slot: int
    ptype: int
    owner: int
    name: str = ""
    values: dict[str, Any] = field(default_factory=dict)

    @property
    def base(self) -> int:
        return PERIPHERAL_BASE + self.slot * 100

    @property
    def type_name(self) -> str:
        return PERIPHERAL_TYPES.get(self.ptype, f"Type {self.ptype}")


def _signed(v: int) -> int:
    return v - 0x10000 if v >= 0x8000 else v


def _decode(dtype: str, regs: list[int]) -> Any:
    v = regs[0]
    if dtype in ("fp100", "fp10", "d2"):
        if v == INVALID_FP:
            return None
        return round(_signed(v) / {"fp100": 100, "fp10": 10, "d2": 1}[dtype], 2)
    if dtype == "u1":
        return None if v == 0xFFFF or v == 0xFF else v
    if dtype == "u2":
        return None if v == 0xFFFF else v
    if dtype in ("u4", "ts"):
        if len(regs) < 2:
            return None
        v = (regs[0] << 16) | regs[1]
        if v == 0xFFFFFFFF or (dtype == "ts" and v == 0):
            return None
        return v
    if dtype == "str":
        return _string(regs) or None
    return None


def _encode(dtype: str, value: Any) -> list[int]:
    if dtype in ("fp100", "fp10", "d2"):
        if isinstance(value, int) and value == INVALID_FP:
            return [INVALID_FP]
        return [round(float(value) * {"fp100": 100, "fp10": 10, "d2": 1}[dtype]) & 0xFFFF]
    if dtype in ("u4", "ts"):
        v = int(value) & 0xFFFFFFFF
        return [v >> 16, v & 0xFFFF]
    return [int(value) & 0xFFFF]


def _string(regs: list[int]) -> str:
    raw = b"".join(r.to_bytes(2, "big") for r in regs).split(b"\x00")[0]
    return raw.decode("utf-8", "ignore").strip()


def sentio_to_datetime(value: int | None) -> datetime | None:
    """The Sentio clock counts seconds of *local* time (DST included) since 1970-01-01."""
    if value is None:
        return None
    naive = datetime(1970, 1, 1) + timedelta(seconds=int(value))
    return naive.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)


def datetime_to_sentio(when: datetime) -> int:
    local = dt_util.as_local(when).replace(tzinfo=None)
    return int((local - datetime(1970, 1, 1)).total_seconds())


def _blocks(items: list[tuple[int, int]]) -> list[tuple[int, int, list[tuple[int, int]]]]:
    """Group (address, count) items into contiguous blocks of at most MAX_BLOCK registers."""
    blocks: list[tuple[int, int, list[tuple[int, int]]]] = []
    for addr, count in sorted(set(items)):
        if blocks:
            start, length, members = blocks[-1]
            if addr == start + length and length + count <= MAX_BLOCK:
                blocks[-1] = (start, length + count, members + [(addr, count)])
                continue
            if addr < start + length:  # overlapping item (same register used twice): already covered
                if addr + count <= start + length:
                    members.append((addr, count))
                    continue
        blocks.append((addr, count, [(addr, count)]))
    return blocks


class ModbusIO:
    """Thin synchronous helper around the library's pymodbus client."""

    def __init__(self, client: Any, device_id: int) -> None:
        self.client = client
        self.device_id = device_id

    def _kw(self, fn: Any) -> dict[str, int]:
        params = inspect.signature(fn).parameters
        return {"device_id": self.device_id} if "device_id" in params or "slave" not in params else {"slave": self.device_id}

    def read(self, kind: str, addr: int, count: int = 1) -> list[int] | bool | None:
        """Read one register / block. Discrete inputs: a bool for count 1, a list of bools otherwise."""
        fn = {"ir": self.client.read_input_registers, "hr": self.client.read_holding_registers, "di": self.client.read_discrete_inputs}[kind]
        for attempt in range(2):
            with MODBUS_LOCK:
                try:
                    rsp = fn(addr, count=count, **self._kw(fn))
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Modbus read %s %s/%s failed: %s", kind, addr, count, err)
                    return None
            if rsp is None:
                return None
            if rsp.isError():
                if getattr(rsp, "exception_code", None) == 6 and attempt == 0:  # device busy: repeat the request
                    time.sleep(0.3)
                    continue
                return None
            if kind == "di":
                bits = [bool(b) for b in rsp.bits[:count]]
                return bits[0] if count == 1 else bits
            regs = list(rsp.registers)
            return regs if len(regs) >= count else None
        return None

    def read_many(self, kind: str, items: list[tuple[int, int]]) -> dict[int, Any]:
        """Read several (address, count) items, batching contiguous ones. Returns address -> raw."""
        out: dict[int, Any] = {}
        for start, length, members in _blocks(items):
            raw = self.read(kind, start, length) if len(members) > 1 else None
            if raw is not None:
                if kind == "di":
                    bits = raw if isinstance(raw, list) else [raw]
                    for addr, _count in members:
                        out[addr] = bits[addr - start]
                else:
                    for addr, count in members:
                        out[addr] = raw[addr - start: addr - start + count]
                continue
            for addr, count in members:  # single item, or the block was rejected: one by one
                r = self.read(kind, addr, count)
                if r is not None:
                    out[addr] = r
        return out

    def write(self, addr: int, value: int) -> tuple[bool, int | None]:
        return self.write_many(addr, [value])

    def write_many(self, addr: int, values: list[int]) -> tuple[bool, int | None]:
        single = len(values) == 1
        fn = self.client.write_register if single else self.client.write_registers
        code = None
        for _attempt in range(3):
            with MODBUS_LOCK:
                try:
                    rsp = fn(addr, values[0] if single else values, **self._kw(fn))
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Modbus write %s failed: %s", addr, err)
                    return False, None
            if rsp is not None and not rsp.isError():
                return True, None
            code = getattr(rsp, "exception_code", None)
            if code != 6:
                break
            time.sleep(0.3)
        return False, code


def room_device_info(serial: str, index: int, name: str) -> dict[str, Any]:
    # Only the identifier: the device itself (name, parent, ...) is registered once in register_devices().
    return {"identifiers": {(DOMAIN, f"{serial}_room_{index}")}}


def object_device_info(serial: str, scope: str, index: int) -> dict[str, Any]:
    return {"identifiers": {(DOMAIN, f"{serial}_{scope}_{index}")}}


def peripheral_device_info(serial: str, sn: int) -> dict[str, Any]:
    return {"identifiers": {(DOMAIN, f"{serial}_periph_{sn}")}}


def register_devices(hass: HomeAssistant, entry: Any, serial: str, firmware: str | None, rooms: dict[int, str],
                     objects: dict[str, str], peripherals: list[Peripheral] | None = None, hw: str | None = None) -> None:
    """Create the CCU device and its room / circuit / peripheral child devices (children point at the CCU)."""
    from homeassistant.helpers import device_registry as dr

    reg = dr.async_get(hass)
    ccu = reg.async_get_or_create(config_entry_id=entry.entry_id, **ccu_device_info(serial, firmware, hw))

    def child(identifier: str, name: str, model: str, **extra: Any) -> None:
        kwargs = dict(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, identifier)},
            name=name,
            manufacturer="Wavin",
            model=model,
            **extra,
        )
        try:
            reg.async_get_or_create(via_device_id=ccu.id, **kwargs)
        except TypeError:  # older Home Assistant: only the identifier form exists
            kwargs.pop("serial_number", None)
            reg.async_get_or_create(via_device=(DOMAIN, serial), **kwargs)

    for idx, name in rooms.items():
        child(f"{serial}_room_{idx}", name, "Sentio room")

    # Looked up among this entry's own devices: async_get_device() is deprecated (identifiers are no
    # longer unique across config entries) and goes away in Home Assistant 2027.8.
    by_identifier = {
        ident: dev
        for dev in dr.async_entries_for_config_entry(reg, entry.entry_id)
        for d, ident in dev.identifiers
        if d == DOMAIN
    }

    def room_name(idx: int) -> str:
        """The name Home Assistant shows for a room: the user's own name for its device, if any."""
        dev = by_identifier.get(f"{serial}_room_{idx}")
        if dev is not None and (dev.name_by_user or dev.name):
            return dev.name_by_user or dev.name
        return rooms.get(idx, f"Room {idx + 1}")

    for key, name in objects.items():
        scope, idx = key.split(":")
        child(f"{serial}_{scope}_{idx}", name, OBJECT_SCOPES.get(scope, (0, 0, 0, scope.upper()))[3])
    for p in peripherals or []:
        child(f"{serial}_periph_{p.sn}", peripheral_name(p, None if p.owner == 0 else room_name(p.owner - 1)),
              p.type_name, serial_number=str(p.sn))


def peripheral_name(p: Peripheral, room: str | None) -> str:
    """A peripheral's device name: its room first, then its model, e.g. "1. Halle RT-250IR".

    The CCU holds only the model as a peripheral's name, so without the room seven thermostats would all
    be "RT-250". One that belongs to the CCU itself (outdoor sensor, extension module) keeps its own name.
    The name follows the room at every setup, so a thermostat moved to another room is renamed too; a
    name the user gave the device in Home Assistant always wins over it.
    """
    own = p.name or p.type_name
    if not room:
        return own
    return own if own.startswith(room) else f"{room} {own}"


def ccu_device_info(serial: str, fw: str | None = None, hw: str | None = None) -> dict[str, Any]:
    info: dict[str, Any] = {
        "identifiers": {(DOMAIN, serial)},
        "name": "Wavin Sentio",
        "manufacturer": "Wavin",
        "model": "Sentio CCU",
    }
    if fw:
        info["sw_version"] = fw
    if hw:
        info["hw_version"] = hw
    return info


class SentioExtras:
    """Probes and polls the extra registers; owns the coordinator the extra entities use."""

    def __init__(self, hass: HomeAssistant, handler: Any, entry: Any = None) -> None:
        self.hass = hass
        self.handler = handler
        self.entry = entry
        self.io: ModbusIO | None = None
        self.active: dict[str, Active] = {}
        self.buttons: list[Active] = []
        self.values: dict[str, Any] = {}
        self.objects: dict[str, str] = {}  # "scope:index" -> name
        self.peripherals: dict[int, Peripheral] = {}  # serial number -> peripheral
        self.coordinator: DataUpdateCoordinator | None = None
        self.serial = "sentio"
        self.firmware: str | None = None
        self.hw_version: str | None = None
        self.clock_read_at: datetime | None = None
        self._cycle = 0

    # ------------------------------------------------------------------ helpers
    def get(self, key: str, index: int = 0) -> Any:
        return self.values.get(f"{key}:{index}")

    @property
    def modbus_writable(self) -> bool:
        mode = self.get("modbus_mode")
        return mode is None or mode == MODBUS_MODE_RW

    def object_name(self, scope: str, index: int) -> str:
        return self.objects.get(f"{scope}:{index}", f"{scope} {index + 1}")

    def active_for(self, platform: str) -> list[Active]:
        if platform == "button":
            return list(self.buttons)
        return [a for a in self.active.values() if a.reg.platform == platform]

    def clock_drift(self) -> float | None:
        """Seconds the Sentio clock is ahead (+) or behind (-) Home Assistant, at the last read."""
        value = self.get("clock")
        if value is None or self.clock_read_at is None:
            return None
        return value - datetime_to_sentio(self.clock_read_at)

    # ------------------------------------------------------------------ probe / refresh (blocking)
    def _address(self, reg: Reg, idx: int) -> int:
        return reg.addr + (idx * 100 if reg.scope not in ("location", "outdoor") else 0)

    def _read_regs(self, wanted: list[tuple[Reg, int]]) -> dict[tuple[int, str, int], Any]:
        """Read (reg, address) pairs in batches. Returns (address, kind, count) -> decoded value."""
        assert self.io is not None
        by_kind: dict[str, list[tuple[int, int]]] = {}
        for reg, address in wanted:
            by_kind.setdefault(reg.kind, []).append((address, reg.count))
        raw: dict[tuple[str, int], Any] = {}
        for kind, items in by_kind.items():
            for addr, val in self.io.read_many(kind, items).items():
                raw[(kind, addr)] = val
        out: dict[tuple[int, str, int], Any] = {}
        for reg, address in wanted:
            r = raw.get((reg.kind, address))
            if r is None:
                continue
            if reg.kind == "di":
                out[(address, reg.kind, reg.count)] = int(r)
            else:
                out[(address, reg.kind, reg.count)] = _decode(reg.dtype, r[: reg.count])
        return out

    def _probe(self) -> None:
        api = self.handler._api  # noqa: SLF001  (SentioModbus instance of the library)
        self.io = ModbusIO(api.client, api.slaveId)
        data = self.handler.sentioData
        self.serial = str(data.serial_number or "sentio")
        self.firmware = f"FW {data.firmware_version_major}.{data.firmware_version_minor}"
        rooms = {r.index: r.name for r in (self.handler.getAvailableRooms() or [])}
        started = time.monotonic()

        targets: dict[str, dict[int, str]] = {"location": {0: "Wavin Sentio"}, "outdoor": {0: "Outdoor"}, "room": rooms}
        for scope, (name_addr, count, maxn, _label) in OBJECT_SCOPES.items():
            for idx in range(maxn):
                regs = self.io.read("hr", name_addr + idx * 100, count)
                name = _string(regs) if isinstance(regs, list) else ""
                if name:
                    targets.setdefault(scope, {})[idx] = name
                    self.objects[f"{scope}:{idx}"] = name

        dummy_rooms = set()
        for idx in rooms:
            rt = self.io.read("ir", idx * 100 + 127, 1)
            if isinstance(rt, list) and rt[0] == 1:
                dummy_rooms.add(idx)

        wanted: list[tuple[Reg, int, int, str]] = []
        for reg in REGS:
            if reg.platform == "button":
                continue
            for idx, name in targets.get(reg.scope, {}).items():
                if reg.scope == "room" and reg.normal_only and idx in dummy_rooms:
                    continue
                wanted.append((reg, idx, self._address(reg, idx), name))
        values = self._read_regs([(reg, address) for reg, _i, address, _n in wanted])
        override_present = False
        for reg, idx, address, name in wanted:
            key = (address, reg.kind, reg.count)
            if key not in values:
                continue
            value = values[key]
            if reg.key == "outdoor_override":
                override_present = True  # the register exists; "invalid" just means: no override active
            elif value is None or value in reg.hide_if:
                continue
            act = Active(reg, idx, address, name)
            self.active[act.uid] = act
            self.values[act.uid] = value
        if self.get("clock") is not None:
            self.clock_read_at = dt_util.utcnow()
        hw = self.get("hw_version")
        self.hw_version = None if hw is None else str(hw)

        present = {a.uid for a in self.active.values()}
        if override_present:
            present.add("outdoor_override_present:0")
        for reg in REGS:
            if reg.platform != "button":
                continue
            for idx, name in targets.get(reg.scope, {}).items():
                if f"{reg.requires}:{idx}" in present:
                    self.buttons.append(Active(reg, idx, self._address(reg, idx), name))

        # objects without a name register answer: drop devices that ended up without any entity
        used = {f"{a.reg.scope}:{a.index}" for a in [*self.active.values(), *self.buttons]}
        self.objects = {k: v for k, v in self.objects.items() if k in used}

        self._scan_peripherals()
        _LOGGER.info(
            "Sentio extras: %d registers, %d buttons, %d peripherals available (%d rooms, objects: %s) in %.1fs",
            len(self.active), len(self.buttons), len(self.peripherals), len(rooms),
            ", ".join(sorted(self.objects.values())) or "none", time.monotonic() - started,
        )

    # ------------------------------------------------------------------ peripherals
    def _read_peripheral_slot(self, slot: int) -> tuple[int, int, int, int] | None:
        """(type, serial, owner, signal) of one slot, or None when the slot is empty."""
        assert self.io is not None
        regs = self.io.read("ir", PERIPHERAL_BASE + slot * 100 + 1, 5)
        if not isinstance(regs, list) or len(regs) < 5:
            return None
        ptype, sn = regs[0], (regs[1] << 16) | regs[2]
        if ptype == 0xFFFF or sn in (0, 0xFFFFFFFF):
            return None
        return ptype, sn, regs[3], regs[4]

    def _scan_peripherals(self) -> set[int]:
        """Walk the peripheral slots. New serial numbers are only added on the first scan (entities exist then)."""
        assert self.io is not None
        first = not self.peripherals
        found: set[int] = set()
        misses = 0
        for slot in range(1, PERIPHERAL_SLOTS + 1):
            info = self._read_peripheral_slot(slot)
            if info is None:
                misses += 1
                if misses >= 3:
                    break
                continue
            misses = 0
            ptype, sn, owner, signal = info
            if ptype == CCU_TYPE:
                continue  # the control unit itself: already the parent device
            p = self.peripherals.get(sn)
            if p is None:
                if not first:
                    continue
                p = Peripheral(sn=sn, slot=slot, ptype=ptype, owner=owner)
                name = self.io.read("hr", p.base + 1, 16)
                p.name = _string(name) if isinstance(name, list) else ""
                self.peripherals[sn] = p
            p.slot, p.ptype, p.owner = slot, ptype, owner
            p.values["signal"] = None if signal == 0xFF else signal
            p.values["owner"] = owner
            found.add(sn)
        if not first and found != set(self.peripherals):
            _LOGGER.info("Sentio peripherals changed (%d of %d known found); reload the integration to pick up new ones",
                         len(found), len(self.peripherals))
        for sn, p in self.peripherals.items():
            if sn not in found:
                p.slot = 0  # unknown slot: no values until it shows up again
                p.values = {k: None for k in p.values}
        self._refresh_peripheral_bits()
        return found

    def _refresh_peripherals(self) -> None:
        assert self.io is not None
        for p in self.peripherals.values():
            info = self._read_peripheral_slot(p.slot) if p.slot else None
            if info is None or info[1] != p.sn:
                # a peripheral was learned / removed (the slots shifted) or one is missing: find everybody again,
                # at most once per slow cycle when nothing moved but one stays missing
                if p.slot or self._cycle % SLOW_EVERY == 0:
                    self._scan_peripherals()
                    return
                continue
            p.ptype, p.owner = info[0], info[2]
            p.values["signal"] = None if info[3] == 0xFF else info[3]
            p.values["owner"] = info[2]
        self._refresh_peripheral_bits()

    def _refresh_peripheral_bits(self) -> None:
        assert self.io is not None
        for p in self.peripherals.values():
            if not p.slot:
                continue
            bits = self.io.read("di", p.base + 1, 4)
            if isinstance(bits, list) and len(bits) == 4:
                for k, b in zip(("warning", "error", "battery", "lost"), bits):
                    p.values[k] = int(b)

    # ------------------------------------------------------------------ refresh
    def _refresh(self) -> dict[str, Any]:
        assert self.io is not None
        self._cycle += 1
        slow_cycle = self._cycle % SLOW_EVERY == 0
        values = dict(self.values)
        acts = [a for a in self.active.values() if slow_cycle or not a.reg.is_slow]
        decoded = self._read_regs([(a.reg, a.address) for a in acts])
        for act in acts:
            key = (act.address, act.reg.kind, act.reg.count)
            if key not in decoded:
                continue  # keep the previous value on a single failed read
            values[act.uid] = decoded[key]
            if act.reg.key == "clock":
                self.clock_read_at = dt_util.utcnow()
        try:
            self._refresh_peripherals()
        except Exception as err:  # noqa: BLE001  peripherals are a bonus: never break the refresh
            _LOGGER.debug("Sentio peripheral refresh failed: %s", err)
        return values

    def _write(self, act: Active, raw: list[int]) -> None:
        assert self.io is not None
        ok, code = self.io.write_many(act.address, raw)
        if not ok:
            hint = ""
            if code in (1, 4) or not self.modbus_writable:
                hint = " The Sentio's Modbus access mode is probably 'Read only'; set it to 'Read/write' on the Sentio."
            elif code == 6:
                hint = " The Sentio reported it is busy; try again."
            raise HomeAssistantError(f"Writing '{act.reg.name}' to the Wavin Sentio failed (Modbus exception {code}).{hint}")

    def _write_and_read_back(self, act: Active, raw: list[int]) -> Any:
        self._write(act, raw)
        time.sleep(0.3)
        back = self.io.read(act.reg.kind, act.address, act.reg.count) if self.io else None  # the unit clamps / aligns values
        return _decode(act.reg.dtype, back) if isinstance(back, list) else None

    # ------------------------------------------------------------------ async API
    async def async_setup(self) -> None:
        await self.hass.async_add_executor_job(self._probe)
        self.coordinator = DataUpdateCoordinator(
            self.hass,
            _LOGGER,
            config_entry=self.entry,
            name="WavinSentioExtras",
            update_method=self._async_update,
            update_interval=EXTRAS_UPDATE_INTERVAL,
        )
        self.coordinator.async_set_updated_data(dict(self.values))

    async def _async_update(self) -> dict[str, Any]:
        self.values = await self.hass.async_add_executor_job(self._refresh)
        return self.values

    def _publish(self) -> None:
        if self.coordinator is not None:
            self.coordinator.async_set_updated_data(dict(self.values))

    async def async_write(self, act: Active, value: float | int) -> None:
        back = await self.hass.async_add_executor_job(self._write_and_read_back, act, _encode(act.reg.dtype, value))
        self.values[act.uid] = back if back is not None or act.reg.key == "outdoor_override" else value
        self._publish()

    async def async_press(self, act: Active) -> None:
        reg = act.reg
        if reg.press == "now":
            value: Any = datetime_to_sentio(dt_util.utcnow())
        else:
            value = reg.press
        await self.hass.async_add_executor_job(self._write, act, _encode(reg.dtype, value))
        # mirror the new value into the entity that shows this register
        for other in self.active.values():
            if other.address == act.address and other.reg.kind == reg.kind and other.index == act.index:
                if reg.press == "now":
                    self.clock_read_at = dt_util.utcnow()
                    self.values[other.uid] = value
                elif other.reg.key == "outdoor_override":
                    self.values[other.uid] = None
                else:
                    self.values[other.uid] = value
        self._publish()
