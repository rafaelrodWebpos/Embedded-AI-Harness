"""villa-3 (CR-TB-20): bench-dac pure logic — MCP4728 frames, config and request checks."""
import importlib
import json
import pathlib
import sys
import types

import pytest

import dac_mcp4728 as dac

EXAMPLE = pathlib.Path(__file__).resolve().parents[2] / "pi" / "config" / "dac.json"


def _cfg(**over):
    data = {"enabled": True, "bus": 1, "address": 0x60, "vdd_v": 5.0,
            "channels": [{"channel": 0, "label": "p", "max_v": 5.0, "default_v": 0.0},
                         {"channel": 2, "label": "vref", "max_v": 3.3, "default_v": 3.3}]}
    data.update(over)
    return dac.parse_config(data)


class FakeBus:
    def __init__(self, bus):
        self.bus = bus
        self.writes = []

    def write_i2c_block_data(self, addr, cmd, data):
        self.writes.append((addr, cmd, list(data)))


def test_multi_write_frame_matches_datasheet():
    # Multi-Write: 0 1 0 0 0 DAC1 DAC0 UDAC | VREF PD1 PD0 Gx D11-D8 | D7-D0
    assert dac.multi_write_frame(0, 0) == bytes([0x40, 0x00, 0x00])
    assert dac.multi_write_frame(1, 0xABC) == bytes([0x42, 0x0A, 0xBC])
    assert dac.multi_write_frame(3, 4095) == bytes([0x46, 0x0F, 0xFF])
    for bad in [(4, 0), (-1, 0), (0, 4096), (0, -1)]:
        with pytest.raises(ValueError):
            dac.multi_write_frame(*bad)


def test_code_for_rounds_and_clamps():
    assert dac.code_for(0, 5.0) == 0
    assert dac.code_for(2.5, 5.0) == 2048
    assert dac.code_for(5.0, 5.0) == 4095
    assert dac.code_for(9.0, 5.0) == 4095
    assert dac.code_for(-1, 5.0) == 0
    for v in [0.1, 1.0, 3.3, 4.2]:
        assert abs(dac.volts_for(dac.code_for(v, 5.0), 5.0) - v) <= 5.0 / 4096 / 2 + 1e-9


def test_disabled_or_absent_config_is_none(tmp_path):
    assert dac.parse_config({"enabled": False}) is None
    assert dac.parse_config({}) is None
    assert dac.load_config(tmp_path / "missing.json") is None


def test_shipped_example_is_valid_and_disabled():
    data = json.loads(EXAMPLE.read_text())
    assert data["enabled"] is False
    cfg = dac.parse_config({**data, "enabled": True})
    assert cfg["channels"][2]["max_v"] <= 3.3          # the follower channel never above 3.3 V
    assert cfg["channels"][2]["reference"] == "internal"   # 3.3 V circuits: independent of VDD
    assert cfg["bus"] == 1 and cfg["address"] == 0x60  # hardware I2C, behind the level shifter
    assert not dac.si5351_conflict(cfg, None)          # S6: the Si5351 is off by default
    assert dac.si5351_conflict(cfg, {"si5351": {"enabled": True}})       # refused when enabled
    sg = json.loads((EXAMPLE.parent / "signalgen.json").read_text())
    assert sg["si5351"]["enabled"] is False and not dac.si5351_conflict(cfg, sg)


