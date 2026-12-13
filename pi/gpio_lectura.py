"""villa: bench-gpio-read — read-only state of the Pi's DUT-control GPIOs (2026-12-13).

GET /api/gpio/read?pins=23,24,25,26 reports, per pin, what `pinctrl get <pin>` says:
function (ip / op / a0..a8 / no), pull (pu / pd / pn), level (hi / lo) and the raw line.

Why: /api/gpio/status only lists the lines the portal itself requested, and reading a
pin through /api/gpio/set "z" re-requests it as an input and can change its pull. This
route never requests a line and never writes: it only runs `pinctrl get`, one pin at a
time, so whatever drives the pin (the portal, a DUT, a stim board) is left untouched.

- Pins: only GPIO_ALLOWED (the DUT-control set, 16-27); anything else is refused.
- One miss is not a fault: a pinctrl call that fails or times out is retried up to 3
  times; a pin that never answers is reported with "error", the others still answer.
- pinctrl missing on the Pi -> the route says so (501 at the portal).
"""
import re
import shutil
import subprocess
import time

ALLOWED = frozenset(range(16, 28))
ATTEMPTS = 3
TIMEOUT_S = 3.0          # pinctrl answers in a few ms; 3 s is far above x3
RETRY_S = 0.05

# " 23: ip    pd | lo // GPIO23 = input"   or   "26: op dh pn | hi // GPIO26 = output"
_LINE = re.compile(
    r"^\s*(?P<pin>\d+):\s+(?P<func>[a-z0-9]+)(?:\s+(?P<drive>d[hl]))?\s+(?P<pull>pu|pd|pn|--)?\s*"
    r"\|\s*(?P<level>hi|lo|--)\s*(?://\s*(?P<desc>.*))?$")


class GpioReadError(ValueError):
    pass


def parse_pins(text, allowed=ALLOWED):
    """'23,24,25-26' -> [23, 24, 25, 26]; None/'' -> every allowed pin. Refuses others."""
    if not text:
        return sorted(allowed)
    pins = set()
    for part in str(text).split(","):
        part = part.strip()
        m = re.fullmatch(r"(\d{1,2})(?:-(\d{1,2}))?", part)
        if not m:
            raise GpioReadError(f"bad pin list: {part!r}")
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if a > b:
            raise GpioReadError(f"bad range: {part!r}")
        for p in range(a, b + 1):
            if p not in allowed:
                raise GpioReadError(f"GPIO{p} is not a DUT-control pin")
            pins.add(p)
    return sorted(pins)


def parse_line(line, pin):
    """One pinctrl line -> dict, or None if it is not this pin's line."""
    m = _LINE.match(line or "")
    if not m or int(m.group("pin")) != pin:
        return None
    return {"pin": pin, "func": m.group("func"), "pull": m.group("pull") or "--",
            "level": m.group("level"), "raw": line.strip()}


class Reader:
    def __init__(self, run=subprocess.run, sleep=time.sleep, which=shutil.which):
        self._run, self._sleep = run, sleep
        self.available = which("pinctrl") is not None

    def _one(self, pin):
        last = "no answer"
        for i in range(ATTEMPTS):
            if i:
                self._sleep(RETRY_S)
            try:
                r = self._run(["pinctrl", "get", str(pin)], capture_output=True, text=True,
                              timeout=TIMEOUT_S, check=False)
            except subprocess.TimeoutExpired:
                last = "timeout"
                continue
            if r.returncode != 0:
                last = f"pinctrl exit {r.returncode}"
                continue
            for line in (r.stdout or "").splitlines():
                got = parse_line(line, pin)
                if got:
                    return got
            last = "unrecognised pinctrl output"
        return {"pin": pin, "error": last}

    def read(self, pins):
        return {"pins": [self._one(p) for p in pins]}
