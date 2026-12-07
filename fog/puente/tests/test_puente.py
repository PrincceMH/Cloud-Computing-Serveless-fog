"""Pruebas del puente HiveMQ ↔ fog: conversión de datos, comandos y histéresis."""
import json
import logging
import os
import re
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import puente_hivemq as ph  # noqa: E402
from puente_hivemq import ControlActuadores, comando_json, convertir, histeresis  # noqa: E402

MENSAJE = {"id": "nodo1", "seq": 84, "t1": 25.8, "h1": 45.4, "t2": 27.3, "h2": 38.0, "llama": 0}


def lectura(seq=1, t1=25.0, h1=45.0, t2=25.0, h2=40.0, llama=0):
    return {"id": "nodo1", "seq": seq, "t1": t1, "h1": h1, "t2": t2, "h2": h2, "llama": llama}


def campo_firmware(texto: str, clave: str) -> int:
    """Réplica de campo() del firmware: strstr('"clave":') + saltar espacios + strtol."""
    patron = f'"{clave}":'
    i = texto.find(patron)
    if i < 0:
        return -1
    resto = texto[i + len(patron):].lstrip(" ")
    numero = re.match(r"[+-]?\d+", resto)
    return int(numero.group()) if numero else 0  # strtol devuelve 0 si no hay número


# Ida: datos del ESP32 → contrato FogGuard

def test_formato_del_companero():
    lecturas = dict(convertir(MENSAJE))
    assert lecturas["fogguard/lecturas/valle"] == {
        "estacion": "nodo1", "zona": "valle", "temp": 25.8, "hum": 45.4, "llama": 0, "seq": 84}
    assert lecturas["fogguard/lecturas/altura"] == {
        "estacion": "nodo1", "zona": "altura", "temp": 27.3, "hum": 38.0, "llama": 0, "seq": 84}


def test_llama_solo_en_la_zona_configurada():
    con_llama = {**MENSAJE, "llama": 1}
    por_defecto = dict(convertir(con_llama))
    assert por_defecto["fogguard/lecturas/valle"]["llama"] == 1
    assert por_defecto["fogguard/lecturas/altura"]["llama"] == 0
    en_altura = dict(convertir(con_llama, zona_llama="altura"))
    assert en_altura["fogguard/lecturas/valle"]["llama"] == 0
    assert en_altura["fogguard/lecturas/altura"]["llama"] == 1


def test_dht_fallido_se_reenvia_como_null_para_que_lo_limpie_el_fog():
    lecturas = dict(convertir({**MENSAJE, "t2": None, "h2": None}))
    assert lecturas["fogguard/lecturas/altura"]["temp"] is None


def test_zona_ausente_se_omite():
    lecturas = convertir({"id": "nodo1", "t1": 20.0, "h1": 50.0, "llama": 0})
    assert [t for t, _ in lecturas] == ["fogguard/lecturas/valle"]


@pytest.mark.parametrize("malo", [
    "texto", [1, 2], {"seq": 1, "t1": 20}, {"id": "a b", "t1": 20},
    {"id": "../x", "t1": 20}, {"id": "nodo1", "llama": 1},
])
def test_mensajes_invalidos(malo):
    with pytest.raises(ValueError):
        convertir(malo)


# Vuelta: formato del comando

