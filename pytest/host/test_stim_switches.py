"""villa-3 (CR-TB-16…18, 27): bench-lazos-fuga pure logic — config, switch bits, start order, routes."""
import json
import pathlib
import types

import pytest

import stim_switches as st

EXAMPLE = pathlib.Path(__file__).resolve().parents[2] / "pi" / "config" / "stim.json"


def _loop(n, addr=0x20, base=0):
    return {"loop": n, "address": addr, "series": base, "wet": base + 1, "short": base + 2}


def _lim(name, addr=0x23, base=0):
    return {"limit": name, "address": addr, "cut": base, "force": base + 1}


def _cfg(**over):
    data = {"enabled": True, "bus": 1,
            "loops": [_loop(1, 0x20, 0), _loop(2, 0x20, 3), _loop(5, 0x21, 9)]}
    data.update(over)
    return st.parse_config(data)


class FakeBus:
    def __init__(self, fail_at=None):
        self.log = []
        self.fail_at = fail_at
        self.closed = False

    def write_i2c_block_data(self, addr, reg, data):
        if self.fail_at is not None and len(self.log) == self.fail_at:
            self.fail_at = None                                       # one NACK, then the bus answers
            raise OSError("nack")
        self.log.append((addr, reg, list(data)))

    def close(self):
        self.closed = True


def _word(data):
    return data[0] | data[1] << 8


def test_shipped_example_is_valid_and_disabled():
    data = json.loads(EXAMPLE.read_text())
    assert data["enabled"] is False
    cfg = st.parse_config({**data, "enabled": True})
    assert sorted(cfg["loops"]) == list(range(1, 9))
    assert cfg["reset_state"] == "seca"
    assert {lp["address"] for n, lp in cfg["loops"].items() if n <= 4} == {0x20}   # owner's map
    assert {lp["address"] for n, lp in cfg["loops"].items() if n > 4} == {0x21}
    assert st.output_masks(cfg) == {0x20: 0x0FFF, 0x21: 0x0FFF, 0x23: 0x00FF}      # 12 + 12 + 4 limits + 4 inputs
    assert sorted(cfg["limits"]) == ["abierta", "cerrada"]
    assert st.capabilities(cfg) == ["bench-lazos-fuga", "bench-finales-valvula", "bench-entradas-digitales",
                                     "bench-pulsos-medidor"]
    assert {n: i["reset"] for n, i in cfg["inputs"].items()} == {"flotador": "abierto", "red": "cerrado",
                                                                  "boton": "abierto", "medidor": "abierto"}


def test_disabled_or_absent_is_none(tmp_path):
    assert st.parse_config({"enabled": False}) is None
    assert st.load_config(tmp_path / "none.json") is None


@pytest.mark.parametrize("over", [
    {"bus": -1}, {"bus": True}, {"reset_state": "mojada!"},
    {"loops": []},
    {"loops": [_loop(0)]}, {"loops": [_loop(9)]}, {"loops": [{**_loop(1), "loop": True}]},
    {"loops": [_loop(1, 0x22)]},                                   # DUT-outputs expander: never driven
    {"loops": [_loop(1, 0x60)]},
    {"loops": [_loop(1, 0x20, 14)]},                               # short pin 16
    {"loops": [{**_loop(1), "wet": 0}]},                           # same pin twice in a loop
    {"loops": [_loop(1, 0x20, 0), _loop(2, 0x20, 2)]},             # pin shared between loops
    {"loops": [_loop(1), _loop(1, 0x21)]},                         # loop twice
    {"loops": [{**_loop(1), "short": None}]},
    {"reset_state": []}, {"loops": 5}, {"loops": {"1": _loop(1)}}, {"loops": [1]},
    {"limits": [_lim("medio")]}, {"limits": [{**_lim("abierta"), "limit": 1}]},
    {"limits": [_lim("abierta", 0x22)]},
    {"limits": [_lim("abierta"), _lim("abierta", 0x24)]},
    {"limits": [_lim("abierta", 0x20, 0)]},                        # pin of loop 1
    {"limits": [{**_lim("cerrada"), "force": None}]},
    {"loops": [], "limits": []},
    {"enabled": "true"},
])
def test_bad_config_refused(over):
    if over == {"enabled": "true"}:
        assert _cfg(**over) is None                                # only a real true enables it
        return
    with pytest.raises(st.StimConfigError):
        _cfg(**over)


