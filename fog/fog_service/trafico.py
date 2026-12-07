"""Monitor del tráfico que recibe el broker del fog (ventanas de 5 s) y simulador de tráfico anómalo."""
from __future__ import annotations

import json
import logging
import os
import statistics
import threading
import time
from collections import deque
from datetime import datetime, timezone

import svm_trafico as svm

log = logging.getLogger("fog")

PREFIJO_SIM = "sim-trafico"          # Clientes del simulador: marcan la ventana, el SVM no lo ve
TOPICO_SIM = "fogguard/sim/trafico"
MAX_CLAVES_SEQ = 1000


def iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def analizar(topico: str, datos: bytes, topico_datos: str) -> tuple[bool, tuple | None, int | None]:
    """(válido, clave de seq, seq) de un mensaje que llegó al broker."""
    if topico.startswith("fogguard/estado/"):
        return True, None, None
    try:
        cuerpo = json.loads(datos)
    except (ValueError, UnicodeDecodeError):
        return False, None, None
    if not isinstance(cuerpo, dict):
        return False, None, None
    seq = cuerpo.get("seq")
    seq = seq if isinstance(seq, int) and not isinstance(seq, bool) else None
    if topico == topico_datos:
        ident = cuerpo.get("id")
        if not isinstance(ident, str) or seq is None:
            return False, None, None
        return True, ("datos", ident), seq
    if topico.startswith("fogguard/lecturas/") and isinstance(cuerpo.get("estacion"), str):
        return True, ("lectura", cuerpo["estacion"], topico), seq
    return True, None, None


class MonitorTrafico:
    """Cuenta lo que publican los clientes externos (no el propio fog) y cierra ventanas de 5 s."""

    def __init__(self, internos: tuple[str, ...], topico_datos: str = "unsa/meral/fog/datos",
                 reloj=time.time):
        self.internos = tuple(internos)
        self.topico_datos = topico_datos
        self.reloj = reloj
        self._candado = threading.Lock()
        self._ultima_llegada: float | None = None
        self._seq: dict[tuple, int] = {}
        self.ventanas: deque = deque(maxlen=720)   # Última hora
        self.inicio = reloj()
        self._vaciar()

    def _vaciar(self) -> None:
        self._n = self._bytes = self._con = self._inv = self._seq_mal = 0
        self._intervalos: list[float] = []
        self._sim = False

    def es_interno(self, cliente: str) -> bool:
        return any(cliente.startswith(p) for p in self.internos)

    def conexion(self, cliente: str) -> None:
        if self.es_interno(cliente):
            return
        with self._candado:
            self._con += 1
            self._sim = self._sim or cliente.startswith(PREFIJO_SIM)

    def mensaje(self, cliente: str, topico: str, datos: bytes) -> None:
        if self.es_interno(cliente) or topico.startswith("$"):
            return
        ahora = self.reloj()
        valido, clave, seq = analizar(topico, datos or b"", self.topico_datos)
        with self._candado:
            self._n += 1
            self._bytes += len(datos or b"")
            if self._ultima_llegada is not None:
                self._intervalos.append(ahora - self._ultima_llegada)
            self._ultima_llegada = ahora
            if not valido:
                self._inv += 1
            if clave is not None and seq is not None:
                anterior = self._seq.get(clave)
                if anterior is not None and seq != anterior + 1:
                    self._seq_mal += 1
                if len(self._seq) >= MAX_CLAVES_SEQ and clave not in self._seq:
                    self._seq.clear()
                self._seq[clave] = seq
            self._sim = self._sim or cliente.startswith(PREFIJO_SIM)

    def cerrar(self) -> dict:
        """Features de la ventana que termina ahora; reinicia los contadores."""
        ahora = self.reloj()
        with self._candado:
            n, total = self._n, self._bytes
            intervalos = self._intervalos
            x = [round(n / svm.VENTANA_S, 3), round(total / svm.VENTANA_S, 1),
                 round(total / n, 1) if n else 0.0,
                 round(statistics.pstdev(intervalos), 4) if len(intervalos) >= 2 else 0.0,
                 self._con, self._inv, self._seq_mal]
            ventana = {"t": ahora, "ts": iso_utc(ahora), "x": x, "sim": self._sim, "n": n}
            self._vaciar()
        return ventana

    def guardar(self, ventana: dict) -> None:
        with self._candado:
            self.ventanas.append(ventana)

    def entre(self, desde: float, hasta: float) -> list[dict]:
        with self._candado:
            return [v for v in self.ventanas if desde <= v["t"] <= hasta]


def _cliente(nombre: str, usuario: str | None, clave: str | None):
    import paho.mqtt.client as mqtt

    c = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                    client_id=f"{PREFIJO_SIM}-{nombre}-{os.getpid()}", protocol=mqtt.MQTTv311)
    if usuario:
        c.username_pw_set(usuario, clave or "")
    return c