class TestFormatoComando:
    def test_json_exacto_con_el_mismo_seq(self):
        comando, _ = ControlActuadores().actualizar(MENSAJE)
        assert comando_json(comando) == \
            '{"rociadores":0,"ventilacion":0,"deshumidificador":0,"seq":84}'

    def test_valores_son_enteros_no_booleanos(self):
        comando, _ = ControlActuadores().actualizar(
            lectura(t1=31.0, h1=70.0, llama=1, seq=387))
        for clave in ("rociadores", "ventilacion", "deshumidificador", "seq"):
            assert type(comando[clave]) is int, clave
        texto = comando_json(comando)
        assert "true" not in texto and "false" not in texto
        assert texto == '{"rociadores":1,"ventilacion":1,"deshumidificador":1,"seq":387}'

    def test_el_parser_del_firmware_lee_los_valores(self):
        comando, _ = ControlActuadores().actualizar(lectura(t1=31.0, seq=387))
        texto = comando_json(comando)
        assert campo_firmware(texto, "rociadores") == 0
        assert campo_firmware(texto, "ventilacion") == 1
        assert campo_firmware(texto, "deshumidificador") == 0
        assert campo_firmware(texto, "seq") == 387

    def test_por_que_no_booleanos(self):
        # Con true/false el firmware leería 0 y la ventilación nunca se encendería
        assert campo_firmware(json.dumps({"ventilacion": True}), "ventilacion") == 0

    def test_sin_seq_no_se_inventa_uno(self):
        datos = lectura()
        del datos["seq"]
        comando, _ = ControlActuadores().actualizar(datos)
        assert "seq" not in comando

    @pytest.mark.parametrize("seq", [True, "12", -1, 3.5])
    def test_seq_raro_no_se_reenvia(self, seq):
        comando, _ = ControlActuadores().actualizar(lectura(seq=seq))
        assert "seq" not in comando


# Histéresis

def _secuencia(control, campo, valores, **fijos):
    estados = []
    for i, valor in enumerate(valores):
        comando, _ = control.actualizar(lectura(seq=i, **{**fijos, campo: valor}))
        estados.append(comando)
    return estados


class TestVentilacion:
    def test_histeresis_30_29(self):
        estados = _secuencia(ControlActuadores(), "t1",
                             [29.5, 30.0, 30.1, 29.5, 29.0, 28.9, 29.9, 30.0, 30.5])
        assert [e["ventilacion"] for e in estados] == [0, 0, 1, 1, 1, 0, 0, 0, 1]

    def test_cualquiera_enciende_y_ambas_deben_bajar_para_apagar(self):
        c = ControlActuadores()
        assert c.actualizar(lectura(t1=25.0, t2=30.5))[0]["ventilacion"] == 1  # t2 enciende
        assert c.actualizar(lectura(t1=25.0, t2=29.5))[0]["ventilacion"] == 1  # t2 aún ≥ 29
        assert c.actualizar(lectura(t1=29.2, t2=28.0))[0]["ventilacion"] == 1  # t1 aún ≥ 29
        assert c.actualizar(lectura(t1=28.9, t2=28.0))[0]["ventilacion"] == 0  # Ambas < 29

    def test_null_se_ignora(self):
        c = ControlActuadores()
        assert c.actualizar(lectura(t1=None, t2=31.0))[0]["ventilacion"] == 1
        # Encendida, t1 válida y < 29 y t2 null: se apaga porque todas las válidas están < 29
        assert c.actualizar(lectura(t1=28.0, t2=None))[0]["ventilacion"] == 0

    def test_sin_ningun_valor_valido_conserva_el_estado(self):
        c = ControlActuadores()
        c.actualizar(lectura(t1=31.0))
        assert c.actualizar(lectura(t1=None, t2=None))[0]["ventilacion"] == 1
        c2 = ControlActuadores()
        assert c2.actualizar(lectura(t1=None, t2=None))[0]["ventilacion"] == 0

    @pytest.mark.parametrize("basura", ["abc", float("nan"), float("inf"), 200.0, True])
    def test_valores_invalidos_se_ignoran(self, basura):
        c = ControlActuadores()
        assert c.actualizar(lectura(t1=basura, t2=25.0))[0]["ventilacion"] == 0


