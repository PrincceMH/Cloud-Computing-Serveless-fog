"""Pruebas de la lógica pura del fog: limpieza, reglas de detección y antirrebote."""
import math

import pytest

import ml

T0 = 1_764_866_400.0  # Instante de referencia (epoch en segundos)


def lectura(temp=22.0, hum=60.0, llama=0, zona="valle", estacion="esp32-01", ts=T0, **extra):
    datos = {"estacion": estacion, "zona": zona, "temp": temp, "hum": hum,
             "llama": llama, "ts": ts}
    datos.update(extra)
    return datos


def tipos(alertas):
    return {a["tipo"]: a["nivel"] for a in alertas}


# Limpieza

class TestLimpieza:
    def test_lectura_normal_pasa(self):
        limpia, motivo = ml.limpiar(lectura(seq=3, rssi=-60), ahora=T0)
        assert motivo is None
        assert limpia["temp"] == 22.0 and limpia["hum"] == 60.0
        assert limpia["seq"] == 3 and limpia["rssi"] == -60

    @pytest.mark.parametrize("temp,hum", [
        (float("nan"), 50.0), (20.0, float("nan")), (None, 50.0), ("abc", 50.0),
        (-41.0, 50.0), (81.0, 50.0), (20.0, -1.0), (20.0, 100.5),
    ])
    def test_descarta_nan_y_fuera_de_rango(self, temp, hum):
        limpia, motivo = ml.limpiar(lectura(temp=temp, hum=hum), ahora=T0)
        assert limpia is None
        assert motivo

    def test_limites_del_rango_son_validos(self):
        assert ml.limpiar(lectura(temp=-40.0, hum=0.0), ahora=T0)[0] is not None
        assert ml.limpiar(lectura(temp=80.0, hum=100.0), ahora=T0)[0] is not None

    def test_descarta_salto_mayor_a_25_en_menos_de_5s(self):
        anterior = {"temp": 20.0, "ts": T0}
        limpia, motivo = ml.limpiar(lectura(temp=46.0, ts=T0 + 3), anterior, ahora=T0 + 3)
        assert limpia is None
        assert "salto" in motivo

    def test_acepta_salto_grande_si_pasaron_5s_o_mas(self):
        anterior = {"temp": 20.0, "ts": T0}
        limpia, _ = ml.limpiar(lectura(temp=46.0, ts=T0 + 5), anterior, ahora=T0 + 5)
        assert limpia is not None

    def test_acepta_salto_de_25_exactos(self):
        anterior = {"temp": 20.0, "ts": T0}
        assert ml.limpiar(lectura(temp=45.0, ts=T0 + 1), anterior, ahora=T0 + 1)[0] is not None

    @pytest.mark.parametrize("crudo,esperado", [
        (0, 0), (1, 1), (True, 1), (False, 0), ("1", 1), ("0", 0), ("true", 1),
        (2, 1), (0.0, 0), (None, 0), ("x", 0), (float("nan"), 0),
    ])
    def test_normaliza_llama(self, crudo, esperado):
        limpia, _ = ml.limpiar(lectura(llama=crudo), ahora=T0)
        assert limpia["llama"] == esperado

    def test_fuego_nunca_se_descarta_aunque_el_clima_sea_invalido(self):
        limpia, motivo = ml.limpiar(lectura(temp=float("nan"), hum=None, llama=1), ahora=T0)
        assert motivo is None
        assert limpia["llama"] == 1 and limpia["temp"] is None and limpia["hum"] is None

    def test_ts_ausente_o_desfasado_usa_el_del_fog(self):
        sin_ts = lectura()
        del sin_ts["ts"]
        assert ml.limpiar(sin_ts, ahora=T0)[0]["ts"] == T0
        # ESP32 sin NTP: manda un ts absurdo
        assert ml.limpiar(lectura(ts=12), ahora=T0)[0]["ts"] == T0

    def test_faltan_campos_obligatorios(self):
        assert ml.limpiar({"temp": 20}, ahora=T0)[0] is None
        assert ml.limpiar("no es dict", ahora=T0)[0] is None


# Reglas de detección

class TestFuego:
    def test_llama_es_critica(self, modelo):
        alertas = ml.evaluar(lectura(llama=1), [], modelo)
        assert tipos(alertas)["fuego"] == "critica"

    def test_fuego_con_clima_invalido_solo_dispara_fuego(self, modelo):
        limpia, _ = ml.limpiar(lectura(temp=None, llama=1), ahora=T0)
        assert tipos(ml.evaluar(limpia, [], modelo)) == {"fuego": "critica"}

    def test_sin_llama_y_clima_normal_no_hay_alertas(self, modelo):
        assert ml.evaluar(lectura(), [(T0 - 10, 21.5)], modelo) == []


class TestTemperatura:
    def test_temp_critica(self, modelo):
        assert tipos(ml.evaluar(lectura(temp=50.0), [], modelo))["temp_critica"] == "critica"
        assert "temp_critica" not in tipos(ml.evaluar(lectura(temp=49.9), [], modelo))

    def test_calor_rapido_dentro_de_la_ventana(self, modelo):
        historial = [(T0 - 50, 22.0), (T0 - 30, 24.0), (T0 - 10, 26.0)]
        alertas = ml.evaluar(lectura(temp=27.0), historial, modelo)
        assert tipos(alertas)["calor_rapido"] == "advertencia"

    def test_calor_rapido_ignora_lecturas_fuera_de_la_ventana(self, modelo):
        historial = [(T0 - 120, 15.0), (T0 - 30, 24.0)]  # El 15 °C es de hace 2 min
        assert "calor_rapido" not in tipos(ml.evaluar(lectura(temp=27.0), historial, modelo))

    def test_calor_rapido_justo_en_el_umbral(self, modelo):
        assert "calor_rapido" in tipos(ml.evaluar(lectura(temp=27.0), [(T0 - 5, 22.0)], modelo))
        assert "calor_rapido" not in tipos(
            ml.evaluar(lectura(temp=26.9), [(T0 - 5, 22.0)], modelo))

    def test_bajada_rapida_no_es_calor(self, modelo):
        assert "calor_rapido" not in tipos(ml.evaluar(lectura(temp=15.0), [(T0 - 5, 22.0)], modelo))


