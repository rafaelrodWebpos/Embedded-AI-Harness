"""gpio-test's checked_at carries its UTC offset (never a bare local time), whatever the Pi's zone."""
import ast
import pathlib
import re
import time
from datetime import datetime

import pytest

PORTAL = pathlib.Path(__file__).resolve().parents[2] / "pi" / "portal.py"
SRC = PORTAL.read_text(encoding="utf-8")


def _helper():
    tree = ast.parse(SRC)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_now_local_iso")
    ns = {"datetime": datetime}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(PORTAL), "exec"), ns)
    return ns["_now_local_iso"]


@pytest.mark.parametrize("zone,offset", [("UTC", "+00:00"), ("America/Santo_Domingo", "-04:00"),
                                         ("Asia/Kolkata", "+05:30")])
def test_checked_at_has_offset(zone, offset, monkeypatch):
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        v = _helper()()
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d", v), v
        assert v.endswith(offset)
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_gpio_wiring_uses_helper():
    assert '"checked_at": _now_local_iso(),' in SRC
    assert 'time.strftime("%Y-%m-%dT%H:%M:%S")' not in SRC
