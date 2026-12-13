"""villa (hardware health, part A): read-only I²C presence on the Pi's bus.

The fake bus only has read_byte; any other method (a write of any kind) fails the test.
"""
import errno
import json
import pathlib

import pytest

import bench_i2c as bi
import dac_mcp4728 as dac
import i2c_health as ih

CONFIG = pathlib.Path(__file__).resolve().parents[2] / "pi" / "config"


class ReadOnlyBus:
    """Answers for the addresses in `present`; `flaky` = {addr: misses before the ACK}."""

    def __init__(self, present=(), flaky=None):
        self.present = set(present)
        self.flaky = dict(flaky or {})
        self.reads = []
        self.closed = False

    def read_byte(self, addr):
        self.reads.append(addr)
        if self.flaky.get(addr, 0) > 0:
            self.flaky[addr] -= 1
            raise OSError(errno.EREMOTEIO, "Remote I/O error")
        if addr in self.present:
            return 0
        raise OSError(errno.ENXIO, "No such device or address")

    def close(self):
        self.closed = True

    def __getattr__(self, name):           # write_byte, write_quick, write_i2c_block_data...
        raise AssertionError(f"health check used {name}: it must never write to the bus")


def cfg(entries, bus=1):
    return ih.parse_config({"enabled": True, "bus": bus, "addresses": entries})


EXPECTED = [{"address": a, "label": f"chip {a:#x}", "expect": "present"} for a in (0x48, 0x49, 0x4A, 0x60)]


def checker(config, bus, **kw):
    return ih.Checker(config, bus_factory=lambda n: bus, sleep=lambda s: None, now=lambda: "T", **kw)


# --- config -------------------------------------------------------------------

def test_shipped_example_is_disabled_and_valid_when_enabled():
    data = json.loads((CONFIG / "i2c_health.json").read_text())
    assert data["enabled"] is False and ih.parse_config(data) is None
    c = ih.parse_config({**data, "enabled": True})
    # Owner decision 2026-12-13: the blue ADS1115 live on the DUT's own I2C bus; the Pi
    # must see only the red MCP4728. A blue answering here means the buses are joined.
    assert [(e["address"], e["expect"]) for e in c["addresses"]] == [
        (0x60, "present"), (0x48, "absent"), (0x49, "absent"), (0x4A, "absent")]


@pytest.mark.parametrize("enabled", [None, False, "true", 1])
def test_only_enabled_true_turns_it_on(enabled):
    assert ih.parse_config({"enabled": enabled, "addresses": EXPECTED}) is None


@pytest.mark.parametrize("entries", [
    [], [{"address": 0x02}], [{"address": 0x78}], [{"address": "0x4g"}], [{"address": True}],
    [{"address": 0x48}, {"address": "0x48"}], [{"address": 0x48, "expect": "maybe"}],
    [{"address": 0x48, "label": "x" * 41}], ["0x48"],
])
def test_bad_configs_are_refused(entries):
    with pytest.raises(ih.HealthConfigError):
        cfg(entries)


def test_hex_strings_are_accepted():
    assert cfg([{"address": "0x60"}])["addresses"][0]["address"] == 0x60


# --- probing ------------------------------------------------------------------

def test_all_present_is_ok_and_only_reads():
    bus = ReadOnlyBus(present={0x48, 0x49, 0x4A, 0x60})
    r = checker(cfg(EXPECTED), bus).check()
    assert r["result"] == "ok" and r["missing"] == [] and r["unexpected"] == []
    assert [x["address"] for x in r["addresses"]] == ["0x48", "0x49", "0x4a", "0x60"]
    assert bus.reads == [0x48, 0x49, 0x4A, 0x60] and bus.closed


def test_missing_chip_is_falla_after_three_misses_only():
    bus = ReadOnlyBus(present={0x48, 0x49, 0x60})
    r = checker(cfg(EXPECTED), bus).check()
    assert r["result"] == "falla" and r["missing"] == ["0x4a"]
    assert bus.reads.count(0x4A) == ih.ATTEMPTS == 3


def test_one_or_two_misses_then_ack_is_present():
    bus = ReadOnlyBus(present={0x48, 0x49, 0x4A, 0x60}, flaky={0x49: 2})
    r = checker(cfg(EXPECTED), bus).check()
    assert r["result"] == "ok" and bus.reads.count(0x49) == 3


def test_sleep_between_attempts_not_after_the_last():
    sleeps = []
    bus = ReadOnlyBus()
    c = ih.Checker(cfg([{"address": 0x48}]), bus_factory=lambda n: bus, sleep=sleeps.append, now=lambda: "T")
    c.check()
    assert sleeps == [ih.RETRY_S] * (ih.ATTEMPTS - 1) and ih.RETRY_S >= 0.01


def test_absent_expected_answering_is_unexpected():
    # an address that must not answer on this bus (e.g. a chip moved to the DUT's bus)
    entries = [{"address": 0x48, "expect": "absent"}, {"address": 0x60}]
    r = checker(cfg(entries), ReadOnlyBus(present={0x48, 0x60})).check()
    assert r["result"] == "falla" and r["unexpected"] == ["0x48"]
    r = checker(cfg(entries), ReadOnlyBus(present={0x60})).check()
    assert r["result"] == "ok" and r["unexpected"] == []


