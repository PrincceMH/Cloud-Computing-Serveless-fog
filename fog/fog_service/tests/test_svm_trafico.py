"""SVM de tráfico de red, monitor de ventanas, comparación fog vs. nube y orden del botón."""
import json
from pathlib import Path

import numpy as np
import pytest

import comparacion
import ordenes
import svm_trafico as svm
import trafico

V0 = json.loads((Path(svm.__file__).with_name("modelo_svm_v0.json")).read_text(encoding="utf-8"))


# Modelo
def test_v0_es_valido_y_documenta_que_es_sintetico():
    svm.validar(V0)
    assert V0["version"] == "v0" and "sintético" in V0["origen"]
    assert V0["metricas"]["f1"] >= 0.95


def test_numpy_decide_igual_que_sklearn():
    pytest.importorskip("sklearn")
    from sklearn.preprocessing import StandardScaler
    from sklearn.svm import SVC

    rng = np.random.default_rng(3)
    X = np.vstack([svm.normales_sinteticas(200, rng), svm.ataques_sinteticos(200, rng)])
    y = [0] * 200 + [1] * 200
    modelo = svm.entrenar(X, y, "vt", "prueba")
    Z = svm.transformar(X)
    esc = StandardScaler().fit(Z)
    ref = SVC(kernel="rbf", C=10.0, gamma="scale", class_weight="balanced").fit(esc.transform(Z), y)
    prueba = np.vstack([svm.normales_sinteticas(50, rng), svm.ataques_sinteticos(50, rng)])
    esperado = ref.decision_function(esc.transform(svm.transformar(prueba)))
    assert np.allclose(svm.ModeloSVM(modelo).decision(prueba), esperado, atol=1e-3)


def test_v0_separa_el_esp32_de_los_ataques():
    m = svm.ModeloSVM(V0)
    esp32 = [0.4, 40.0, 100.0, 0.05, 0, 0, 0]          # 2 mensajes de ~100 B en 5 s
    silencio = [0, 0, 0, 0, 0, 0, 0]
    inundacion = [100.0, 6000.0, 60.0, 0.002, 1, 0, 0]
    gigantes = [2.0, 40000.0, 20000.0, 0.1, 1, 5, 0]
    rafaga = [6.0, 70.0, 12.0, 0.05, 30, 0, 0]
    assert not m.puntuar(esp32)["anomalo"] and not m.puntuar(silencio)["anomalo"]
    for x in (inundacion, gigantes, rafaga):
        r = m.puntuar(x)
        assert r["anomalo"] and r["puntaje"] > 0.5, x


def test_metricas_y_matriz_de_confusion():
    m = svm.metricas([1, 1, 0, 0, 1], [1, 0, 0, 1, 1])
    assert (m["vp"], m["fn"], m["fp"], m["vn"]) == (2, 1, 1, 1)
    assert m["precision"] == 0.667 and m["recall"] == 0.667 and m["f1"] == 0.667
    assert svm.metricas([0, 0], [0, 0])["precision"] is None


@pytest.mark.parametrize("roto", [{}, {**V0, "formato": "otro"}, {**V0, "features": ["a"]},
                                  {**V0, "svm": {**V0["svm"], "coef": []}}])
def test_modelo_invalido_se_rechaza(roto):
    with pytest.raises(ValueError):
        svm.ModeloSVM(roto)


# Monitor de ventanas del broker
class Reloj:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_monitor_ignora_clientes_internos_y_cuenta_lo_raro():
    reloj = Reloj()
    mon = trafico.MonitorTrafico(("fog-a-local", "puente-hivemq-"), reloj=reloj)
    datos = lambda seq: json.dumps({"id": "nodo1", "seq": seq, "t1": 20}).encode()  # noqa: E731
    mon.conexion("puente-hivemq-1")
    mon.mensaje("fog-a-local", "fogguard/lecturas/valle", b"{}")
    mon.conexion("esp32-nodo1-aa")
    for seq in (1, 2, 4, 4):          # Un salto y una repetición
        reloj.t += 1
        mon.mensaje("esp32-nodo1-aa", "unsa/meral/fog/datos", datos(seq))
    mon.mensaje("esp32-nodo1-aa", "unsa/meral/fog/datos", b"\x00no-json")
    v = mon.cerrar()
    x = dict(zip(svm.FEATURES, v["x"]))
    assert v["n"] == 5 and x["conexiones"] == 1 and x["invalidos"] == 1 and x["seq_anomalos"] == 2
    assert v["sim"] is False
    assert mon.cerrar()["n"] == 0  # Cada ventana empieza de cero


def test_ventana_del_simulador_queda_marcada():
    mon = trafico.MonitorTrafico(("fog-a-local",))
    mon.conexion(f"{trafico.PREFIJO_SIM}-con1-9")
    mon.mensaje(f"{trafico.PREFIJO_SIM}-con1-9", trafico.TOPICO_SIM, b'{"id":"sim"}')
    assert mon.cerrar()["sim"] is True


