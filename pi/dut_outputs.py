"""villa-3 (CR-TB-22): `bench-salidas-dut` — read the DUT's outputs with timestamps.

An MCP23017 on the 3.3 V side of the bench's I²C bus 1 (address 0x22 on the
CR-TB-22 bench) has its 16 pins wired to DUT outputs (pump-enable lines, relay,
buzzer, LEDs). A thread polls both ports every `poll_ms` and records every
change with the bench clock (`time.time()` on the Pi).

API: `GET /api/dut_outputs/state` (current level of every named output) and
`GET /api/dut_outputs/changes?since=<epoch>&until=<epoch>` (changes in that
window, oldest first: `{"t", "output", "value"}`).

Safety:
* The expander only listens: at start-up every pin is written as an input
  (IODIRA/B = 0xFF) with its pull-up off (GPPUA/B = 0x00), so it never drives
  a DUT pin. Nothing else is ever written to it.
* The expander refuses 0x20, 0x21 and 0x23: those drive the CD4066 stimulus
  switches on the 5 V side.
* Pin names, which pins are used and whether a pin is active-low are bench
  wiring facts in `/etc/rfc2217/dut_outputs.json` (installed disabled).

Timing: each change is stamped right after the read that saw it, so its time is
late by up to poll_ms + one bus read (about 5-6 ms at poll_ms 5), and a pulse
shorter than that can be missed. `time.time()` follows the Pi's clock, which
NTP may step; compare times from the same window, not across a clock step.

`pytest/host/test_dut_outputs.py` covers the pure parts with a fake bus and a
fake clock; only `Expander` touches the bus.
"""

import collections
import json
import math
import threading
import time

try:
    import smbus2  # type: ignore[import-not-found]
except ImportError:  # allows import on non-Pi machines
    smbus2 = None

# MCP23017 registers, IOCON.BANK = 0 (power-on default)
IODIRA, IODIRB = 0x00, 0x01
GPPUA, GPPUB = 0x0C, 0x0D
GPIOA = 0x12                    # GPIOA, GPIOB read together (sequential)
PINS = 16                       # 0-7 = GPA0-7, 8-15 = GPB0-7
MAX_CHANGES = 20000
NAME_MAX = 20
# 5 V side expanders that drive the CD4066 switches (docs/fork-villa.md):
# reconfiguring one of them as inputs would leave stimulus switches floating.
RESERVED_ADDRESSES = (0x20, 0x21, 0x23)


class OutputsConfigError(ValueError):
    pass


def parse_config(data):
    """Validate dut_outputs.json. Returns a dict, or None when disabled."""
    if not isinstance(data, dict) or not data.get("enabled"):
        return None
    bus = data.get("bus", 1)
    address = data.get("address", 0x22)
    poll_ms = data.get("poll_ms", 5)
    if isinstance(bus, bool) or not isinstance(bus, int) or bus < 0:
        raise OutputsConfigError("bus must be a non-negative integer")
    if isinstance(address, bool) or not isinstance(address, int) or not 0x20 <= address <= 0x27:
        raise OutputsConfigError("address must be 0x20-0x27 (MCP23017)")
    if address in RESERVED_ADDRESSES:
        raise OutputsConfigError(f"address 0x{address:02x} drives the CD4066 stimulus switches")
    if isinstance(poll_ms, bool) or not isinstance(poll_ms, int) or not 1 <= poll_ms <= 100:
        raise OutputsConfigError("poll_ms must be an integer 1-100")
    outputs = {}
    pins = set()
    for item in data.get("outputs") or []:
        if not isinstance(item, dict):
            raise OutputsConfigError("each output must be an object")
        name, pin = item.get("name"), item.get("pin")
        if not isinstance(name, str) or not name or len(name) > NAME_MAX \
                or not all(c.isalnum() or c == "_" for c in name):
            raise OutputsConfigError(f"output name must be 1-{NAME_MAX} letters, digits or _")
        if isinstance(pin, bool) or pin not in range(PINS):
            raise OutputsConfigError(f"output {name}: pin must be 0-{PINS - 1}")
        if name in outputs:
            raise OutputsConfigError(f"output {name} configured twice")
        if pin in pins:
            raise OutputsConfigError(f"pin {pin} used twice")
        active_low = item.get("active_low", False)
        if not isinstance(active_low, bool):
            raise OutputsConfigError(f"output {name}: active_low must be true or false")
        outputs[name] = {"pin": pin, "active_low": active_low}
        pins.add(pin)
    if not outputs:
        raise OutputsConfigError("no output configured")
    return {"bus": bus, "address": address, "poll_ms": poll_ms, "outputs": outputs}