def test_same_pin_on_other_expander_is_fine():
    cfg = _cfg(loops=[_loop(1, 0x20, 0), _loop(2, 0x21, 0)])
    assert st.output_masks(cfg) == {0x20: 0b111, 0x21: 0b111}


@pytest.mark.parametrize("state, bits", [
    ("seca", 0b001), ("mojada", 0b011), ("abierta", 0b000), ("corto", 0b101),
])
def test_loop_bits_truth_table(state, bits):
    cfg = _cfg()
    assert st.loop_bits(cfg, 2, state) == (0x20, 0b111 << 3, bits << 3)
    assert st.loop_bits(cfg, 5, state) == (0x21, 0b111 << 9, bits << 9)


def test_start_latches_reset_state_before_making_outputs():
    cfg = _cfg()
    bus = FakeBus()
    sw = st.Switches(cfg, bus_factory=lambda n: bus)
    sw.start()
    by_addr = {}
    for addr, reg, data in bus.log:
        by_addr.setdefault(addr, []).append((reg, _word(data)))
    # per expander: OLAT first (every loop seca), then IODIR with only the used pins as outputs
    assert by_addr[0x20] == [(st.OLATA, 0b001001), (st.IODIRA, 0xFFFF & ~0b111111)]
    assert by_addr[0x21] == [(st.OLATA, 0b001 << 9), (st.IODIRA, 0xFFFF & ~(0b111 << 9))]
    assert set(by_addr) == {0x20, 0x21}
    assert all(s["state"] == "seca" for s in sw.status()["loops"])


def test_start_failure_closes_bus_and_reports_nothing():
    cfg = _cfg()
    bus = FakeBus(fail_at=1)
    sw = st.Switches(cfg, bus_factory=lambda n: bus)
    with pytest.raises(OSError):
        sw.start()
    assert bus.closed
    assert all(s["state"] is None for s in sw.status()["loops"])


def test_set_loop_is_one_write_and_keeps_other_loops():
    cfg = _cfg()
    bus = FakeBus()
    sw = st.Switches(cfg, bus_factory=lambda n: bus)
    sw.start()
    n = len(bus.log)
    sw.set_loop(2, "mojada")
    assert bus.log[n:] == [(0x20, st.OLATA, [0b011001, 0])]       # loop 1 still seca, one transfer
    sw.set_loop(1, "corto")
    assert _word(bus.log[-1][2]) == 0b011101
    sw.set_loop(1, "abierta")
    assert _word(bus.log[-1][2]) == 0b011000
    assert [s["state"] for s in sw.status()["loops"]] == ["abierta", "mojada", "seca"]
    sw.reset()
    assert [(a, _word(d)) for a, _, d in bus.log[n + 3:]] == [(0x20, 0b001001), (0x21, 0b001 << 9)]   # one per expander


