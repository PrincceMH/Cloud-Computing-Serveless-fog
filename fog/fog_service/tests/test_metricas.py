"""Pruebas de las métricas del nodo fog: /proc, periodos, resúmenes, latidos y eventos."""
import json

import pytest

import fog
import metricas


def escribir(ruta, texto):
    ruta.write_text(texto, encoding="ascii")
    return str(ruta)


# CPU y RAM desde /proc

def test_cpu_por_diferencia_entre_muestras(tmp_path):
    stat = tmp_path / "stat"
    escribir(stat, "cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3 4\n")
    antes = metricas.leer_cpu(str(stat))
    assert antes == (800, 1000)
    escribir(stat, "cpu  200 0 200 1300 100 0 0 0 0 0\n")
    despues = metricas.leer_cpu(str(stat))
    # 800 ticks nuevos, 600 ociosos: 25 % de uso
    assert metricas.porcentaje_cpu(antes, despues) == 25.0


@pytest.mark.parametrize("contenido", ["", "intr 1 2 3\n", "cpu x y z w\n"])
def test_cpu_ilegible_es_none(tmp_path, contenido):
    assert metricas.leer_cpu(escribir(tmp_path / "stat", contenido)) is None


def test_cpu_sin_muestras_o_sin_tiempo_es_none():
    assert metricas.porcentaje_cpu(None, (1, 2)) is None
    assert metricas.porcentaje_cpu((5, 10), (5, 10)) is None


def test_ram_con_memavailable(tmp_path):
    ruta = escribir(tmp_path / "meminfo",
                    "MemTotal:  1000000 kB\nMemFree: 100000 kB\nMemAvailable:  250000 kB\n")
    assert metricas.porcentaje_ram(ruta) == 75.0


def test_ram_sin_archivo_es_none(tmp_path):
    assert metricas.porcentaje_ram(str(tmp_path / "no-existe")) is None
    assert metricas.porcentaje_ram(escribir(tmp_path / "m", "MemTotal: 10 kB\n")) is None


def test_reduccion():
    assert metricas.reduccion(30, 2) == 93.3
    assert metricas.reduccion(0, 0) is None
    assert metricas.reduccion(1, 2) == 0.0


# Periodo de resumen

class Reloj:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_periodo_con_latencias_y_tasa(tmp_path):
    reloj = Reloj()
    m = metricas.Medidor(str(tmp_path / "sin-stat"), str(tmp_path / "sin-meminfo"), reloj)
    for ms in (1.0, 2.0, 3.0):
        m.lectura(ms)
    m.alerta(4.0)
    reloj.t += 30
    datos = m.cerrar_periodo(resumenes=1, cola=7, atiende=["nodo1"])
    assert datos["lecturas"] == 3 and datos["resumenes"] == 1 and datos["eventos"] == 1
    assert datos["msg_min"] == 6.0
    assert datos["reduccion_pct"] == 66.7
    assert (datos["lat_proceso_ms_avg"], datos["lat_proceso_ms_max"]) == (2.0, 3.0)
    assert (datos["lat_alerta_ms_avg"], datos["lat_alerta_ms_max"]) == (4.0, 4.0)
    assert datos["cola"] == 7 and datos["atiende"] == ["nodo1"]
    # Sin /proc no se inventan valores
    assert datos["cpu_pct"] is None and datos["ram_pct"] is None


def test_periodo_vacio_no_inventa_latencias(tmp_path):
    reloj = Reloj()
    m = metricas.Medidor(str(tmp_path / "x"), str(tmp_path / "y"), reloj)
    m.lectura(1.0)
    reloj.t += 30
    m.cerrar_periodo(1, 0, [])
    reloj.t += 30
    datos = m.cerrar_periodo(0, 0, [])
    assert datos["lecturas"] == 0 and datos["msg_min"] == 0.0
    assert datos["reduccion_pct"] is None
    assert datos["lat_proceso_ms_avg"] is None and datos["lat_alerta_ms_max"] is None
    assert datos["lecturas_total"] == 1 and datos["resumenes_total"] == 1


# Nodo fog completo, sin red

@pytest.fixture
def nodo(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_DESHABILITADO", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NODE_ID", "fog-a")
    n = fog.NodoFog(fog.Config())
    n.publicados = []
    n.local.publish = lambda topico, payload, qos=0, retain=False: \
        n.publicados.append((topico, payload))
    yield n
    n.buffer.cerrar()


def lectura(**cambios):
    datos = {"estacion": "nodo1", "zona": "valle", "temp": 22.0, "hum": 50.0, "llama": 0,
             "seq": 1, "actuadores": {"rociadores": 0, "ventilacion": 1, "deshumidificador": 0}}
    datos.update(cambios)
    return json.dumps(datos).encode()


def cola(nodo):
    return [(topico, json.loads(payload)) for _, topico, payload in nodo.buffer.siguientes(100)]


def test_resumen_lleva_metricas_actuadores_y_estado(nodo):
    nodo._estado_estacion("pasarela-hivemq", "online")
    for i in range(3):
        nodo.procesar_lectura(lectura(seq=i), "valle")
    nodo.generar_resumenes()
    (topico, resumen), = cola(nodo)
    assert topico == "fogguard/fog-a/resumen"
    assert resumen["zona"] == "valle" and resumen["n"] == 3
    assert isinstance(resumen["ts_ms"], int)
    assert resumen["actuadores"] == {"rociadores": 0, "ventilacion": 1, "deshumidificador": 0}
    m = resumen["metricas"]
    assert m["lecturas"] == 3 and m["resumenes"] == 1 and m["atiende"] == ["nodo1"]
    assert m["lat_proceso_ms_avg"] is not None and m["lat_alerta_ms_avg"] is None
    assert resumen["estaciones_estado"]["pasarela-hivemq"]["estado"] == "online"
    assert resumen["estaciones_estado"]["nodo1"]["hace_s"] >= 0


def test_sin_lecturas_se_envia_un_latido_sin_zona(nodo):
    nodo.generar_resumenes()
    (_, latido), = cola(nodo)
    assert latido["latido"] is True and "zona" not in latido
    assert latido["metricas"]["lecturas"] == 0 and latido["metricas"]["atiende"] == []


def test_actuadores_invalidos_no_se_reenvian(nodo):
    nodo.procesar_lectura(lectura(actuadores={"rociadores": True, "ventilacion": 0,
                                              "deshumidificador": 0}), "valle")
    nodo.generar_resumenes()
    (_, resumen), = cola(nodo)
    assert "actuadores" not in resumen


def test_evento_lleva_latencia_local_y_ts_ms(nodo):
    nodo.procesar_lectura(lectura(llama=1), "valle")
    eventos = [d for t, d in cola(nodo) if t.endswith("/eventos")]
    assert eventos and eventos[0]["tipo"] == "fuego"
    assert eventos[0]["latencia_local_ms"] >= 0 and isinstance(eventos[0]["ts_ms"], int)
    assert nodo.publicados[0][0] == "fogguard/alertas/local/valle"
    assert nodo.medidor.cerrar_periodo(0, 0, [])["lat_alerta_ms_max"] is not None


def test_lectura_descartada_tambien_se_cuenta(nodo):
    nodo.procesar_lectura(b"no es json", "valle")
    assert nodo.medidor.cerrar_periodo(0, 0, [])["lecturas"] == 1


def test_salud_incluye_metricas(nodo):
    assert nodo.salud()["metricas"] is None
    nodo.generar_resumenes()
    assert nodo.salud()["metricas"]["lecturas"] == 0
