"""villa-3 (CR-TB-22): bench-salidas-dut pure logic — config, decoding, window, recorder."""
import json
import math
import pathlib

import pytest

import dut_outputs as do

EXAMPLE = pathlib.Path(__file__).resolve().parents[2] / "pi" / "config" / "dut_outputs.json"


def _cfg(**over):
    data = {"enabled": True, "bus": 1, "address": 0x22, "poll_ms": 5,
            "outputs": [{"name": "in1", "pin": 0}, {"name": "rele", "pin": 9},
                        {"name": "led", "pin": 15, "active_low": True}]}
    data.update(over)
    return do.parse_config(data)


class FakeBus:
    def __init__(self, words):
        self.words = list(words)
        self.writes = []
        self.reads = []

    def write_i2c_block_data(self, addr, reg, data):
        self.writes.append((addr, reg, list(data)))

    def read_i2c_block_data(self, addr, reg, n):
        self.reads.append((addr, reg, n))
        w = self.words.pop(0)
        if isinstance(w, Exception):
            raise w
        return [w & 0xFF, w >> 8]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        self.t += 0.005
        return self.t


def test_shipped_example_is_valid_and_disabled():
    data = json.loads(EXAMPLE.read_text())
    assert data["enabled"] is False
    cfg = do.parse_config({**data, "enabled": True})
    assert cfg["address"] == 0x22 and cfg["bus"] == 1        # 3.3 V side, owner's map
    assert set(cfg["outputs"]) == {"in1", "in2", "rele", "zumbador", "led_rojo", "led_verde"}


def test_disabled_or_absent_is_none(tmp_path):
    assert do.parse_config({"enabled": False}) is None
    assert do.load_config(tmp_path / "none.json") is None


@pytest.mark.parametrize("over", [
    {"address": 0x60}, {"address": True}, {"bus": -1}, {"poll_ms": 0}, {"poll_ms": 101}, {"poll_ms": 2.5},
    {"outputs": []},
    {"outputs": [{"name": "a", "pin": 16}]},
    {"outputs": [{"name": "a", "pin": True}]},
    {"outputs": [{"name": "", "pin": 0}]},
    {"outputs": [{"name": "a b", "pin": 0}]},
    {"outputs": [{"name": "x" * 21, "pin": 0}]},
    {"outputs": [{"name": "a", "pin": 0}, {"name": "a", "pin": 1}]},
    {"outputs": [{"name": "a", "pin": 0}, {"name": "b", "pin": 0}]},
    {"outputs": [{"name": "a", "pin": 0, "active_low": 1}]},
])
def test_bad_config_refused(over):
    with pytest.raises(do.OutputsConfigError):
        _cfg(**over)


def test_levels_and_changes():
    cfg = _cfg()
    # pin 0 = 1, pin 9 (GPB1) = 1, pin 15 = 0 → led active-low = 1
    assert do.levels(0x0201, cfg) == {"in1": 1, "rele": 1, "led": 1}
    assert do.levels(0x8000, cfg) == {"in1": 0, "rele": 0, "led": 0}
    assert do.changes(None, 0x0201, 1.0, cfg) == []                 # baseline, not a change
    assert do.changes(0x0201, 0x0201, 1.0, cfg) == []
    assert do.changes(0x0000, 0x8201, 2.0, cfg) == [(2.0, "in1", 1), (2.0, "rele", 1), (2.0, "led", 0)]
    assert do.changes(0x0000, 0x0004, 2.0, cfg) == []               # unnamed pin ignored


def test_parse_window():
    assert do.parse_window({}) == (0.0, math.inf)
    assert do.parse_window({"since": ["10"], "until": ["20.5"]}) == (10.0, 20.5)
    for qs in [{"since": ["x"]}, {"until": ["nan"]}, {"since": ["inf"]}, {"since": ["5"], "until": ["4"]}]:
        with pytest.raises(ValueError):
            do.parse_window(qs)


def test_expander_only_ever_configures_inputs():
    cfg = _cfg()
    bus = FakeBus([0x0001])
    exp = do.Expander(cfg, bus_factory=lambda n: bus)
    exp.setup_inputs()
    assert bus.writes == [(0x22, do.IODIRA, [0xFF, 0xFF]), (0x22, do.GPPUA, [0x00, 0x00])]
    assert exp.read_word() == 0x0001
    assert bus.reads == [(0x22, 0x12, 2)]


