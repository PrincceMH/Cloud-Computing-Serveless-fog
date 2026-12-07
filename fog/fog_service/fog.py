"""Nodo fog: limpia lecturas, alerta en local y reenvía resúmenes y eventos a AWS IoT Core."""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import ssl
import threading
import time
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import paho.mqtt.client as mqtt

import metricas
import ml
import svm_trafico as svm
import trafico
from buffer import (BufferOffline, PRIORIDAD_ADVERTENCIA, PRIORIDAD_CRITICA,
                    PRIORIDAD_RESUMEN)
from comparacion import Comparador
from ordenes import Ordenes

log = logging.getLogger("fogguard")

ZONA_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
ESTACION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
TIPOS_ESCENARIO = ("helada", "calor", "fuego", "normal")
ACTUADORES = ("rociadores", "ventilacion", "deshumidificador")
ESTADO_MAX_S = 3600  # Estaciones sin noticias por más tiempo no se informan en el resumen
DIR_CODIGO = os.path.dirname(os.path.abspath(__file__))
CODIGO = "2026-12-07-local"  # Versión del código: el dashboard la muestra
EXPIRA_RESPUESTA_S = 7 * 86400
VENTANAS_POR_LOTE = 12       # Un minuto de ventanas de tráfico por mensaje a la nube
ZONA_RED = "red"             # Zona de las alertas de tráfico anómalo


def _env(nombre: str, defecto: str = "") -> str:
    return os.environ.get(nombre, defecto).strip()


def _env_bool(nombre: str, defecto: bool = False) -> bool:
    valor = os.environ.get(nombre)
    if valor is None:
        return defecto
    return valor.strip().lower() in ("1", "true", "si", "sí", "yes", "on")


def iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def actuadores_validos(valor) -> dict | None:
    """Estado de los 4 actuadores que manda la pasarela, o None si no viene o es inválido."""
    if not isinstance(valor, dict):
        return None
    salida = {}
    for clave in ACTUADORES:
        v = valor.get(clave)
        if isinstance(v, bool) or v not in (0, 1):
            return None
        salida[clave] = int(v)
    return salida


@dataclass
class Config:
    """Configuración del nodo leída de variables de entorno."""
    nodo: str = field(default_factory=lambda: _env("NODE_ID", "fog-local"))
    mqtt_host: str = field(default_factory=lambda: _env("MQTT_LOCAL_HOST", "mosquitto"))
    mqtt_port: int = field(default_factory=lambda: int(_env("MQTT_LOCAL_PORT", "1883")))
    mqtt_user: str = field(default_factory=lambda: _env("MQTT_LOCAL_USER", "fog"))
    mqtt_pass: str = field(default_factory=lambda: _env("MQTT_LOCAL_PASS"))
    aws_deshabilitado: bool = field(default_factory=lambda: _env_bool("AWS_DESHABILITADO"))
    iot_endpoint: str = field(default_factory=lambda: _env("IOT_ENDPOINT"))
    aws_cert_dir: str = field(default_factory=lambda: _env("AWS_CERT_DIR", "/certs/aws"))
    aws_region: str = field(default_factory=lambda: _env("AWS_REGION", "us-east-1"))
    models_bucket: str = field(default_factory=lambda: _env("MODELS_BUCKET"))
    peer_ip: str = field(default_factory=lambda: _env("PEER_IP"))
    peer_port: int = field(default_factory=lambda: int(_env("PEER_PORT", "8080")))
    http_port: int = field(default_factory=lambda: int(_env("HTTP_PORT", "8080")))
    data_dir: str = field(default_factory=lambda: _env("DATA_DIR", "/data"))
    modelo_inicial: str = field(default_factory=lambda: _env(
        "MODELO_INICIAL", os.path.join(DIR_CODIGO, "modelo_inicial.json")))
    resumen_s: float = field(default_factory=lambda: float(_env("RESUMEN_S", "60")))
    peer_cada_s: float = field(default_factory=lambda: float(_env("PEER_CADA_S", "10")))
    intervalo_normal_ms: int = field(
        default_factory=lambda: int(_env("INTERVALO_NORMAL_MS", "10000")))
    intervalo_anomalia_ms: int = field(
        default_factory=lambda: int(_env("INTERVALO_ANOMALIA_MS", "2000")))
    calma_s: float = field(default_factory=lambda: float(_env("CALMA_S", "60")))
    cloudwatch: bool = field(default_factory=lambda: _env_bool("CLOUDWATCH", True))
    modelo_svm_v0: str = field(default_factory=lambda: _env(
        "MODELO_SVM_V0", os.path.join(DIR_CODIGO, "modelo_svm_v0.json")))
    comparar_cada_s: float = field(default_factory=lambda: float(_env("COMPARAR_CADA_S", "10")))

    @property
    def cert_aws(self) -> str:
        return os.path.join(self.aws_cert_dir, "cert.pem")

    @property
    def llave_aws(self) -> str:
        return os.path.join(self.aws_cert_dir, "private.key")

    @property
    def ca_aws(self) -> str:
        return os.path.join(self.aws_cert_dir, "AmazonRootCA1.pem")


def _cliente_mqtt(client_id: str) -> mqtt.Client:
    return mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                       client_id=client_id, protocol=mqtt.MQTTv311)