@pytest.mark.parametrize("over", [
    {"vdd_v": 6.0}, {"vdd_v": "5"}, {"vdd_v": True}, {"address": 0x50}, {"bus": -1},
    {"channels": []},
    {"channels": [{"channel": 4, "max_v": 1.0}]},
    {"channels": [{"channel": 0, "max_v": 5.5}]},                         # above vdd
    {"channels": [{"channel": 0, "max_v": 0}]},
    {"channels": [{"channel": 0, "max_v": 3.3, "default_v": 3.4}]},
    {"channels": [{"channel": 0, "max_v": 3.3}, {"channel": 0, "max_v": 3.3}]},
    {"channels": [{"channel": True, "max_v": 3.3}]},
    {"channels": [{"channel": 0, "max_v": float("nan")}]},
    {"channels": [{"channel": 0, "max_v": 3.3, "default_v": -0.1}]},
    {"channels": [{"channel": 0, "max_v": 3.3, "label": 5}]},
    {"channels": [{"channel": 0, "max_v": 3.3, "label": "x" * 41}]},
    {"channels": [{"channel": 0, "max_v": 3.3, "reference": "ext"}]},
    {"channels": [{"channel": 0, "max_v": 4.2, "reference": "internal"}]},   # above 4.096 V
    {"vdd_v": 3.3, "channels": [{"channel": 0, "max_v": 3.6, "reference": "internal"}]},  # above vdd
])
def test_bad_config_refused(over):
    with pytest.raises(dac.DacConfigError):
        _cfg(**over)


def test_set_request_limits():
    cfg = _cfg()
    assert dac.parse_set_request({"channel": 0, "volts": 2.5}, cfg) == (0, 2.5, 2048)
    ch, v, code = dac.parse_set_request({"channel": 2, "volts": 3.3}, cfg)
    assert ch == 2 and dac.volts_for(code, 5.0) <= 3.3
    for body in [{"channel": 1, "volts": 1.0},           # not configured
                 {"channel": 2, "volts": 3.31},          # above max_v: refused, not clamped
                 {"channel": 0, "volts": -0.1},
                 {"channel": 0, "volts": "1"},
                 {"channel": 0, "volts": float("inf")},
                 {"channel": "0", "volts": 1.0},
                 {"channel": True, "volts": 1.0},
                 {"volts": 1.0}, [], None]:
        with pytest.raises(ValueError):
            dac.parse_set_request(body, cfg)


def test_bool_is_not_a_channel_or_a_voltage():
    cfg = _cfg(channels=[{"channel": 1, "max_v": 3.3}])
    for body in [{"channel": True, "volts": 1.0}, {"channel": 1, "volts": True}]:
        with pytest.raises(ValueError):
            dac.parse_set_request(body, cfg)


def test_internal_reference_frame_and_codes():
    assert dac.multi_write_frame(2, 3300, internal=True) == bytes([0x44, 0x90 | 0x0C, 0xE4])
    cfg = _cfg(channels=[{"channel": 2, "max_v": 3.3, "default_v": 3.3, "reference": "internal"}])
    assert dac.parse_set_request({"channel": 2, "volts": 3.3}, cfg)[2] == 3300   # 1 mV per step
    bus = FakeBus(1)
    d = dac.Mcp4728(cfg, bus_factory=lambda n: bus)
    d.reset()
    frames = {c: data for _, c, data in bus.writes}
    assert frames[0x44] == [0x9C, 0xE4]                  # VREF=1, Gx=1, code 3300
    assert frames[0x40] == [0x00, 0x00]                  # unconfigured: VDD ref, 0 V
    assert d.status()["channels"][2]["volts"] == pytest.approx(3.3)


@pytest.mark.parametrize("siggen, conflict", [
    (None, False),                                        # S6: the Si5351 is off by default
    ({}, False),
    ({"si5351": {"bus": 1, "address": 0x60}}, False),     # no "enabled": off
    ({"si5351": {"enabled": "yes", "bus": 1, "address": 0x60}}, False),   # only literal true
    ({"si5351": {"enabled": True, "bus": 1, "address": 0x61}}, False),
    ({"si5351": {"enabled": True, "bus": 3, "address": 0x60}}, False),
    ({"si5351": {"enabled": True, "bus": 1, "address": 0x60}}, True),    # PM 2026-12-02: enabled → refused
    ({"si5351": {"enabled": False, "bus": 1, "address": 0x60}}, False),  # disabled → DAC on bus 1 at 0x60
    ({"si5351": {"enabled": False}}, False),
])
def test_si5351_conflict(siggen, conflict):
    assert dac.si5351_conflict(_cfg(), siggen) is conflict


