"""villa-3 (CR-TB-20): programmable voltages from a generic MCP4728 4-channel DAC.

Capability `bench-dac`: `GET /api/dac/status`, `POST /api/dac/set`
`{"channel": 0-3, "volts": x}`, `POST /api/dac/reset`.

The DAC is powered from VDD (5 V on the CR-TB-20 bench). Each channel uses
either VDD as its reference (Vout = VDD * code / 4096, as exact as VDD itself:
write the measured VDD in `vdd_v`) or the internal 2.048 V reference with gain
x2 (Vout = 4.096 V * code / 4096, independent of VDD; for every channel that
feeds a 3.3 V circuit). Which channel drives what, and the
highest voltage each one may ever output, are bench wiring facts and live in
`pi/config/dac.json` (never in the code): a channel that feeds a 3.3 V input
goes through a 3.3 V follower or a divider, and its `max_v` says so.

Safety:
* Only configured channels can be set; anything above the channel's `max_v`
  (or below 0) is refused with 400, never clamped silently.
* Every configured channel is driven to its `default_v` at portal start-up and
  on `POST /api/dac/reset`; unconfigured channels are held at 0 V.
* Only the volatile DAC registers are written (Multi-Write, no EEPROM): after a
  power cycle the DAC comes back with whatever its EEPROM holds (0 V from the
  factory) until the portal starts again.

The frame builders and the config/request checks are pure functions, tested on
any host (`pytest/host/test_dac_mcp4728.py`); only `Mcp4728` touches the bus.
"""

import json
import math
import threading

try:
    import smbus2  # type: ignore[import-not-found]
except ImportError:  # allows import on non-Pi machines
    smbus2 = None

CHANNELS = 4
FULL_SCALE = 4096          # 12-bit
MAX_CODE = FULL_SCALE - 1
DEFAULT_ADDRESS = 0x60     # MCP4728 factory address
ADDRESS_MIN, ADDRESS_MAX = 0x60, 0x67
MULTI_WRITE = 0x40         # C2 C1 W1 W2 = 0 1 0 0 0 (Multi-Write, DAC registers only)
INTERNAL_FS_V = 4.096      # internal 2.048 V reference, gain x2
REFERENCES = ("vdd", "internal")
EPS_V = 1e-9               # float noise only (a DAC step is >= 0.67 mV)


class DacConfigError(ValueError):
    pass


def code_for(volts, fs_v):
    """12-bit code whose output is closest to `volts` with full scale `fs_v`."""
    code = int(math.floor(volts / fs_v * FULL_SCALE + 0.5))
    return max(0, min(MAX_CODE, code))


def volts_for(code, fs_v):
    return code * fs_v / FULL_SCALE


def full_scale(config, channel):
    c = config["channels"].get(channel)
    return INTERNAL_FS_V if c and c["reference"] == "internal" else config["vdd_v"]


def multi_write_frame(channel, code, internal=False):
    """The three bytes after the address for one channel: VDD reference (VREF=0,
    gain x1) or internal 2.048 V with gain x2 (VREF=1, Gx=1); normal mode
    (PD1 PD0 = 00); UDAC=0 (output updates at the end of the write)."""
    if channel not in range(CHANNELS):
        raise ValueError(f"channel must be 0-{CHANNELS - 1}")
    if code not in range(FULL_SCALE):
        raise ValueError("code out of range")
    return bytes([MULTI_WRITE | (channel << 1),
                  (0x90 if internal else 0x00) | ((code >> 8) & 0x0F),
                  code & 0xFF])