def test_bus_that_cannot_open_is_falla_with_reason():
    def no_bus(n):
        raise FileNotFoundError(2, "No such file or directory: '/dev/i2c-1'")
    r = ih.Checker(cfg(EXPECTED), bus_factory=no_bus, sleep=lambda s: None, now=lambda: "T").check()
    assert r["result"] == "falla" and "unavailable" in r["error"]


def test_other_errors_are_not_swallowed_as_absent():
    class Broken(ReadOnlyBus):
        def read_byte(self, addr):
            raise ValueError("driver bug")
    with pytest.raises(ValueError):
        checker(cfg(EXPECTED), Broken()).check()


def test_checked_at_comes_from_the_clock_with_offset():
    r = ih.Checker(cfg([{"address": 0x60}]), bus_factory=lambda n: ReadOnlyBus({0x60}),
                   sleep=lambda s: None).check()
    assert r["checked_at"][-6] in "+-" and r["checked_at"][-3] == ":"


# --- one owner per address ----------------------------------------------------

def test_enabled_si5351_address_is_never_probed():
    claims = bi.claims({"si5351": {"enabled": True, "bus": 1, "address": 0x60}})
    bus = ReadOnlyBus(present={0x48, 0x49, 0x4A, 0x60})
    r = checker(cfg(EXPECTED), bus, claims=claims).check()
    row = r["addresses"][3]
    assert row["owner"] == bi.SIGGEN and row["responds"] is None and "not probed" in row["note"]
    assert 0x60 not in bus.reads and r["result"] == "incompleto"


def test_dac_address_is_probed_by_the_dac_itself():
    dac_bus = ReadOnlyBus(present={0x60})
    d = dac.Mcp4728({"bus": 1, "address": 0x60, "vdd_v": 5.0, "channels": {}}, bus_factory=lambda n: dac_bus)
    claims = bi.claims(None, {"bus": 1, "address": 0x60})
    health_bus = ReadOnlyBus(present={0x48, 0x49, 0x4A, 0x60})
    r = checker(cfg(EXPECTED), health_bus, claims=claims, owners={bi.DAC: d}).check()
    assert 0x60 not in health_bus.reads and dac_bus.reads == [0x60]
    assert r["addresses"][3]["via"] == bi.DAC and r["result"] == "ok"


def test_dac_claimed_but_not_running_is_not_probed():
    claims = bi.claims(None, {"bus": 1, "address": 0x60})
    bus = ReadOnlyBus(present={0x60})
    r = checker(cfg([{"address": 0x60}]), bus, claims=claims, owners={bi.DAC: None}).check()
    assert bus.reads == [] and r["result"] == "incompleto"


def test_owner_on_another_bus_does_not_block():
    claims = bi.claims({"si5351": {"enabled": True, "bus": 3, "address": 0x60}})
    bus = ReadOnlyBus(present={0x60})
    r = checker(cfg([{"address": 0x60}]), bus, claims=claims).check()
    assert bus.reads == [0x60] and r["result"] == "ok"


def test_dac_probe_never_writes():
    bus = ReadOnlyBus(present=set())
    d = dac.Mcp4728({"bus": 1, "address": 0x60, "vdd_v": 5.0, "channels": {}}, bus_factory=lambda n: bus)
    assert d.probe() is False and bus.reads == [0x60] * 3


# --- wiring (portal cannot be imported on a host: source checks) ---------------

ROOT = pathlib.Path(__file__).resolve().parents[2]
PORTAL_SRC = (ROOT / "pi" / "portal.py").read_text(encoding="utf-8")


def test_route_is_get_only_and_501_when_off():
    i = PORTAL_SRC.index('elif path == "/api/i2c/health":')
    assert PORTAL_SRC.rfind("def do_GET", 0, i) > PORTAL_SRC.rfind("def do_POST", 0, i)
    block = PORTAL_SRC[i:i + 400]
    assert "I2C_HEALTH is None" in block and "501" in block and "I2C_HEALTH.check()" in block
    assert PORTAL_SRC.count('"/api/i2c/health"') == 1          # no POST/PUT twin


def test_capability_global_and_owner_wiring():
    assert 'caps.append("bench-i2c-health")' in PORTAL_SRC
    assert "DAC, DUT_OUTPUTS, STIM, I2C_HEALTH" in PORTAL_SRC
    assert "owners={bench_i2c.DAC: DAC}" in PORTAL_SRC and "claims=bench_i2c.claims(" in PORTAL_SRC


def test_install_and_way_back_cover_the_new_files():
    inst = (ROOT / "pi" / "install.sh").read_text()
    back = (ROOT / "pi" / "scripts" / "harness-volver-original.sh").read_text()
    assert '/usr/local/bin/i2c_health.py' in inst and 'config/i2c_health.json" /etc/rfc2217/i2c_health.json' in inst
    assert "[ ! -f /etc/rfc2217/i2c_health.json ]" in inst        # never overwrites the Pi's own list
    for f in ("/usr/local/bin/i2c_health.py", "/etc/rfc2217/i2c_health.json", "bench-i2c-health"):
        assert back.count(f) >= 2 or (f == "bench-i2c-health" and f in back), f