def test_api_routes():
    assert st.api("GET", "/api/stim/loops", None, None)[0] == 501
    cfg = _cfg()
    bus = FakeBus()
    sw = st.Switches(cfg, bus_factory=lambda n: bus)
    sw.start()
    code, body, line = st.api("POST", "/api/stim/loop", lambda: {"loop": 5, "state": "corto"}, sw)
    assert code == 200 and body["loops"][2]["state"] == "corto"
    assert line == "stimulus loop 5: seca -> corto"
    for bad in [{"loop": 3, "state": "seca"}, {"loop": True, "state": "seca"}, {"loop": 1, "state": "wet"},
                {"loop": "1", "state": "seca"}, None, [],
                {"loop": 1, "state": [1]}, {"loop": 1, "state": {}}, {"loop": [1], "state": "seca"}]:
        assert st.api("POST", "/api/stim/loop", lambda b=bad: b, sw)[0] == 400

    def bad_json():
        raise json.JSONDecodeError("x", "", 0)
    assert st.api("POST", "/api/stim/loop", bad_json, sw)[0] == 400
    assert st.api("GET", "/api/stim/loops", None, sw)[1]["loops"][2]["state"] == "corto"
    assert st.api("POST", "/api/stim/reset", None, sw)[1]["loops"][2]["state"] == "seca"
    assert st.api("GET", "/api/stim/other", None, sw)[0] == 404
    bus.fail_at = len(bus.log)
    code, body, line = st.api("POST", "/api/stim/reset", None, sw)
    assert code == 502 and not body["ok"] and line.startswith("stimulus reset failed")


def test_failed_write_leaves_shadow_and_states_on_hardware_truth():
    cfg = _cfg()
    bus = FakeBus()
    sw = st.Switches(cfg, bus_factory=lambda n: bus)
    sw.start()
    bus.fail_at = len(bus.log)
    with pytest.raises(OSError):
        sw.set_loop(1, "corto")
    bus.fail_at = None
    sw.set_loop(2, "mojada")
    assert _word(bus.log[-1][2]) == 0b011001                      # loop 1 still seca on the wire
    assert [s["state"] for s in sw.status()["loops"]] == ["seca", "mojada", "seca"]


def test_reset_failure_on_second_expander_reports_the_first():
    cfg = _cfg()
    bus = FakeBus()
    sw = st.Switches(cfg, bus_factory=lambda n: bus)
    sw.start()
    sw.set_loop(1, "corto")
    sw.set_loop(5, "abierta")
    bus.fail_at = len(bus.log) + 1                                # 0x20 answers, 0x21 does not
    with pytest.raises(OSError):
        sw.reset()
    assert [s["state"] for s in sw.status()["loops"]] == ["seca", "seca", "abierta"]


def test_start_failure_on_second_expander_turns_the_first_off():
    cfg = _cfg()
    bus = FakeBus(fail_at=2)                                      # 0x20 OLAT+IODIR ok, 0x21 OLAT fails
    sw = st.Switches(cfg, bus_factory=lambda n: bus)
    with pytest.raises(OSError):
        sw.start()
    assert bus.log[2:] == [(0x20, st.OLATA, [0, 0]), (0x20, st.IODIRA, [0xFF, 0xFF]),
                           (0x21, st.OLATA, [0, 0]), (0x21, st.IODIRA, [0xFF, 0xFF])]   # the failed one too
    assert bus.closed


def test_all_off_tries_every_expander():
    cfg = _cfg()
    bus = FakeBus(fail_at=0)
    assert st.all_off(cfg, bus_factory=lambda n: bus) == [0x20]
    assert bus.log == [(0x21, st.OLATA, [0, 0]), (0x21, st.IODIRA, [0xFF, 0xFF])]
    assert bus.closed


def test_all_off_drives_low_then_inputs():
    cfg = _cfg()
    bus = FakeBus()
    assert st.all_off(cfg, bus_factory=lambda n: bus) == []
    assert bus.log == [(0x20, st.OLATA, [0, 0]), (0x20, st.IODIRA, [0xFF, 0xFF]),
                       (0x21, st.OLATA, [0, 0]), (0x21, st.IODIRA, [0xFF, 0xFF])]
    assert bus.closed


def _lcfg(**over):
    return _cfg(limits=[_lim("abierta", 0x23, 0), _lim("cerrada", 0x23, 2)], **over)


