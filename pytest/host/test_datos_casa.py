"""Escáner de datos de la casa (tools/ci/datos_casa.py): su autoprueba con negativos corre en la CI."""
import pathlib
import subprocess
import sys

ESCANER = pathlib.Path(__file__).resolve().parents[2] / "tools" / "ci" / "datos_casa.py"


def test_autoprueba_del_escaner():
    r = subprocess.run([sys.executable, str(ESCANER), "autoprueba"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
