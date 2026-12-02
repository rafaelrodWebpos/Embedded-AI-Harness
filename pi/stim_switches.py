"""villa-3 (CR-TB-16): `bench-lazos-fuga` — put each supervised leak loop of the
DUT in `seca`, `mojada`, `abierta` or `corto` with CD4066 analog switches.

Each loop has three switches, driven by MCP23017 outputs on the 5 V side of the
bench's I²C bus 1 (0x20 for loops 1-4, 0x21 for loops 5-8 on the CR-TB-16 bench):

    series  in series with the loop          off -> abierta
    wet     a resistor across the 10 kΩ EOL  on  -> mojada (4.3 kΩ ‖ 10 kΩ ≈ 3 kΩ)
    short   across the node's terminals      on  -> corto

    state     series  wet  short
    seca        on    off   off
    mojada      on    on    off
    abierta     off   off   off
    corto       on    off   on

API: `GET /api/stim/loops`, `POST /api/stim/loop {"loop": 1-8, "state": ...}`,
`POST /api/stim/reset` (every configured loop back to `reset_state`).

Safety:
* Only the pins named in `/etc/rfc2217/stim.json` (installed disabled) are ever
  made outputs; every other pin of the expander stays an input.
* 0x22 is refused: it is the DUT-outputs expander (bench-salidas-dut), inputs only.
* A loop's three switches must sit on one expander: its new state is written
  in one OLAT transfer, so the loop never passes through another state.
* At portal start-up and on reset every loop goes to `reset_state` (`seca`,
  the node's normal state). The output latch is written before the direction
  register, so no pin is ever driven with a stale level.
* Until the portal starts the MCP23017 pins are inputs: the CD4066 control
  lines need pull-downs on the board (all switches off = every loop `abierta`).

`pytest/host/test_stim_switches.py` covers the pure parts with a fake bus.
"""

import json
import threading

try:
    import smbus2  # type: ignore[import-not-found]
except ImportError:  # allows import on non-Pi machines
    smbus2 = None

# MCP23017 registers, IOCON.BANK = 0 (power-on default)
IODIRA = 0x00                   # IODIRA, IODIRB written together (sequential)
OLATA = 0x14                    # OLATA, OLATB written together (sequential)
PINS = 16
LOOPS = range(1, 9)
LOOP_STATES = {                 # (series, wet, short)
    "seca": (1, 0, 0),
    "mojada": (1, 1, 0),
    "abierta": (0, 0, 0),
    "corto": (1, 0, 1),
}
ROLES = ("series", "wet", "short")
RESERVED_ADDRESSES = (0x22,)    # bench-salidas-dut: inputs only, never driven


class StimConfigError(ValueError):
    pass


def _int(value, what, lo, hi):
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise StimConfigError(f"{what} must be an integer {lo}-{hi}")
    return value


def parse_config(data):
    """Validate stim.json. Returns a dict, or None when disabled."""
    if not isinstance(data, dict) or not data.get("enabled"):
        return None
    bus = data.get("bus", 1)
    if isinstance(bus, bool) or not isinstance(bus, int) or bus < 0:
        raise StimConfigError("bus must be a non-negative integer")
    reset_state = data.get("reset_state", "seca")
    if reset_state not in LOOP_STATES:
        raise StimConfigError(f"reset_state must be one of {sorted(LOOP_STATES)}")
    loops = {}
    used = set()
    for item in data.get("loops") or []:
        if not isinstance(item, dict):
            raise StimConfigError("each loop must be an object")
        n = _int(item.get("loop"), "loop", LOOPS.start, LOOPS.stop - 1)
        if n in loops:
            raise StimConfigError(f"loop {n} configured twice")
        addr = _int(item.get("address"), f"loop {n} address", 0x20, 0x27)
        if addr in RESERVED_ADDRESSES:
            raise StimConfigError(f"loop {n}: address 0x{addr:02x} is the DUT-outputs expander")
        pins = {}
        for role in ROLES:
            pin = _int(item.get(role), f"loop {n} {role} pin", 0, PINS - 1)
            if (addr, pin) in used:
                raise StimConfigError(f"loop {n}: pin {pin} at 0x{addr:02x} used twice")
            used.add((addr, pin))
            pins[role] = pin
        loops[n] = {"address": addr, **pins}
    if not loops:
        raise StimConfigError("no loop configured")
    return {"bus": bus, "reset_state": reset_state, "loops": loops}


