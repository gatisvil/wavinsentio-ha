# Wavin Sentio for Home Assistant

## Requirements
Wavin Sentio CCU-208 controller running a recent firmware (tested with FW18)

## Installation
Open https://portal.wavinsentio.com/devices and add your system there. Use the new (FW18+) remote management feature to enable modbus. (Older versions can use the dedicated control box or the older desktop software to connect).

Go to system --> Installer settings --> Modbus configuration --> Sentio Modbus TCP
TCP Mode: Slave Read/Write
Note the IP and port number (often 502)

Add this module to your Home Assistant setup (use of HACS recommended) and restart Home Assistant. Go to integrations and Add Integration, Wavin Sentio Modbus.
Enter your IP number of the CCU and port number (often 502). Slave 1 works fine.

The addon should show a new device with all the subdevices (rooms). It's read/write so you should be able to set the modes/temperatures.
## What this fork exposes (0.4.0)

Everything in the Sentio Modbus map (address space 3.2 - 3.4, 344 registers) except the write-only
Modbus password and the duplicate name / version holding registers. Each register is probed once at
start-up, so only what your installation actually has turns into an entity. Installer settings are
created **disabled**; enable the ones you need under the device page.

| Object | Status (enabled) | Settings (disabled by default) |
|---|---|---|
| CCU | H/C mode and source state, warnings/errors, thermistors T1-T5, clock + clock drift, *Synchronize clock* button, standby, vacation, DST | outdoor limits and change-over, H/C override, update mode, Modbus/RS-485 info, hardware / map version |
| Rooms | heating state, blocked by, mode override + *Cancel override* button, room mode and preset selects, radiator / UFH / drying / ventilation states, *Underfloor heating time* and *Floor-limited time* (hours, long-term statistics), warnings, battery, lost | standby / vacation temperature, adaptive, lock, thermal integration, humidity and dew point thresholds, per-load blocking, associations |
| Outdoor | filtered / geometric temperature, sensor alarms | BMS override + clear button |
| Boiler / heat pump, buffer tank | state, blocked by, temperatures, alarms | runtime and delay timers, charging parameters |
| ITC, HCC | state, blocked by, pump, servo, temperatures, alarms | regulator, heat curve, limiters, frost / HTCO protection, cooling |
| DHW-201, DHW tank | state, temperatures, pressure, flow, pumps, alarms | mode, setpoints, circulation, legionella, exclusions |
| Ventilation, dehumidifier | state, fan speeds, temperatures, filter, alarms | fan levels, filter lifetime + reset button, modes |
| Peripherals | one device per thermostat / sensor / module, named after its room (e.g. *1. Halle RT-250IR*): signal strength (0-6), low battery, lost, warning, error | assigned room |

Status registers are polled every minute (contiguous registers in one request), settings every ten minutes.

The Sentio clock is not corrected when the unit has no internet access. *Clock drift* shows the
difference to Home Assistant; press *Synchronize clock* (or call it from an automation) to fix it.

*Underfloor heating time* counts the hours a room's underfloor heating has been heating, and
*Floor-limited time* the hours the floor temperature limit has held it back. Both only grow, survive
restarts and get long-term statistics, so hours per day / week / year can be shown. Time is counted
only while Home Assistant runs and the CCU answers. (Idea from
[HairingX/ha_wavin_sentio_connect](https://github.com/HairingX/ha_wavin_sentio_connect).)

The room climate entity uses *Auto* for the room's schedule and *Heat* / *Cool* for manual mode.