@pytest.mark.parametrize("state, bits", [("real", 0b01), ("activo", 0b11), ("cortado", 0b00)])
def test_limit_bits_truth_table(state, bits):
    cfg = _lcfg()
    assert st.channel_bits(cfg, "limit", "cerrada", state) == (0x23, 0b11 << 2, bits << 2)


def test_limits_only_config_and_capabilities():
    cfg = _cfg(loops=[], limits=[_lim("abierta")])
    assert st.capabilities(cfg) == ["bench-finales-valvula"]
    assert st.capabilities(_cfg()) == ["bench-lazos-fuga"]
    sw = st.Switches(cfg, bus_factory=lambda n: FakeBus())
    sw.start()
    assert st.api("GET", "/api/stim/loops", None, sw)[0] == 501
    assert st.api("POST", "/api/stim/loop", lambda: {"loop": 1, "state": "seca"}, sw)[0] == 501
    assert st.api("GET", "/api/stim/limits", None, sw)[0] == 200


def test_start_latches_limits_real_with_loops_seca():
    cfg = _lcfg()
    bus = FakeBus()
    st.Switches(cfg, bus_factory=lambda n: bus).start()
    by_addr = {a: (_word(d0), _word(d1)) for (a, _, d0), (_, _, d1) in zip(bus.log[::2], bus.log[1::2])}
    assert by_addr[0x23] == (0b0101, 0xFFFF & ~0b1111)            # both limits real: cut on, force off
    assert by_addr[0x20] == (0b001001, 0xFFFF & ~0b111111)


def test_limit_routes_and_reset():
    cfg = _lcfg()
    bus = FakeBus()
    sw = st.Switches(cfg, bus_factory=lambda n: bus)
    sw.start()
    code, body, line = st.api("POST", "/api/stim/limit", lambda: {"limit": "abierta", "state": "activo"}, sw)
    assert code == 200 and line == "stimulus limit abierta: real -> activo"
    assert bus.log[-1] == (0x23, st.OLATA, [0b0111, 0])            # one write, cerrada untouched
    st.api("POST", "/api/stim/limit", lambda: {"limit": "cerrada", "state": "cortado"}, sw)
    assert _word(bus.log[-1][2]) == 0b0011
    lims = {x["limit"]: x["state"] for x in st.api("GET", "/api/stim/limits", None, sw)[1]["limits"]}
    assert lims == {"abierta": "activo", "cerrada": "cortado"}
    for bad in [{"limit": "medio", "state": "real"}, {"limit": "abierta", "state": "seca"},
                {"limit": 1, "state": "real"}, {"limit": ["abierta"], "state": "real"},
                {"loop": 1, "state": "real"}]:
        assert st.api("POST", "/api/stim/limit", lambda b=bad: b, sw)[0] == 400
    sw.set_loop(1, "corto")
    code, body, line = st.api("POST", "/api/stim/reset", None, sw)
    assert code == 200 and line == "stimulus reset: every channel to its idle state"
    assert {x["state"] for x in body["limits"]} == {"real"} and {x["state"] for x in body["loops"]} == {"seca"}


def test_all_off_includes_limit_expander():
    bus = FakeBus()
    assert st.all_off(_lcfg(), bus_factory=lambda n: bus) == []
    assert [a for a, reg, _ in bus.log if reg == st.IODIRA] == [0x20, 0x21, 0x23]


def _icfg(**over):
    return _cfg(loops=[], inputs=[{"input": "flotador", "address": 0x23, "contact": 4},
                                  {"input": "red", "address": 0x23, "contact": 5, "reset": "cerrado"},
                                  {"input": "boton", "address": 0x23, "contact": 6}], **over)


class FakeTimer:
    pending = []

    def __init__(self, delay, fn, args):
        self.delay, self.fn, self.args = delay, fn, args

    def start(self):
        FakeTimer.pending.append(self)

    @classmethod
    def fire(cls):
        t = cls.pending.pop(0)
        t.fn(*t.args)
        return t.delay