def load_config(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as e:
        raise StimConfigError(f"cannot read {path}: {e}") from e
    return parse_config(data)


def output_masks(config):
    """{address: 16-bit mask of the pins this config drives}."""
    masks = {}
    for lp in config["loops"].values():
        for role in ROLES:
            masks[lp["address"]] = masks.get(lp["address"], 0) | (1 << lp[role])
    return masks


def loop_bits(config, loop, state):
    """(address, mask, value) for one loop in one state."""
    lp = config["loops"][loop]
    mask = value = 0
    for role, on in zip(ROLES, LOOP_STATES[state]):
        mask |= 1 << lp[role]
        value |= on << lp[role]
    return lp["address"], mask, value


def parse_loop_request(body, config):
    """`{"loop": n, "state": s}` -> (loop, state). ValueError -> 400."""
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    n = body.get("loop")
    if isinstance(n, bool) or not isinstance(n, int) or n not in config["loops"]:
        raise ValueError(f"loop must be one of {sorted(config['loops'])}")
    state = body.get("state")
    if state not in LOOP_STATES:
        raise ValueError(f"state must be one of {sorted(LOOP_STATES)}")
    return n, state


class Switches:
    """The 5 V expanders, with a shadow of each output latch."""

    def __init__(self, config, bus_factory=None):
        self.config = config
        self._lock = threading.Lock()
        self._masks = output_masks(config)
        self._olat = {a: 0 for a in self._masks}
        self.states = {n: None for n in config["loops"]}
        if bus_factory is None:
            if smbus2 is None:
                raise StimConfigError("smbus2 not installed")
            bus_factory = smbus2.SMBus
        self._bus = bus_factory(config["bus"])

    def close(self):
        close = getattr(self._bus, "close", None)
        if close:
            close()

    def _write_olat(self, addr):
        w = self._olat[addr]
        self._bus.write_i2c_block_data(addr, OLATA, [w & 0xFF, w >> 8])

    def _apply(self, loop, state):
        addr, mask, value = loop_bits(self.config, loop, state)
        self._olat[addr] = (self._olat[addr] & ~mask) | value
        self._write_olat(addr)
        self.states[loop] = state

    def start(self):
        """Latch the reset state, then make only the configured pins outputs."""
        with self._lock:
            try:
                for n in self.config["loops"]:
                    addr, mask, value = loop_bits(self.config, n, self.config["reset_state"])
                    self._olat[addr] = (self._olat[addr] & ~mask) | value
                for addr, mask in self._masks.items():
                    self._write_olat(addr)
                    iodir = ~mask & 0xFFFF            # 1 = input
                    self._bus.write_i2c_block_data(addr, IODIRA, [iodir & 0xFF, iodir >> 8])
            except Exception:
                self.close()
                raise
            for n in self.config["loops"]:
                self.states[n] = self.config["reset_state"]

    def set_loop(self, loop, state):
        with self._lock:
            self._apply(loop, state)

    def reset(self):
        """Every loop to reset_state: one OLAT transfer per expander."""
        with self._lock:
            for n in self.config["loops"]:
                addr, mask, value = loop_bits(self.config, n, self.config["reset_state"])
                self._olat[addr] = (self._olat[addr] & ~mask) | value
            for addr in self._masks:
                self._write_olat(addr)
            for n in self.config["loops"]:
                self.states[n] = self.config["reset_state"]

    def status(self):
        with self._lock:
            states = dict(self.states)
        return {"bus": self.config["bus"], "reset_state": self.config["reset_state"],
                "loops": [{"loop": n, "address": self.config["loops"][n]["address"], "state": s}
                          for n, s in sorted(states.items())]}


def api(method, path, read_body, switches):
    """The stimulus routes, for the portal: (http_status, response body).
    `read_body()` returns the parsed JSON body (ValueError on bad JSON)."""
    if switches is None:
        return 501, {"ok": False, "error": "bench-lazos-fuga not available"}
    if method == "GET" and path == "/api/stim/loops":
        return 200, {"ok": True, **switches.status()}
    if method == "POST" and path == "/api/stim/loop":
        try:
            n, state = parse_loop_request(read_body(), switches.config)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}
        action = lambda: switches.set_loop(n, state)   # noqa: E731
    elif method == "POST" and path == "/api/stim/reset":
        action = switches.reset
    else:
        return 404, {"ok": False, "error": "not found"}
    try:
        action()
    except Exception as e:
        return 502, {"ok": False, "error": f"switch write failed: {e}"}
    return 200, {"ok": True, **switches.status()}


def all_off(config, bus_factory=None):
    """Way back: every configured pin low and back to input (all loops abierta)."""
    sw = Switches(config, bus_factory)
    for addr in output_masks(config):
        sw._bus.write_i2c_block_data(addr, OLATA, [0, 0])
        sw._bus.write_i2c_block_data(addr, IODIRA, [0xFF, 0xFF])
    sw.close()


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 3 or sys.argv[1] != "--off":
        sys.exit("usage: stim_switches.py --off <stim.json>")
    cfg = load_config(sys.argv[2])
    if cfg is None:
        print("stimulus switches not enabled: nothing to do")
    else:
        all_off(cfg)
        print("stimulus switches: all off, pins back to inputs")
