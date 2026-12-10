"""In-process fake of a Sentio CCU behind a pymodbus-like sync client."""
import time
from datetime import datetime


class Rsp:
    def __init__(self, registers=None, bits=None, code=None):
        self.registers = registers or []
        self.bits = bits or []
        self.exception_code = code

    def isError(self):
        return self.exception_code is not None


def fp(v):
    return round(v * 100) & 0xFFFF


def string(s, n=16):
    b = s.encode().ljust(n * 2, b"\0")
    return [int.from_bytes(b[i:i + 2], "big") for i in range(0, n * 2, 2)]


class FakeSentio:
    def __init__(self):
        self.ir, self.hr, self.di = {}, {}, {}
        self.calls = []
        self.writes = []
        ir, hr, di = self.ir, self.hr, self.di
        # location
        ir.update({1: 3, 2: 4, 10: 1, 11: 7, 12: 16, 13: 2, 14: 1530, 15: 0x0001, 16: 0x2345, 20: 0})
        hr.update({1: 3, 2: 4, 3: 1, 4: 19200, 5: 2, 7: 0, 8: 0, 26: 0, 27: 0, 30: 1, 31: fp(22), 32: fp(18), 33: 1, 34: 0, 35: 14, 36: fp(16), 37: fp(20)})
        for i, r in enumerate(string("Maja")):
            hr[10 + i] = r
        from homeassistant.util import dt as dt_util
        t = int((dt_util.now().replace(tzinfo=None) - datetime(1970, 1, 1)).total_seconds()) - 125  # 125 s behind
        hr[28], hr[29] = t >> 16, t & 0xFFFF
        di.update({1: 0, 2: 0})
        # H/C source, boiler, buffer, thermistors
        ir.update({8101: 2, 8201: 3, 8202: 0, 8203: fp(35.5), 8204: fp(38)})
        di.update({8101: 0, 8102: 0, 8103: 0, 8201: 0, 8202: 0, 8203: 0, 8204: 0})
        hr.update({8217: 10, 8218: 5, 8219: 2, 8220: 3})
        for i, r in enumerate(string("")):
            hr[8201 + i] = r
        ir.update({8301: 1, 8302: 0, 8303: fp(40), 8304: fp(45.2), 8305: fp(30.1)})
        di.update({a: 0 for a in range(8301, 8307)})
        hr.update({8317: fp(5), 8318: fp(2), 8319: 0, 8320: 0, 8321: 1, 8322: 15})
        ir.update({12801: fp(21.5), 12802: 0x7FFF, 12803: 0x7FFF, 12804: 0x7FFF, 12805: 0x7FFF})
        # outdoor
        ir.update({3301: fp(-3.2), 3302: fp(-2.9), 3303: fp(-3.0)})
        hr[3317] = 0x7FFF
        di.update({3301: 0, 3302: 0, 3303: 1, 3304: 0})
        for i, r in enumerate(string("Outdoor")):
            hr[3301 + i] = r
        # rooms: 0 Halle (floor), 1 Virtuve, 2 Dummy
        for idx, name in enumerate(["Halle", "Virtuve", "Garaza"]):
            b = idx * 100
            for i, r in enumerate(string(name)):
                hr[b + 101 + i] = r
            ir.update({b + 101: fp(21), b + 102: 2, b + 103: 0, b + 104: fp(20.6), b + 105: fp(24.3), b + 106: fp(41), b + 107: fp(7.1),
                       b + 111: 0, b + 112: 81, b + 114: 0, b + 115: 0, b + 116: 0, b + 117: 0, b + 118: 2, b + 119: 0, b + 120: 0,
                       b + 121: 0, b + 122: 0, b + 123: 0, b + 124: 0, b + 125: 0, b + 126: 0, b + 127: 1 if idx == 2 else 0, b + 128: 81})
            hr.update({b + 117: 1, b + 118: 0, b + 119: fp(21), b + 120: 32, b + 121: fp(16), b + 122: fp(12), b + 123: 0, b + 124: 1, b + 135: 1})
            if idx != 1:  # room 2 ("Virtuve") on an older firmware: no thermal integration / humidity registers
                hr.update({b + a: fp(v) for a, v in zip(range(125, 135), [1, 0.5, 60, 65, 5, 0, 1, 2, 1, 70])})
            di.update({b + 101: 0, b + 102: 0, b + 103: 0, b + 104: 0})
        # peripherals: slot 1 CCU, 2 RT-250 (room 1), 3 RS-251 (room 2), 4 EU-206-VFR (location)
        for slot, (ptype, sn, owner, sig, name) in enumerate(
                [(0x11E0, 1530000, 0, 6, ""), (0x6, 2001001, 1, 4, ""), (0x8, 2001002, 2, 2, "Virtuves sensors"), (0xB, 2001003, 0, 6, "")], start=1):
            b = 51100 + slot * 100
            ir.update({b + 1: ptype, b + 2: sn >> 16, b + 3: sn & 0xFFFF, b + 4: owner, b + 5: sig})
            di.update({b + 1: 0, b + 2: 0, b + 3: 1 if slot == 3 else 0, b + 4: 0})
            for i, r in enumerate(string(name)):
                hr[b + 1 + i] = r

    # ------------------------------------------------------------------ client API
    class DATATYPE:
        INT32 = "int32"
        INT64 = "int64"

    def __call__(self, *args, **kwargs):  # used as the ModbusTcpClient class
        return self

    def connect(self):
        return True

    def close(self):
        pass

    def convert_from_registers(self, regs, data_type=None):
        v = 0
        for r in regs:
            v = (v << 16) | r
        return v

    def _read(self, table, kind, addr, count):
        self.calls.append((kind, addr, count))
        out = []
        for a in range(addr, addr + count):
            if a not in table:
                return Rsp(code=2)
            out.append(table[a])
        return out

    def read_input_registers(self, address, count=1, **kw):
        r = self._read(self.ir, "ir", address, count)
        return r if isinstance(r, Rsp) else Rsp(registers=r)

    def read_holding_registers(self, address, count=1, **kw):
        r = self._read(self.hr, "hr", address, count)
        return r if isinstance(r, Rsp) else Rsp(registers=r)

    def read_discrete_inputs(self, address, count=1, **kw):
        r = self._read(self.di, "di", address, count)
        return r if isinstance(r, Rsp) else Rsp(bits=[bool(b) for b in r] + [False] * 7)

    def write_register(self, address, value, **kw):
        if address not in self.hr:
            return Rsp(code=2)
        self.writes.append((address, [value]))
        self.hr[address] = value
        b = address % 100
        if address < 3300 and b == 119:
            self.ir[address - 18] = value  # effective setpoint follows
        return Rsp()

    def write_registers(self, address, values, **kw):
        self.writes.append((address, list(values)))
        for i, v in enumerate(values):
            self.hr[address + i] = v
        return Rsp()