@pytest.mark.parametrize("over", [
    {"inputs": [{"input": "sirena", "address": 0x23, "contact": 4}]},
    {"inputs": [{"input": "boton", "address": 0x23, "contact": 4, "reset": "on"}]},
    {"inputs": [{"input": "boton", "address": 0x23, "contact": 4, "reset": 1}]},
    {"inputs": [{"input": "boton", "address": 0x22, "contact": 4}]},
    {"inputs": [{"input": "boton", "address": 0x23, "contact": 16}]},
    {"inputs": [{"input": "boton", "address": 0x20, "contact": 0}]},     # pin of loop 1
    {"inputs": {"boton": 4}},
])
def test_bad_input_config_refused(over):
    with pytest.raises(st.StimConfigError):
        _cfg(**over)


def test_inputs_start_at_their_reset_and_set():
    bus = FakeBus()
    sw = st.Switches(_icfg(), bus_factory=lambda n: bus)
    sw.start()
    assert bus.log == [(0x23, st.OLATA, [0b0100000, 0]), (0x23, st.IODIRA, [0xFF & ~0b1110000, 0xFF])]
    assert st.capabilities(sw.config) == ["bench-entradas-digitales"]
    code, body, line = st.api("POST", "/api/stim/input", lambda: {"input": "flotador", "state": "cerrado"}, sw)
    assert code == 200 and line == "stimulus input flotador: abierto -> cerrado"
    assert _word(bus.log[-1][2]) == 0b0110000
    ins = {x["input"]: x["state"] for x in body["inputs"]}
    assert ins == {"flotador": "cerrado", "red": "cerrado", "boton": "abierto"}
    for bad in [{"input": "sirena", "state": "cerrado"}, {"input": "red", "state": "seca"}, {"input": 1, "state": "abierto"}]:
        assert st.api("POST", "/api/stim/input", lambda b=bad: b, sw)[0] == 400


def test_pulse_closes_then_returns_to_idle():
    FakeTimer.pending = []
    bus = FakeBus()
    sw = st.Switches(_icfg(), bus_factory=lambda n: bus)
    sw.start()
    assert sw.pulse("boton", 3000, timer=FakeTimer) == "cerrado"
    assert _word(bus.log[-1][2]) == 0b1100000                       # boton closed, red still closed
    assert sw.status()["pulsing"] == ["boton"]
    assert sw.pulse("boton", 50, timer=FakeTimer) is None           # one at a time
    n = len(bus.log)
    assert FakeTimer.fire() == 3.0
    assert bus.log[n:] == [(0x23, st.OLATA, [0b0100000, 0])]       # back to idle, one write
    assert sw.status()["pulsing"] == [] and sw.status()["inputs"][0]["state"] == "abierto"


def test_reset_ends_a_running_pulse():
    FakeTimer.pending = []
    bus = FakeBus()
    sw = st.Switches(_icfg(), bus_factory=lambda n: bus)
    sw.start()
    sw.pulse("boton", 5000, timer=FakeTimer)
    sw.reset()
    n = len(bus.log)
    FakeTimer.fire()                                                # stale timer: nothing written
    assert len(bus.log) == n and sw.status()["pulsing"] == []
    assert sw.pulse("boton", 100, timer=FakeTimer) == "cerrado"


def test_stale_timer_does_not_end_a_newer_pulse():
    FakeTimer.pending = []
    bus = FakeBus()
    sw = st.Switches(_icfg(), bus_factory=lambda n: bus)
    sw.start()
    sw.pulse("boton", 100, timer=FakeTimer)
    sw.reset()
    sw.pulse("boton", 5000, timer=FakeTimer)
    n = len(bus.log)
    FakeTimer.fire()                                                # the old 100 ms timer
    assert len(bus.log) == n and sw.status()["pulsing"] == ["boton"]
    assert sw.status()["inputs"][0]["state"] == "cerrado"
    FakeTimer.fire()                                                # the new one ends it
    assert sw.status()["inputs"][0]["state"] == "abierto"