class TestDeshumidificador:
    def test_histeresis_65_62(self):
        estados = _secuencia(ControlActuadores(), "h2",
                             [60.0, 65.0, 65.1, 63.0, 62.0, 61.9, 64.9, 66.0])
        assert [e["deshumidificador"] for e in estados] == [0, 0, 1, 1, 1, 0, 0, 1]

    def test_cualquiera_enciende_y_ambas_deben_bajar_para_apagar(self):
        c = ControlActuadores()
        assert c.actualizar(lectura(h1=66.0, h2=40.0))[0]["deshumidificador"] == 1
        assert c.actualizar(lectura(h1=61.0, h2=62.5))[0]["deshumidificador"] == 1
        assert c.actualizar(lectura(h1=61.0, h2=61.5))[0]["deshumidificador"] == 0

    def test_null_se_ignora(self):
        c = ControlActuadores()
        assert c.actualizar(lectura(h1=None, h2=70.0))[0]["deshumidificador"] == 1
        assert c.actualizar(lectura(h1=None, h2=None))[0]["deshumidificador"] == 1
        assert c.actualizar(lectura(h1=50.0, h2=None))[0]["deshumidificador"] == 0


class TestRociadores:
    @pytest.mark.parametrize("llama,esperado", [
        (1, 1), (0, 0), (True, 1), ("1", 1), (None, 0), (2, 0), ("x", 0)])
    def test_rociadores_siguen_a_la_llama(self, llama, esperado):
        assert ControlActuadores().actualizar(lectura(llama=llama))[0]["rociadores"] == esperado

    def test_sin_histeresis(self):
        c = ControlActuadores()
        assert [c.actualizar(lectura(llama=x))[0]["rociadores"] for x in (0, 1, 1, 0)] == \
            [0, 1, 1, 0]


def test_medidas_independientes():
    comando, _ = ControlActuadores().actualizar(lectura(t1=31.0, h1=70.0, llama=1))
    assert (comando["rociadores"], comando["ventilacion"], comando["deshumidificador"]) == \
        (1, 1, 1)


def test_cambio_solo_cuando_cambia_algun_actuador():
    c = ControlActuadores()
    cambios = [c.actualizar(lectura(t1=t))[1] for t in (25.0, 26.0, 31.0, 30.0, 28.0, 27.0)]
    assert cambios == [True, False, True, False, True, False]  # El primero siempre cuenta


def test_funcion_histeresis_directa():
    assert histeresis(0, [None, None], 30, 29) == 0
    assert histeresis(1, [], 30, 29) == 1
    assert histeresis(0, [30.01], 30, 29) == 1
    assert histeresis(1, [28.99, None], 30, 29) == 0


# Puente completo sin red: se interceptan las publicaciones

@pytest.fixture
def puente(monkeypatch):
    monkeypatch.delenv("ENVIAR_COMANDOS", raising=False)
    monkeypatch.delenv("HIVEMQ_TOPICO_COMANDOS", raising=False)
    p = ph.Puente()
    p.publicados_fuente = []
    p.publicados_local = []
    p.fuente.publish = lambda topico, payload, qos=0, retain=False: \
        p.publicados_fuente.append((topico, payload))
    p.local.publish = lambda topico, payload, qos=0, retain=False: \
        p.publicados_local.append((topico, payload))
    return p


def _bytes(datos):
    return json.dumps(datos).encode()


