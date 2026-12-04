"""villa-3 (CR-TB-16, CR-TB-17, CR-TB-18, CR-TB-27): stimulus switches — CD4066 analog switches
driven by MCP23017 outputs on the 5 V side of the bench's I²C bus 1.

`bench-lazos-fuga` (CR-TB-16): put each supervised leak loop of the DUT in
`seca`, `mojada`, `abierta` or `corto`.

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

API: `GET /api/stim/loops`, `POST /api/stim/loop {"loop": 1-8, "state": ...}`.

`bench-finales-valvula` (CR-TB-17): with the real valve, each limit switch
(`abierta`, `cerrada`) has two switches (0x23 on the CR-TB-17 bench):

    cut     in series with the real limit contact   off -> the limit never arrives
    force   across the node's limit input           on  -> the limit is active

    state     cut  force
    real       on   off     the node sees the real contact (follows the motor)
    activo     on   on      forced active
    cortado    off  off     cut: never arrives

API: `GET /api/stim/limits`, `POST /api/stim/limit {"limit": "abierta"|"cerrada",
"state": "real"|"activo"|"cortado"}`.

`bench-entradas-digitales` (CR-TB-18): one switch per digital input of the DUT
(`flotador`, `red`, `boton`; 0x23 on the CR-TB-18 bench), across the input's
contact: `cerrado` (switch on) or `abierto` (off). What `cerrado` means for the
node (water / no water, mains present / absent) is wiring: each input's
`reset` in the config is its idle state.

API: `GET /api/stim/inputs`, `POST /api/stim/input {"input": ..., "state":
"cerrado"|"abierto"}`, `POST /api/stim/pulse {"input": ..., "ms": 10-60000}`
(the opposite of the input's idle state for `ms`, then back to idle; one pulse
at a time per input, 409 while one runs; setting the input ends its pulse).

`bench-pulsos-medidor` (CR-TB-27): a fourth input, `medidor` (idle `abierto`),
across the DUT's meter input (GPIO18 to GND). `POST /api/stim/meter {"count",
"close_ms", "period_ms", "bounces", "bounce_ms"}` runs a train of closures in a
thread (edges at absolute deadlines; each edge's error measured and reported);
`GET /api/stim/meter`, `POST /api/stim/meter/stop`. See docs/fork-villa.md.

`POST /api/stim/reset`: every loop back to `reset_state`, every limit to `real`,
every input to its `reset` (a running pulse ends there too).

Safety:
* Only the pins named in `/etc/rfc2217/stim.json` (installed disabled) are ever
  made outputs; every other pin of the expander stays an input.
* 0x22 is refused: it is the DUT-outputs expander (bench-salidas-dut), inputs only.
* A loop's (or a limit's) switches must sit on one expander: its new state is
  written in one OLAT transfer, so it never passes through another state.
* At portal start-up and on reset every loop goes to `reset_state` (`seca`,
  the node's normal state) and every limit to `real`. The output latch is written before the direction
  register, so no pin is ever driven with a stale level.
* After a power cut the MCP23017 pins are inputs until the portal starts: the
  CD4066 control lines need 10 kΩ pull-downs on the board (all switches off = every
  loop `abierta`, every limit `cortado`). If the portal stops or crashes, the
  expanders keep driving their last state; the way back turns them off.
* The shadow of each latch follows only acknowledged writes; a write whose ACK
  was lost may have reached the expander anyway (status could then be stale).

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
LIMITS = ("abierta", "cerrada")
LIMIT_STATES = {                # (cut, force)
    "real": (1, 0),
    "activo": (1, 1),
    "cortado": (0, 0),
}
LIMIT_ROLES = ("cut", "force")
LIMIT_RESET = "real"
INPUTS = ("flotador", "red", "boton", "medidor")
INPUT_STATES = {"cerrado": (1,), "abierto": (0,)}
PULSE_MS = (10, 60000)
# bench-pulsos-medidor (CR-TB-27): trains of dry-contact closures on the "medidor" input
METER_INPUT = "medidor"
METER_LIMITS = {"count": (1, 1000), "close_ms": (3, 1000), "period_ms": (4, 60000),
                "bounces": (0, 5), "bounce_ms": (0, 5)}
METER_BOUNCE_MS = (2, 5)        # when bounces > 0
METER_MAX_S = 3600              # longest train
METER_TOLERANCE_MS = 2.0        # an edge written later than this is counted in "late"
METER_SPIN_S = 0.002            # sleep until this close to an edge, then spin
RESERVED_ADDRESSES = (0x22,)    # bench-salidas-dut: inputs only, never driven
# kind -> (config key, id field, roles, states, capability)
KINDS = {
    "loop": ("loops", "loop", ROLES, LOOP_STATES, "bench-lazos-fuga"),
    "limit": ("limits", "limit", LIMIT_ROLES, LIMIT_STATES, "bench-finales-valvula"),
    "input": ("inputs", "input", ("contact",), INPUT_STATES, "bench-entradas-digitales"),
}
NAMES = {"limit": LIMITS, "input": INPUTS}


class StimConfigError(ValueError):
    pass


def _int(value, what, lo, hi):
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise StimConfigError(f"{what} must be an integer {lo}-{hi}")
    return value


def _channel_id(kind, value):
    if kind == "loop":
        return _int(value, "loop", LOOPS.start, LOOPS.stop - 1)
    if not isinstance(value, str) or value not in NAMES[kind]:
        raise StimConfigError(f"{kind} must be one of {list(NAMES[kind])}")
    return value


def parse_config(data):
    """Validate stim.json. Returns a dict, or None when disabled."""
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    bus = data.get("bus", 1)
    if isinstance(bus, bool) or not isinstance(bus, int) or bus < 0:
        raise StimConfigError("bus must be a non-negative integer")
    reset_state = data.get("reset_state", "seca")
    if not isinstance(reset_state, str) or reset_state not in LOOP_STATES:
        raise StimConfigError(f"reset_state must be one of {sorted(LOOP_STATES)}")
    out = {"bus": bus, "reset_state": reset_state}
    used = set()
    for kind, (key, field, roles, _, _) in KINDS.items():
        items = data.get(key) or []
        if not isinstance(items, list):
            raise StimConfigError(f"{key} must be a list")
        chans = {}
        for item in items:
            if not isinstance(item, dict):
                raise StimConfigError(f"each {kind} must be an object")
            n = _channel_id(kind, item.get(field))
            if n in chans:
                raise StimConfigError(f"{kind} {n} configured twice")
            addr = _int(item.get("address"), f"{kind} {n} address", 0x20, 0x27)
            if addr in RESERVED_ADDRESSES:
                raise StimConfigError(f"{kind} {n}: address 0x{addr:02x} is the DUT-outputs expander")
            pins = {}
            for role in roles:
                pin = _int(item.get(role), f"{kind} {n} {role} pin", 0, PINS - 1)
                if (addr, pin) in used:
                    raise StimConfigError(f"{kind} {n}: pin {pin} at 0x{addr:02x} used twice")
                used.add((addr, pin))
                pins[role] = pin
            chans[n] = {"address": addr, **pins}
            if kind == "input":
                reset = item.get("reset", "abierto")
                if not isinstance(reset, str) or reset not in INPUT_STATES:
                    raise StimConfigError(f"input {n}: reset must be one of {sorted(INPUT_STATES)}")
                chans[n]["reset"] = reset
                if n == METER_INPUT and reset != "abierto":
                    raise StimConfigError("input medidor: reset must be abierto (the meter's contact is open at rest)")
        out[key] = chans
    if not any(out[KINDS[k][0]] for k in KINDS):
        raise StimConfigError("no loop, limit or input configured")
    return out


def load_config(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as e:
        raise StimConfigError(f"cannot read {path}: {e}") from e
    return parse_config(data)


def capabilities(config):
    """The capabilities this config provides (a kind with no channel: none)."""
    caps = [KINDS[k][4] for k in KINDS if config[KINDS[k][0]]]
    if METER_INPUT in config["inputs"]:
        caps.append("bench-pulsos-medidor")
    return caps


def _channels(config):
    """[(kind, id)] of every configured channel."""
    return [(k, n) for k in KINDS for n in config[KINDS[k][0]]]


def _reset_state(config, kind, n):
    if kind == "loop":
        return config["reset_state"]
    if kind == "limit":
        return LIMIT_RESET
    return config["inputs"][n]["reset"]


def output_masks(config):
    """{address: 16-bit mask of the pins this config drives}."""
    masks = {}
    for kind, n in _channels(config):
        key, _, roles, _, _ = KINDS[kind]
        ch = config[key][n]
        for role in roles:
            masks[ch["address"]] = masks.get(ch["address"], 0) | (1 << ch[role])
    return masks


def channel_bits(config, kind, n, state):
    """(address, mask, value) for one channel in one state."""
    key, _, roles, states, _ = KINDS[kind]
    ch = config[key][n]
    mask = value = 0
    for role, on in zip(roles, states[state]):
        mask |= 1 << ch[role]
        value |= on << ch[role]
    return ch["address"], mask, value


def loop_bits(config, loop, state):
    return channel_bits(config, "loop", loop, state)


def parse_request(kind, body, config):
    """`{"loop"|"limit": id, "state": s}` -> (id, state). ValueError -> 400."""
    key, field, _, states, _ = KINDS[kind]
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    n = body.get(field)
    valid = config[key]
    if isinstance(n, bool) or not isinstance(n, (int, str)) or n not in valid:
        raise ValueError(f"{field} must be one of {sorted(valid)}")
    state = body.get("state")
    if not isinstance(state, str) or state not in states:
        raise ValueError(f"state must be one of {sorted(states)}")
    return n, state


def parse_loop_request(body, config):
    return parse_request("loop", body, config)


def parse_meter_request(body, config):
    """`{"count", "close_ms", "period_ms", "bounces", "bounce_ms"}` -> dict. ValueError -> 400.
    Bounces sit inside `close_ms`: 2 × bounces × bounce_ms at each edge, leaving a steady close."""
    if METER_INPUT not in config["inputs"]:
        raise ValueError("input medidor not configured")
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    out = {}
    for key, (lo, hi) in METER_LIMITS.items():
        v = body.get(key, 0 if key in ("bounces", "bounce_ms") else None)
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            raise ValueError(f"{key} must be an integer {lo}-{hi}")
        out[key] = v
    if out["close_ms"] >= out["period_ms"]:
        raise ValueError("close_ms must be below period_ms (the contact must open between closures)")
    if out["bounces"]:
        lo, hi = METER_BOUNCE_MS
        if not lo <= out["bounce_ms"] <= hi:
            raise ValueError(f"bounce_ms must be {lo}-{hi} when bounces > 0")
        if 4 * out["bounces"] * out["bounce_ms"] >= out["close_ms"]:
            raise ValueError("bounces do not fit: 4 × bounces × bounce_ms must be below close_ms")
    if out["count"] * out["period_ms"] > METER_MAX_S * 1000:
        raise ValueError(f"train longer than {METER_MAX_S} s")
    return out


def meter_schedule(count, close_ms, period_ms, bounces=0, bounce_ms=0):
    """[(ms from the start, closed, end_of_closure)] for a train. Each closure starts at
    i × period_ms; with bounces, each edge is followed (start) or preceded (end) by
    `bounces` openings of `bounce_ms`, each then closed for `bounce_ms`, inside close_ms."""
    ev = []
    b = bounce_ms if bounces else 0
    for i in range(count):
        t = i * period_ms
        ev.append((t, True, False))
        for k in range(bounces):                       # leading bounces: open, close
            ev.append((t + (2 * k + 1) * b, False, False))
            ev.append((t + (2 * k + 2) * b, True, False))
        e = t + close_ms - 2 * bounces * b
        for k in range(bounces):                       # trailing bounces: open, close
            ev.append((e + 2 * k * b, False, False))
            ev.append((e + (2 * k + 1) * b, True, False))
        ev.append((t + close_ms, False, True))
    return ev


class Switches:
    """The 5 V expanders, with a shadow of each output latch."""

    def __init__(self, config, bus_factory=None):
        self.config = config
        self._lock = threading.Lock()
        self._masks = output_masks(config)
        self._olat = {a: 0 for a in self._masks}
        self.states = {c: None for c in _channels(config)}
        self._pulses = {}               # input -> generation of the running pulse
        self.meter = {"running": False, "count": 0, "sent": 0, "max_error_ms": 0.0,
                      "late": 0, "errors": 0}
        self._meter_gen = 0
        self.pulse_errors = 0           # pulse ends the expander did not acknowledge
        self._gen = 0
        if bus_factory is None:
            if smbus2 is None:
                raise StimConfigError("smbus2 not installed")
            bus_factory = smbus2.SMBus
        self._bus = bus_factory(config["bus"])

    def close(self):
        close = getattr(self._bus, "close", None)
        if close:
            close()

    def _write_olat(self, addr, word):
        self._bus.write_i2c_block_data(addr, OLATA, [word & 0xFF, word >> 8])

    def _plan(self, targets):
        """{address: new latch word} with each (kind, id, state) applied; nothing written."""
        new = dict(self._olat)
        for kind, n, state in targets:
            addr, mask, value = channel_bits(self.config, kind, n, state)
            new[addr] = (new[addr] & ~mask) | value
        return new

    def _reset_targets(self):
        return [(k, n, _reset_state(self.config, k, n)) for k, n in _channels(self.config)]

    def _commit(self, addr, word):
        """Write one expander's latch; the shadow and the states follow only
        what the expander acknowledged."""
        self._write_olat(addr, word)
        self._olat[addr] = word
        for kind, n in self.states:
            if self.config[KINDS[kind][0]][n]["address"] == addr:
                self.states[(kind, n)] = self._decode(kind, n)

    def _decode(self, kind, n):
        key, _, roles, states, _ = KINDS[kind]
        ch = self.config[key][n]
        bits = tuple((self._olat[ch["address"]] >> ch[r]) & 1 for r in roles)
        for name, b in states.items():
            if b == bits:
                return name
        return None

    def start(self):
        """Latch the reset states, then make only the configured pins outputs.
        On any failure the expanders already touched go back to all-off inputs."""
        with self._lock:
            new = self._plan(self._reset_targets())
            touched = []
            try:
                for addr, mask in self._masks.items():
                    touched.append(addr)
                    self._write_olat(addr, new[addr])
                    iodir = ~mask & 0xFFFF            # 1 = input
                    self._bus.write_i2c_block_data(addr, IODIRA, [iodir & 0xFF, iodir >> 8])
            except Exception:
                for addr in touched:
                    _off(self._bus, addr)
                self.close()
                raise
            self._olat = new
            for kind, n, state in self._reset_targets():
                self.states[(kind, n)] = state

    def set(self, kind, n, state):
        """One OLAT write; returns the channel's previous state. Setting an input
        ends a pulse running on it (its timer then writes nothing)."""
        with self._lock:
            before = self.states[(kind, n)]
            if kind == "input":
                self._pulses.pop(n, None)
                if n == METER_INPUT:
                    self._end_meter()
            addr = self.config[KINDS[kind][0]][n]["address"]
            self._commit(addr, self._plan([(kind, n, state)])[addr])
            return before

    def set_loop(self, loop, state):
        return self.set("loop", loop, state)

    def reset(self):
        """Every channel to its reset state: one OLAT transfer per expander."""
        with self._lock:
            self._pulses.clear()
            self._end_meter()
            new = self._plan(self._reset_targets())
            for addr in self._masks:
                self._commit(addr, new[addr])

    def pulse(self, n, ms, timer=threading.Timer):
        """Input `n` to the opposite of its idle state now, back to idle after `ms`
        (button: a press; mains with idle `cerrado`: a timed cut). Returns the
        pulse state, or None (nothing written) while a pulse already runs on it."""
        with self._lock:
            if n in self._pulses or (n == METER_INPUT and self.meter["running"]):
                return None
            idle = self.config["inputs"][n]["reset"]
            state = "abierto" if idle == "cerrado" else "cerrado"
            addr = self.config["inputs"][n]["address"]
            self._commit(addr, self._plan([("input", n, state)])[addr])
            self._gen += 1
            gen = self._pulses[n] = self._gen
            try:
                t = timer(ms / 1000.0, self._end_pulse, (n, gen))
                t.daemon = True
                t.start()
            except Exception:
                del self._pulses[n]          # no timer: back to idle now, not stuck in 409
                self._commit(addr, self._plan([("input", n, idle)])[addr])
                raise
        return state

    def _end_pulse(self, n, gen):
        with self._lock:
            if self._pulses.get(n) != gen:          # reset (or a later pulse) took over
                return
            del self._pulses[n]
            addr = self.config["inputs"][n]["address"]
            try:
                self._commit(addr, self._plan([("input", n, self.config["inputs"][n]["reset"])])[addr])
            except Exception:
                self.pulse_errors += 1

    def _end_meter(self):
        """Under the lock: the running train (if any) writes nothing more."""
        self._meter_gen += 1
        self.meter["running"] = False

    def meter_start(self, req, clock=None, sleep=None, thread=threading.Thread):
        """Start a train (parse_meter_request's dict). Returns its duration in s,
        or None (nothing written) while a train or a pulse runs on the meter input."""
        import time
        clock = clock or time.monotonic
        sleep = sleep or time.sleep
        events = meter_schedule(**req)
        with self._lock:
            if self.meter["running"] or METER_INPUT in self._pulses:
                return None
            self._meter_gen += 1
            gen = self._meter_gen
            self.meter = {"running": True, "count": req["count"], "sent": 0, "max_error_ms": 0.0,
                          "late": 0, "errors": 0}
        t = thread(target=self._run_meter, args=(gen, events, clock, sleep), daemon=True)
        try:
            t.start()
        except Exception:
            with self._lock:
                if self._meter_gen == gen:
                    self.meter["running"] = False
            raise
        return req["count"] * req["period_ms"] / 1000.0

    def _run_meter(self, gen, events, clock, sleep):
        """Each edge at an absolute deadline from the start (no drift): sleep until
        METER_SPIN_S before it, then spin. The error of each edge is measured after
        its write is acknowledged; a failed write stops the train, contact open."""
        addr = self.config["inputs"][METER_INPUT]["address"]
        t0 = clock()
        for at_ms, closed, end in events:
            deadline = t0 + at_ms / 1000.0
            while True:
                left = deadline - clock()
                if left <= 0:
                    break
                sleep(left - METER_SPIN_S if left > METER_SPIN_S else 0)
            with self._lock:
                if self._meter_gen != gen:
                    return
                state = "cerrado" if closed else "abierto"
                try:
                    self._commit(addr, self._plan([("input", METER_INPUT, state)])[addr])
                except Exception:
                    self.meter["errors"] += 1
                    self.meter["running"] = False
                    try:
                        self._commit(addr, self._plan([("input", METER_INPUT, "abierto")])[addr])
                    except Exception:
                        pass
                    return
                err = (clock() - deadline) * 1000.0
                m = self.meter
                m["max_error_ms"] = round(max(m["max_error_ms"], err), 3)
                if err > METER_TOLERANCE_MS:
                    m["late"] += 1
                if end:
                    m["sent"] += 1
        with self._lock:
            if self._meter_gen == gen:
                self.meter["running"] = False

    def meter_stop(self):
        """End the train now, contact open."""
        with self._lock:
            self._end_meter()
            addr = self.config["inputs"][METER_INPUT]["address"]
            self._commit(addr, self._plan([("input", METER_INPUT, "abierto")])[addr])

    def meter_status(self):
        with self._lock:
            return dict(self.meter, tolerance_ms=METER_TOLERANCE_MS)

    def status(self):
        with self._lock:
            states = dict(self.states)
            pulsing = sorted(self._pulses)
            pulse_errors = self.pulse_errors
        out = {"bus": self.config["bus"], "reset_state": self.config["reset_state"],
               "limit_reset": LIMIT_RESET, "pulsing": pulsing, "pulse_errors": pulse_errors}
        for kind, (key, field, _, _, _) in KINDS.items():
            out[key] = [{field: n, "address": self.config[key][n]["address"], "state": states[(kind, n)]}
                        for n in sorted(self.config[key])]
        return out


ROUTES = {"/api/stim/loops": "loop", "/api/stim/limits": "limit", "/api/stim/inputs": "input",
          "/api/stim/meter": "input"}
SET_ROUTES = {"/api/stim/loop": "loop", "/api/stim/limit": "limit", "/api/stim/input": "input",
              "/api/stim/pulse": "input", "/api/stim/meter": "input", "/api/stim/meter/stop": "input"}
METER_ROUTES = ("/api/stim/meter", "/api/stim/meter/stop")


def parse_pulse_request(body, config):
    """`{"input": name, "ms": n}` -> (name, ms). ValueError -> 400."""
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    n = body.get("input")
    if not isinstance(n, str) or n not in config["inputs"]:
        raise ValueError(f"input must be one of {sorted(config['inputs'])}")
    ms = body.get("ms")
    lo, hi = PULSE_MS
    if isinstance(ms, bool) or not isinstance(ms, int) or not lo <= ms <= hi:
        raise ValueError(f"ms must be an integer {lo}-{hi}")
    return n, ms


def api(method, path, read_body, switches):
    """The stimulus routes, for the portal: (http_status, response body, log line
    or None). `read_body()` returns the parsed JSON body (ValueError on bad JSON).
    A kind with no configured channel answers 501 (its capability is not reported)."""
    kind = ROUTES.get(path) if method == "GET" else SET_ROUTES.get(path) if method == "POST" else None
    if switches is None or (kind and not switches.config[KINDS[kind][0]]):
        cap = KINDS[kind][4] if kind else "stimulus switches"
        return 501, {"ok": False, "error": f"{cap} not available"}, None
    if path in METER_ROUTES and kind:
        return _meter_api(method, path, read_body, switches)
    if method == "GET" and kind:
        return 200, {"ok": True, **switches.status()}, None
    if method == "POST" and path == "/api/stim/pulse":
        try:
            n, ms = parse_pulse_request(read_body(), switches.config)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}, f"stimulus pulse refused: {e}"
        try:
            state = switches.pulse(n, ms)
        except Exception as e:
            return 502, {"ok": False, "error": f"pulse failed: {e}", **switches.status()}, \
                f"stimulus pulse {n} {ms} ms failed: {e}"
        if state is None:
            return 409, {"ok": False, "error": f"a pulse is already running on {n}", **switches.status()}, \
                f"stimulus pulse {n} refused: one already running"
        return 200, {"ok": True, **switches.status()}, f"stimulus pulse {n}: {state} for {ms} ms"
    if method == "POST" and kind:
        try:
            n, state = parse_request(kind, read_body(), switches.config)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}, f"stimulus {kind} refused: {e}"
        what = f"{kind} {n} -> {state}"
        action = lambda: f"{kind} {n}: {switches.set(kind, n, state)} -> {state}"   # noqa: E731
    elif method == "POST" and path == "/api/stim/reset":
        what = "reset"
        action = lambda: (switches.reset(), "reset: every channel to its idle state")[1]  # noqa: E731
    else:
        return 404, {"ok": False, "error": "not found"}, None
    try:
        line = action()
    except Exception as e:
        return 502, {"ok": False, "error": f"switch write failed: {e}", **switches.status()}, \
            f"stimulus {what} failed: {e}"
    return 200, {"ok": True, **switches.status()}, f"stimulus {line}"


def _meter_api(method, path, read_body, switches):
    if METER_INPUT not in switches.config["inputs"]:
        return 501, {"ok": False, "error": "bench-pulsos-medidor not available"}, None
    if method == "GET":
        return 200, {"ok": True, **switches.meter_status()}, None
    if path == "/api/stim/meter/stop":
        try:
            switches.meter_stop()
        except Exception as e:
            return 502, {"ok": False, "error": f"switch write failed: {e}", **switches.meter_status()}, \
                f"meter train stop failed: {e}"
        return 200, {"ok": True, **switches.meter_status()}, "meter train stopped, contact open"
    try:
        req = parse_meter_request(read_body(), switches.config)
    except ValueError as e:
        return 400, {"ok": False, "error": str(e)}, f"meter train refused: {e}"
    try:
        duration = switches.meter_start(req)
    except Exception as e:
        return 502, {"ok": False, "error": f"meter train failed to start: {e}", **switches.meter_status()}, \
            f"meter train failed to start: {e}"
    if duration is None:
        return 409, {"ok": False, "error": "a train or a pulse is already running on medidor",
                     **switches.meter_status()}, "meter train refused: one already running"
    return 200, {"ok": True, "duration_s": duration, **switches.meter_status()}, \
        (f"meter train: {req['count']} × {req['close_ms']}/{req['period_ms']} ms, "
         f"{req['bounces']} × {req['bounce_ms']} ms bounces")


def _off(bus, addr):
    """Best effort: latch low, then every pin an input."""
    for reg in (OLATA, IODIRA):
        try:
            bus.write_i2c_block_data(addr, reg, [0, 0] if reg == OLATA else [0xFF, 0xFF])
        except Exception:
            pass


def all_off(config, bus_factory=None):
    """Way back: every configured pin low and back to input (loops abierta, limits cortado, inputs abierto).
    Every expander is tried even if one does not answer; returns the ones that failed."""
    sw = Switches(config, bus_factory)
    failed = []
    try:
        for addr in output_masks(config):
            try:
                sw._bus.write_i2c_block_data(addr, OLATA, [0, 0])
                sw._bus.write_i2c_block_data(addr, IODIRA, [0xFF, 0xFF])
            except Exception:
                failed.append(addr)
    finally:
        sw.close()
    return failed


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 3 or sys.argv[1] != "--off":
        sys.exit("usage: stim_switches.py --off <stim.json>")
    cfg = load_config(sys.argv[2])
    if cfg is None:
        print("stimulus switches not enabled: nothing to do")
    else:
        bad = all_off(cfg)
        if bad:
            sys.exit("stimulus switches: no answer from " + ", ".join(f"0x{a:02x}" for a in bad))
        print("stimulus switches: all off, pins back to inputs")