def test_recorder_timestamps_window_and_errors():
    cfg = _cfg()
    bus = FakeBus([0x0000, 0x0001, 0x0001, OSError("nack"), 0x0201, 0x0200])
    rec = do.Recorder(cfg, do.Expander(cfg, bus_factory=lambda n: bus), clock=Clock())
    rec._exp.setup_inputs()
    for _ in range(6):
        rec.poll_once()
    w = rec.window(0, math.inf)["changes"]
    assert [(c["output"], c["value"]) for c in w] == [("in1", 1), ("rele", 1), ("in1", 0)]
    assert [round(c["t"], 3) for c in w] == [1000.010, 1000.020, 1000.025]
    assert rec.state()["errors"] == 1
    assert rec.state()["outputs"] == {"in1": 0, "rele": 1, "led": 1}
    assert [c["output"] for c in rec.window(1000.015, 1000.022)["changes"]] == ["rele"]
    assert len(bus.writes) == 2                                    # nothing written while polling


def test_recorder_ring_counts_dropped(monkeypatch):
    monkeypatch.setattr(do, "MAX_CHANGES", 4)
    cfg = _cfg()
    words = [0x0000] + [0x0001 if i % 2 == 0 else 0x0000 for i in range(6)]
    rec = do.Recorder(cfg, do.Expander(cfg, bus_factory=lambda n: FakeBus(words)), clock=Clock())
    for _ in range(7):
        rec.poll_once()
    out = rec.window(0, math.inf)
    assert len(out["changes"]) == 4 and out["dropped"] == 2


@pytest.mark.parametrize("addr", [0x20, 0x21, 0x23])
def test_cd4066_driver_addresses_refused(addr):
    with pytest.raises(do.OutputsConfigError):
        _cfg(address=addr)


class ClosingBus(FakeBus):
    closed = False

    def close(self):
        self.closed = True


def test_start_configures_inputs_first_and_takes_baseline():
    cfg = _cfg()
    bus = ClosingBus([0x0001] + [0x0001] * 1000)
    rec = do.Recorder(cfg, do.Expander(cfg, bus_factory=lambda n: bus), clock=Clock())
    rec.start()
    rec.stop()
    assert bus.writes == [(0x22, do.IODIRA, [0xFF, 0xFF]), (0x22, do.GPPUA, [0x00, 0x00])]
    assert rec.state()["outputs"]["in1"] == 1 and rec.window(0, math.inf)["changes"] == []


def test_start_failure_closes_bus():
    class Failing(ClosingBus):
        def write_i2c_block_data(self, *a):
            raise OSError("nack")
    cfg = _cfg()
    bus = Failing([])
    rec = do.Recorder(cfg, do.Expander(cfg, bus_factory=lambda n: bus))
    with pytest.raises(OSError):
        rec.start()
    assert bus.closed


def test_window_edges_state_time_and_oldest():
    cfg = _cfg()
    bus = FakeBus([0x0000, 0x0001, 0x0000])
    rec = do.Recorder(cfg, do.Expander(cfg, bus_factory=lambda n: bus), clock=Clock())
    for _ in range(3):
        rec.poll_once()
    out = rec.window(1000.010, 1000.015)                  # both edges inclusive
    assert [round(c["t"], 3) for c in out["changes"]] == [1000.010, 1000.015]
    assert round(out["oldest"], 3) == 1000.010
    assert round(rec.state()["t"], 3) == 1000.015


def test_api_get_routes():
    assert do.api_get("/api/dut_outputs/state", {}, None)[0] == 501
    assert do.api_get("/api/dut_outputs/changes", {}, None)[0] == 501
    cfg = _cfg()
    rec = do.Recorder(cfg, do.Expander(cfg, bus_factory=lambda n: FakeBus([0x0000, 0x0001])), clock=Clock())
    rec.poll_once()
    rec.poll_once()
    st, body = do.api_get("/api/dut_outputs/state", {}, rec)
    assert st == 200 and body["ok"] and body["outputs"]["in1"] == 1
    st, body = do.api_get("/api/dut_outputs/changes", {"since": ["0"]}, rec)
    assert st == 200 and [c["output"] for c in body["changes"]] == ["in1"]
    st, body = do.api_get("/api/dut_outputs/changes", {"since": ["nan"]}, rec)
    assert st == 400 and not body["ok"]