def test_rounding_never_crosses_max_v():
    # a max_v that falls between two codes: the code chosen stays at or below it
    cfg = _cfg(channels=[{"channel": 0, "max_v": 3.3007, "default_v": 3.3007}])
    _, _, code = dac.parse_set_request({"channel": 0, "volts": 3.3007}, cfg)
    assert dac.volts_for(code, 5.0) <= 3.3007
    (_, c0), *_ = dac.reset_plan(cfg)
    assert dac.volts_for(c0, 5.0) <= 3.3007


def test_reset_drives_defaults_and_zero_elsewhere():
    cfg = _cfg()
    buses = []
    d = dac.Mcp4728(cfg, bus_factory=lambda n: buses.append(FakeBus(n)) or buses[-1])
    d.reset()
    w = buses[0].writes
    assert buses[0].bus == 1
    assert [(a, c) for a, c, _ in w] == [(0x60, 0x40), (0x60, 0x42), (0x60, 0x44), (0x60, 0x46)]
    codes = [((data[0] & 0x0F) << 8) | data[1] for _, _, data in w]
    assert codes[0] == 0 and codes[1] == 0 and codes[3] == 0
    assert dac.volts_for(codes[2], 5.0) <= 3.3 and codes[2] == 2703
    assert all(data[0] & 0xF0 == 0 for _, _, data in w)   # VDD ref, normal mode, gain x1
    st = d.status()
    assert [c["configured"] for c in st["channels"]] == [True, False, True, False]
    assert st["channels"][2]["volts"] == pytest.approx(3.2996, abs=1e-3)


def test_zero_all_writes_zero_everywhere():
    cfg = _cfg()
    bus = FakeBus(1)
    dac.zero_all(cfg, bus_factory=lambda n: bus)
    assert [(c, data) for _, c, data in bus.writes] == [(0x40 | ch << 1, [0, 0]) for ch in range(4)]


@pytest.mark.parametrize("enabled, probed", [(True, True), (False, False), (None, False), ("true", False)])
def test_signal_generator_skips_si5351_probe_when_disabled(monkeypatch, enabled, probed):
    import signal_generator as sg
    calls = []
    monkeypatch.setattr(sg.Si5351, "probe", staticmethod(lambda bus, addr: calls.append((bus, addr)) or True))
    si = {"bus": 1, "address": 0x60} if enabled is None else {"enabled": enabled, "bus": 1, "address": 0x60}
    gen = sg.SignalGenerator({"si5351": si,
                              "gpclk": {"default_pin": 5}, "pe4302": {"enabled": False}})
    assert bool(calls) is probed
    assert gen.hardware_status()["si5351"] is probed


def test_vref_lazos_channel_refuses_5v_without_writing(monkeypatch):
    """villa §2: channel 2 (MCP6002 follower at 3.3 V, «vref lazos») never above 3.3 V.

    The follower's input takes at most VDD + 0.3 V = 3.6 V and the DAC can give 5 V:
    5 V on that channel must be refused (400), never clamped, and nothing written."""
    data = json.loads(EXAMPLE.read_text())
    cfg = dac.parse_config({**data, "enabled": True})
    c2 = cfg["channels"][2]
    assert c2["label"] == "vref lazos" and c2["max_v"] <= 3.3
    for volts in (5.0, 3.6, 3.31):
        with pytest.raises(ValueError):
            dac.parse_set_request({"channel": 2, "volts": volts}, cfg)
    # the route itself: 400 and no DAC write (portal imported with gpiod stubbed)
    monkeypatch.setitem(sys.modules, "gpiod", types.ModuleType("gpiod"))
    monkeypatch.syspath_prepend(str(EXAMPLE.parents[1]))
    portal = importlib.import_module("portal")
    writes, sent = [], []
    monkeypatch.setattr(portal, "DAC", types.SimpleNamespace(
        config=cfg, write=lambda ch, code: writes.append((ch, code)), status=lambda: {}))
    for volts in (5.0, 3.3):
        h = types.SimpleNamespace(_read_json=lambda v=volts: {"channel": 2, "volts": v},
                                  _send_json=lambda body, status=200: sent.append(status))
        portal.Handler._handle_dac_set(h)
    assert sent == [400, 200] and len(writes) == 1 and writes[0][0] == 2