def test_evaluar_y_explicar_en_lenguaje_simple():
    ventanas = ([{"t": i * 5.0, "sim": False, "anomalo": False, "puntaje": 0.01} for i in range(6)]
                + [{"t": 30 + i * 5.0, "sim": True, "anomalo": i > 0, "puntaje": 0.9} for i in range(6)])
    r = trafico.evaluar(ventanas)
    assert r["detectado"] and r["ventanas_ataque"] == 6 and r["detectadas"] == 5
    assert r["recall"] == 0.833 and r["precision"] == 1.0 and r["segundos_hasta_detectar"] == 10.0
    texto = trafico.explicar(r)
    assert texto.startswith("Sí, lo detectó a los 10.0 s") and "precisión 100 %" in texto
    assert trafico.explicar(trafico.evaluar([])).startswith("No se registraron")


# Comparación fog vs. nube
def test_comparador_mide_cada_salto_e_ignora_lat_negativa():
    publicados = []
    reloj = Reloj()
    comp = comparacion.Comparador("fog-a", lambda t, d: publicados.append((t, d)) or True,
                                  cada_s=10, reloj=reloj)
    comando = {"rociadores": 0, "ventilacion": 1, "deshumidificador": 0}
    comp.decision_local({"seq": 1, "t1": 31, "lat": 14}, comando, {}, 1000.0, 1000.002, 1000.003)
    comp.decision_local({"seq": 2, "t1": 31, "lat": -1}, comando, {}, 1002.0, 1002.001, 1002.002)
    assert len(publicados) == 1 and publicados[0][0] == "fogguard/fog-a/decision/solicitud"
    sol = publicados[0][1]
    reloj.t = 1000.4
    muestra = comp.respuesta({"id": sol["id"], "comando": comando,
                              "t_iot_recibe": sol["t_fog_publica"] + 150,
                              "t_lambda_decide": sol["t_fog_publica"] + 200})
    saltos = {s["salto"]: s["ms"] for s in muestra["saltos"]}
    assert saltos["fog publica → IoT Core recibe"] == 150 and muestra["coincide"]
    r = comp.resumen(ahora=1001.0)
    assert r["fog_ms"] == 14.0 and r["muestras_fog"] == 2 and r["nube_ida_vuelta_ms"] is not None
    assert comp.respuesta({"id": "desconocido"}) is None


# Nodo fog: ventana anómala → alerta trafico_anomalo y lote para S3
@pytest.fixture
def nodo(tmp_path, monkeypatch):
    import fog

    monkeypatch.setenv("AWS_DESHABILITADO", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NODE_ID", "fog-a")
    n = fog.NodoFog(fog.Config())
    n.trafico = trafico.MonitorTrafico(("fog-a-local",))
    n.publicados = []
    n.local.publish = lambda topico, payload, qos=0, retain=False: \
        n.publicados.append((topico, payload))
    yield n
    n.buffer.cerrar()


def test_ventana_anomala_alerta_en_la_zona_red_y_se_sube_en_lotes(nodo):
    normal = {"t": 1000.0, "ts": "2026-12-07T10:00:00Z", "x": [0.4, 40.0, 100.0, 0.05, 0, 0, 0],
              "sim": False, "n": 2}
    nodo.procesar_ventana(dict(normal))
    assert not [t for t, _ in nodo.publicados if "alertas" in t]
    ataque = {**normal, "t": 1005.0, "x": [2.0, 40000.0, 20000.0, 0.1, 1, 5, 0], "sim": True, "n": 10}
    nodo.procesar_ventana(ataque)
    (topico, payload), = [(t, p) for t, p in nodo.publicados if "alertas" in t]
    alerta = json.loads(payload)
    assert topico.endswith("/red") and alerta["tipo"] == "trafico_anomalo"
    assert "tamaño medio del mensaje alto" in alerta["mensaje"] or "inválidos alto" in alerta["mensaje"]
    assert nodo.estado_trafico["anomalo"] and nodo.estado_trafico["anomalas_min"] == 1
    for i in range(10):
        nodo.procesar_ventana({**normal, "t": 1010.0 + 5 * i})
    assert nodo.buffer.tamano() >= 1  # 12 ventanas → un lote a fogguard/fog-a/trafico


# Orden del botón
class AppFalsa:
    def __init__(self, con_monitor=False):
        self.respuestas = []
        self.trafico = trafico.MonitorTrafico(("x",)) if con_monitor else None

    def responder(self, datos, directo=False):
        self.respuestas.append(datos)


def test_orden_distinta_de_trafico_responde_error():
    app = AppFalsa()
    ordenes.Ordenes(app).recibir({"id": "a1", "accion": "corte"})
    assert app.respuestas[0]["estado"] == "error" and "trafico" in app.respuestas[0]["detalle"]


def test_fog_sin_monitor_no_simula():
    app = AppFalsa()
    r = ordenes.Ordenes(app).trafico("a2")
    assert r["estado"] == "error" and "fog local" in r["detalle"]


def test_id_invalido_se_ignora():
    app = AppFalsa()
    ordenes.Ordenes(app).recibir({"id": "../x y", "accion": "trafico"})
    assert app.respuestas == []
