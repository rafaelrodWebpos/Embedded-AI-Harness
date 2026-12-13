"""villa (bench hardware health, part A): which I²C addresses answer on the Pi's bus.

Read-only: each address gets an SMBus "receive byte" (a read transfer: address byte
with R=1, one byte clocked in). Nothing is ever written to the bus: no quick-write
probe (i2cdetect's default), no register pointer, no data byte.

One owner per address (bench_i2c): an address that a configured device claims is
never probed from here.
* The DAC (MCP4728) answers through its own object (Mcp4728.probe, the same read
  under its own lock), so the DAC stays the only one talking to 0x60.
* Any other claimed address (the Si5351 when its config says "enabled": true, the
  DUT-outputs or stimulus expanders) is reported as "not probed" with its owner.

Not a fault on the first miss: an address counts as absent only after ATTEMPTS
reads in a row get no ACK (villa resilience rule §7.2); one ACK = present.

Config: /etc/rfc2217/i2c_health.json (shipped disabled; pi/config/i2c_health.json):
  {"enabled": true, "bus": 1,
   "addresses": [{"address": 96, "label": "MCP4728 (red)", "expect": "present"}, ...]}
"expect" is "present" or "absent" (an address that must NOT answer, e.g. a chip that
now lives on another bus: if it answers, the buses are joined).
"""
import json
import threading
import time
from datetime import datetime

try:
    import smbus2  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - host tests inject a fake bus
    smbus2 = None

ATTEMPTS = 3
RETRY_S = 0.02              # between attempts; a probe of 4 absent addresses stays < 0.5 s
EXPECT = ("present", "absent")
LABEL_MAX = 40


class HealthConfigError(ValueError):
    pass


def _address(value):
    if isinstance(value, str):
        try:
            value = int(value, 0)
        except ValueError:
            raise HealthConfigError(f"address {value!r} is not a number")
    if isinstance(value, bool) or not isinstance(value, int):
        raise HealthConfigError(f"address {value!r} is not a number")
    if not 0x03 <= value <= 0x77:
        raise HealthConfigError(f"address 0x{value:02x} outside the 7-bit range 0x03-0x77")
    return value


def parse_config(data):
    """Validated config, or None when absent or "enabled" is not true."""
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    bus = data.get("bus", 1)
    if isinstance(bus, bool) or not isinstance(bus, int) or bus < 0:
        raise HealthConfigError(f"bus {bus!r} is not a bus number")
    entries = data.get("addresses")
    if not isinstance(entries, list) or not entries:
        raise HealthConfigError("addresses must be a non-empty list")
    out, seen = [], set()
    for e in entries:
        if not isinstance(e, dict):
            raise HealthConfigError("each address entry must be an object")
        a = _address(e.get("address"))
        if a in seen:
            raise HealthConfigError(f"address 0x{a:02x} listed twice")
        seen.add(a)
        expect = e.get("expect", "present")
        if expect not in EXPECT:
            raise HealthConfigError(f"expect {expect!r} must be 'present' or 'absent'")
        label = e.get("label", "")
        if not isinstance(label, str) or len(label) > LABEL_MAX:
            raise HealthConfigError(f"label must be text of at most {LABEL_MAX} characters")
        out.append({"address": a, "label": label, "expect": expect})
    return {"bus": bus, "addresses": out}


def load_config(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    return parse_config(data)


def owners_on_bus(claims, bus):
    """{address: owner} from bench_i2c.claims(...) for one bus."""
    return {addr: owner for owner, b, addr in claims if b == bus}


def _now_local_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def probe_read(read_byte, address, attempts=ATTEMPTS, sleep=time.sleep, retry_s=RETRY_S):
    """True if any of `attempts` reads gets an ACK; False if none does.
    An OSError (NACK: ENXIO/EREMOTEIO, or a timeout) is one miss; other errors propagate."""
    for i in range(attempts):
        try:
            read_byte(address)
            return True
        except OSError:
            if i + 1 < attempts:
                sleep(retry_s)
    return False


def summarize(rows):
    """'ok' when every probed address matches its expectation and none was skipped,
    'falla' when any probed address does not, 'incompleto' otherwise."""
    if any(r["ok"] is False for r in rows):
        return "falla"
    if any(r["ok"] is None for r in rows):
        return "incompleto"
    return "ok"


class Checker:
    """Runs one read-only pass per request. `owners` maps owner name -> live object with
    probe(address) -> bool (only the DAC today); an owned address without a live object
    that can probe is reported, not touched."""

    def __init__(self, config, claims=(), owners=None, bus_factory=None, sleep=time.sleep, now=_now_local_iso):
        self.config = config
        self._owned = owners_on_bus(claims, config["bus"])
        self._owners = owners or {}
        if bus_factory is None:
            if smbus2 is None:
                raise HealthConfigError("smbus2 not installed")
            bus_factory = smbus2.SMBus
        self._bus_factory = bus_factory
        self._sleep = sleep
        self._now = now
        self._lock = threading.Lock()

    def check(self):
        with self._lock:
            rows, bus, error = [], None, None
            try:
                for e in self.config["addresses"]:
                    a = e["address"]
                    row = {"address": f"0x{a:02x}", "label": e["label"], "expect": e["expect"],
                           "responds": None, "ok": None, "owner": self._owned.get(a)}
                    owner = row["owner"]
                    if owner is not None:
                        obj = self._owners.get(owner)
                        if obj is not None and hasattr(obj, "probe"):
                            row["responds"] = bool(obj.probe(a))
                            row["via"] = owner
                        else:
                            row["note"] = f"owned by {owner}: not probed"
                    else:
                        if bus is None:
                            bus = self._bus_factory(self.config["bus"])
                        row["responds"] = probe_read(bus.read_byte, a, sleep=self._sleep)
                    if row["responds"] is not None:
                        row["ok"] = row["responds"] == (e["expect"] == "present")
                    rows.append(row)
            except OSError as ex:
                error = f"I2C bus {self.config['bus']} unavailable ({type(ex).__name__})"
            finally:
                if bus is not None and hasattr(bus, "close"):
                    bus.close()
            if error:
                return {"bus": self.config["bus"], "result": "falla", "error": error,
                        "addresses": rows, "checked_at": self._now()}
            unexpected = [r["address"] for r in rows if r["expect"] == "absent" and r["responds"] is True]
            missing = [r["address"] for r in rows if r["expect"] == "present" and r["responds"] is False]
            return {"bus": self.config["bus"], "result": summarize(rows), "missing": missing,
                    "unexpected": unexpected, "addresses": rows, "checked_at": self._now()}
