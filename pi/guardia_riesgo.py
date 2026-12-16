"""Guardia de riesgo del banco (reglas 4.1, 4.11 y 4.12 del propietario, 13-dic-2026).

Lógica pura (sin red, sin disco, sin hardware) para que corra en el nivel host. El portal la
llama en POST /api/test/update; el cliente (pytest/testbench_driver.py) manda el nivel de cada
prueba, que sale de `nivel:` del plan del proyecto.

Reglas:
  1. Cada prueba que va a usar el banco (`current`) declara su `nivel`: critico / importante / confort.
     Sin nivel, o con un valor que no es ninguno de los tres, se rechaza (falla cerrado).
  2. CONFORT no usa el banco (regla 4.1): solo CI. Se rechaza con 409.
  3. Tope de fallas de hardware (regla 4.11): `result` con `causa: "hardware"` y resultado FAIL
     cuenta. Con N seguidas (por defecto 2) la guardia queda en «aparcar»: no se acepta otra
     prueba hasta `reanudar` con un motivo escrito. Un PASS o un FAIL que no es de hardware
     reinicia la cuenta; SKIP y XFAIL no la tocan.
  4. El estado vive en memoria del portal: dura mientras el portal corre, también entre sesiones
     de prueba (cerrar y abrir otra sesión no libera el tope).
Devuelve siempre (código_http, mensaje | None): 200 y None si pasa.
"""
import threading
import unicodedata

NIVELES = ("critico", "importante", "confort")
TOPE_FALLAS_HW = 2


def normalizar_nivel(valor):
    """«Crítico», «CRITICO» y «critico» valen igual; lo que no es un nivel conocido da None."""
    if not isinstance(valor, str):
        return None
    sin_tilde = "".join(c for c in unicodedata.normalize("NFD", valor) if unicodedata.category(c) != "Mn")
    v = sin_tilde.strip().lower()
    return v if v in NIVELES else None


class Guardia:
    def __init__(self, tope=TOPE_FALLAS_HW):
        self.tope = tope
        self._lock = threading.Lock()
        self.fallas_hw_seguidas = 0
        self.aparcada = False
        self.motivo_reanudar = None

    def estado(self):
        with self._lock:
            return {"aparcada": self.aparcada, "fallas_hw_seguidas": self.fallas_hw_seguidas,
                    "tope": self.tope, "reanudada_con": self.motivo_reanudar}

    def _rechazo_por_aparcada(self):
        return (409, f"aparcar, regla 4.11: {self.fallas_hw_seguidas} fallas de hardware seguidas; "
                     "no se acepta otra prueba hasta reanudar con un motivo escrito")

    def revisar(self, cuerpo):
        """Revisa un cuerpo de /api/test/update antes de aplicarlo."""
        with self._lock:
            if cuerpo.get("end"):
                return 200, None                      # cerrar una sesión siempre se puede
            if "reanudar" in cuerpo:
                reanudar = cuerpo["reanudar"]
                if not isinstance(reanudar, str) or len(reanudar.strip()) < 10:
                    return 400, "reanudar pide un motivo escrito (al menos 10 caracteres)"
                self.aparcada = False
                self.fallas_hw_seguidas = 0
                self.motivo_reanudar = reanudar.strip()[:200]
                return 200, None

            # Una prueba que va a usar el banco: el paso actual lleva su nivel. El inicio de sesión
            # (`spec`) es de toda la suite: solo mira el tope, y si trae nivel también lo valida.
            actual = cuerpo.get("current")
            es_prueba = isinstance(actual, dict) and bool(actual)
            if "spec" in cuerpo or es_prueba:
                if self.aparcada:
                    return self._rechazo_por_aparcada()
                fuente = actual if es_prueba else cuerpo
                crudo = fuente.get("nivel")
                nivel = normalizar_nivel(crudo)
                if nivel is None and (es_prueba or crudo is not None):
                    return 409, ("falta el nivel de riesgo de la prueba (regla 4.12): critico, "
                                 "importante o confort, sacado de `nivel:` del plan")
                if nivel == "confort":
                    return 409, "CONFORT no usa el banco (regla 4.1): solo CI"

            resultado = cuerpo.get("result")
            if isinstance(resultado, dict):
                veredicto = str(resultado.get("result", "")).strip().upper()
                if veredicto == "FAIL" and resultado.get("causa") == "hardware":
                    self.fallas_hw_seguidas += 1
                    if self.fallas_hw_seguidas >= self.tope:
                        self.aparcada = True
                elif veredicto in ("PASS", "FAIL"):
                    self.fallas_hw_seguidas = 0
            return 200, None
