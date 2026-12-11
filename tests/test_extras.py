import pytest
from datetime import datetime
from unittest.mock import patch

from homeassistant.const import CONF_HOST, CONF_PORT, CONF_SLAVE, CONF_TYPE
from homeassistant.helpers import entity_registry as er, device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from homeassistant.util import dt as dt_util
from datetime import timedelta

from fake_sentio import FakeSentio, fp

DOMAIN = "wavinsentiomodbus"


async def _setup(hass, fake):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_TYPE: 0, CONF_HOST: "1.2.3.4", CONF_PORT: 502, CONF_SLAVE: 1})
    entry.add_to_hass(hass)
    with patch("WavinSentioModbus.SentioApi.ModbusTcpClient", fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def ent(hass, unique_id, domain):
    reg = er.async_get(hass)
    eid = reg.async_get_entity_id(domain, DOMAIN, unique_id)
    assert eid, f"no {domain} entity for {unique_id}"
    return eid


async def test_full(hass):
    fake = FakeSentio()
    entry = await _setup(hass, fake)
    reg = er.async_get(hass)
    ents = [e for e in reg.entities.values() if e.config_entry_id == entry.entry_id]
    by_domain = {}
    for e in ents:
        by_domain[e.domain] = by_domain.get(e.domain, 0) + 1
    print("entities per domain", by_domain, "total", len(ents))
    extras = hass.data[DOMAIN].extras
    serial = extras.serial
    print("serial", serial, "active", len(extras.active), "buttons", len(extras.buttons), "peripherals", len(extras.peripherals))

    # existing keys keep their unique_id
    assert hass.states.get(ent(hass, f"{serial}_boiler_state_0", "sensor")).state == "Heating active"
    assert hass.states.get(ent(hass, f"{serial}_buffer_upper_0", "sensor")).state == "45.2"
    # new: boiler delay number (disabled by default -> registry only)
    eid = ent(hass, f"{serial}_boiler_min_runtime_0", "number")
    assert reg.async_get(eid).disabled_by is not None
    # clock + drift
    clock = hass.states.get(ent(hass, f"{serial}_clock_0", "sensor"))
    drift = hass.states.get(ent(hass, f"{serial}_clock_drift", "sensor"))
    print("clock", clock.state, "drift", drift.state)
    assert -130 <= float(drift.state) <= -120
    # sync button
    await hass.services.async_call("button", "press", {"entity_id": ent(hass, f"{serial}_clock_sync_0", "button")}, blocking=True)
    await hass.async_block_till_done()
    assert fake.writes[-1][0] == 28 and len(fake.writes[-1][1]) == 2
    assert abs(float(hass.states.get(ent(hass, f"{serial}_clock_drift", "sensor")).state)) <= 2
    # room selects
    preset = ent(hass, f"{serial}_room_preset_0", "select")
    assert hass.states.get(preset).state == "Comfort"
    await hass.services.async_call("select", "select_option", {"entity_id": preset, "option": "Eco"}, blocking=True)
    assert fake.hr[135] == 0 and hass.states.get(preset).state == "Eco"
    mode = ent(hass, f"{serial}_room_mode_0", "select")
    assert hass.states.get(mode).state == "Manual"
    # dummy room has no adaptive switch / access; room 1 (no humidity regs) has no humidity numbers
    assert reg.async_get_entity_id("switch", DOMAIN, f"{serial}_room_adaptive_2") is None
    assert reg.async_get_entity_id("number", DOMAIN, f"{serial}_room_hum_heating_1") is None
    assert reg.async_get_entity_id("number", DOMAIN, f"{serial}_room_hum_heating_0") is not None
    # hidden when "not used"
    assert reg.async_get_entity_id("sensor", DOMAIN, f"{serial}_room_drying_state_0") is None
    # outdoor override: number + clear button
    num = ent(hass, f"{serial}_outdoor_override_0", "number")
    reg.async_update_entity(num, disabled_by=None)
    btn = ent(hass, f"{serial}_outdoor_override_clear_0", "button")
    # peripherals: CCU skipped
    assert len(extras.peripherals) == 3
    sig = hass.states.get(ent(hass, f"{serial}_periph_2001001_signal", "sensor"))
    assert sig.state == "4"
    bat = hass.states.get(ent(hass, f"{serial}_periph_2001002_battery", "binary_sensor"))
    assert bat.state == "on"
    devs = dr.async_get(hass)
    names = sorted(d.name for d in devs.devices.values() if d.config_entries and entry.entry_id in d.config_entries)
    print("devices", names)
    assert "Halle RT-250" in names and "Virtuves sensors" in names and "EU-206-VFR" in names
    # error path: write rejected
    # refresh cycle with block reads; slot shift
    calls_before = len(fake.calls)
    await extras.coordinator.async_refresh()
    print("transactions per refresh", len(fake.calls) - calls_before)
    # peripherals shift: remove slot 2, move others up
    for k in list(fake.ir):
        if 51200 <= k < 51700:
            fake.ir.pop(k)
    b = 51200 + 100
    sn = 2001002
    fake.ir.update({b + 1: 0x8, b + 2: sn >> 16, b + 3: sn & 0xFFFF, b + 4: 2, b + 5: 5})
    await extras.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert extras.peripherals[2001002].slot == 2
    assert hass.states.get(ent(hass, f"{serial}_periph_2001002_signal", "sensor")).state == "5"
    assert hass.states.get(ent(hass, f"{serial}_periph_2001001_signal", "sensor")).state == "unknown"
    # u4 number write: not present on this unit; check encode helper
    from custom_components.wavinsentiomodbus.extras import _encode, _decode, _blocks
    assert _encode("u4", 70000) == [1, 4464] and _decode("u4", [1, 4464]) == 70000
    assert _encode("fp100", -2.5) == [(-250) & 0xFFFF] and _decode("fp100", [(-250) & 0xFFFF]) == -2.5
    assert _decode("fp100", [0x7FFF]) is None
    # climate still works
    climates = [s for s in hass.states.async_all("climate")]
    assert len(climates) == 3, climates
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_write_errors_and_probe_cost(hass):
    import time as _t
    fake = FakeSentio()
    t0 = _t.monotonic()
    entry = await _setup(hass, fake)
    extras = hass.data[DOMAIN].extras
    serial = extras.serial
    print("setup transactions", len(fake.calls), "in", round(_t.monotonic() - t0, 2), "s")
    # rejected write -> HomeAssistantError with a hint
    from homeassistant.exceptions import HomeAssistantError
    orig = fake.write_register
    fake.write_register = lambda a, v, **kw: __import__("fake_sentio").Rsp(code=1)
    sw = ent(hass, f"{serial}_standby_0", "switch")
    with pytest.raises(HomeAssistantError, match="Read only"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": sw}, blocking=True)
    fake.write_register = orig
    await hass.services.async_call("switch", "turn_on", {"entity_id": sw}, blocking=True)
    assert fake.hr[26] == 1 and hass.states.get(sw).state == "on"
    # negative number write round trip
    num = ent(hass, f"{serial}_room_standby_temp_0", "number")
    await hass.services.async_call("number", "set_value", {"entity_id": num, "value": 15.5}, blocking=True)
    assert fake.hr[121] == 1550 and hass.states.get(num).state == "15.5"
    # cancel override button
    fake.hr[118] = 1
    await extras.coordinator.async_refresh()
    await hass.async_block_till_done()
    await hass.services.async_call("button", "press", {"entity_id": ent(hass, f"{serial}_room_override_clear_0", "button")}, blocking=True)
    assert fake.hr[118] == 0
    # library fix: schedule mode (0) is seen after manual
    room = hass.data[DOMAIN].getRoom(0)
    fake.hr[117] = 0
    await hass.async_add_executor_job(room.updateData)
    from WavinSentioModbus.SentioTypes import SentioRoomMode
    assert room.getRoomMode() == SentioRoomMode.SCHEDULE
    fake.hr[135] = 2  # extra comfort does not crash the library any more
    fake.ir[103] = 24
    fake.ir[102] = 4
    await hass.async_add_executor_job(room.updateData)
    # 10 refreshes: slow registers once
    fake.calls.clear()
    for _ in range(10):
        await extras.coordinator.async_refresh()
    print("transactions for 10 refreshes", len(fake.calls))
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_ufh_hours(hass, freezer):
    fake = FakeSentio()
    entry = await _setup(hass, fake)
    extras = hass.data[DOMAIN].extras
    serial = extras.serial
    heat = ent(hass, f"{serial}_ufh_heating_time_0", "sensor")
    floor = ent(hass, f"{serial}_ufh_floor_limited_time_0", "sensor")
    st = hass.states.get(heat)
    assert st.attributes["unit_of_measurement"] == "h" and st.attributes["state_class"] == "total_increasing"
    assert float(st.state) == 0
    # one hour heating -> 1 h; floor limit not active
    freezer.tick(timedelta(hours=1))
    await extras.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert abs(float(hass.states.get(heat).state) - 1) < 0.01
    assert float(hass.states.get(floor).state) == 0
    # heating stops, floor limit holds it back for 30 min
    fake.ir[118] = 1
    fake.ir[123] = 3
    await extras.coordinator.async_refresh()
    freezer.tick(timedelta(minutes=30))
    await extras.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert abs(float(hass.states.get(heat).state) - 1) < 0.01
    assert abs(float(hass.states.get(floor).state) - 0.5) < 0.01
    assert await hass.config_entries.async_unload(entry.entry_id)