def load_config(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as e:
        raise OutputsConfigError(f"cannot read {path}: {e}") from e
    return parse_config(data)


def levels(word, config):
    """{name: 0/1} from the 16-bit port word (GPA in the low byte), active-low applied."""
    out = {}
    for name, o in config["outputs"].items():
        bit = (word >> o["pin"]) & 1
        out[name] = bit ^ 1 if o["active_low"] else bit
    return out


def changes(prev_word, word, t, config):
    """[(t, name, value)] for every named output that differs, in config order."""
    if prev_word is None:
        return []
    before, after = levels(prev_word, config), levels(word, config)
    return [(t, n, after[n]) for n in config["outputs"] if after[n] != before[n]]


def parse_window(qs):
    """`since`/`until` (epoch seconds, from parse_qs) → (since, until). ValueError → 400."""
    def one(key, default):
        vals = qs.get(key)
        if not vals:
            return default
        try:
            v = float(vals[0])
        except ValueError:
            raise ValueError(f"{key} must be a number (epoch seconds)") from None
        if not math.isfinite(v):
            raise ValueError(f"{key} must be finite")
        return v
    since, until = one("since", 0.0), one("until", math.inf)
    if until < since:
        raise ValueError("until must be >= since")
    return since, until


def api_get(path, query, recorder):
    """The two GET routes, for the portal: (http_status, body)."""
    if recorder is None:
        return 501, {"ok": False, "error": "bench-salidas-dut not available"}
    if path.endswith("/state"):
        return 200, {"ok": True, **recorder.state()}
    try:
        since, until = parse_window(query)
    except ValueError as e:
        return 400, {"ok": False, "error": str(e)}
    return 200, {"ok": True, **recorder.window(since, until)}


class Expander:
    """The MCP23017 on the bus: inputs only."""

    def __init__(self, config, bus_factory=None):
        self.config = config
        if bus_factory is None:
            if smbus2 is None:
                raise OutputsConfigError("smbus2 not installed")
            bus_factory = smbus2.SMBus
        self._bus = bus_factory(config["bus"])

    def close(self):
        close = getattr(self._bus, "close", None)
        if close:
            close()

    def setup_inputs(self):
        a = self.config["address"]
        self._bus.write_i2c_block_data(a, IODIRA, [0xFF, 0xFF])   # IODIRA, IODIRB: all inputs
        self._bus.write_i2c_block_data(a, GPPUA, [0x00, 0x00])    # GPPUA, GPPUB: no pull-ups

    def read_word(self):
        lo, hi = self._bus.read_i2c_block_data(self.config["address"], GPIOA, 2)
        return lo | (hi << 8)


class Recorder:
    """Polls the expander and keeps the last MAX_CHANGES changes."""

    def __init__(self, config, expander, clock=time.time):
        self.config = config
        self._exp = expander
        self._clock = clock
        self._lock = threading.Lock()
        self._changes = collections.deque(maxlen=MAX_CHANGES)
        self._word = None
        self._t_word = None
        self.errors = 0
        self.dropped = 0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        try:
            self._exp.setup_inputs()
        except Exception:
            self._exp.close()
            raise
        self.poll_once()                       # first reading: the baseline, not a change
        self._thread = threading.Thread(target=self._run, name="dut-outputs", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        period = self.config["poll_ms"] / 1000.0
        while not self._stop.wait(period):
            self.poll_once()

    def poll_once(self):
        try:
            word = self._exp.read_word()
        except Exception:
            with self._lock:
                self.errors += 1
            return
        t = self._clock()
        with self._lock:
            new = changes(self._word, word, t, self.config)
            if len(self._changes) + len(new) > MAX_CHANGES:
                self.dropped += len(self._changes) + len(new) - MAX_CHANGES
            self._changes.extend(new)
            self._word, self._t_word = word, t

    def state(self):
        with self._lock:
            word, t = self._word, self._t_word
            errors, dropped = self.errors, self.dropped
        return {"t": t, "outputs": levels(word, self.config) if word is not None else None,
                "errors": errors, "dropped": dropped,
                "address": self.config["address"], "poll_ms": self.config["poll_ms"]}

    def window(self, since, until):
        with self._lock:
            sel = [c for c in self._changes if since <= c[0] <= until]
            dropped = self.dropped
            oldest = self._changes[0][0] if self._changes else None
        return {"changes": [{"t": t, "output": n, "value": v} for t, n, v in sel],
                "dropped": dropped, "oldest": oldest}
