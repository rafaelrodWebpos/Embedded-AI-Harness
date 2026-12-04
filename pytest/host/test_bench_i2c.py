"""villa-3 (S6): one I²C address, one owner; the way back zeroes a disabled DAC."""
import json
import pathlib

import pytest

import bench_i2c as bi
import dac_mcp4728 as dac
import dut_outputs
import stim_switches as st

CONFIG = pathlib.Path(__file__).resolve().parents[2] / "pi" / "config"


def _example(name, parse):
    return parse({**json.loads((CONFIG / name).read_text()), "enabled": True})


def test_shipped_examples_do_not_clash():
    d = _example("dac.json", dac.parse_config)
    o = _example("dut_outputs.json", dut_outputs.parse_config)
    s = _example("stim.json", st.parse_config)
    sg = json.loads((CONFIG / "signalgen.json").read_text())
    assert bi.clashes(sg, d, o, s) == {}
    assert {(b, a) for _, b, a in bi.claims(sg, d, o, s)} == {(1, 0x60), (1, 0x22), (1, 0x20), (1, 0x21), (1, 0x23)}


def test_si5351_counts_only_when_enabled_true():
    d = {"bus": 1, "address": 0x60}
    for sg in (None, {}, {"si5351": {}}, {"si5351": {"enabled": "true"}}, {"si5351": {"enabled": False}}):
        assert bi.clashes(sg, d) == {}
    c = bi.clashes({"si5351": {"enabled": True}}, d)
    assert set(c) == {bi.SIGGEN, bi.DAC} and "0x60" in c[bi.DAC]
    assert bi.clashes({"si5351": {"enabled": True, "bus": 3}}, d) == {}


def test_crossed_expanders_are_refused_both_ways():
    stim = {"bus": 1, "loops": {1: {"address": 0x24}}, "limits": {}, "inputs": {}}
    c = bi.clashes(None, None, {"bus": 1, "address": 0x24}, stim)
    assert set(c) == {bi.DUT_OUTPUTS, bi.STIM}
    assert bi.STIM in c[bi.DUT_OUTPUTS] and bi.DUT_OUTPUTS in c[bi.STIM]
    assert bi.clashes(None, None, {"bus": 3, "address": 0x24}, stim) == {}     # other bus


def test_portal_refuses_each_device_on_a_clash():
    src = (CONFIG.parent / "portal.py").read_text()
    for name, err in (("DAC", "dac_mcp4728.DacConfigError"), ("DUT_OUTPUTS", "dut_outputs.OutputsConfigError"),
                      ("STIM", "stim_switches.StimConfigError")):
        assert f"bench_i2c.{name} in I2C_CLASHES:\n            raise {err}(I2C_CLASHES[bench_i2c.{name}])" in src
    assert src.index("I2C_CLASHES = bench_i2c.clashes(") < src.index("dac = dac_mcp4728.Mcp4728(cfg)")
    assert 'cp "$SCRIPT_DIR/bench_i2c.py"' in (CONFIG.parent / "install.sh").read_text()
    back = (CONFIG.parent / "scripts" / "harness-volver-original.sh").read_text()
    assert "/usr/local/bin/bench_i2c.py" in back and "bench-pulsos-medidor" in back


@pytest.mark.parametrize("raw, sg, target", [
    ({"enabled": False, "bus": 1, "address": 0x61}, None, (1, 0x61)),     # disabled: still zeroed
    ({}, None, (1, 0x60)),
    ({"bus": "x", "address": 0x10}, None, (1, 0x60)),                    # junk: defaults
    ({"bus": True, "address": True}, None, (1, 0x60)),
    ([], None, (1, 0x60)),
    ({"bus": 1, "address": 0x60}, {"si5351": {"enabled": True}}, None),  # would hit the Si5351
    ({"bus": 1, "address": 0x60}, {"si5351": {"bus": 1}}, (1, 0x60)),    # Si5351 off (default)
])
def test_zero_target(raw, sg, target):
    assert dac.zero_target(raw, sg) == target


class Bus:
    def __init__(self, n, fail=False):
        self.writes, self.fail = [], fail

    def write_i2c_block_data(self, addr, cmd, data):
        if self.fail:
            raise OSError("nack")
        self.writes.append((addr, cmd, list(data)))


def test_zero_raw_writes_zero_on_every_channel_or_raises():
    bus = Bus(1)
    dac.zero_raw(1, 0x61, bus_factory=lambda n: bus)
    assert bus.writes == [(0x61, 0x40 | ch << 1, [0, 0]) for ch in range(4)]
    with pytest.raises(OSError):
        dac.zero_raw(1, 0x60, bus_factory=lambda n: Bus(1, fail=True))
