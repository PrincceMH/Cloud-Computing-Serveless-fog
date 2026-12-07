"""Lambda fogguard-decision-nube: mismas reglas que el fog y respuesta por IoT Core."""
import json
import sys

import pytest

from falsos import RAIZ, Registro, cargar

sys.path.insert(0, str(RAIZ / "fog" / "puente"))
import puente_hivemq  # noqa: E402


@pytest.fixture(scope="module")
def decision():
    return cargar("decision_nube")


@pytest.mark.parametrize("lectura,previo", [
    ({"t1": 31, "h1": 50, "t2": 20, "h2": 50, "llama": 0}, {}),
    ({"t1": 29.5, "h1": 63, "t2": 20, "h2": 50, "llama": 0}, {"ventilacion": 1, "deshumidificador": 1}),
    ({"t1": 28, "h1": 61, "t2": 20, "h2": 50, "llama": 1}, {"ventilacion": 1, "deshumidificador": 1}),
    ({"t1": None, "h1": None, "t2": 20, "h2": 70, "llama": 0}, {}),
    ({"t1": "nan", "h1": 120, "t2": None, "h2": None, "llama": 0}, {"ventilacion": 1}),
])
def test_decide_igual_que_el_fog(decision, lectura, previo):
    nube = decision.decidir({**lectura, "previo": previo})
    assert set(nube) == {"rociadores", "ventilacion", "deshumidificador"}
    assert nube["rociadores"] == (1 if lectura["llama"] else 0)
    assert decision.VENT_ENCENDER == 30.0 and decision.DESH_APAGAR == 62.0
    if lectura["t1"] == 31:
        assert nube["ventilacion"] == 1
    if lectura["t1"] == 29.5:
        assert nube["ventilacion"] == 1 and nube["deshumidificador"] == 1  # Histéresis
    if lectura["t1"] == 28:
        assert nube["ventilacion"] == 0 and nube["deshumidificador"] == 0


def test_misma_secuencia_de_comandos_que_el_puente(decision):
    control = puente_hivemq.ControlActuadores()
    previo = {}
    for t, h, llama in [(25, 50, 0), (30.5, 60, 0), (29.5, 66, 0), (28.9, 63, 1), (28, 61, 0),
                        (None, None, 0), (90, -5, "1"), (31, 70, 0)]:
        lectura = {"t1": t, "h1": h, "t2": None, "h2": None, "llama": llama}
        nube = decision.decidir({**lectura, "previo": previo})
        fog, _ = control.actualizar(lectura)
        assert nube == {k: fog[k] for k in nube}, lectura
        previo = nube


def test_responde_por_iot_con_las_marcas_de_tiempo(decision, monkeypatch):
    iot = Registro()
    monkeypatch.setitem(decision._clientes, "iot-data", iot)
    r = decision.handler({"id": "1-5", "nodo": "fog-a", "t1": 35, "t_iot_recibe": 1000,
                          "previo": {}, "llama": 0}, None)
    assert r["ok"] and r["comando"]["ventilacion"] == 1
    metodo, kw = iot.llamadas[0]
    assert kw["topic"] == "fogguard/fog-a/decision/respuesta"
    cuerpo = json.loads(kw["payload"])
    assert cuerpo["t_iot_recibe"] == 1000 and cuerpo["t_lambda_decide"] > 1000


def test_solicitud_invalida_no_publica(decision, monkeypatch):
    iot = Registro()
    monkeypatch.setitem(decision._clientes, "iot-data", iot)
    assert decision.handler({"nodo": "../x", "id": "1"}, None) == {"ok": False}
    assert not iot.llamadas
