"""Métricas del nodo fog: CPU y RAM desde /proc, acumuladores por resumen y por minuto (CloudWatch)."""
from __future__ import annotations

import os
import threading
import time


def leer_cpu(ruta: str = "/proc/stat") -> tuple[int, int] | None:
    """(tiempo ocioso, tiempo total) de la línea cpu de /proc/stat, o None si no se puede leer."""
    if os.name == "nt" and ruta == "/proc/stat":
        return _cpu_psutil()
    try:
        with open(ruta, encoding="ascii") as f:
            campos = f.readline().split()
    except OSError:
        return None
    if not campos or campos[0] != "cpu" or len(campos) < 5:
        return None
    try:
        valores = [int(v) for v in campos[1:9]]
    except ValueError:
        return None
    ocioso = valores[3] + (valores[4] if len(valores) > 4 else 0)  # idle + iowait
    return ocioso, sum(valores)


def _cpu_psutil() -> tuple[int, int] | None:
    """En Windows (fog local) no hay /proc: se usa psutil si está instalado."""
    try:
        import psutil
    except ImportError:
        return None
    t = psutil.cpu_times()
    return int(t.idle * 100), int(sum(t) * 100)


def porcentaje_cpu(antes: tuple[int, int] | None, despues: tuple[int, int] | None) -> float | None:
    """Uso de CPU entre dos muestras de leer_cpu(); None si falta alguna o no pasó tiempo."""
    if antes is None or despues is None:
        return None
    total = despues[1] - antes[1]
    if total <= 0:
        return None
    ocupado = total - (despues[0] - antes[0])
    return round(max(0.0, min(100.0, 100.0 * ocupado / total)), 1)


def porcentaje_ram(ruta: str = "/proc/meminfo") -> float | None:
    """RAM en uso según MemTotal y MemAvailable, o None si no se puede leer."""
    if os.name == "nt" and ruta == "/proc/meminfo":
        try:
            import psutil
        except ImportError:
            return None
        return round(float(psutil.virtual_memory().percent), 1)
    valores = {}
    try:
        with open(ruta, encoding="ascii") as f:
            for linea in f:
                clave, _, resto = linea.partition(":")
                if clave in ("MemTotal", "MemAvailable"):
                    valores[clave] = int(resto.split()[0])
    except (OSError, ValueError, IndexError):
        return None
    total, libre = valores.get("MemTotal"), valores.get("MemAvailable")
    if not total or libre is None:
        return None
    return round(100.0 * (total - libre) / total, 1)


def _resumen_latencias(valores: list[float]) -> tuple[float | None, float | None]:
    if not valores:
        return None, None
    return round(sum(valores) / len(valores), 2), round(max(valores), 2)