def _protegido(func):
    """Evita que una excepción en un callback de paho mate el hilo de red."""
    def envoltura(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:  # noqa: BLE001
            log.exception("Error inesperado en %s", func.__name__)
    envoltura.__name__ = func.__name__
    return envoltura


# Enlace con AWS IoT Core: eventos, resúmenes y Device Shadow
class EnlaceNube:
    def __init__(self, app: "NodoFog"):
        self.app = app
        self.cfg = app.cfg
        self.cliente: mqtt.Client | None = None
        self.conectado = threading.Event()
        self.corte = False
        self._candado = threading.Lock()
        self._candado_modelo = threading.Lock()
        self._mid_shadow: int | None = None
        self._ultimo_intento = 0.0
        self._base_shadow = f"$aws/things/{self.cfg.nodo}/shadow"
        self.topico_ordenes = f"fogguard/{self.cfg.nodo}/ordenes"
        self.topico_decision = f"fogguard/{self.cfg.nodo}/decision/respuesta"

    @property
    def habilitado(self) -> bool:
        return not self.cfg.aws_deshabilitado

    def iniciar(self) -> None:
        if not self.habilitado:
            log.info("[NUBE] deshabilitada (AWS_DESHABILITADO=1): todo queda en el buffer local")
            return
        self._conectar()

    def asegurar(self) -> None:
        """Reintenta cada 30 s si al arrancar aún no estaban los certificados."""
        if not self.habilitado or self.corte or self.cliente is not None:
            return
        if time.time() - self._ultimo_intento >= 30:
            self._conectar()

    def _conectar(self) -> None:
        """Conecta en segundo plano con el certificado X.509 del thing; paho reconecta solo."""
        with self._candado:
            if self.cliente is not None or self.corte:
                return
            self._ultimo_intento = time.time()
            if not self.cfg.iot_endpoint:
                log.error("[NUBE] falta IOT_ENDPOINT: no se puede conectar a AWS IoT Core")
                return
            faltan = [r for r in (self.cfg.cert_aws, self.cfg.llave_aws, self.cfg.ca_aws)
                      if not os.path.isfile(r)]
            if faltan:
                log.error("[NUBE] faltan certificados de AWS IoT: %s", ", ".join(faltan))
                return
            cliente = _cliente_mqtt(self.cfg.nodo)
            cliente.tls_set(ca_certs=self.cfg.ca_aws, certfile=self.cfg.cert_aws,
                            keyfile=self.cfg.llave_aws, cert_reqs=ssl.CERT_REQUIRED)
            cliente.reconnect_delay_set(min_delay=1, max_delay=30)
            cliente.max_inflight_messages_set(50)
            cliente.on_connect = self._al_conectar
            cliente.on_disconnect = self._al_desconectar
            cliente.on_subscribe = self._al_suscribir
            cliente.on_message = self._al_mensaje
            cliente.connect_async(self.cfg.iot_endpoint, 8883, keepalive=60)
            cliente.loop_start()
            self.cliente = cliente
            log.info("[NUBE] conectando a %s como %s...", self.cfg.iot_endpoint, self.cfg.nodo)

    def cortar(self) -> None:
        """Simula la caída del enlace con AWS para la demo del buffer offline."""
        with self._candado:
            self.corte = True
            cliente, self.cliente = self.cliente, None
            self.conectado.clear()
        if cliente is not None:
            cliente.disconnect()
            cliente.loop_stop()
        log.warning("[NUBE] CORTE SIMULADO activado: el enlace con AWS queda caído; "
                    "los datos se acumulan en el buffer")

    def reanudar(self) -> None:
        with self._candado:
            self.corte = False
        log.warning("[NUBE] corte simulado desactivado: reconectando y vaciando el buffer")
        if self.habilitado:
            self._conectar()

    @_protegido
    def _al_conectar(self, cliente, _userdata, _flags, reason_code, _props):
        """Al conectar se suscribe a las respuestas y deltas del shadow."""
        if reason_code.is_failure:
            log.error("[NUBE] AWS IoT rechazó la conexión: %s", reason_code)
            return
        self.conectado.set()
        log.info("[NUBE] conectado a AWS IoT Core (cola pendiente: %d)", self.app.buffer.tamano())
        self._mid_shadow = cliente.subscribe([
            (f"{self._base_shadow}/get/accepted", 1),
            (f"{self._base_shadow}/get/rejected", 1),
            (f"{self._base_shadow}/update/delta", 1),
            (self.topico_ordenes, 1),
            (self.topico_decision, 0),
        ])[1]

    @_protegido
    def _al_suscribir(self, cliente, _userdata, mid, _codigos, _props):
        """Pide el shadow solo tras confirmar la suscripción, para no perder la respuesta."""
        if mid == self._mid_shadow:
            cliente.publish(f"{self._base_shadow}/get", "{}", qos=1)
            log.info("[MODELO] solicitando el Device Shadow de %s", self.cfg.nodo)

    @_protegido
    def _al_desconectar(self, _cliente, _userdata, _flags, reason_code, _props):
        self.conectado.clear()
        if not self.corte:
            log.warning("[NUBE] desconectado de AWS IoT (%s); reintentando...", reason_code)

    def publicar_directo(self, topico: str, payload: dict, espera_s: float = 3.0) -> bool:
        """Publica sin pasar por el buffer; True si AWS IoT confirmó."""
        cliente = self.cliente
        if cliente is None or not self.conectado.is_set():
            return False
        try:
            info = cliente.publish(topico, json.dumps(payload, ensure_ascii=False), qos=1)
            info.wait_for_publish(timeout=espera_s)
            return info.is_published()
        except (RuntimeError, ValueError):
            return False

    @_protegido
    def _al_mensaje(self, _cliente, _userdata, msg):
        """Atiende órdenes de la demo y el Device Shadow (modelo pedido o reporte del actual)."""
        try:
            datos = json.loads(msg.payload or b"{}")
        except ValueError:
            log.warning("[NUBE] mensaje ilegible en %s", msg.topic)
            return
        if msg.topic == self.topico_decision:
            self.app.comparador.respuesta(datos)
        elif msg.topic == self.topico_ordenes:
            # En otro hilo: una orden puede publicar y esperar confirmación
            threading.Thread(target=self.app.ordenes.recibir, args=(datos,), name="orden",
                             daemon=True).start()
        elif msg.topic.endswith("/get/accepted"):
            deseado = (datos.get("state") or {}).get("desired") or {}
            if isinstance(deseado.get("svm"), dict):
                self._aplicar_svm(deseado["svm"])
            if isinstance(deseado.get("modelo"), dict):
                self._aplicar_modelo_deseado(deseado["modelo"])
            self.reportar_modelo()
        elif msg.topic.endswith("/get/rejected"):
            log.info("[MODELO] el shadow aún no existe (%s); se reporta el modelo actual",
                     datos.get("message", datos.get("code")))
            self.reportar_modelo()
        elif msg.topic.endswith("/update/delta"):
            estado = datos.get("state") or {}
            if isinstance(estado.get("svm"), dict) and estado["svm"].get("url"):
                self._aplicar_svm(estado["svm"])
            elif "svm" in estado and self.cliente is not None:
                # Delta incompleto: se pide el shadow completo
                self.cliente.publish(f"{self._base_shadow}/get", "{}", qos=1)
            if isinstance(estado.get("modelo"), dict) and estado["modelo"].get("url"):
                self._aplicar_modelo_deseado(estado["modelo"])

    def _aplicar_modelo_deseado(self, deseado: dict) -> None:
        """Reglas de los sensores: solo se cambian si el shadow trae una URL prefirmada."""
        version = str(deseado.get("version") or "")
        if not deseado.get("url") or not version or version == self.app.modelo_version:
            return
        threading.Thread(target=self._descargar, args=("reglas", deseado), name="descarga-modelo",
                         daemon=True).start()

    def _aplicar_svm(self, deseado: dict) -> None:
        """Modelo SVM nuevo: se descarga por la URL prefirmada si no es la versión en uso."""
        version = str(deseado.get("version") or "")
        if not deseado.get("url") or not version:
            log.info("[MODELO] desired.svm sin URL o sin versión: se mantiene %s",
                     self.app.svm_version)
            return
        if version == self.app.svm_version:
            log.info("[MODELO] el SVM pedido (%s) ya está en uso", version)
            return
        threading.Thread(target=self._descargar, args=("svm", deseado), name="descarga-svm",
                         daemon=True).start()

    def _descargar(self, tipo: str, deseado: dict) -> None:
        """Baja el modelo por HTTPS (sin credenciales de AWS en el fog), lo valida y lo instala."""
        with self._candado_modelo:
            version = str(deseado.get("version"))
            try:
                url = str(deseado["url"])
                if not url.startswith("https://"):
                    raise ValueError("la URL del modelo no es HTTPS")
                log.info("[MODELO] descargando %s %s por URL prefirmada de S3...", tipo, version)
                with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 - solo https
                    modelo = json.loads(resp.read(5_000_000))
                modelo["version"] = version
                if tipo == "svm":
                    self.app.instalar_svm(modelo)
                else:
                    ml.validar_modelo(modelo)
                    modelo["_key"] = str(deseado.get("key") or "")
                    self.app.instalar_modelo(modelo)
                self.reportar_modelo()
            except Exception as exc:  # noqa: BLE001
                log.error("[MODELO] no se pudo cargar el %s %s (%s); se mantiene el actual",
                          tipo, version, exc)

    def reportar_modelo(self) -> None:
        """Publica en reported.modelo la versión en uso."""
        cliente = self.cliente
        if cliente is None or not self.conectado.is_set():
            return
        modelo = self.app.modelo
        estado = {"state": {"reported": {
            "modelo": {"key": modelo.get("_key", ""), "version": str(modelo.get("version")),
                       "codigo": CODIGO},
            "svm": {"version": self.app.svm_version, "codigo": CODIGO}}}}
        cliente.publish(f"{self._base_shadow}/update", json.dumps(estado), qos=1)
        log.info("[MODELO] reportado al shadow: reglas %s, SVM %s", modelo.get("version"),
                 self.app.svm_version)


# Nodo fog: MQTT local, detección, buffer, hilos periódicos y API HTTP
class NodoFog:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.detener = threading.Event()
        self._candado = threading.RLock()
        os.makedirs(cfg.data_dir, exist_ok=True)
        self.buffer = BufferOffline(os.path.join(cfg.data_dir, "buffer.db"))
        self.modelo = self._cargar_modelo_local()

        self.antirrebote = ml.Antirrebote(30)
        self.seguimiento = ml.SeguimientoOk(60)
        self._anterior: dict[tuple[str, str], dict] = {}
        self._historial: dict[tuple[str, str], deque] = defaultdict(lambda: deque(maxlen=600))
        self._acumulado: dict[str, dict] = {}
        self._ultimas: dict[str, dict] = {}
        self._estaciones: dict[str, dict] = {}
        self._intervalo: dict[str, int] = {}
        self._ultima_anomalia: dict[str, float] = {}
        self.peer_ok = False
        self.medidor = metricas.Medidor()
        self.svm = self._cargar_svm()
        self.trafico: trafico.MonitorTrafico | None = None  # Lo conecta fog_local/iniciar.py
        self._lote_trafico: list[dict] = []
        self.estado_trafico: dict = {}
        self.alertas_recientes: deque = deque(maxlen=20)
        self.ordenes = Ordenes(self)
        self.cloudwatch_estado = "sin publicar"
        self.reloj = time.time  # Las pruebas lo reemplazan para simular el paso del tiempo

        self.local = _cliente_mqtt(f"{cfg.nodo}-local")
        self.local_conectado = threading.Event()
        self.nube = EnlaceNube(self)
        self.comparador = Comparador(cfg.nodo, self._publicar_nube, cfg.comparar_cada_s)

    def _publicar_nube(self, topico: str, payload: dict) -> bool:
        """QoS 0 y sin buffer: una muestra de latencia vieja no sirve."""
        cliente = self.nube.cliente
        if cliente is None or not self.nube.conectado.is_set():
            return False
        return cliente.publish(topico, json.dumps(payload), qos=0).rc == mqtt.MQTT_ERR_SUCCESS

    # SVM de tráfico anómalo de red
    @property
    def svm_version(self) -> str:
        return self.svm.version if self.svm else "sin modelo"

    def _ruta_svm(self) -> str:
        return os.path.join(self.cfg.data_dir, "modelo_svm.json")

    def _cargar_svm(self) -> svm.ModeloSVM | None:
        """El último modelo recibido de la nube o, si no hay, el v0 que trae el código."""
        for ruta in (self._ruta_svm(), self.cfg.modelo_svm_v0):
            try:
                with open(ruta, encoding="utf-8") as f:
                    modelo = svm.ModeloSVM(json.load(f))
                log.info("[MODELO] SVM %s cargado desde %s", modelo.version, ruta)
                return modelo
            except FileNotFoundError:
                continue
            except Exception as exc:  # noqa: BLE001
                log.warning("[MODELO] %s no es un SVM válido (%s); se ignora", ruta, exc)
        log.error("[MODELO] no hay SVM: el tráfico se mide pero no se clasifica")
        return None

    def instalar_svm(self, datos: dict) -> None:
        """Valida, guarda con escritura atómica y activa el SVM que llegó de la nube."""
        nuevo = svm.ModeloSVM(datos)
        ruta = self._ruta_svm()
        with open(ruta + ".tmp", "w", encoding="utf-8") as f:
            json.dump(datos, f, ensure_ascii=False)
        os.replace(ruta + ".tmp", ruta)
        anterior, self.svm = self.svm_version, nuevo
        log.warning("[MODELO] SVM actualizado: %s → %s", anterior, nuevo.version)

    # Modelo ML
    @property
    def modelo_version(self) -> str:
        return str(self.modelo.get("version", "?"))

    def _ruta_modelo(self) -> str:
        return os.path.join(self.cfg.data_dir, "modelo.json")

    def _cargar_modelo_local(self) -> dict:
        """Usa el modelo guardado en /data o, si no hay, modelo_inicial.json."""
        for ruta in (self._ruta_modelo(), self.cfg.modelo_inicial):
            try:
                with open(ruta, encoding="utf-8") as f:
                    modelo = json.load(f)
                ml.validar_modelo(modelo)
                log.info("[MODELO] cargada la versión %s desde %s", modelo["version"], ruta)
                return modelo
            except FileNotFoundError:
                continue
            except Exception as exc:  # noqa: BLE001
                log.warning("[MODELO] %s no es válido (%s); se ignora", ruta, exc)
        raise SystemExit("[MODELO] no hay ningún modelo válido; revisa modelo_inicial.json")

    def instalar_modelo(self, modelo: dict) -> None:
        """Guarda el modelo con escritura atómica y lo activa."""
        ruta = self._ruta_modelo()
        temporal = ruta + ".tmp"
        with open(temporal, "w", encoding="utf-8") as f:
            json.dump(modelo, f, ensure_ascii=False, indent=2)
        os.replace(temporal, ruta)
        anterior = self.modelo_version
        self.modelo = modelo  # Asignación atómica: los hilos ven el modelo viejo o el nuevo
        log.warning("[MODELO] modelo actualizado: %s → %s", anterior, modelo["version"])

    # MQTT local
    def _iniciar_local(self) -> None:
        c = self.local
        c.username_pw_set(self.cfg.mqtt_user, self.cfg.mqtt_pass)
        c.reconnect_delay_set(min_delay=1, max_delay=10)
        c.on_connect = self._local_conectado
        c.on_disconnect = self._local_desconectado
        c.on_message = self._local_mensaje
        c.connect_async(self.cfg.mqtt_host, self.cfg.mqtt_port, keepalive=30)
        c.loop_start()

    @_protegido
    def _local_conectado(self, cliente, _userdata, _flags, reason_code, _props):
        if reason_code.is_failure:
            log.error("[LOCAL] Mosquitto rechazó la conexión: %s (¿usuario/contraseña?)",
                      reason_code)
            return
        self.local_conectado.set()
        cliente.subscribe([("fogguard/lecturas/+", 1), ("fogguard/estado/+", 1)])
        log.info("[LOCAL] conectado a Mosquitto %s:%s como '%s'",
                 self.cfg.mqtt_host, self.cfg.mqtt_port, self.cfg.mqtt_user)

    @_protegido
    def _local_desconectado(self, _cliente, _userdata, _flags, reason_code, _props):
        self.local_conectado.clear()
        log.warning("[LOCAL] desconectado de Mosquitto (%s); reintentando...", reason_code)

    @_protegido
    def _local_mensaje(self, _cliente, _userdata, msg):
        partes = msg.topic.split("/")
        if len(partes) == 3 and partes[1] == "lecturas":
            self.procesar_lectura(msg.payload, partes[2])
        elif len(partes) == 3 and partes[1] == "estado":
            self._estado_estacion(partes[2], msg.payload.decode("utf-8", "replace").strip('" '))

    def _estado_estacion(self, estacion: str, estado: str) -> None:
        """Registra online/offline y, si vuelve en anomalía, le reenvía el muestreo rápido."""
        if not ESTACION_RE.match(estacion):
            return
        ahora = time.time()
        with self._candado:
            info = self._estaciones.setdefault(estacion, {})
            cambio = info.get("estado") != estado
            info["estado"] = estado
            info["visto"] = iso_utc(ahora)
            info["t"] = ahora
            reenviar = (estado == "online" and cambio
                        and self._intervalo.get(estacion) == self.cfg.intervalo_anomalia_ms)
        if cambio:
            log.info("[ESTACION] %s está %s", estacion, estado)
        if reenviar:
            self._enviar_intervalo(estacion, self.cfg.intervalo_anomalia_ms, "reconexión")

    # Procesamiento de lecturas
    def procesar_lectura(self, payload: bytes, zona_topico: str) -> list[dict]:
        """Procesa una lectura y registra cuánto tardó, aunque se descarte."""
        t_rx = time.perf_counter()
        valida = [False]
        try:
            return self._procesar_lectura(payload, zona_topico, t_rx, valida)
        finally:
            self.medidor.lectura((time.perf_counter() - t_rx) * 1000, valida[0])

    def _procesar_lectura(self, payload: bytes, zona_topico: str, t_rx: float,
                          valida: list) -> list[dict]:
        """Limpieza y reglas duras: la alerta local sale en milisegundos."""
        ahora = self.reloj()
        try:
            datos = json.loads(payload)
        except ValueError:
            log.info("[LIMPIEZA] descartada: JSON inválido en fogguard/lecturas/%s", zona_topico)
            return []
        if not isinstance(datos, dict):
            return []
        datos.setdefault("zona", zona_topico)
        zona = str(datos.get("zona", "")).strip().lower()
        estacion = str(datos.get("estacion", "")).strip()
        if not ZONA_RE.match(zona) or not ESTACION_RE.match(estacion):
            log.info("[LIMPIEZA] descartada: zona o estación inválida (%r, %r)", zona, estacion)
            return []

        with self._candado:
            clave = (estacion, zona)
            limpia, motivo = ml.limpiar(datos, self._anterior.get(clave), ahora)
            if limpia is None:
                log.info("[LIMPIEZA] descartada %s/%s: %s", estacion, zona, motivo)
                return []
            valida[0] = limpia["temp"] is not None
            simulada = isinstance(limpia.get("simulacion"), dict)
            historial = self._historial[clave]
            alertas = ml.evaluar(limpia, list(historial), self.modelo)
            if limpia["temp"] is not None:
                historial.append((limpia["ts"], limpia["temp"]))
                # Conserva solo la ventana necesaria para detectar subidas rápidas
                limite = limpia["ts"] - max(float(self.modelo.get("ventana_subida_s", 60)), 60) - 5
                while historial and historial[0][0] < limite:
                    historial.popleft()
                self._anterior[clave] = limpia
            if not simulada:
                # Las estaciones simuladas no entran en resúmenes, estado ni datos de entrenamiento
                self._acumular(limpia, actuadores_validos(datos.get("actuadores")))
                info = self._estaciones.setdefault(estacion, {})
                info.update({"zona": zona, "ultima": iso_utc(ahora), "visto": iso_utc(ahora),
                             "estado": "online", "t": ahora})

            self._publicar(zona, limpia, alertas, ahora, t_rx)
            cambiar = False
            if alertas and not simulada:
                self._ultima_anomalia[estacion] = ahora
                cambiar = self._intervalo.get(estacion) != self.cfg.intervalo_anomalia_ms
        if cambiar:
            self._enviar_intervalo(estacion, self.cfg.intervalo_anomalia_ms, "anomalía")
        return alertas

    def _publicar(self, zona: str, limpia: dict, alertas: list[dict], ahora: float,
                  t_rx: float) -> list[dict]:
        """Antirrebote, alerta local y evento hacia la nube, en ese orden."""
        publicadas = []
        for alerta in alertas:
            self.seguimiento.registrar_alerta(zona, ahora)
            if self.antirrebote.permitir(zona, alerta["tipo"], alerta["nivel"], ahora):
                publicadas.append(alerta)
        latencias = [self._publicar_alerta_local(zona, alerta, ahora, t_rx)
                     for alerta in publicadas]
        for alerta, latencia_ms in zip(publicadas, latencias):
            self._encolar_evento(limpia, alerta, ahora, latencia_ms)
        return publicadas

    def _acumular(self, lectura: dict, actuadores: dict | None = None) -> None:
        """Acumula la lectura para el próximo resumen y guarda la última por zona."""
        zona = lectura["zona"]
        acc = self._acumulado.setdefault(zona, {"n": 0, "temps": [], "hums": [], "llama_max": 0,
                                                "estaciones": set()})
        acc["n"] += 1
        if lectura["temp"] is not None:
            acc["temps"].append(lectura["temp"])
        if lectura["hum"] is not None:
            acc["hums"].append(lectura["hum"])
        acc["llama_max"] = max(acc["llama_max"], lectura["llama"])
        acc["estaciones"].add(lectura["estacion"])
        ultima = self._ultimas.setdefault(zona, {})
        ultima.update({"estacion": lectura["estacion"], "llama": lectura["llama"],
                       "ts": iso_utc(lectura["ts"])})
        if actuadores is not None:
            acc["actuadores"] = actuadores
            ultima["actuadores"] = actuadores
        if lectura["temp"] is not None:
            ultima.update({"temp": lectura["temp"], "hum": lectura["hum"]})

    def _publicar_alerta_local(self, zona: str, alerta: dict, ahora: float,
                               t_rx: float) -> float:
        """Publica la alerta en el panel local y devuelve la latencia desde la recepción."""
        mensaje = {"zona": zona, "nivel": alerta["nivel"], "tipo": alerta["tipo"],
                   "mensaje": alerta["mensaje"], "nodo": self.cfg.nodo, "ts": int(ahora)}
        self.local.publish(f"fogguard/alertas/local/{zona}",
                           json.dumps(mensaje, ensure_ascii=False), qos=1)
        latencia_ms = (time.perf_counter() - t_rx) * 1000
        self.medidor.alerta(latencia_ms)
        self.alertas_recientes.append({**mensaje, "ts": iso_utc(ahora),
                                       "latencia_ms": round(latencia_ms, 2)})
        log.warning("[ALERTA LOCAL] %s %s en %s: %s (%.1f ms)", alerta["nivel"].upper(),
                    alerta["tipo"], zona, alerta["mensaje"], latencia_ms)
        return latencia_ms

    def _encolar_evento(self, lectura: dict, alerta: dict, ahora: float,
                        latencia_ms: float | None = None) -> None:
        # ts_ms es la llegada de la lectura: la nube mide sus latencias desde el mismo origen
        evento = {
            "nodo": self.cfg.nodo, "zona": lectura["zona"], "ts": iso_utc(ahora),
            "ts_ms": int(ahora * 1000),
            "tipo": alerta["tipo"], "nivel": alerta["nivel"], "mensaje": alerta["mensaje"],
            "valor": alerta["valor"], "estacion": lectura["estacion"],
            "modelo_version": self.modelo_version,
        }
        if latencia_ms is not None:
            evento["latencia_local_ms"] = round(latencia_ms, 2)
        for extra in ("puntaje", "umbral", "features"):
            if extra in alerta:
                evento[extra] = alerta[extra]
        marca = lectura.get("simulacion")
        if isinstance(marca, dict) or alerta.get("simulado"):
            evento["simulacion"] = str((marca or {}).get("id", "")) or "simulada"
        prioridad = PRIORIDAD_CRITICA if alerta["nivel"] == ml.NIVEL_CRITICA \
            else PRIORIDAD_ADVERTENCIA
        self.buffer.encolar(f"fogguard/{self.cfg.nodo}/eventos", evento, prioridad)
        log.info("[BUFFER] evento %s/%s encolado (cola=%d)", alerta["tipo"], lectura["zona"],
                 self.buffer.tamano())

    def _enviar_intervalo(self, estacion: str, intervalo_ms: int, motivo: str) -> None:
        with self._candado:
            self._intervalo[estacion] = intervalo_ms
        self.local.publish(f"fogguard/cmd/{estacion}",
                           json.dumps({"intervalo_ms": intervalo_ms}), qos=1)
        log.info("[MUESTREO] %s → %d ms (%s)", estacion, intervalo_ms, motivo)

    # Hilos periódicos
    def _hilo_resumen(self) -> None:
        while not self.detener.wait(self.cfg.resumen_s):
            self.generar_resumenes()

    def estado_estaciones(self, ahora: float) -> dict:
        """Estado de cada estación y segundos desde su última noticia."""
        with self._candado:
            return {e: {"estado": i.get("estado", "?"), "hace_s": int(ahora - i["t"])}
                    for e, i in sorted(self._estaciones.items())
                    if "t" in i and ahora - i["t"] <= ESTADO_MAX_S}

    def generar_resumenes(self) -> None:
        """Encola un resumen por zona con lo recibido y las métricas del nodo."""
        ahora = time.time()
        with self._candado:
            acumulado, self._acumulado = self._acumulado, {}
        atiende = sorted({e for acc in acumulado.values() for e in acc["estaciones"]})
        medidas = self.medidor.cerrar_periodo(len(acumulado), self.buffer.tamano(), atiende)
        comunes = {
            "nodo": self.cfg.nodo, "ts": iso_utc(ahora), "ts_ms": int(ahora * 1000),
            "peer_ok": self.peer_ok, "aws_conectado": self.nube.conectado.is_set(),
            "modelo_version": self.modelo_version, "metricas": medidas,
            "estaciones_estado": self.estado_estaciones(ahora), "codigo": CODIGO,
            "cloudwatch": self.cloudwatch_estado,
            "modelo_svm": self.svm.info() if self.svm else None,
            "trafico": self.estado_trafico or None,
            "comparacion": self.comparador.resumen(ahora),
        }
        if not acumulado:
            # Latido sin zona: el nodo sigue vivo aunque no le lleguen lecturas
            latido = {**comunes, "latido": True}
            self.buffer.encolar(f"fogguard/{self.cfg.nodo}/resumen", latido, PRIORIDAD_RESUMEN)
            log.info("[BUFFER] latido encolado (sin lecturas en el periodo, cola=%d)",
                     self.buffer.tamano())
            return
        for zona, acc in sorted(acumulado.items()):
            temps, hums = acc["temps"], acc["hums"]
            resumen = {
                **comunes, "zona": zona, "n": acc["n"],
                "temp_avg": round(sum(temps) / len(temps), 2) if temps else None,
                "temp_min": round(min(temps), 2) if temps else None,
                "temp_max": round(max(temps), 2) if temps else None,
                "hum_avg": round(sum(hums) / len(hums), 2) if hums else None,
                "hum_min": round(min(hums), 2) if hums else None,
                "hum_max": round(max(hums), 2) if hums else None,
                "llama_max": acc["llama_max"],
                "estaciones": ",".join(sorted(acc["estaciones"])),
            }
            if "actuadores" in acc:
                resumen["actuadores"] = acc["actuadores"]
            self.buffer.encolar(f"fogguard/{self.cfg.nodo}/resumen", resumen, PRIORIDAD_RESUMEN)
            log.info("[BUFFER] resumen %s encolado (n=%d, temp_avg=%s, cola=%d)",
                     zona, acc["n"], resumen["temp_avg"], self.buffer.tamano())

    def _hilo_tic(self) -> None:
        """Cada segundo: publica 'ok' en zonas en calma y relaja el muestreo adaptativo."""
        while not self.detener.wait(1.0):
            ahora = time.time()
            with self._candado:
                zonas_ok = self.seguimiento.zonas_para_ok(ahora)
                relajar = [e for e, i in self._intervalo.items()
                           if i == self.cfg.intervalo_anomalia_ms
                           and ahora - self._ultima_anomalia.get(e, 0) >= self.cfg.calma_s]
            for zona in zonas_ok:
                mensaje = {"zona": zona, "nivel": ml.NIVEL_OK, "tipo": "ok",
                           "mensaje": f"Sin alertas en {zona}", "nodo": self.cfg.nodo,
                           "ts": int(ahora)}
                self.local.publish(f"fogguard/alertas/local/{zona}",
                                   json.dumps(mensaje, ensure_ascii=False), qos=1)
                log.info("[ALERTA LOCAL] OK en %s: 60 s sin alertas", zona)
            for estacion in relajar:
                self._enviar_intervalo(estacion, self.cfg.intervalo_normal_ms, "calma")
            self.nube.asegurar()

    def _hilo_emisor(self) -> None:
        """Vacía el buffer hacia AWS IoT con QoS 1; solo borra lo confirmado."""
        while not self.detener.is_set():
            cliente = self.nube.cliente
            if cliente is None or not self.nube.conectado.is_set():
                self.detener.wait(1.0)
                continue
            filas = self.buffer.siguientes(25)
            if not filas:
                self.detener.wait(0.5)
                continue
            enviados = []
            for fila_id, topico, payload in filas:
                try:
                    info = cliente.publish(topico, payload, qos=1)
                except Exception:  # noqa: BLE001
                    break
                if info.rc != mqtt.MQTT_ERR_SUCCESS:
                    break
                enviados.append((fila_id, info))
            confirmados = []
            for fila_id, info in enviados:
                try:
                    info.wait_for_publish(timeout=10)
                except (RuntimeError, ValueError):
                    pass
                if info.is_published():
                    confirmados.append(fila_id)
            self.buffer.borrar(confirmados)
            if confirmados:
                log.info("[NUBE] %d mensajes confirmados por AWS IoT (cola=%d)",
                         len(confirmados), self.buffer.tamano())
            if len(confirmados) < len(filas):
                self.detener.wait(2.0)

    def _hilo_peer(self) -> None:
        """Vigila el /health del nodo par para informar peer_ok en los resúmenes."""
        if not self.cfg.peer_ip:
            log.info("[PEER] sin PEER_IP: no hay nodo par que vigilar")
            return
        url = f"http://{self.cfg.peer_ip}:{self.cfg.peer_port}/health"
        while not self.detener.is_set():
            try:
                with urllib.request.urlopen(url, timeout=3) as resp:
                    ok = resp.status == 200 and bool(json.loads(resp.read()).get("ok"))
            except Exception:  # noqa: BLE001
                ok = False
            if ok != self.peer_ok:
                if ok:
                    log.info("[PEER] el nodo par %s responde", self.cfg.peer_ip)
                else:
                    log.warning("[PEER] el nodo par %s NO responde", self.cfg.peer_ip)
            self.peer_ok = ok
            self.detener.wait(self.cfg.peer_cada_s)

    # API HTTP de salud y demostración
    def salud(self) -> dict:
        with self._candado:
            zonas = {z: dict(v) for z, v in self._ultimas.items()}
            estaciones = {e: {k: v for k, v in i.items() if k != "t"}
                          for e, i in self._estaciones.items()}
            en_alerta = self.seguimiento.en_alerta()
        sim = self.ordenes.en_curso
        return {
            "nodo": self.cfg.nodo,
            "codigo": CODIGO,
            "ok": self.local_conectado.is_set(),
            "aws_conectado": self.nube.conectado.is_set(),
            "aws_habilitado": self.nube.habilitado,
            "corte": self.nube.corte,
            "cola": self.buffer.tamano(),
            "modelo_version": self.modelo_version,
            "peer_ok": self.peer_ok,
            "zonas": zonas,
            "zonas_en_alerta": en_alerta,
            "estaciones": estaciones,
            "metricas": self.medidor.ultimo or None,
            "svm": self.svm.info() if self.svm else None,
            "trafico": self.estado_trafico or None,
            "simulacion": sim,
            "ultima_simulacion": self.ordenes.ultima,
            "comparacion": self.comparador.resumen(),
            "alertas_recientes": list(self.alertas_recientes)[-8:],
            "cloudwatch": self.cloudwatch_estado,
        }

    # Apoyo de las órdenes de la demo
    def responder(self, datos: dict, directo: bool = False) -> None:
        """Respuesta a una orden: la regla IoT la escribe en DynamoDB como item DEMO."""
        ahora = time.time()
        item = {"pk": "DEMO", "sk": datos["id"], "nodo": self.cfg.nodo, "ts": iso_utc(ahora),
                "expira": int(ahora) + EXPIRA_RESPUESTA_S,
                **{k: v for k, v in datos.items() if k != "id" and v is not None}}
        topico = f"fogguard/{self.cfg.nodo}/respuestas"
        if directo and self.nube.publicar_directo(topico, item):
            return
        self.buffer.encolar(topico, item, PRIORIDAD_CRITICA)

    def _hilo_cloudwatch(self) -> None:
        """Cada minuto: latido y métricas por IoT Core; la regla fogguard_metricas los pasa a CloudWatch."""
        if self.cfg.aws_deshabilitado or not self.cfg.cloudwatch:
            self.cloudwatch_estado = "deshabilitado"
            return
        while not self.detener.wait(60 - time.time() % 60 + 5):
            valores = self.medidor.cerrar_minuto(self.buffer.tamano())
            comparacion = self.comparador.resumen(ventana_s=60)
            valores.update({"TraficoAnomalo": self.estado_trafico.get("anomalas_min", 0),
                            "LatenciaEsp32Ms": comparacion["fog_ms"],
                            "LatenciaNubeMs": comparacion["nube_ida_vuelta_ms"]})
            payload = {"nodo": self.cfg.nodo, "ts": int(time.time()),
                       **{k: v for k, v in valores.items() if v is not None}}
            if self.nube.publicar_directo(f"fogguard/{self.cfg.nodo}/metricas", payload):
                if self.cloudwatch_estado != "ok":
                    log.info("[CLOUDWATCH] métricas por IoT Core cada minuto (namespace FogGuard)")
                self.cloudwatch_estado = "ok"
            else:
                self.cloudwatch_estado = "sin conexión con AWS IoT: latido no enviado"

    def _hilo_trafico(self) -> None:
        """Cada 5 s cierra la ventana de tráfico del broker, la clasifica con el SVM y la guarda."""
        if self.trafico is None:
            return
        log.info("[TRAFICO] monitor del broker activo: ventanas de %.0f s, SVM %s",
                 svm.VENTANA_S, self.svm_version)
        while not self.detener.wait(svm.VENTANA_S - time.time() % svm.VENTANA_S):
            self.procesar_ventana(self.trafico.cerrar())

    def procesar_ventana(self, ventana: dict) -> None:
        modelo = self.svm
        if modelo is not None:
            ventana.update(modelo.puntuar(ventana["x"]))
            ventana["modelo"] = modelo.version
        self.trafico.guardar(ventana)
        ultimas = self.trafico.entre(ventana["t"] - 60, ventana["t"])
        self.estado_trafico = {
            "ts": ventana["ts"], "anomalo": bool(ventana.get("anomalo")),
            "puntaje": ventana.get("puntaje"), "x": ventana["x"], "features": list(svm.FEATURES),
            "anomalas_min": sum(1 for v in ultimas if v.get("anomalo")),
            "ventanas_hora": len(self.trafico.ventanas), "modelo": self.svm_version}
        if ventana.get("anomalo"):
            # La feature más alejada de lo normal, en desviaciones estándar del escalador
            z = (svm.transformar([ventana["x"]])[0] - modelo.media) / modelo.escala
            peor = int(z.argmax())
            alerta = {"tipo": "trafico_anomalo", "nivel": ml.NIVEL_ADVERTENCIA,
                      "mensaje": f"Tráfico anómalo en el broker del fog: puntaje SVM "
                                 f"{ventana['puntaje']:.2f} ({ventana['n']} mensajes en 5 s, "
                                 f"{svm.NOMBRES[svm.FEATURES[peor]]} alto)",
                      "valor": ventana["puntaje"], "puntaje": ventana["puntaje"],
                      "features": ventana["x"], "simulado": ventana.get("sim", False)}
            lectura = {"zona": ZONA_RED, "estacion": "broker", "ts": ventana["t"]}
            self._publicar(ZONA_RED, lectura, [alerta], ventana["t"], time.perf_counter())
        self._lote_trafico.append({k: ventana.get(k) for k in
                                   ("ts", "x", "sim", "anomalo", "puntaje", "modelo")})
        if len(self._lote_trafico) >= VENTANAS_POR_LOTE:
            lote, self._lote_trafico = self._lote_trafico, []
            self.buffer.encolar(f"fogguard/{self.cfg.nodo}/trafico",
                                {"nodo": self.cfg.nodo, "ts": ventana["ts"], "ventanas": lote},
                                PRIORIDAD_RESUMEN)

    def publicar_escenario(self, escenario: dict) -> dict:
        """Valida un escenario de demo y lo reenvía al simulador."""
        zona = str(escenario.get("zona", "")).strip().lower()
        tipo = str(escenario.get("tipo", "")).strip().lower()
        try:
            duracion = int(escenario.get("duracion_s", 120))
        except (TypeError, ValueError):
            duracion = -1
        if not ZONA_RE.match(zona) or tipo not in TIPOS_ESCENARIO or not 1 <= duracion <= 3600:
            raise ValueError("se espera {zona, tipo: helada|calor|fuego|normal, "
                             "duracion_s: 1..3600}")
        limpio = {"zona": zona, "tipo": tipo, "duracion_s": duracion}
        self.local.publish("fogguard/sim/escenario", json.dumps(limpio), qos=1)
        log.info("[SIM] escenario publicado: %s", limpio)
        return limpio

    def _servidor_http(self) -> ThreadingHTTPServer:
        """Sirve GET /health, POST /corte y POST /escenario en el puerto HTTP_PORT."""
        app = self

        class Manejador(BaseHTTPRequestHandler):
            server_version = "FogGuard"

            def _responder(self, codigo: int, cuerpo: dict) -> None:
                datos = json.dumps(cuerpo, ensure_ascii=False).encode("utf-8")
                self.send_response(codigo)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(datos)))
                self.end_headers()
                self.wfile.write(datos)

            def do_GET(self):  # noqa: N802
                ruta = urlparse(self.path).path
                if ruta == "/health":
                    self._responder(200, app.salud())
                elif ruta in ("/", "/index.html"):
                    with open(os.path.join(DIR_CODIGO, "estado.html"), "rb") as f:
                        datos = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(datos)))
                    self.end_headers()
                    self.wfile.write(datos)
                else:
                    self._responder(404, {"error": "ruta no encontrada"})

            def do_POST(self):  # noqa: N802
                ruta = urlparse(self.path)
                if ruta.path == "/corte":
                    activo = (parse_qs(ruta.query).get("activo") or [""])[0].lower()
                    if activo in ("1", "true"):
                        app.nube.cortar()
                    elif activo in ("0", "false"):
                        app.nube.reanudar()
                    else:
                        self._responder(400, {"error": "usa /corte?activo=1 o /corte?activo=0"})
                        return
                    self._responder(200, {"nodo": app.cfg.nodo, "corte": app.nube.corte,
                                          "cola": app.buffer.tamano()})
                elif ruta.path == "/trafico":
                    ident = "local-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                    threading.Thread(target=app.ordenes.trafico, args=(ident, "terminal"),
                                     name="trafico", daemon=True).start()
                    self._responder(202, {"id": ident, "detalle": "simulación iniciada (~45 s); "
                                          "el resultado queda en /health → ultima_simulacion"})
                elif ruta.path == "/escenario":
                    try:
                        largo = min(int(self.headers.get("Content-Length") or 0), 4096)
                        escenario = json.loads(self.rfile.read(largo) or b"{}")
                        self._responder(200, app.publicar_escenario(escenario))
                    except (ValueError, AttributeError) as exc:
                        self._responder(400, {"error": str(exc)})
                else:
                    self._responder(404, {"error": "ruta no encontrada"})

            def log_message(self, formato, *args):
                log.debug("[HTTP] " + formato, *args)

        return ThreadingHTTPServer(("0.0.0.0", self.cfg.http_port), Manejador)

    # Ciclo de vida
    def ejecutar(self) -> None:
        log.info("Nodo fog %s iniciando (código %s, modelo %s, AWS %s)", self.cfg.nodo, CODIGO,
                 self.modelo_version,
                 "deshabilitado" if self.cfg.aws_deshabilitado else "habilitado")
        servidor = self._servidor_http()
        hilos = [
            threading.Thread(target=servidor.serve_forever, name="http", daemon=True),
            threading.Thread(target=self._hilo_resumen, name="resumen", daemon=True),
            threading.Thread(target=self._hilo_tic, name="tic", daemon=True),
            threading.Thread(target=self._hilo_emisor, name="emisor", daemon=True),
            threading.Thread(target=self._hilo_peer, name="peer", daemon=True),
            threading.Thread(target=self._hilo_cloudwatch, name="cloudwatch", daemon=True),
            threading.Thread(target=self._hilo_trafico, name="trafico", daemon=True),
        ]
        self._iniciar_local()
        self.nube.iniciar()
        for hilo in hilos:
            hilo.start()
        log.info("Página local en http://localhost:%d (API: /health, /trafico, /corte)",
                 self.cfg.http_port)
        while not self.detener.wait(1.0):
            pass
        log.info("Deteniendo el nodo fog...")
        servidor.shutdown()
        self.local.disconnect()
        self.local.loop_stop()
        if self.nube.cliente is not None:
            self.nube.cliente.disconnect()
            self.nube.cliente.loop_stop()
        self.buffer.cerrar()


def main() -> None:
    logging.basicConfig(level=_env("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(message)s")
    nodo = NodoFog(Config())

    def _parar(*_):
        nodo.detener.set()

    signal.signal(signal.SIGTERM, _parar)
    signal.signal(signal.SIGINT, _parar)
    nodo.ejecutar()


if __name__ == "__main__":
    main()