class TestPuente:
    def test_responde_cada_lectura_aunque_no_cambie_nada(self, puente):
        puente.local_conectado.set()
        for seq in (10, 11, 12):
            puente.procesar(_bytes(lectura(seq=seq)))
        assert puente.publicados_fuente == [
            ("unsa/meral/fog/comandos",
             f'{{"rociadores":0,"ventilacion":0,"deshumidificador":0,"seq":{seq}}}')
            for seq in (10, 11, 12)]
        lecturas = [t for t, _ in puente.publicados_local if t.startswith("fogguard/lecturas/")]
        assert len(lecturas) == 6  # 3 mensajes × 2 zonas

    def test_responde_aunque_el_fog_local_este_caido(self, puente):
        assert not puente.local_conectado.is_set()
        puente.procesar(_bytes(lectura(seq=5, t1=31.0)))
        assert puente.publicados_fuente == [
            ("unsa/meral/fog/comandos",
             '{"rociadores":0,"ventilacion":1,"deshumidificador":0,"seq":5}')]
        assert puente.publicados_local == []

    def test_no_responde_a_duplicados_retenidos_ni_basura(self, puente):
        puente.procesar(_bytes(lectura(seq=7)))
        puente.procesar(_bytes(lectura(seq=7)))                # Duplicado
        puente.procesar(_bytes(lectura(seq=8)), retenido=True)  # Retenido (antiguo)
        puente.procesar(b"esto no es json")
        puente.procesar(_bytes({"seq": 9, "t1": 20}))           # Sin id
        assert [p for _, p in puente.publicados_fuente] == \
            ['{"rociadores":0,"ventilacion":0,"deshumidificador":0,"seq":7}']

    def test_log_comando_solo_al_cambiar(self, puente, caplog):
        caplog.set_level(logging.INFO, logger="puente")
        for seq, t1 in ((385, 25.0), (386, 25.5), (387, 30.6), (388, 30.2), (389, 28.0)):
            puente.procesar(_bytes(lectura(seq=seq, t1=t1)))
        lineas = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[COMANDO]")]
        assert lineas == [
            "[COMANDO] → roc=0 vent=0 desh=0 (seq 385)",
            "[COMANDO] → roc=0 vent=1 desh=0 (seq 387)",
            "[COMANDO] → roc=0 vent=0 desh=0 (seq 389)",
        ]
        assert len(puente.publicados_fuente) == 5

    def test_enviar_comandos_0_solo_escucha(self, monkeypatch):
        monkeypatch.setenv("ENVIAR_COMANDOS", "0")
        p = ph.Puente()
        enviados = []
        p.fuente.publish = lambda *a, **k: enviados.append(a)
        p.procesar(_bytes(lectura(seq=1, t1=35.0)))
        assert enviados == []


# Pasarela: actuadores en la lectura, estado y failover entre fog-a y fog-b

def test_lectura_reenviada_lleva_los_actuadores(puente):
    puente.local_conectado.set()
    puente.procesar(_bytes(lectura(seq=3, t1=31.0)))
    lecturas = [json.loads(p) for t, p in puente.publicados_local
                if t.startswith("fogguard/lecturas/")]
    assert len(lecturas) == 2
    for lect in lecturas:
        assert lect["actuadores"] == {"rociadores": 0, "ventilacion": 1, "deshumidificador": 0}


def test_sin_comandos_no_se_inventan_actuadores(monkeypatch):
    monkeypatch.setenv("ENVIAR_COMANDOS", "0")
    p = ph.Puente()
    publicados = []
    p.local.publish = lambda topico, payload, qos=0, retain=False: \
        publicados.append((topico, payload))
    p.local_conectado.set()
    p.procesar(_bytes(lectura(seq=1)))
    assert all("actuadores" not in json.loads(pl) for t, pl in publicados
               if t.startswith("fogguard/lecturas/"))


def test_brokers_en_orden_de_preferencia(monkeypatch):
    monkeypatch.setenv("FOG_A_HOST", "1.1.1.1")
    monkeypatch.setenv("FOG_B_HOST", "2.2.2.2")
    assert ph.brokers_fog() == [("fog-a", "1.1.1.1"), ("fog-b", "2.2.2.2")]
    monkeypatch.delenv("FOG_A_HOST")
    monkeypatch.delenv("FOG_B_HOST")
    monkeypatch.setenv("MQTT_HOST", "mosquitto")
    assert ph.brokers_fog() == [("local", "mosquitto")]


