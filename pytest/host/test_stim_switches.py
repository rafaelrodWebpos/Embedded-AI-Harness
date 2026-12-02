"""villa-3 (CR-TB-16): bench-lazos-fuga pure logic — config, switch bits, start order, routes."""
import json
import pathlib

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
    assert st.output_masks(cfg) == {0x20: 0x0FFF, 0x21: 0x0FFF, 0x23: 0x000F}      # 12 + 12 + 4 limits
    assert sorted(cfg["limits"]) == ["abierta", "cerrada"]
    assert st.capabilities(cfg) == ["bench-lazos-fuga", "bench-finales-valvula"]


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
    assert code == 200 and line == "stimulus reset: loops seca, limits real"
    assert {x["state"] for x in body["limits"]} == {"real"} and {x["state"] for x in body["loops"]} == {"seca"}


def test_all_off_includes_limit_expander():
    bus = FakeBus()
    assert st.all_off(_lcfg(), bus_factory=lambda n: bus) == []
    assert [a for a, reg, _ in bus.log if reg == st.IODIRA] == [0x20, 0x21, 0x23]