def test_set_ends_the_running_pulse():
    FakeTimer.pending = []
    bus = FakeBus()
    sw = st.Switches(_icfg(), bus_factory=lambda n: bus)
    sw.start()
    sw.pulse("boton", 5000, timer=FakeTimer)
    sw.set("input", "boton", "cerrado")
    assert sw.status()["pulsing"] == []
    n = len(bus.log)
    FakeTimer.fire()                                                # timer of the ended pulse
    assert len(bus.log) == n and sw.status()["inputs"][0]["state"] == "cerrado"
    assert sw.pulse("boton", 100, timer=FakeTimer) == "cerrado"     # not stuck in 409; always opposite of idle


def test_pulse_on_idle_closed_input_is_a_timed_cut():
    FakeTimer.pending = []
    bus = FakeBus()
    sw = st.Switches(_icfg(), bus_factory=lambda n: bus)
    sw.start()
    assert sw.pulse("red", 2000, timer=FakeTimer) == "abierto"
    assert _word(bus.log[-1][2]) == 0
    FakeTimer.fire()
    assert _word(bus.log[-1][2]) == 0b0100000 and sw.status()["inputs"][2]["state"] == "cerrado"


def test_pulse_timer_failure_goes_back_to_idle():
    class NoThread(FakeTimer):
        def start(self):
            raise RuntimeError("can't start new thread")
    bus = FakeBus()
    sw = st.Switches(_icfg(), bus_factory=lambda n: bus)
    sw.start()
    with pytest.raises(RuntimeError):
        sw.pulse("boton", 100, timer=NoThread)
    assert sw.status()["pulsing"] == [] and _word(bus.log[-1][2]) == 0b0100000


def test_pulse_end_failure_is_counted():
    FakeTimer.pending = []
    bus = FakeBus()
    sw = st.Switches(_icfg(), bus_factory=lambda n: bus)
    sw.start()
    sw.pulse("boton", 100, timer=FakeTimer)
    bus.fail_at = len(bus.log)
    FakeTimer.fire()
    st_ = sw.status()
    assert st_["pulse_errors"] == 1 and st_["inputs"][0]["state"] == "cerrado"   # boton: hardware truth


def test_pulse_route(monkeypatch):
    FakeTimer.pending = []
    bus = FakeBus()
    sw = st.Switches(_icfg(), bus_factory=lambda n: bus)
    sw.start()
    monkeypatch.setattr(sw, "pulse", lambda n, ms, _p=sw.pulse: _p(n, ms, timer=FakeTimer))
    code, body, line = st.api("POST", "/api/stim/pulse", lambda: {"input": "boton", "ms": 3000}, sw)
    assert code == 200 and line == "stimulus pulse boton: cerrado for 3000 ms" and body["pulsing"] == ["boton"]
    code, body, line = st.api("POST", "/api/stim/pulse", lambda: {"input": "boton", "ms": 3000}, sw)
    assert code == 409 and body["pulsing"] == ["boton"] and "refused" in line
    for bad in [{"input": "boton", "ms": 9}, {"input": "boton", "ms": 60001}, {"input": "boton", "ms": 1.5},
                {"input": "boton", "ms": True}, {"input": "sirena", "ms": 100}, {"input": ["boton"], "ms": 100}, None]:
        assert st.api("POST", "/api/stim/pulse", lambda b=bad: b, sw)[0] == 400
    bus.fail_at = len(bus.log)
    assert st.api("POST", "/api/stim/pulse", lambda: {"input": "flotador", "ms": 100}, sw)[0] == 502
    assert sw.status()["pulsing"] == ["boton"]                      # the failed one is not stuck
    assert st.api("POST", "/api/stim/pulse", lambda: {"input": "flotador", "ms": 100}, sw)[0] == 200
    assert st.api("POST", "/api/stim/pulse", lambda: {"input": "boton", "ms": 100}, None)[0] == 501


