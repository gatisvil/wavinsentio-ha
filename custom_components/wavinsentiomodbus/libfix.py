"""Fixes for bugs in the bundled WavinSentioModbus 0.9.0 library, applied at import time.

SentioRoom.updateData() in 0.9.0:
* ignores room mode 0 (SCHEDULE) because it tests ``if value:``, so a room switched back to schedule
  (on the thermostat, in the app or from HA) keeps showing as manual until Home Assistant restarts;
* compares the preset register (an int) with an Enum, which raises TypeError for COMFORT / EXTRA COMFORT
  and stops the update of every room after it;
* raises ValueError for blocking sources newer than the library's enum (e.g. 24).
"""
from __future__ import annotations

import logging

_LOGGER = logging.getLogger(__name__)


def _install() -> None:
    try:
        import importlib

        room_mod = importlib.import_module("WavinSentioModbus.SentioRoom")
        from WavinSentioModbus.Defaults import Defaults
        from WavinSentioModbus.SentioRegisterMap import SentioRegisterMap as M
        from WavinSentioModbus.SentioTypes import (
            SentioHeatingStates,
            SentioRoomBlockingReasons,
            SentioRoomMode,
            SentioRoomPreset,
        )
    except ImportError:  # pragma: no cover
        return
    cls = room_mod.SentioRoom
    if getattr(cls.updateData, "_wavin_fixed", False):
        return

    def _valid(value):
        return None if value is None or value == Defaults.InvalidFP2_100 else value

    def _enum(enum, value):
        try:
            return enum(value)
        except (ValueError, TypeError):
            return None

    def updateData(self):  # noqa: N802  (library naming)
        read = self._api.readRegister
        idx = self.index
        self.temperatureSetPoint = _valid(read(M.RoomTempSetpoint, _subIndex=idx))
        self.calculatedDewPoint = _valid(read(M.RoomCalcDewPoint, _subIndex=idx))
        self.floorTemp = _valid(read(M.RoomFloorTempActual, _subIndex=idx))
        self.airTemp = _valid(read(M.RoomAirTempActual, _subIndex=idx))
        self.humidity = _valid(read(M.RoomRelHumidity, _subIndex=idx))

        state = _enum(SentioHeatingStates, read(M.RoomHeatingState, _subIndex=idx))
        if state is not None:
            self.heatingState = state
        mode = _enum(SentioRoomMode, read(M.RoomMode, _subIndex=idx))
        if mode is not None:
            self.roomMode = mode
        preset = read(M.RoomPresetMode, _subIndex=idx)
        if preset in (0, 1, 2):
            self.roomPreset = SentioRoomPreset(preset)
        if self.heatingState in (SentioHeatingStates.BLOCKED_COOLING, SentioHeatingStates.BLOCKED_HEATING):
            self.roomBlockingMode = _enum(SentioRoomBlockingReasons, read(M.RoomBlockingReason, _subIndex=idx))
        else:
            self.roomBlockingMode = None

    updateData._wavin_fixed = True
    cls.updateData = updateData
    _LOGGER.debug("Patched WavinSentioModbus SentioRoom.updateData")


_install()
