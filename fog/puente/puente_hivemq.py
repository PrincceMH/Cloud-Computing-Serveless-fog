"""Pasarela HiveMQ ↔ fog: reenvía las lecturas del ESP32 al fog y le responde con comandos."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import signal
import threading
import time

import paho.mqtt.client as mqtt

log = logging.getLogger("puente")

ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# Zona y claves de temperatura y humedad en el mensaje del ESP32
ZONAS = (("valle", "t1", "h1"), ("altura", "t2", "h2"))
RANGO_TEMP = (-40.0, 80.0)
RANGO_HUM = (0.0, 100.0)
ACTUADORES = ("rociadores", "ventilacion", "deshumidificador")
# Estado de la pasarela en el fog: online, sin-hivemq u offline (LWT)
TOPICO_PASARELA = "fogguard/estado/pasarela-hivemq"


def _env(nombre: str, defecto: str = "") -> str:
    return os.environ.get(nombre, defecto).strip()


def _env_bool(nombre: str, defecto: str) -> bool:
    return _env(nombre, defecto).lower() not in ("0", "false", "no", "")


def brokers_fog() -> list[tuple[str, str]]:
    """Brokers en orden de preferencia: fog-a y fog-b, o MQTT_HOST en la prueba local."""
    brokers = [(nombre, host) for nombre, host in
               (("fog-a", _env("FOG_A_HOST")), ("fog-b", _env("FOG_B_HOST"))) if host]
    return brokers or [("local", _env("MQTT_HOST", "mosquitto"))]


def convertir(datos, zona_llama: str = "valle") -> list[tuple[str, dict]]:
    """Convierte un mensaje del ESP32 en una lectura por zona; la limpieza fina la hace el fog."""
    if not isinstance(datos, dict):
        raise ValueError("el mensaje no es un objeto JSON")
    estacion = str(datos.get("id", "")).strip()
    if not ID_RE.match(estacion):
        raise ValueError(f"'id' de estación inválido: {datos.get('id')!r}")
    llama = datos.get("llama", 0)
    lecturas = []
    for zona, clave_t, clave_h in ZONAS:
        if clave_t not in datos and clave_h not in datos:
            continue
        lectura = {"estacion": estacion, "zona": zona, "temp": datos.get(clave_t),
                   "hum": datos.get(clave_h), "llama": llama if zona == zona_llama else 0}
        for extra in ("seq", "rssi", "ts", "lat"):
            if extra in datos:
                lectura[extra] = datos[extra]
        lecturas.append((f"fogguard/lecturas/{zona}", lectura))
    if not lecturas:
        raise ValueError("el mensaje no trae t1/h1 ni t2/h2")
    return lecturas


# Decisión de actuadores, sin red
def _numero(valor, rango: tuple[float, float]) -> float | None:
    """Número finito dentro del rango, o None (null, NaN, texto, booleano o fuera de rango)."""
    if valor is None or isinstance(valor, bool):
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    if math.isnan(numero) or math.isinf(numero) or not rango[0] <= numero <= rango[1]:
        return None
    return numero


def _llama_activa(valor) -> bool:
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, str):
        return valor.strip() == "1"
    try:
        return float(valor) == 1
    except (TypeError, ValueError):
        return False


def histeresis(activo: int, valores: list, encender_sobre: float, apagar_bajo: float) -> int:
    """Enciende si algún valor supera el umbral y apaga solo cuando todos bajan del otro."""
    validos = [v for v in valores if v is not None]
    if not validos:
        return 1 if activo else 0
    if activo:
        return 0 if all(v < apagar_bajo for v in validos) else 1
    return 1 if any(v > encender_sobre for v in validos) else 0


class ControlActuadores:
    """Actuadores con histéresis: ventilación 30/29 °C y deshumidificador 65/62 %."""

    def __init__(self, vent_encender: float = 30.0, vent_apagar: float = 29.0,
                 desh_encender: float = 65.0, desh_apagar: float = 62.0):
        self.vent_encender, self.vent_apagar = vent_encender, vent_apagar
        self.desh_encender, self.desh_apagar = desh_encender, desh_apagar
        self.rociadores = 0
        self.ventilacion = 0
        self.deshumidificador = 0
        self._ultimo_enviado: tuple[int, int, int] | None = None

    def actualizar(self, datos: dict) -> tuple[dict, bool]:
        """Aplica las reglas y devuelve (comando con el seq de la lectura, si algo cambió)."""
        temps = [_numero(datos.get(k), RANGO_TEMP) for k in ("t1", "t2")]
        hums = [_numero(datos.get(k), RANGO_HUM) for k in ("h1", "h2")]
        # Sin histéresis: el ESP32 ya mantiene la llama activa 3 s
        self.rociadores = 1 if _llama_activa(datos.get("llama")) else 0
        self.ventilacion = histeresis(self.ventilacion, temps, self.vent_encender,
                                      self.vent_apagar)
        self.deshumidificador = histeresis(self.deshumidificador, hums, self.desh_encender,
                                           self.desh_apagar)
        estado = (self.rociadores, self.ventilacion, self.deshumidificador)
        cambio = estado != self._ultimo_enviado
        self._ultimo_enviado = estado
        # Enteros 1/0: el firmware los lee con strtol y un true valdría 0
        comando = {"rociadores": estado[0], "ventilacion": estado[1],
                   "deshumidificador": estado[2]}
        seq = datos.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0:
            comando["seq"] = seq
        return comando, cambio


def comando_json(comando: dict) -> str:
    """JSON compacto, p. ej. {"rociadores":0,"ventilacion":1,"deshumidificador":0,"seq":387}."""
    return json.dumps(comando, separators=(",", ":"))


def _texto_zona(lectura: dict) -> str:
    temp, hum = lectura.get("temp"), lectura.get("hum")
    t = f"{temp} °C" if temp is not None else "temp=?"
    h = f"{hum} %" if hum is not None else "hum=?"
    return f"{lectura['zona']} {t} {h}"


# Pasarela entre el broker público y los nodos fog
class Puente:
    def __init__(self):
        self.hivemq_host = _env("HIVEMQ_HOST", "broker.hivemq.com")
        self.hivemq_port = int(_env("HIVEMQ_PORT", "1883"))
        self.topico = _env("HIVEMQ_TOPICO", "unsa/meral/fog/datos")
        self.topico_comandos = _env("HIVEMQ_TOPICO_COMANDOS", "unsa/meral/fog/comandos")
        self.enviar_comandos = _env_bool("ENVIAR_COMANDOS", "1")
        self.zona_llama = _env("ZONA_LLAMA", "valle").lower()
        self.sin_datos_s = float(_env("SIN_DATOS_S", "10"))
        self.control = ControlActuadores()
        self.detener = threading.Event()
        self._candado = threading.Lock()
        self._ultimo: dict[str, float] = {}       # Estación → hora del último mensaje
        self._ultima_seq: dict[str, object] = {}  # Estación → último seq, para descartar duplicados
        self._online: set[str] = set()
        self.mensajes = 0
        self.comandos = 0
        self.fuente_conectada = threading.Event()
        self.local_conectado = threading.Event()
        # Lo conecta fog_local/iniciar.py: compara cada decisión con la de la nube
        self.al_decidir = None
        self.t_decidido = 0.0

        # Nodos fog: TLS con la CA propia y failover tras 2 fallos seguidos, como el ESP32
        self.brokers = brokers_fog()
        self.puerto_fog = int(_env("MQTT_PORT", "1883"))
        self.tls = _env_bool("MQTT_TLS", "0")
        self.ca = _env("MQTT_CA", "/certs/mqtt/ca.crt")
        self.idx = 0
        self.fallos = 0
        self.fog_actual = ""

        self._sufijo = secrets.token_hex(4)  # El broker público exige client_id únicos
        self.local = self._crear_local()

        self.fuente = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"fogguard-puente-{self._sufijo}",
                                  protocol=mqtt.MQTTv311)
        self.fuente.reconnect_delay_set(1, 30)
        self.fuente.on_connect = self._fuente_conectada
        self.fuente.on_disconnect = self._fuente_desconectada
        self.fuente.on_message = self._fuente_mensaje

    # Conexión con los nodos fog
    def _crear_local(self) -> mqtt.Client:
        cliente = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                              client_id=f"puente-hivemq-{self._sufijo}", protocol=mqtt.MQTTv311)
        cliente.username_pw_set(_env("MQTT_USER", "estacion"), _env("MQTT_PASS"))
        cliente.will_set(TOPICO_PASARELA, "offline", qos=1, retain=True)
        if self.tls:
            # Verifica la cadena con la CA propia y la IP del fog contra el SAN
            cliente.tls_set(ca_certs=self.ca)
        cliente.on_connect = self._local_conectado
        cliente.on_disconnect = self._local_desconectado
        return cliente

    @property
    def broker_actual(self) -> tuple[str, str]:
        return self.brokers[self.idx]

    def _soltar_local(self) -> None:
        self.local_conectado.clear()
        try:
            self.local.disconnect()
            self.local.loop_stop()
        except Exception:  # noqa: BLE001
            pass

    def _intentar_conectar(self) -> bool:
        """Un intento contra el fog actual; tras 2 fallos seguidos pasa al otro nodo."""
        nombre, host = self.broker_actual
        self.local = self._crear_local()
        try:
            self.local.connect(host, self.puerto_fog, keepalive=15)
            self.local.loop_start()
            if not self.local_conectado.wait(5):
                raise ConnectionError("el broker no respondió (sin CONNACK)")
            self.fallos = 0
            return True
        except Exception as exc:  # noqa: BLE001
            self._soltar_local()
            self.fallos += 1
            log.warning("[PUENTE] fallo %d al conectar con %s (%s:%d): %s", self.fallos, nombre,
                        host, self.puerto_fog, exc)
            if self.fallos >= 2 and len(self.brokers) > 1:
                self.idx = (self.idx + 1) % len(self.brokers)
                self.fallos = 0
                log.warning("[FAILOVER] la pasarela cambia a %s (%s)", *self.broker_actual)
            return False

    def _conexion_fog(self) -> None:
        """Mantiene la conexión: reintento inmediato al caer y luego cada 5 s."""
        proximo = 0.0
        estaba_conectado = False
        while not self.detener.is_set():
            if self.local_conectado.is_set():
                estaba_conectado = True
            else:
                if estaba_conectado:
                    estaba_conectado = False
                    self._soltar_local()
                    proximo = 0.0
                if time.monotonic() >= proximo:
                    antes = self.idx
                    if not self._intentar_conectar():
                        # Tras cambiar de nodo se prueba el nuevo de inmediato
                        proximo = time.monotonic() + (0 if self.idx != antes else 5)
            self.detener.wait(0.5)

    def _estado_pasarela(self) -> str:
        return "online" if self.fuente_conectada.is_set() else "sin-hivemq"

    def _publicar_estado_pasarela(self) -> None:
        if self.local_conectado.is_set():
            self.local.publish(TOPICO_PASARELA, self._estado_pasarela(), qos=1, retain=True)

    def _local_conectado(self, cliente, _u, _f, reason_code, _p):
        if cliente is not self.local:
            return
        if reason_code.is_failure:
            log.error("[PUENTE] %s rechazó la conexión: %s (¿usuario o contraseña?)",
                      self.broker_actual[0], reason_code)
            return
        with self._candado:
            self._online.clear()  # El fog nuevo aún no sabe qué estaciones están online
        self.fog_actual = self.broker_actual[0]
        self.local_conectado.set()
        cliente.publish(TOPICO_PASARELA, self._estado_pasarela(), qos=1, retain=True)
        log.info("[PUENTE] conectado a %s (%s:%d%s)", self.fog_actual, self.broker_actual[1],
                 self.puerto_fog, ", TLS" if self.tls else "")

    def _local_desconectado(self, cliente, _u, _f, reason_code, _p):
        if cliente is not self.local:
            return
        if self.local_conectado.is_set():
            log.warning("[PUENTE] se perdió la conexión con %s (%s)", self.fog_actual,
                        reason_code)
        self.local_conectado.clear()

    # Broker público HiveMQ
    def _fuente_conectada(self, cliente, _u, _f, reason_code, _p):
        if reason_code.is_failure:
            log.error("[PUENTE] %s rechazó la conexión: %s", self.hivemq_host, reason_code)
            return
        cliente.subscribe(self.topico, qos=0)
        self.fuente_conectada.set()
        self._publicar_estado_pasarela()
        log.info("[PUENTE] conectado a %s:%d; escuchando '%s'", self.hivemq_host,
                 self.hivemq_port, self.topico)
        if self.enviar_comandos:
            log.info("[PUENTE] se responderá cada lectura en '%s'", self.topico_comandos)
        else:
            log.info("[PUENTE] ENVIAR_COMANDOS=0: no se publican comandos al ESP32")

    def _fuente_desconectada(self, _c, _u, _f, reason_code, _p):
        self.fuente_conectada.clear()
        self._publicar_estado_pasarela()
        log.warning("[PUENTE] desconectado de %s (%s); reintentando...", self.hivemq_host,
                    reason_code)

    def _fuente_mensaje(self, _c, _u, msg):
        try:
            self.procesar(msg.payload, msg.retain)
        except Exception:  # noqa: BLE001 - un mensaje malformado no debe detener el puente
            log.exception("[PUENTE] error procesando un mensaje")

    def procesar(self, payload: bytes, retenido: bool = False) -> None:
        """Ignora retenidos y duplicados, responde al ESP32 y reenvía la lectura al fog."""
        t_recibe = time.time()
        if retenido:
            log.info("[PUENTE] se ignora un mensaje retenido (es antiguo)")
            return
        try:
            datos = json.loads(payload)
            lecturas = convertir(datos, self.zona_llama)
        except ValueError as exc:
            log.warning("[PUENTE] mensaje descartado (%s): %r", exc, payload[:200])
            return
        estacion = lecturas[0][1]["estacion"]
        seq = datos.get("seq")
        ahora = time.time()
        with self._candado:
            if seq is not None and self._ultima_seq.get(estacion) == seq \
                    and ahora - self._ultimo.get(estacion, 0) < 5:
                log.info("[PUENTE] duplicado ignorado: %s seq=%s", estacion, seq)
                return
            self._ultima_seq[estacion] = seq
            self._ultimo[estacion] = ahora

        # Responde a cada lectura para que el ESP32 no supere su timeout de 6 s
        if self.enviar_comandos:
            previo = {"ventilacion": self.control.ventilacion,
                      "deshumidificador": self.control.deshumidificador}
            comando = self.responder(datos)
            if self.al_decidir is not None:
                try:
                    self.al_decidir(datos, comando, previo, t_recibe, self.t_decidido, time.time())
                except Exception:  # noqa: BLE001 - la comparación nunca frena al ESP32
                    log.exception("[PUENTE] falló la comparación con la nube")
            # Estado ordenado a los actuadores; viaja con la lectura hasta el dashboard
            actuadores = {k: comando[k] for k in ACTUADORES}
            for _, lectura in lecturas:
                lectura["actuadores"] = actuadores

        # Reenvía la lectura al fog como una estación más
        if not self.local_conectado.is_set():
            log.warning("[PUENTE] ningún fog disponible: no se reenvía %s seq=%s", estacion, seq)
            return
        with self._candado:
            nueva = estacion not in self._online
            self._online.add(estacion)
            self.mensajes += 1
        if nueva:
            self.local.publish(f"fogguard/estado/{estacion}", "online", qos=1, retain=True)
            log.info("[PUENTE] %s está enviando datos (estación online en %s)", estacion,
                     self.fog_actual or self.broker_actual[0])
        for topico, lectura in lecturas:
            self.local.publish(topico, json.dumps(lectura), qos=1)
        log.info("[PUENTE] %s #%s → %s | llama %s", estacion, seq,
                 " | ".join(_texto_zona(lect) for _, lect in lecturas), datos.get("llama", 0))

    def responder(self, datos: dict) -> dict:
        """Calcula y publica el comando para el ESP32 a partir de una lectura."""
        with self._candado:
            comando, cambio = self.control.actualizar(datos)
            self.comandos += 1
        self.t_decidido = time.time()
        self.fuente.publish(self.topico_comandos, comando_json(comando), qos=0)
        if cambio:
            log.info("[COMANDO] → roc=%d vent=%d desh=%d (seq %s)", comando["rociadores"],
                     comando["ventilacion"], comando["deshumidificador"],
                     comando.get("seq", "?"))
        return comando

    # Vigilancia de estaciones que dejan de enviar datos
    def _vigilar(self) -> None:
        ultimo_aviso = ultimo_latido = time.time()
        while not self.detener.wait(1.0):
            ahora = time.time()
            # Repite el estado cada 10 s: el fog distingue así un retenido viejo de uno vigente
            if ahora - ultimo_latido >= 10:
                ultimo_latido = ahora
                self._publicar_estado_pasarela()
            with self._candado:
                caidas = [e for e in self._online
                          if ahora - self._ultimo.get(e, 0) > self.sin_datos_s]
                for estacion in caidas:
                    self._online.discard(estacion)
                hay_datos = any(ahora - t <= self.sin_datos_s for t in self._ultimo.values())
            for estacion in caidas:
                if self.local_conectado.is_set():
                    self.local.publish(f"fogguard/estado/{estacion}", "offline", qos=1,
                                       retain=True)
                log.warning("[PUENTE] sin datos de %s hace más de %.0f s "
                            "(¿ESP32 apagado o sin WiFi?)", estacion, self.sin_datos_s)
            if not hay_datos and self.fuente_conectada.is_set() and ahora - ultimo_aviso >= 20:
                ultimo_aviso = ahora
                log.info("[PUENTE] esperando datos en '%s' (¿está encendido el ESP32?)",
                         self.topico)

    def ejecutar(self) -> None:
        destinos = ", ".join(f"{n}={h}" for n, h in self.brokers)
        log.info("[PUENTE] %s:%d '%s' → %s, puerto %d%s (llama asignada a %s)",
                 self.hivemq_host, self.hivemq_port, self.topico, destinos, self.puerto_fog,
                 " con TLS" if self.tls else "", self.zona_llama)
        conexion = threading.Thread(target=self._conexion_fog, name="conexion-fog", daemon=True)
        conexion.start()
        self.fuente.connect_async(self.hivemq_host, self.hivemq_port, keepalive=30)
        self.fuente.loop_start()
        vigilante = threading.Thread(target=self._vigilar, name="vigilante", daemon=True)
        vigilante.start()
        while not self.detener.wait(1.0):
            pass
        log.info("[PUENTE] deteniendo... (%d lecturas, %d comandos)", self.mensajes,
                 self.comandos)
        self.fuente.disconnect()
        self.fuente.loop_stop()
        conexion.join(timeout=12)
        if self.local_conectado.is_set():
            with self._candado:
                online = list(self._online)
            for estacion in online:
                self.local.publish(f"fogguard/estado/{estacion}", "offline", qos=1, retain=True)
            # Una desconexión limpia no dispara el LWT: se avisa a mano
            self.local.publish(TOPICO_PASARELA, "offline", qos=1, retain=True)
        self._soltar_local()


def main() -> None:
    logging.basicConfig(level=_env("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(message)s")
    puente = Puente()

    def _parar(*_):
        puente.detener.set()

    signal.signal(signal.SIGTERM, _parar)
    signal.signal(signal.SIGINT, _parar)
    puente.ejecutar()


if __name__ == "__main__":
    main()