# --- bench-pulsos-medidor (CR-TB-27) ---

def _mcfg():
    return _cfg(loops=[], inputs=[{"input": "boton", "address": 0x23, "contact": 6},
                                  {"input": "medidor", "address": 0x23, "contact": 7}])


class FakeClock:
    """Time moves only when the train sleeps, and by `write_ms` per bus write."""
    def __init__(self, bus=None, write_ms=0.0):
        self.t = 100.0
        if bus is not None:
            orig = bus.write_i2c_block_data

            def write(addr, reg, data):
                self.t += write_ms / 1000.0
                orig(addr, reg, data)
            bus.write_i2c_block_data = write

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0.0001)


class NowThread:
    """Runs the target at start(), in the caller's thread."""
    def __init__(self, target, args, daemon):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def _meter_bits(bus):
    return [(_word(d) >> 7) & 1 for a, r, d in bus.log if r == st.OLATA]


def test_meter_schedule_with_bounces():
    ev = st.meter_schedule(count=2, close_ms=100, period_ms=200, bounces=2, bounce_ms=3)
    first = ev[:len(ev) // 2]
    assert first == [(0, True, False), (3, False, False), (6, True, False), (9, False, False),
                     (12, True, False), (88, False, False), (91, True, False), (94, False, False),
                     (97, True, False), (100, False, True)]
    assert [t - 200 for t, _, _ in ev[len(ev) // 2:]] == [t for t, _, _ in first]
    assert st.meter_schedule(1, 60, 120) == [(0, True, False), (60, False, True)]


@pytest.mark.parametrize("body", [
    {"count": 0, "close_ms": 60, "period_ms": 200},
    {"count": 1001, "close_ms": 60, "period_ms": 200},
    {"count": 1, "close_ms": 2, "period_ms": 200},          # below 3 ms
    {"count": 1, "close_ms": 200, "period_ms": 200},        # never opens
    {"count": 1, "close_ms": 60, "period_ms": 200, "bounces": 1, "bounce_ms": 1},
    {"count": 1, "close_ms": 60, "period_ms": 200, "bounces": 5, "bounce_ms": 3},   # 60 >= 60
    {"count": 1000, "close_ms": 60, "period_ms": 60000},    # > 1 h
    {"count": True, "close_ms": 60, "period_ms": 200},
    {"count": 1, "close_ms": 60.5, "period_ms": 200},
    {"count": 1, "close_ms": 60},
    [],
])
def test_meter_request_refused(body):
    with pytest.raises(ValueError):
        st.parse_meter_request(body, _mcfg())


def test_meter_needs_its_input_and_open_rest():
    assert "bench-pulsos-medidor" not in st.capabilities(_icfg())
    sw = st.Switches(_icfg(), bus_factory=lambda n: FakeBus())
    assert st.api("GET", "/api/stim/meter", None, sw)[0] == 501
    assert st.api("POST", "/api/stim/meter", lambda: {"count": 1, "close_ms": 60, "period_ms": 200}, sw)[0] == 501
    with pytest.raises(st.StimConfigError):
        _cfg(inputs=[{"input": "medidor", "address": 0x23, "contact": 7, "reset": "cerrado"}])


def test_meter_train_counts_and_ends_open():
    bus = FakeBus()
    sw = st.Switches(_mcfg(), bus_factory=lambda n: bus)
    sw.start()
    clock = FakeClock(bus, write_ms=0.3)
    req = st.parse_meter_request({"count": 3, "close_ms": 60, "period_ms": 120, "bounces": 1,
                                  "bounce_ms": 3}, sw.config)
    n0 = len(bus.log)
    assert sw.meter_start(req, clock=clock, sleep=clock.sleep, thread=NowThread) == pytest.approx(0.36)
    bits = [(_word(d) >> 7) & 1 for a, r, d in bus.log[n0:]]
    assert bits == [1, 0, 1, 0, 1, 0] * 3                    # 1 bounce at each edge, ends open
    assert all((_word(d) >> 6) & 1 == 0 for a, r, d in bus.log[n0:])   # boton untouched
    m = sw.meter_status()
    assert m["running"] is False and m["sent"] == 3 and m["late"] == 0 and m["errors"] == 0
    assert 0 < m["max_error_ms"] <= st.METER_TOLERANCE_MS     # measured after the write


def test_meter_late_edges_are_counted():
    bus = FakeBus()
    sw = st.Switches(_mcfg(), bus_factory=lambda n: bus)
    sw.start()
    clock = FakeClock(bus, write_ms=5.0)                      # a slow bus: every edge 5 ms late
    req = st.parse_meter_request({"count": 2, "close_ms": 60, "period_ms": 200}, sw.config)
    sw.meter_start(req, clock=clock, sleep=clock.sleep, thread=NowThread)
    m = sw.meter_status()
    assert m["sent"] == 2 and m["late"] == 4 and m["max_error_ms"] >= 5.0


def test_meter_write_failure_stops_the_train_open():
    bus = FakeBus()
    sw = st.Switches(_mcfg(), bus_factory=lambda n: bus)
    sw.start()
    bus.fail_at = len(bus.log) + 1                            # the first opening is lost
    clock = FakeClock()
    req = st.parse_meter_request({"count": 5, "close_ms": 60, "period_ms": 200}, sw.config)
    sw.meter_start(req, clock=clock, sleep=clock.sleep, thread=NowThread)
    m = sw.meter_status()
    assert m["errors"] == 1 and m["running"] is False and m["sent"] == 0
    assert _meter_bits(bus)[-1] == 0                          # contact open


def test_meter_one_at_a_time_and_set_or_reset_ends_it():
    FakeTimer.pending = []
    bus = FakeBus()
    sw = st.Switches(_mcfg(), bus_factory=lambda n: bus)
    sw.start()
    held = []

    def hold(target, args, daemon):
        held.append((target, args))
        return types.SimpleNamespace(start=lambda: None)
    req = st.parse_meter_request({"count": 2, "close_ms": 60, "period_ms": 200}, sw.config)
    assert sw.meter_start(req, thread=hold) == pytest.approx(0.4)
    assert sw.meter_start(req, thread=hold) is None                       # 409
    assert sw.pulse("medidor", 100, timer=FakeTimer) is None              # no pulse during a train
    code, body, _ = st.api("POST", "/api/stim/meter", lambda: {"count": 1, "close_ms": 60, "period_ms": 200}, sw)
    assert code == 409
    sw.set("input", "medidor", "abierto")                                 # set ends the train
    n0 = len(bus.log)
    target, args = held[0]
    target(*args)                                                         # stale thread writes nothing
    assert len(bus.log) == n0 and sw.meter_status()["running"] is False
    assert sw.meter_start(req, thread=hold) is not None
    sw.reset()                                                            # reset ends it too
    n0 = len(bus.log)
    target, args = held[-1]
    target(*args)
    assert len(bus.log) == n0 and sw.meter_status()["running"] is False


def test_meter_routes():
    bus = FakeBus()
    sw = st.Switches(_mcfg(), bus_factory=lambda n: bus)
    sw.start()
    assert "/api/stim/meter" in st.ROUTES and "/api/stim/meter/stop" in st.SET_ROUTES
    code, body, _ = st.api("GET", "/api/stim/meter", None, sw)
    assert code == 200 and body["running"] is False and body["tolerance_ms"] == 2.0
    assert st.api("POST", "/api/stim/meter", lambda: {"count": 1, "close_ms": 2, "period_ms": 9}, sw)[0] == 400
    code, body, _ = st.api("POST", "/api/stim/meter/stop", lambda: {}, sw)
    assert code == 200 and _meter_bits(bus)[-1] == 0
