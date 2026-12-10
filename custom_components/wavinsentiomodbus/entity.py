"""Entities for the extra Sentio registers (see extras.py)."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .extras import (
    Active,
    Peripheral,
    SentioExtras,
    ccu_device_info,
    object_device_info,
    peripheral_device_info,
    room_device_info,
    sentio_to_datetime,
)

_CATEGORY = {"diagnostic": EntityCategory.DIAGNOSTIC, "config": EntityCategory.CONFIG}


def get_extras(hass) -> SentioExtras | None:
    handler = hass.data.get(DOMAIN)
    extras = getattr(handler, "extras", None)
    if extras is None or extras.coordinator is None:
        return None
    return extras


class ExtraEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, extras: SentioExtras, act: Active) -> None:
        super().__init__(extras.coordinator)
        self._extras = extras
        self._act = act
        reg = act.reg
        self._attr_unique_id = f"{extras.serial}_{reg.key}_{act.index}"
        self._attr_entity_registry_enabled_default = reg.enabled
        self._attr_entity_category = _CATEGORY.get(reg.category or "")
        if reg.icon:
            self._attr_icon = reg.icon
        self._attr_name = reg.name
        scope = reg.scope
        if scope == "room":
            self._attr_device_info = room_device_info(extras.serial, act.index, act.obj_name)
        elif scope in ("location", "outdoor"):
            self._attr_device_info = ccu_device_info(extras.serial, extras.firmware, extras.hw_version)
        else:  # dhw / tank / hcc / itc / vent / dehum: their own device
            self._attr_device_info = object_device_info(extras.serial, scope, act.index)

    @property
    def _value(self):
        return self._extras.values.get(self._act.uid)


class ExtraSensor(ExtraEntity, SensorEntity):
    def __init__(self, extras, act):
        super().__init__(extras, act)
        reg = act.reg
        if reg.states:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(reg.states.values())
        else:
            if reg.device_class:
                self._attr_device_class = SensorDeviceClass(reg.device_class)
            self._attr_native_unit_of_measurement = reg.unit
            if reg.measurement:
                self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        v = self._value
        reg = self._act.reg
        if reg.states:
            return reg.states.get(v) if v is not None else None
        if reg.dtype == "ts":
            return sentio_to_datetime(v)
        return v


class ClockDriftSensor(CoordinatorEntity, SensorEntity):
    """How far the Sentio clock is off. Without internet (NTP) the unit's clock drifts."""

    _attr_has_entity_name = True
    _attr_name = "Clock drift"
    _attr_icon = "mdi:clock-alert-outline"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, extras: SentioExtras) -> None:
        super().__init__(extras.coordinator)
        self._extras = extras
        self._attr_unique_id = f"{extras.serial}_clock_drift"
        self._attr_device_info = ccu_device_info(extras.serial, extras.firmware, extras.hw_version)

    @property
    def native_value(self):
        drift = self._extras.clock_drift()
        return None if drift is None else round(drift)


class ExtraBinarySensor(ExtraEntity, BinarySensorEntity):
    def __init__(self, extras, act):
        super().__init__(extras, act)
        if act.reg.device_class:
            self._attr_device_class = BinarySensorDeviceClass(act.reg.device_class)

    @property
    def is_on(self):
        v = self._value
        return None if v is None else bool(v)


class ExtraSwitch(ExtraEntity, SwitchEntity):
    @property
    def is_on(self):
        v = self._value
        return None if v is None else bool(v)

    async def async_turn_on(self, **kwargs):
        await self._extras.async_write(self._act, 1)

    async def async_turn_off(self, **kwargs):
        await self._extras.async_write(self._act, 0)


class ExtraNumber(ExtraEntity, NumberEntity):
    _attr_mode = NumberMode.BOX

    def __init__(self, extras, act):
        super().__init__(extras, act)
        reg = act.reg
        self._attr_native_min_value = reg.vmin
        self._attr_native_max_value = reg.vmax
        self._attr_native_step = reg.step
        self._attr_native_unit_of_measurement = reg.unit
        if reg.unit == "°C":
            self._attr_device_class = NumberDeviceClass.TEMPERATURE

    @property
    def native_value(self):
        return self._value

    async def async_set_native_value(self, value: float) -> None:
        await self._extras.async_write(self._act, value)