class ClienteFalso:
    """Cliente MQTT sin red: falla al conectar con los hosts caídos y si no, da el CONNACK."""

    def __init__(self, caidos, intentos):
        self.caidos, self.intentos = caidos, intentos
        self.publicados = []
        self.on_connect = self.on_disconnect = None

    def connect(self, host, puerto, keepalive=60):
        self.intentos.append(host)
        if host in self.caidos:
            raise TimeoutError("timed out")

    def loop_start(self):
        self.on_connect(self, None, None, types.SimpleNamespace(is_failure=False), None)

    def publish(self, topico, payload, qos=0, retain=False):
        self.publicados.append((topico, payload, retain))

    def disconnect(self):
        pass

    def loop_stop(self):
        pass


@pytest.fixture
def pasarela(monkeypatch):
    monkeypatch.setenv("FOG_A_HOST", "10.9.9.1")
    monkeypatch.setenv("FOG_B_HOST", "10.9.9.2")
    p = ph.Puente()
    p.caidos, p.intentos = set(), []

    def crear():
        cliente = ClienteFalso(p.caidos, p.intentos)
        cliente.on_connect, cliente.on_disconnect = p._local_conectado, p._local_desconectado
        return cliente

    p._crear_local = crear
    return p


class TestFailover:
    def test_prefiere_fog_a(self, pasarela):
        assert pasarela._intentar_conectar()
        assert pasarela.intentos == ["10.9.9.1"] and pasarela.fog_actual == "fog-a"

    def test_tras_2_fallos_pasa_a_fog_b(self, pasarela):
        pasarela.caidos.add("10.9.9.1")
        assert not pasarela._intentar_conectar()
        assert not pasarela._intentar_conectar()
        assert pasarela._intentar_conectar()
        assert pasarela.intentos == ["10.9.9.1", "10.9.9.1", "10.9.9.2"]
        assert pasarela.fog_actual == "fog-b" and pasarela.local_conectado.is_set()

    def test_sigue_en_fog_b_hasta_que_falle(self, pasarela):
        pasarela.caidos.add("10.9.9.1")
        for _ in range(3):
            pasarela._intentar_conectar()
        pasarela.caidos.clear()
        pasarela._soltar_local()
        assert pasarela._intentar_conectar()
        assert pasarela.fog_actual == "fog-b"

    def test_si_caen_los_dos_vuelve_a_probar_fog_a(self, pasarela):
        pasarela.caidos.update({"10.9.9.1", "10.9.9.2"})
        for _ in range(5):
            pasarela._intentar_conectar()
        assert pasarela.intentos == ["10.9.9.1", "10.9.9.1", "10.9.9.2", "10.9.9.2",
                                     "10.9.9.1"]

    def test_al_conectar_publica_el_estado_de_la_pasarela(self, pasarela):
        pasarela._intentar_conectar()
        assert pasarela.local.publicados[-1] == (ph.TOPICO_PASARELA, "sin-hivemq", True)
        pasarela.fuente_conectada.set()
        pasarela._publicar_estado_pasarela()
        assert pasarela.local.publicados[-1] == (ph.TOPICO_PASARELA, "online", True)

    def test_al_cambiar_de_fog_la_estacion_vuelve_a_anunciarse(self, pasarela):
        pasarela.fuente.publish = lambda *a, **k: None
        pasarela._intentar_conectar()
        pasarela.procesar(_bytes(lectura(seq=1)))
        pasarela._soltar_local()
        pasarela.caidos.add("10.9.9.1")
        pasarela._intentar_conectar()
        pasarela._intentar_conectar()
        pasarela._intentar_conectar()
        pasarela.procesar(_bytes(lectura(seq=2)))
        assert ("fogguard/estado/nodo1", "online", True) in pasarela.local.publicados

    def test_callbacks_de_un_cliente_viejo_se_ignoran(self, pasarela):
        pasarela._intentar_conectar()
        viejo = pasarela.local
        pasarela._intentar_conectar()
        pasarela._local_desconectado(viejo, None, None, "cerrado", None)
        assert pasarela.local_conectado.is_set()