class TestHelada:
    def test_helada_advertencia(self, modelo):
        alertas = ml.evaluar(lectura(temp=1.5, hum=85.0, zona="altura"), [], modelo)
        assert tipos(alertas)["helada"] == "advertencia"

    def test_helada_critica(self, modelo):
        alertas = ml.evaluar(lectura(temp=-0.5, hum=90.0, zona="altura"), [], modelo)
        assert tipos(alertas)["helada"] == "critica"

    def test_frio_seco_no_es_helada(self, modelo):
        alertas = ml.evaluar(lectura(temp=1.0, hum=50.0, zona="altura"), [], modelo)
        assert "helada" not in tipos(alertas)

    def test_humedo_templado_no_es_helada(self, modelo):
        alertas = ml.evaluar(lectura(temp=2.1, hum=95.0, zona="altura"), [], modelo)
        assert "helada" not in tipos(alertas)


def test_validar_modelo(modelo):
    ml.validar_modelo(modelo)
    roto = dict(modelo)
    del roto["helada"]
    with pytest.raises(ValueError):
        ml.validar_modelo(roto)
    with pytest.raises(ValueError):
        ml.validar_modelo({**modelo, "temp_critica": "x"})
    with pytest.raises(ValueError):
        ml.validar_modelo({**modelo, "isolation_forest": "models/x.joblib"})


def test_acepta_el_formato_viejo_con_z_score(modelo):
    ml.validar_modelo({**modelo, "umbral_z": 3.0, "zonas": {"valle": {}}})


# Antirrebote y vuelta a ok

class TestAntirrebote:
    def test_suprime_repeticiones_dentro_de_30s(self):
        ar = ml.Antirrebote(30)
        assert ar.permitir("valle", "fuego", "critica", T0)
        assert not ar.permitir("valle", "fuego", "critica", T0 + 10)
        assert not ar.permitir("valle", "fuego", "critica", T0 + 29.9)
        assert ar.permitir("valle", "fuego", "critica", T0 + 30)

    def test_independiente_por_zona_y_tipo(self):
        ar = ml.Antirrebote(30)
        assert ar.permitir("valle", "fuego", "critica", T0)
        assert ar.permitir("altura", "fuego", "critica", T0 + 1)
        assert ar.permitir("valle", "calor_rapido", "advertencia", T0 + 2)

    def test_escalar_severidad_pasa_de_inmediato(self):
        ar = ml.Antirrebote(30)
        assert ar.permitir("altura", "helada", "advertencia", T0)
        assert ar.permitir("altura", "helada", "critica", T0 + 5)
        assert not ar.permitir("altura", "helada", "advertencia", T0 + 6)
        assert not ar.permitir("altura", "helada", "critica", T0 + 7)

    def test_suprimidas_no_renuevan_la_ventana(self):
        ar = ml.Antirrebote(30)
        ar.permitir("valle", "fuego", "critica", T0)
        ar.permitir("valle", "fuego", "critica", T0 + 20)  # Suprimida
        assert ar.permitir("valle", "fuego", "critica", T0 + 31)


class TestSeguimientoOk:
    def test_ok_tras_60s_sin_alertas_una_sola_vez(self):
        so = ml.SeguimientoOk(60)
        so.registrar_alerta("valle", T0)
        assert so.zonas_para_ok(T0 + 59) == []
        assert so.zonas_para_ok(T0 + 60) == ["valle"]
        assert so.zonas_para_ok(T0 + 120) == []

    def test_nuevas_alertas_reinician_el_reloj(self):
        so = ml.SeguimientoOk(60)
        so.registrar_alerta("valle", T0)
        so.registrar_alerta("valle", T0 + 50)
        assert so.zonas_para_ok(T0 + 100) == []
        assert so.zonas_para_ok(T0 + 110) == ["valle"]

    def test_zona_sin_alertas_nunca_recibe_ok(self):
        assert ml.SeguimientoOk(60).zonas_para_ok(T0 + 1000) == []


def test_escenario_secadora_completo(modelo):
    """Secadora sobre el DHT22 de valle: sube ~0,3 °C/s. Altura no se ve afectada."""
    historial = []
    anterior = None
    primeras = {}
    for i in range(0, 120, 2):
        t = T0 + i
        crudo = lectura(temp=22.0 + 0.3 * i, hum=60.0 - 0.1 * i, ts=t)
        limpia, motivo = ml.limpiar(crudo, anterior, ahora=t)
        assert motivo is None
        for alerta in ml.evaluar(limpia, historial, modelo):
            primeras.setdefault(alerta["tipo"], i)
        historial.append((t, limpia["temp"]))
        anterior = limpia
    assert primeras["calor_rapido"] < primeras["temp_critica"]
    assert not math.isnan(primeras["calor_rapido"])
    assert ml.evaluar(lectura(zona="altura", temp=14.0, hum=70.0), [], modelo) == []
