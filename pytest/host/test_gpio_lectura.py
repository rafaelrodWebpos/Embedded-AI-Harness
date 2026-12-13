"""villa: bench-gpio-read — read-only pinctrl reading of the DUT-control GPIOs (2026-12-13)."""
import pathlib
import subprocess

import pytest

import gpio_lectura as gl

ROOT = pathlib.Path(__file__).resolve().parents[2]
PORTAL_SRC = (ROOT / "pi" / "portal.py").read_text()


class R:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout = rc, out


def fake_run(answers):
    """answers: pin -> list of (rc, out) or 'timeout', consumed in order. Records every call."""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        assert cmd[:2] == ["pinctrl", "get"] and len(cmd) == 3, f"only 'pinctrl get <pin>' allowed: {cmd}"
        assert kw.get("timeout", 0) >= 1.0
        a = answers[int(cmd[2])].pop(0)
        if a == "timeout":
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return R(*a)
    return run, calls


def reader(answers):
    run, calls = fake_run(answers)
    return gl.Reader(run=run, sleep=lambda s: None, which=lambda n: "/usr/bin/pinctrl"), calls


# --- pins -----------------------------------------------------------------------

def test_pin_list_and_default():
    assert gl.parse_pins("23,24,25-26") == [23, 24, 25, 26]
    assert gl.parse_pins("26,23,23") == [23, 26]
    assert gl.parse_pins("") == list(range(16, 28)) and gl.parse_pins(None) == list(range(16, 28))


@pytest.mark.parametrize("text", ["2", "3", "5", "28", "15-17", "23;24", "x", "26-23", "023x", "-1"])
def test_pins_outside_the_dut_set_or_malformed_are_refused(text):
    with pytest.raises(gl.GpioReadError):
        gl.parse_pins(text)


# --- parsing --------------------------------------------------------------------

@pytest.mark.parametrize("line,want", [
    ("23: ip    pd | lo // GPIO23 = input", ("ip", "pd", "lo")),
    (" 24: ip    pu | hi // GPIO24 = input", ("ip", "pu", "hi")),
    ("26: op dh pn | hi // GPIO26 = output", ("op", "pn", "hi")),
    ("25: no    pd | -- // GPIO25 = none", ("no", "pd", "--")),
    ("18: a5    pn | lo // GPIO18 = PWM0_CHAN2", ("a5", "pn", "lo")),
])
def test_pinctrl_lines(line, want):
    pin = int(line.split(":")[0])
    got = gl.parse_line(line, pin)
    assert (got["func"], got["pull"], got["level"]) == want and got["raw"] == line.strip()


def test_line_of_another_pin_or_garbage_is_not_taken():
    assert gl.parse_line("24: ip pu | hi // GPIO24 = input", 23) is None
    assert gl.parse_line("pinctrl: unknown gpio", 23) is None


# --- reading --------------------------------------------------------------------

def test_reads_each_pin_once_with_get_only():
    r, calls = reader({23: [(0, "23: ip    pd | lo // GPIO23 = input\n")],
                       24: [(0, "24: ip    pu | hi // GPIO24 = input\n")]})
    out = r.read([23, 24])["pins"]
    assert [(p["pin"], p["level"], p["pull"]) for p in out] == [(23, "lo", "pd"), (24, "hi", "pu")]
    assert calls == [["pinctrl", "get", "23"], ["pinctrl", "get", "24"]]


def test_a_single_miss_is_retried_not_reported():
    r, calls = reader({25: ["timeout", (1, ""), (0, "25: ip pd | lo // GPIO25 = input")]})
    assert r.read([25])["pins"][0]["level"] == "lo" and len(calls) == 3


def test_three_misses_report_error_but_other_pins_still_answer():
    r, _ = reader({25: ["timeout", "timeout", "timeout"], 26: [(0, "26: ip pd | hi // GPIO26 = input")]})
    out = r.read([25, 26])["pins"]
    assert out[0] == {"pin": 25, "error": "timeout"} and out[1]["level"] == "hi"


def test_unrecognised_output_is_an_error_after_retries():
    r, calls = reader({23: [(0, "???")] * 3})
    assert r.read([23])["pins"][0]["error"] == "unrecognised pinctrl output" and len(calls) == 3


def test_no_pinctrl_means_not_available():
    assert gl.Reader(which=lambda n: None).available is False


def test_module_never_writes():
    src = (ROOT / "pi" / "gpio_lectura.py").read_text()
    for bad in ('"set"', "'set'", "request_lines", "gpiod", "set_value", "/sys/class/gpio"):
        assert bad not in src, bad


# --- wiring ---------------------------------------------------------------------

def test_route_is_get_only_with_501_and_400():
    i = PORTAL_SRC.index('elif path == "/api/gpio/read":')
    assert PORTAL_SRC.rfind("def do_GET", 0, i) > PORTAL_SRC.rfind("def do_POST", 0, i)
    block = PORTAL_SRC[i:i + 700]
    assert "501" in block and "400" in block and "GPIO_READ.read(pins)" in block
    assert PORTAL_SRC.count('"/api/gpio/read"') == 1


def test_capability_install_and_way_back():
    assert 'caps.append("bench-gpio-read")' in PORTAL_SRC
    inst = (ROOT / "pi" / "install.sh").read_text()
    back = (ROOT / "pi" / "scripts" / "harness-volver-original.sh").read_text()
    assert "/usr/local/bin/gpio_lectura.py" in inst
    assert back.count("/usr/local/bin/gpio_lectura.py") >= 2 and "bench-gpio-read" in back