class ExtraSelect(ExtraEntity, SelectEntity):
    def __init__(self, extras, act):
        super().__init__(extras, act)
        self._attr_options = list(act.reg.states.values())

    @property
    def current_option(self):
        v = self._value
        return self._act.reg.states.get(v) if v is not None else None

    async def async_select_option(self, option: str) -> None:
        for raw, label in self._act.reg.states.items():
            if label == option:
                await self._extras.async_write(self._act, raw)
                return


class ExtraButton(ExtraEntity, ButtonEntity):
    async def async_press(self) -> None:
        await self._extras.async_press(self._act)


# ---------------------------------------------------------------------------- peripherals
class PeripheralEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, extras: SentioExtras, p: Peripheral, key: str, name: str) -> None:
        super().__init__(extras.coordinator)
        self._extras = extras
        self._p = p
        self._key = key
        self._attr_name = name
        self._attr_unique_id = f"{extras.serial}_periph_{p.sn}_{key}"
        self._attr_device_info = peripheral_device_info(extras.serial, p.sn)
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def _value(self):
        return self._p.values.get(self._key)


class PeripheralSignalSensor(PeripheralEntity, SensorEntity):
    _attr_icon = "mdi:signal"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = None

    def __init__(self, extras, p):
        super().__init__(extras, p, "signal", "Signal strength")

    @property
    def native_value(self):
        return self._value

    @property
    def extra_state_attributes(self):
        return {"scale": "0 (worst) .. 6 (best)", "serial_number": self._p.sn, "type": self._p.type_name}


class PeripheralOwnerSensor(PeripheralEntity, SensorEntity):
    _attr_icon = "mdi:home-map-marker"
    _attr_entity_registry_enabled_default = False

    def __init__(self, extras, p, rooms: dict[int, str]):
        super().__init__(extras, p, "owner", "Assigned to")
        self._rooms = rooms

    @property
    def native_value(self):
        v = self._value
        if v is None:
            return None
        return "Sentio" if v == 0 else self._rooms.get(v - 1, f"Room {v}")


class PeripheralBinarySensor(PeripheralEntity, BinarySensorEntity):
    def __init__(self, extras, p, key, name, device_class):
        super().__init__(extras, p, key, name)
        self._attr_device_class = device_class

    @property
    def is_on(self):
        v = self._value
        return None if v is None else bool(v)


def peripheral_entities(extras: SentioExtras, platform: str, rooms: dict[int, str]) -> list:
    out: list = []
    for p in extras.peripherals.values():
        if platform == "sensor":
            out.append(PeripheralSignalSensor(extras, p))
            out.append(PeripheralOwnerSensor(extras, p, rooms))
        elif platform == "binary_sensor":
            out.append(PeripheralBinarySensor(extras, p, "battery", "Low battery", BinarySensorDeviceClass.BATTERY))
            out.append(PeripheralBinarySensor(extras, p, "lost", "Lost", BinarySensorDeviceClass.PROBLEM))
            out.append(PeripheralBinarySensor(extras, p, "warning", "Warning", BinarySensorDeviceClass.PROBLEM))
            out.append(PeripheralBinarySensor(extras, p, "error", "Error", BinarySensorDeviceClass.PROBLEM))
    return out


def extra_entities(hass, platform: str, cls) -> list:
    extras = get_extras(hass)
    if extras is None:
        return []
    entities: list = [cls(extras, act) for act in extras.active_for(platform)]
    rooms = {r.index: r.name for r in (hass.data[DOMAIN].getAvailableRooms() or [])}
    entities.extend(peripheral_entities(extras, platform, rooms))
    if platform == "sensor" and extras.get("clock") is not None:
        entities.append(ClockDriftSensor(extras))
    return entities


async def setup_platform(hass, async_add_entities, platform: str, cls) -> None:
    entities = extra_entities(hass, platform, cls)
    if entities:
        async_add_entities(entities)
