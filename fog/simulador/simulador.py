"""Simulador de estaciones: ciclo diurno, failover TLS entre los dos fog y escenarios de demo."""
from __future__ import annotations

import json
import logging
import math
import os
import random
import signal
import threading
import time
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt

log = logging.getLogger("simulador")

INTERVALO_MIN_MS = 2000
INTERVALO_MAX_MS = 60000
TIPOS = ("helada", "calor", "fuego", "normal")

# Clima base por zona: media y amplitud del ciclo diurno
CLIMA_ZONAS = {
    "valle": {"temp": 20.0, "temp_amp": 5.0, "hum": 60.0, "hum_amp": 12.0},
    "altura": {"temp": 14.0, "temp_amp": 5.0, "hum": 70.0, "hum_amp": 12.0},
}
CLIMA_POR_DEFECTO = {"temp": 18.0, "temp_amp": 5.0, "hum": 65.0, "hum_amp": 12.0}


def _env(nombre: str, defecto: str = "") -> str:
    return os.environ.get(nombre, defecto).strip()


class Escenarios:
    """Escenarios activos por zona, compartidos por todas las estaciones del simulador."""

    def __init__(self):
        self._candado = threading.Lock()
        self._activos: dict[str, tuple[str, float]] = {}

    def aplicar(self, datos: dict, origen: str) -> None:
        """Activa un escenario en una zona durante duracion_s (máximo 1 h)."""
        zona = str(datos.get("zona", "")).strip().lower()
        tipo = str(datos.get("tipo", "")).strip().lower()
        try:
            duracion = max(1, min(int(datos.get("duracion_s", 120)), 3600))
        except (TypeError, ValueError):
            duracion = 120
        if not zona or tipo not in TIPOS:
            log.warning("[SIM] escenario inválido ignorado: %s", datos)
            return
        with self._candado:
            previo = self._activos.get(zona)
            if tipo == "normal":
                self._activos.pop(zona, None)
            else:
                self._activos[zona] = (tipo, time.time() + duracion)
        if previo is None or previo[0] != tipo:
            log.warning("[SIM] escenario '%s' en %s durante %d s (recibido por %s)",
                        tipo, zona, duracion, origen)

    def actual(self, zona: str) -> str:
        with self._candado:
            activo = self._activos.get(zona)
            if activo is None:
                return "normal"
            tipo, hasta = activo
            if time.time() >= hasta:
                del self._activos[zona]
                log.warning("[SIM] fin del escenario '%s' en %s", tipo, zona)
                return "normal"
            return tipo


class Clima:
    """Temperatura y humedad de una estación: ciclo diurno + escenario + ruido."""

    def __init__(self, zona: str, utc_offset_h: float):
        self.zona = zona
        self.base = CLIMA_ZONAS.get(zona, CLIMA_POR_DEFECTO)
        self.utc_offset_h = utc_offset_h
        self.temp, self.hum = self._objetivo_normal()

    def _objetivo_normal(self) -> tuple[float, float]:
        ahora = datetime.now(timezone.utc) + timedelta(hours=self.utc_offset_h)
        hora = ahora.hour + ahora.minute / 60
        fase = math.sin(2 * math.pi * (hora - 9) / 24)  # Máximo a las 15:00 y mínimo a las 3:00
        return (self.base["temp"] + self.base["temp_amp"] * fase,
                self.base["hum"] - self.base["hum_amp"] * fase)

    def actualizar(self, dt: float, escenario: str) -> None:
        temp_obj, hum_obj = self._objetivo_normal()
        subida = 0.06  # °C/s: retorno lento para no disparar un calor_rapido falso
        if escenario == "calor":
            temp_obj, hum_obj, subida = temp_obj + 32.0, max(10.0, hum_obj - 35.0), 0.3
        elif escenario == "helada":
            temp_obj, hum_obj = -1.0, 92.0
        elif escenario == "fuego":
            temp_obj, hum_obj = temp_obj + 6.0, max(10.0, hum_obj - 10.0)
        self.temp = _acercar(self.temp, temp_obj, subida * dt, 1.0 * dt)
        self.hum = _acercar(self.hum, hum_obj, 1.5 * dt, 1.5 * dt)

    def medir(self) -> tuple[float, float]:
        temp = self.temp + random.gauss(0, 0.15)
        hum = min(100.0, max(0.0, self.hum + random.gauss(0, 0.5)))
        return round(temp, 1), round(hum, 1)