def _number(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DacConfigError(f"{what} must be a number")
    return float(value)


def parse_config(data):
    """Validate the contents of dac.json. Returns a dict or None when disabled."""
    if not isinstance(data, dict) or not data.get("enabled"):
        return None
    bus = data.get("bus", 1)
    address = data.get("address", DEFAULT_ADDRESS)
    if isinstance(bus, bool) or not isinstance(bus, int) or bus < 0:
        raise DacConfigError("bus must be a non-negative integer")
    if isinstance(address, bool) or not isinstance(address, int) or not 0x60 <= address <= 0x67:
        raise DacConfigError("address must be 0x60-0x67")
    vdd_v = _number(data.get("vdd_v"), "vdd_v")
    if not 2.7 <= vdd_v <= 5.5:
        raise DacConfigError("vdd_v must be 2.7-5.5 V (MCP4728 supply range)")
    channels = {}
    for item in data.get("channels") or []:
        if not isinstance(item, dict):
            raise DacConfigError("each channel must be an object")
        ch = item.get("channel")
        if isinstance(ch, bool) or ch not in range(CHANNELS):
            raise DacConfigError(f"channel must be 0-{CHANNELS - 1}")
        if ch in channels:
            raise DacConfigError(f"channel {ch} configured twice")
        reference = item.get("reference", "vdd")
        if reference not in REFERENCES:
            raise DacConfigError(f"channel {ch}: reference must be one of {REFERENCES}")
        fs_v = INTERNAL_FS_V if reference == "internal" else vdd_v
        max_v = _number(item.get("max_v"), f"channel {ch} max_v")
        default_v = _number(item.get("default_v", 0.0), f"channel {ch} default_v")
        if not 0 < max_v <= min(fs_v, vdd_v):
            raise DacConfigError(f"channel {ch}: max_v must be > 0 and <= the channel's full scale and vdd_v")
        if not 0 <= default_v <= max_v:
            raise DacConfigError(f"channel {ch}: default_v must be 0..max_v")
        label = item.get("label", "")
        if not isinstance(label, str) or len(label) > 40:
            raise DacConfigError(f"channel {ch}: label must be a string of <= 40 characters")
        channels[ch] = {"label": label, "reference": reference, "max_v": max_v, "default_v": default_v}
    if not channels:
        raise DacConfigError("no channel configured")
    return {"bus": bus, "address": address, "vdd_v": vdd_v, "channels": channels}


def load_config(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as e:
        raise DacConfigError(f"cannot read {path}: {e}") from e
    return parse_config(data)


def parse_set_request(body, config):
    """`{"channel": n, "volts": x}` → (channel, volts, code). ValueError → 400."""
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    ch = body.get("channel")
    if isinstance(ch, bool) or not isinstance(ch, int) or ch not in config["channels"]:
        raise ValueError(f"channel must be one of {sorted(config['channels'])}")
    v = body.get("volts")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValueError("volts must be a number")
    max_v = config["channels"][ch]["max_v"]
    if not 0 <= v <= max_v:
        raise ValueError(f"volts must be 0..{max_v} on channel {ch}")
    fs_v = full_scale(config, ch)
    code = code_for(v, fs_v)
    if volts_for(code, fs_v) > max_v + EPS_V:   # rounding never crosses the limit
        code -= 1
    return ch, float(v), code


def reset_plan(config):
    """(channel, code) for every channel: its default when configured, 0 otherwise."""
    plan = []
    for ch in range(CHANNELS):
        c = config["channels"].get(ch)
        code = 0
        if c:
            fs_v = full_scale(config, ch)
            code = code_for(c["default_v"], fs_v)
            if volts_for(code, fs_v) > c["max_v"] + EPS_V:
                code -= 1
        plan.append((ch, code))
    return plan


class Mcp4728:
    """The DAC on the bus, with the last code written to each channel."""

    def __init__(self, config, bus_factory=None):
        self.config = config
        self.codes = [None] * CHANNELS
        self._lock = threading.Lock()
        if bus_factory is None:
            if smbus2 is None:
                raise DacConfigError("smbus2 not installed")
            bus_factory = smbus2.SMBus
        self._bus = bus_factory(config["bus"])

    def _write(self, channel, code):
        c = self.config["channels"].get(channel)
        frame = multi_write_frame(channel, code, internal=bool(c) and c["reference"] == "internal")
        self._bus.write_i2c_block_data(self.config["address"], frame[0], list(frame[1:]))
        self.codes[channel] = code

    def write(self, channel, code):
        with self._lock:
            self._write(channel, code)

    def reset(self):
        with self._lock:
            for ch, code in reset_plan(self.config):
                self._write(ch, code)

    def probe(self, address=None):
        """Read-only presence check for i2c_health (the DAC stays the only owner of its
        address): an SMBus receive byte under the DAC's own lock, never a write. True on
        an ACK in any of 3 reads, False when none answers (one miss is not a fault)."""
        import i2c_health
        with self._lock:
            return i2c_health.probe_read(self._bus.read_byte, self.config["address"])

    def status(self):
        vdd = self.config["vdd_v"]
        out = []
        with self._lock:
            codes = list(self.codes)
        for ch in range(CHANNELS):
            c = self.config["channels"].get(ch)
            code = codes[ch]
            out.append({"channel": ch, "configured": c is not None,
                        "label": c["label"] if c else "", "reference": c["reference"] if c else "vdd",
                        "max_v": c["max_v"] if c else 0.0, "code": code,
                        "volts": None if code is None else round(volts_for(code, full_scale(self.config, ch)), 4)})
        return {"address": self.config["address"], "bus": self.config["bus"], "vdd_v": vdd,
                "channels": out}


def si5351_conflict(config, signalgen):
    """True when the signal generator's Si5351 is enabled in its effective config
    on the DAC's bus and address (both chips come at 0x60): the DAC is then
    refused. villa-3 (S6): the Si5351 is enabled only when its section says
    "enabled": true (the signal generator's default: off)."""
    si = signalgen.get("si5351") if isinstance(signalgen, dict) else None
    if not isinstance(si, dict):
        si = {}
    if si.get("enabled") is not True:
        return False
    return si.get("bus", 1) == config["bus"] and si.get("address", 0x60) == config["address"]


def zero_all(config, bus_factory=None):
    """Every channel to 0 V (way back: the DAC holds its last output while powered)."""
    dac = Mcp4728(config, bus_factory)
    for ch in range(CHANNELS):
        dac.write(ch, 0)


def zero_target(data, signalgen=None):
    """(bus, address) to zero on the way back, from dac.json's raw content even when
    it is disabled or invalid (S6: a DAC used and then disabled keeps its last
    output while powered). Defaults bus 1, 0x60 for anything missing or wrong.
    None when the signal generator's Si5351 is enabled at that same pair: the
    frames would reach the Si5351, so nothing is written."""
    data = data if isinstance(data, dict) else {}
    bus, addr = data.get("bus", 1), data.get("address", DEFAULT_ADDRESS)
    if isinstance(bus, bool) or not isinstance(bus, int) or bus < 0:
        bus = 1
    if isinstance(addr, bool) or not isinstance(addr, int) or not ADDRESS_MIN <= addr <= ADDRESS_MAX:
        addr = DEFAULT_ADDRESS
    if si5351_conflict({"bus": bus, "address": addr}, signalgen):
        return None
    return bus, addr


def zero_raw(bus, address, bus_factory=None):
    """Every channel to 0 V at (bus, address), VDD reference, code 0. Returns how
    many channels were written before the first failure (CHANNELS = all; 0 = no
    DAC answered)."""
    dac = Mcp4728({"bus": bus, "address": address, "vdd_v": 5.0, "channels": {}}, bus_factory)
    for ch in range(CHANNELS):
        try:
            dac.write(ch, 0)
        except OSError:
            return ch
    return CHANNELS


if __name__ == "__main__":
    import sys
    if len(sys.argv) not in (3, 4) or sys.argv[1] != "--zero":
        sys.exit("usage: dac_mcp4728.py --zero <dac.json> [<signalgen.json>]")
    try:
        with open(sys.argv[2]) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    sg = None
    if len(sys.argv) == 4:
        try:
            with open(sys.argv[3]) as f:
                sg = json.load(f)
        except (OSError, ValueError):
            sg = None
    target = zero_target(raw, sg)
    if target is None:
        print("DAC not zeroed: the signal generator's Si5351 is enabled at the same bus and address")
    else:
        try:
            done = zero_raw(*target)
        except (OSError, DacConfigError) as e:
            sys.exit(f"DAC zero failed on bus {target[0]} at 0x{target[1]:02x}: {e}")
        if done == 0:
            print(f"no DAC answered on bus {target[0]} at 0x{target[1]:02x}: nothing to do")
        elif done < CHANNELS:
            sys.exit(f"DAC on bus {target[0]} at 0x{target[1]:02x} answered, but only "
                     f"{done} of {CHANNELS} channels were zeroed")
        else:
            print(f"DAC on bus {target[0]} at 0x{target[1]:02x}: every channel at 0 V")