def _esperar(hasta: float, detener: threading.Event | None) -> bool:
    while time.monotonic() < hasta:
        if detener is not None and detener.is_set():
            return False
        time.sleep(min(0.05, max(hasta - time.monotonic(), 0)))
    return True


def simular(host: str, puerto: int, usuario: str | None = None, clave: str | None = None,
            fase_s: float = 10.0, detener: threading.Event | None = None) -> dict:
    """~30 s contra el broker local: inundación, payloads gigantes o malformados y ráfaga de conexiones."""
    resumen = {"mensajes": 0, "bytes": 0, "conexiones": 0, "inicio": time.time()}

    # 1. Inundación: ~100 mensajes por segundo de un solo cliente
    c = _cliente("inundacion", usuario, clave)
    c.connect(host, puerto, keepalive=30)
    c.loop_start()
    resumen["conexiones"] += 1
    fin = time.monotonic() + fase_s
    i = 0
    while time.monotonic() < fin and not (detener and detener.is_set()):
        payload = json.dumps({"id": "sim", "n": i, "relleno": "x" * 40})
        c.publish(TOPICO_SIM, payload, qos=0)
        resumen["mensajes"] += 1
        resumen["bytes"] += len(payload)
        i += 1
        _esperar(time.monotonic() + 0.01, detener)
    c.disconnect()
    c.loop_stop()

    # 2. Payloads gigantes (20 KB) y malformados, 4 por segundo
    c = _cliente("payload", usuario, clave)
    c.connect(host, puerto, keepalive=30)
    c.loop_start()
    resumen["conexiones"] += 1
    fin = time.monotonic() + fase_s
    i = 0
    while time.monotonic() < fin and not (detener and detener.is_set()):
        payload = (json.dumps({"id": "sim", "relleno": "x" * 20000}).encode() if i % 2 == 0
                   else b"\x00\xff{{no-es-json" * 8)
        c.publish(TOPICO_SIM, payload, qos=0)
        resumen["mensajes"] += 1
        resumen["bytes"] += len(payload)
        i += 1
        _esperar(time.monotonic() + 0.25, detener)
    c.disconnect()
    c.loop_stop()

    # 3. Ráfaga de conexiones nuevas: cada cliente conecta, publica una vez y se va
    fin = time.monotonic() + fase_s
    i = 0
    while time.monotonic() < fin and not (detener and detener.is_set()):
        c = _cliente(f"con{i}", usuario, clave)
        try:
            c.connect(host, puerto, keepalive=10)
            c.loop_start()
            c.publish(TOPICO_SIM, b'{"id":"sim"}', qos=0).wait_for_publish(1)
            resumen["conexiones"] += 1
            resumen["mensajes"] += 1
        except Exception:  # noqa: BLE001 - el broker puede rechazar en plena ráfaga
            pass
        finally:
            c.disconnect()
            c.loop_stop()
        i += 1
        _esperar(time.monotonic() + 0.15, detener)
    resumen["fin"] = time.time()
    return resumen


def evaluar(ventanas: list[dict]) -> dict:
    """Aciertos del SVM: las ventanas con tráfico simulado son el ataque real."""
    y_real = [1 if v.get("sim") else 0 for v in ventanas if "anomalo" in v]
    y_pred = [1 if v.get("anomalo") else 0 for v in ventanas if "anomalo" in v]
    datos = svm.metricas(y_real, y_pred)
    ataque = [v for v in ventanas if v.get("sim") and "anomalo" in v]
    detectadas = [v for v in ataque if v.get("anomalo")]
    datos.update({
        "ventanas": len(y_real), "ventanas_ataque": len(ataque), "detectadas": len(detectadas),
        "detectado": bool(detectadas),
        "puntaje_max": max((v.get("puntaje", 0) for v in ataque), default=None),
    })
    if detectadas and ataque:
        datos["segundos_hasta_detectar"] = round(detectadas[0]["t"] - ataque[0]["t"] + svm.VENTANA_S, 1)
    return datos


def explicar(r: dict) -> str:
    """Resultado en lenguaje simple para el dashboard."""
    if not r.get("ventanas_ataque"):
        return "No se registraron ventanas de ataque: el broker local no recibió el tráfico simulado."
    pct = lambda v: "sin datos" if v is None else f"{round(v * 100)} %"  # noqa: E731
    falsas = r.get("fp", 0)
    texto = (f"marcó como anómalas {r['detectadas']} de {r['ventanas_ataque']} ventanas del ataque "
             f"(recall {pct(r.get('recall'))}) y tuvo {falsas} falsa{'s' if falsas != 1 else ''} "
             f"alarma{'s' if falsas != 1 else ''} en el tráfico normal (precisión "
             f"{pct(r.get('precision'))}).")
    if r.get("detectado"):
        return f"Sí, lo detectó a los {r.get('segundos_hasta_detectar')} s: el SVM {texto}"
    return f"No lo detectó: el SVM {texto}"