def _acercar(actual: float, objetivo: float, max_subida: float, max_bajada: float) -> float:
    if objetivo > actual:
        return min(objetivo, actual + max_subida)
    return max(objetivo, actual - max_bajada)


class Estacion(threading.Thread):
    """Estación simulada con failover: tras 2 fallos seguidos cambia de broker."""
    def __init__(self, estacion_id: str, zona: str, preferido: str, brokers: dict[str, str],
                 escenarios: Escenarios, detener: threading.Event):
        super().__init__(name=estacion_id, daemon=True)
        self.id = estacion_id
        self.zona = zona
        self.etiquetas = [preferido] + [e for e in brokers if e != preferido]
        self.brokers = brokers
        self.escenarios = escenarios
        self.detener = detener
        self.puerto = int(_env("MQTT_PORT", "8883"))
        self.tls = _env("MQTT_TLS", "1") not in ("0", "false", "no")
        self.ca = _env("MQTT_CA", "/certs/mqtt/ca.crt")
        self.usuario = _env("MQTT_USER", "estacion")
        self.clave = _env("MQTT_PASS")
        self.intervalo_ms = int(_env("INTERVALO_MS", "10000"))
        self.clima = Clima(zona, float(_env("UTC_OFFSET_H", "-5")))
        self.idx = 0
        self.fallos = 0
        self.cliente: mqtt.Client | None = None
        self.conectado = threading.Event()
        self.seq = 0
        self.llama = 0
        self.proxima = 0.0

    @property
    def broker_actual(self) -> str:
        return self.etiquetas[self.idx]

    # Conexión con failover
    def _crear_cliente(self) -> mqtt.Client:
        cliente = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                              client_id=self.id, protocol=mqtt.MQTTv311)
        cliente.username_pw_set(self.usuario, self.clave)
        cliente.will_set(f"fogguard/estado/{self.id}", "offline", qos=1, retain=True)
        if self.tls:
            # Verifica la cadena con la CA propia y la IP del broker contra el SAN
            cliente.tls_set(ca_certs=self.ca)
        cliente.on_connect = self._al_conectar
        cliente.on_disconnect = self._al_desconectar
        cliente.on_message = self._al_mensaje
        return cliente

    def _soltar_cliente(self) -> None:
        cliente, self.cliente = self.cliente, None
        self.conectado.clear()
        if cliente is not None:
            try:
                cliente.disconnect()
                cliente.loop_stop()
            except Exception:  # noqa: BLE001
                pass

    def _intentar_conectar(self) -> bool:
        etiqueta = self.broker_actual
        host = self.brokers[etiqueta]
        try:
            self.cliente = self._crear_cliente()
            self.cliente.connect(host, self.puerto, keepalive=15)
            self.cliente.loop_start()
            if not self.conectado.wait(5):
                raise ConnectionError("el broker no respondió (sin CONNACK)")
            self.fallos = 0
            return True
        except Exception as exc:  # noqa: BLE001
            self._soltar_cliente()
            self.fallos += 1
            log.warning("[SIM] %s: fallo %d al conectar con fog %s (%s:%d): %s",
                        self.id, self.fallos, etiqueta, host, self.puerto, exc)
            if self.fallos >= 2 and len(self.etiquetas) > 1:
                self.idx = (self.idx + 1) % len(self.etiquetas)
                self.fallos = 0
                log.warning("[FAILOVER] %s cambia al fog %s", self.id, self.broker_actual)
            return False

    def _al_conectar(self, cliente, _userdata, _flags, reason_code, _props):
        if reason_code.is_failure:
            log.error("[SIM] %s: conexión rechazada por fog %s: %s", self.id,
                      self.broker_actual, reason_code)
            return
        cliente.publish(f"fogguard/estado/{self.id}", "online", qos=1, retain=True)
        cliente.subscribe([(f"fogguard/cmd/{self.id}", 1), ("fogguard/sim/escenario", 1),
                           (f"fogguard/alertas/local/{self.zona}", 1)])
        self.conectado.set()
        log.info("[SIM] %s (%s) conectada a fog %s (%s:%d)", self.id, self.zona,
                 self.broker_actual, self.brokers[self.broker_actual], self.puerto)

    def _al_desconectar(self, _cliente, _userdata, _flags, reason_code, _props):
        if self.conectado.is_set():
            log.warning("[SIM] %s perdió la conexión con fog %s (%s)", self.id,
                        self.broker_actual, reason_code)
        self.conectado.clear()

    def _al_mensaje(self, _cliente, _userdata, msg):
        try:
            datos = json.loads(msg.payload)
        except ValueError:
            return
        if not isinstance(datos, dict):
            return
        if msg.topic == f"fogguard/cmd/{self.id}":
            try:
                nuevo = int(datos.get("intervalo_ms"))
            except (TypeError, ValueError):
                return
            nuevo = max(INTERVALO_MIN_MS, min(nuevo, INTERVALO_MAX_MS))
            if nuevo != self.intervalo_ms:
                log.info("[CMD] %s: intervalo %d → %d ms", self.id, self.intervalo_ms, nuevo)
                self.intervalo_ms = nuevo
                self.proxima = min(self.proxima, time.monotonic() + nuevo / 1000)
        elif msg.topic == "fogguard/sim/escenario":
            self.escenarios.aplicar(datos, self.id)
        elif msg.topic.startswith("fogguard/alertas/local/"):
            log.info("[PANEL] %s recibe alerta %s/%s de %s: %s", self.id,
                     datos.get("nivel"), datos.get("tipo"), datos.get("nodo"),
                     datos.get("mensaje"))

    # Ciclo principal
    def _publicar(self) -> None:
        temp, hum = self.clima.medir()
        self.seq += 1
        lectura = {"estacion": self.id, "zona": self.zona, "temp": temp, "hum": hum,
                   "llama": self.llama, "seq": self.seq, "rssi": random.randint(-70, -45),
                   "ts": int(time.time())}
        if self.cliente is not None:
            self.cliente.publish(f"fogguard/lecturas/{self.zona}", json.dumps(lectura), qos=0)
        log.debug("[SIM] %s → %s", self.id, lectura)

    def run(self) -> None:
        ultimo = time.monotonic()
        proximo_intento = 0.0
        while not self.detener.is_set():
            ahora = time.monotonic()
            escenario = self.escenarios.actual(self.zona)
            self.clima.actualizar(ahora - ultimo, escenario)
            ultimo = ahora
            llama = 1 if escenario == "fuego" else 0

            if not self.conectado.is_set():
                if self.cliente is not None:
                    self._soltar_cliente()  # Se perdió la conexión: reintento inmediato
                    proximo_intento = ahora
                if ahora >= proximo_intento:
                    if not self._intentar_conectar():
                        proximo_intento = time.monotonic() + 5
                    else:
                        self.proxima = 0.0
            else:
                if llama != self.llama:  # Un cambio de llama se publica de inmediato
                    self.llama = llama
                    self._publicar()
                    self.proxima = ahora + self.intervalo_ms / 1000
                elif ahora >= self.proxima:
                    self._publicar()
                    self.proxima = ahora + self.intervalo_ms / 1000
            self.llama = llama
            self.detener.wait(0.25)
        self._soltar_cliente()


def main() -> None:
    logging.basicConfig(level=_env("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(message)s")
    brokers = {"A": _env("FOG_A_HOST", "10.0.1.10"), "B": _env("FOG_B_HOST", "10.0.2.10")}
    especificacion = _env("ESTACIONES", "sim-valle-1:valle:A,sim-altura-1:altura:B")
    detener = threading.Event()
    escenarios = Escenarios()
    estaciones = []
    for item in filter(None, (x.strip() for x in especificacion.split(","))):
        estacion_id, zona, preferido = item.split(":")
        estaciones.append(Estacion(estacion_id, zona, preferido.upper(), brokers, escenarios,
                                   detener))

    def _parar(*_):
        detener.set()

    signal.signal(signal.SIGTERM, _parar)
    signal.signal(signal.SIGINT, _parar)
    log.info("Simulador iniciando: %s; brokers %s", [e.id for e in estaciones], brokers)
    for estacion in estaciones:
        estacion.start()
    while not detener.wait(1.0):
        pass
    for estacion in estaciones:
        estacion.join(timeout=5)


if __name__ == "__main__":
    main()