class Medidor:
    """Acumula lo que pasa en un periodo de resumen y lo entrega como un diccionario."""

    def __init__(self, ruta_stat: str = "/proc/stat", ruta_meminfo: str = "/proc/meminfo",
                 reloj=time.monotonic):
        self._ruta_stat = ruta_stat
        self._ruta_meminfo = ruta_meminfo
        self._reloj = reloj
        self._candado = threading.Lock()
        self._inicio = reloj()
        self._cpu = leer_cpu(ruta_stat)
        self._lecturas = 0
        self._validas = 0
        self._eventos = 0
        self._proceso_ms: list[float] = []
        self._alerta_ms: list[float] = []
        # Acumuladores del minuto que se publica en CloudWatch
        self._min_inicio = reloj()
        self._min_cpu = self._cpu
        self._min_lecturas = 0
        self._min_validas = 0
        self._min_alerta_ms: list[float] = []
        self.lecturas_total = 0
        self.resumenes_total = 0
        self.ultimo: dict = {}

    def lectura(self, proceso_ms: float, valida: bool = True) -> None:
        """Cuenta una lectura recibida, si pasó la limpieza y cuánto tardó en procesarse."""
        with self._candado:
            self._lecturas += 1
            self._validas += int(valida)
            self._min_lecturas += 1
            self._min_validas += int(valida)
            self.lecturas_total += 1
            self._proceso_ms.append(proceso_ms)

    def alerta(self, latencia_ms: float) -> None:
        """Latencia desde que llegó la lectura hasta que salió la alerta local."""
        with self._candado:
            self._alerta_ms.append(latencia_ms)
            self._min_alerta_ms.append(latencia_ms)
            self._eventos += 1

    def cerrar_minuto(self, cola: int) -> dict:
        """Valores del minuto para CloudWatch (None si no hay dato); reinicia el minuto."""
        ahora = self._reloj()
        cpu = leer_cpu(self._ruta_stat)
        with self._candado:
            duracion = max(ahora - self._min_inicio, 1e-6)
            lecturas, validas, alerta = self._min_lecturas, self._min_validas, self._min_alerta_ms
            cpu_pct = porcentaje_cpu(self._min_cpu, cpu)
            self._min_inicio, self._min_cpu = ahora, cpu
            self._min_lecturas = self._min_validas = 0
            self._min_alerta_ms = []
        return {
            "Heartbeat": 1,
            "MensajesPorMinuto": round(lecturas * 60.0 / duracion, 1),
            "DatosValidosPct": porcentaje(validas, lecturas),
            "LatenciaAlertaLocalMs": _resumen_latencias(alerta)[0],
            "CpuPct": cpu_pct,
            "RamPct": porcentaje_ram(self._ruta_meminfo),
            "ColaBuffer": cola,
        }

    def cerrar_periodo(self, resumenes: int, cola: int, atiende: list[str]) -> dict:
        """Métricas del periodo que termina; reinicia los acumuladores."""
        ahora = self._reloj()
        cpu = leer_cpu(self._ruta_stat)
        with self._candado:
            duracion = max(ahora - self._inicio, 1e-6)
            lecturas, validas, eventos = self._lecturas, self._validas, self._eventos
            proceso, alerta = self._proceso_ms, self._alerta_ms
            self.resumenes_total += resumenes
            total_lecturas, total_resumenes = self.lecturas_total, self.resumenes_total
            cpu_pct = porcentaje_cpu(self._cpu, cpu)
            self._inicio, self._cpu = ahora, cpu
            self._lecturas = self._validas = self._eventos = 0
            self._proceso_ms, self._alerta_ms = [], []
        proceso_avg, proceso_max = _resumen_latencias(proceso)
        alerta_avg, alerta_max = _resumen_latencias(alerta)
        metricas = {
            "periodo_s": round(duracion, 1),
            "cpu_pct": cpu_pct,
            "ram_pct": porcentaje_ram(self._ruta_meminfo),
            "lecturas": lecturas,
            "validos_pct": porcentaje(validas, lecturas),
            "resumenes": resumenes,
            "eventos": eventos,
            "msg_min": round(lecturas * 60.0 / duracion, 1),
            "reduccion_pct": reduccion(lecturas, resumenes),
            "lecturas_total": total_lecturas,
            "resumenes_total": total_resumenes,
            "reduccion_total_pct": reduccion(total_lecturas, total_resumenes),
            "lat_proceso_ms_avg": proceso_avg,
            "lat_proceso_ms_max": proceso_max,
            "lat_alerta_ms_avg": alerta_avg,
            "lat_alerta_ms_max": alerta_max,
            "cola": cola,
            "atiende": sorted(atiende),
        }
        self.ultimo = metricas
        return metricas


def reduccion(lecturas: int, resumenes: int) -> float | None:
    """Porcentaje de mensajes que no suben a la nube gracias a los resúmenes."""
    if lecturas <= 0:
        return None
    return round(max(0.0, 100.0 * (1 - resumenes / lecturas)), 1)


def porcentaje(parte: int, total: int) -> float | None:
    return round(100.0 * parte / total, 1) if total > 0 else None


UNIDADES_CW = {"Heartbeat": "Count", "MensajesPorMinuto": "Count", "DatosValidosPct": "Percent",
               "LatenciaAlertaLocalMs": "Milliseconds", "CpuPct": "Percent", "RamPct": "Percent",
               "ColaBuffer": "Count"}


def datos_cloudwatch(nodo: str, valores: dict) -> list[dict]:
    """MetricData de PutMetricData (namespace FogGuard, dimensión Nodo); omite los None."""
    return [{"MetricName": nombre, "Dimensions": [{"Name": "Nodo", "Value": nodo}],
             "Value": float(valor), "Unit": UNIDADES_CW[nombre]}
            for nombre, valor in valores.items() if valor is not None and nombre in UNIDADES_CW]
