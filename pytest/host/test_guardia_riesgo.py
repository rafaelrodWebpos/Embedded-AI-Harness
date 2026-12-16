"""Guardia de riesgo del banco (pi/guardia_riesgo.py; reglas 4.1, 4.11 y 4.12 del propietario)."""
import pathlib
import re

import pytest

import guardia_riesgo as gr

RAIZ = pathlib.Path(__file__).resolve().parents[2]


def paso(nivel="importante", id_="T-1"):
    cur = {"id": id_, "name": "n", "step": "s", "manual": False}
    if nivel is not None:
        cur["nivel"] = nivel
    return {"current": cur}


def res(veredicto, causa=None):
    r = {"id": "T-1", "name": "n", "result": veredicto, "details": ""}
    if causa:
        r["causa"] = causa
    return {"result": r}


def hw_fail():
    return res("FAIL", "hardware")


class TestNivel:
    @pytest.mark.parametrize("n", ["critico", "CRITICO", "Crítico", " importante ", "IMPORTANTE"])
    def test_critico_e_importante_pasan(self, n):
        assert gr.Guardia().revisar(paso(n)) == (200, None)

    @pytest.mark.parametrize("n", ["confort", "CONFORT", "Confort"])
    def test_confort_no_usa_el_banco(self, n):
        codigo, msg = gr.Guardia().revisar(paso(n))
        assert codigo == 409 and "CONFORT" in msg and "4.1" in msg

    @pytest.mark.parametrize("n", [None, "", "alto", "urgente", 3, ["critico"]])
    def test_sin_nivel_o_desconocido_falla_cerrado(self, n):
        codigo, msg = gr.Guardia().revisar(paso(n))
        assert codigo == 409 and "nivel" in msg

    def test_inicio_de_sesion_no_exige_nivel_pero_valida_el_que_trae(self):
        g = gr.Guardia()
        assert g.revisar({"spec": "suite", "phase": "p", "total": 3}) == (200, None)
        assert g.revisar({"spec": "suite", "nivel": "confort"})[0] == 409
        assert g.revisar({"spec": "suite", "nivel": "raro"})[0] == 409

    def test_resultados_y_cierre_no_piden_nivel(self):
        g = gr.Guardia()
        assert g.revisar(res("PASS")) == (200, None)
        assert g.revisar({"end": True}) == (200, None)
        assert g.revisar({"phase": "x"}) == (200, None)

    def test_paso_vacio_no_cuenta_como_prueba(self):
        # current: None lo manda el portal al registrar un resultado; no es una prueba nueva
        assert gr.Guardia().revisar({"current": None}) == (200, None)


class TestTopeDeFallasDeHardware:
    def test_una_falla_de_hardware_no_aparca(self):
        g = gr.Guardia()
        g.revisar(hw_fail())
        assert not g.estado()["aparcada"]
        assert g.revisar(paso()) == (200, None)

    def test_dos_seguidas_aparcan_y_rechazan_la_siguiente(self):
        g = gr.Guardia()
        g.revisar(hw_fail())
        g.revisar(hw_fail())
        assert g.estado()["aparcada"] and g.estado()["fallas_hw_seguidas"] == 2
        codigo, msg = g.revisar(paso("critico"))
        assert codigo == 409 and "aparcar" in msg and "4.11" in msg
        assert g.revisar({"spec": "otra"})[0] == 409

    def test_un_pass_reinicia_la_cuenta(self):
        g = gr.Guardia()
        g.revisar(hw_fail())
        g.revisar(res("PASS"))
        g.revisar(hw_fail())
        assert not g.estado()["aparcada"]

    def test_una_falla_que_no_es_de_hardware_reinicia_la_cuenta(self):
        g = gr.Guardia()
        g.revisar(hw_fail())
        g.revisar(res("FAIL"))                      # fallo de firmware, no del banco de juguete
        g.revisar(hw_fail())
        assert not g.estado()["aparcada"]

    def test_skip_y_xfail_no_tocan_la_cuenta(self):
        g = gr.Guardia()
        g.revisar(hw_fail())
        g.revisar(res("SKIP"))
        g.revisar(res("XFAIL"))
        g.revisar(hw_fail())
        assert g.estado()["aparcada"]

    def test_causa_hardware_en_un_pass_no_cuenta(self):
        g = gr.Guardia()
        for _ in range(3):
            g.revisar(res("PASS", "hardware"))
        assert g.estado()["fallas_hw_seguidas"] == 0

    def test_cerrar_la_sesion_no_libera_el_tope(self):
        g = gr.Guardia()
        g.revisar(hw_fail())
        g.revisar(hw_fail())
        assert g.revisar({"end": True}) == (200, None)
        assert g.revisar({"spec": "nueva"})[0] == 409

    def test_tope_configurable(self):
        g = gr.Guardia(tope=3)
        g.revisar(hw_fail())
        g.revisar(hw_fail())
        assert not g.estado()["aparcada"]
        g.revisar(hw_fail())
        assert g.estado()["aparcada"]


class TestReanudar:
    def _aparcada(self):
        g = gr.Guardia()
        g.revisar(hw_fail())
        g.revisar(hw_fail())
        return g

    @pytest.mark.parametrize("motivo", ["", "   ", "corto", None, 5])
    def test_sin_motivo_escrito_no_libera(self, motivo):
        g = self._aparcada()
        assert g.revisar({"reanudar": motivo})[0] == 400
        assert g.estado()["aparcada"]

    def test_con_motivo_libera_y_queda_anotado(self):
        g = self._aparcada()
        assert g.revisar({"reanudar": "pieza cambiada; CRÍTICO sin equipo real, justificado al PM"}) == (200, None)
        e = g.estado()
        assert not e["aparcada"] and e["fallas_hw_seguidas"] == 0 and "justificado" in e["reanudada_con"]
        assert g.revisar(paso()) == (200, None)


class TestPortalYCliente:
    def test_el_portal_llama_a_la_guardia_antes_de_aplicar_el_cuerpo(self):
        src = (RAIZ / "pi" / "portal.py").read_text(encoding="utf-8")
        cuerpo = src[src.index("def _handle_test_update"):]
        cuerpo = cuerpo[:cuerpo.index("# -- GPIO handlers --")]
        assert "_guardia.revisar(body)" in cuerpo
        assert cuerpo.index("_guardia.revisar(body)") < cuerpo.index("_test_session = None")
        assert re.search(r"codigo != 200", cuerpo)

    def test_el_instalador_copia_el_modulo(self):
        assert "guardia_riesgo.py" in (RAIZ / "pi" / "install.sh").read_text(encoding="utf-8")

    def test_nivel_del_plan(self, tmp_path):
        pytest.importorskip("yaml")
        import sys
        sys.path.insert(0, str(RAIZ / "pytest"))
        from testbench_driver import nivel_del_plan
        plan = tmp_path / "plan.yaml"
        plan.write_text("tests:\n- id: TC-A\n  nivel: critico\n- id: TC-B\n  tier: host\n", encoding="utf-8")
        assert nivel_del_plan(str(plan), "TC-A") == "critico"
        assert nivel_del_plan(str(plan), "TC-B") is None          # sin nivel: la guardia lo rechaza
        assert nivel_del_plan(str(plan), "TC-Z") is None
