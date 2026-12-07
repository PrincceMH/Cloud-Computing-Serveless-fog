"""Limpieza, detección y control de alertas sin E/S; se copia tal cual a las Lambdas de MLOps."""
from __future__ import annotations

import math
from typing import Iterable

# Rangos físicos del DHT22 y filtros de ruido
RANGO_TEMP = (-40.0, 80.0)
RANGO_HUM = (0.0, 100.0)
SALTO_MAX_C = 25.0          # Un salto mayor en menos de SALTO_VENTANA_S es ruido del sensor
SALTO_VENTANA_S = 5.0
TS_TOLERANCIA_S = 300.0     # Si el ts de la estación se desvía más, se usa el reloj del fog

NIVEL_CRITICA = "critica"
NIVEL_ADVERTENCIA = "advertencia"
NIVEL_OK = "ok"

# El tráfico de red anómalo lo detecta el SVM (svm_trafico.py) como trafico_anomalo
TIPOS = ("fuego", "temp_critica", "calor_rapido", "helada", "trafico_anomalo")
CLAVES_MODELO = ("version", "temp_critica", "subida_rapida_c", "ventana_subida_s", "helada")


def _a_float(valor) -> float | None:
    """Convierte a float; devuelve None si no es un número finito."""
    if valor is None or isinstance(valor, bool):
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    if math.isnan(numero) or math.isinf(numero):
        return None
    return numero


def normalizar_llama(valor) -> int:
    """Normaliza el campo `llama` a 0/1 (acepta bool, número o texto)."""
    if isinstance(valor, bool):
        return int(valor)
    if isinstance(valor, str):
        return 1 if valor.strip().lower() in ("1", "true", "si", "sí", "on") else 0
    numero = _a_float(valor)
    return 1 if numero is not None and numero > 0 else 0


def limpiar(lectura: dict, anterior: dict | None = None, ahora: float | None = None
            ) -> tuple[dict | None, str | None]:
    """Devuelve (lectura, None) o (None, motivo); una lectura con llama nunca se descarta."""
    if not isinstance(lectura, dict):
        return None, "payload no es un objeto JSON"

    estacion = str(lectura.get("estacion") or "").strip()
    zona = str(lectura.get("zona") or "").strip().lower()
    if not estacion or not zona:
        return None, "faltan 'estacion' o 'zona'"

    llama = normalizar_llama(lectura.get("llama", 0))

    # Usa el ts de la estación solo si es razonable; si no, el del fog
    ts = _a_float(lectura.get("ts"))
    if ahora is not None and (ts is None or abs(ts - ahora) > TS_TOLERANCIA_S):
        ts = ahora
    if ts is None:
        return None, "sin marca de tiempo"

    temp = _a_float(lectura.get("temp"))
    hum = _a_float(lectura.get("hum"))
    motivo = None
    if temp is None or hum is None:
        motivo = "temp/hum NaN o ausente"
    elif not (RANGO_TEMP[0] <= temp <= RANGO_TEMP[1]):
        motivo = f"temp fuera de rango ({temp})"
    elif not (RANGO_HUM[0] <= hum <= RANGO_HUM[1]):
        motivo = f"hum fuera de rango ({hum})"
    elif anterior is not None and anterior.get("temp") is not None:
        dt = ts - float(anterior["ts"])
        if 0 <= dt < SALTO_VENTANA_S and abs(temp - float(anterior["temp"])) > SALTO_MAX_C:
            motivo = f"salto de {temp - float(anterior['temp']):+.1f} °C en {dt:.1f} s"

    if motivo is not None:
        if llama != 1:
            return None, motivo
        temp, hum = None, None  # El fuego se conserva aunque el clima sea inválido

    limpia = {
        "estacion": estacion,
        "zona": zona,
        "temp": temp,
        "hum": hum,
        "llama": llama,
        "ts": ts,
    }
    for extra in ("seq", "rssi", "simulacion"):
        if extra in lectura:
            limpia[extra] = lectura[extra]
    return limpia, None


# Reglas duras de la sección 4.4

def _alerta(tipo: str, nivel: str, mensaje: str, valor) -> dict:
    return {"tipo": tipo, "nivel": nivel, "mensaje": mensaje, "valor": valor}


def evaluar(lectura: dict, historial: Iterable[tuple[float, float]], modelo: dict) -> list[dict]:
    """Reglas duras (fuego, crítica, calor rápido y helada); historial trae (ts, temp)."""
    alertas: list[dict] = []
    zona = lectura["zona"]
    estacion = lectura["estacion"]
    temp = lectura.get("temp")
    hum = lectura.get("hum")
    ts = float(lectura["ts"])

    if lectura.get("llama") == 1:
        alertas.append(_alerta("fuego", NIVEL_CRITICA,
                               f"Llama detectada en {zona} ({estacion})", 1))

    if temp is None:
        return alertas

    temp_critica = float(modelo.get("temp_critica", 50.0))
    if temp >= temp_critica:
        alertas.append(_alerta("temp_critica", NIVEL_CRITICA,
                               f"Temperatura crítica en {zona}: {temp:.1f} °C", temp))

    ventana = float(modelo.get("ventana_subida_s", 60))
    subida = float(modelo.get("subida_rapida_c", 5.0))
    recientes = [t for (t_ts, t) in historial if t is not None and ts - ventana <= t_ts <= ts]
    if recientes:
        minimo = min(recientes)
        if temp - minimo >= subida:
            alertas.append(_alerta("calor_rapido", NIVEL_ADVERTENCIA,
                                   f"Calor rápido en {zona}: +{temp - minimo:.1f} °C en "
                                   f"{int(ventana)} s ({temp:.1f} °C)", round(temp - minimo, 2)))

    helada = modelo.get("helada") or {}
    if hum is not None and temp <= float(helada.get("temp_max", 2.0)) \
            and hum >= float(helada.get("hum_min", 80.0)):
        nivel = NIVEL_CRITICA if temp <= float(helada.get("temp_critica", 0.0)) \
            else NIVEL_ADVERTENCIA
        alertas.append(_alerta("helada", nivel,
                               f"Riesgo de helada en {zona}: {temp:.1f} °C, {hum:.0f} % HR",
                               temp))
    return alertas


def validar_modelo(modelo: dict) -> None:
    """Lanza ValueError si el modelo no trae las reglas duras (acepta también el formato viejo)."""
    if not isinstance(modelo, dict):
        raise ValueError("el modelo no es un objeto JSON")
    for clave in CLAVES_MODELO:
        if clave not in modelo:
            raise ValueError(f"falta la clave '{clave}' en el modelo")
    for clave in ("temp_critica", "subida_rapida_c", "ventana_subida_s"):
        if _a_float(modelo[clave]) is None:
            raise ValueError(f"'{clave}' debe ser numérico")
    helada = modelo["helada"]
    if not isinstance(helada, dict) or any(_a_float(helada.get(k)) is None
                                           for k in ("temp_max", "hum_min", "temp_critica")):
        raise ValueError("'helada' necesita temp_max, hum_min y temp_critica numéricos")
    forest = modelo.get("isolation_forest")
    if forest is not None and not isinstance(forest, dict):
        raise ValueError("'isolation_forest' debe ser un objeto")


# Antirrebote y vuelta a la normalidad por zona

_SEVERIDAD = {NIVEL_ADVERTENCIA: 1, NIVEL_CRITICA: 2}


class Antirrebote:
    """Antirrebote por (zona, tipo) que deja pasar de inmediato una subida de severidad."""

    def __init__(self, ventana_s: float = 30.0):
        self.ventana_s = ventana_s
        self._ultimo: dict[tuple[str, str], tuple[float, str]] = {}

    def permitir(self, zona: str, tipo: str, nivel: str, ahora: float) -> bool:
        clave = (zona, tipo)
        previo = self._ultimo.get(clave)
        if previo is not None:
            t_prev, nivel_prev = previo
            dentro = (ahora - t_prev) < self.ventana_s
            escala = _SEVERIDAD.get(nivel, 0) > _SEVERIDAD.get(nivel_prev, 0)
            if dentro and not escala:
                return False
        self._ultimo[clave] = (ahora, nivel)
        return True


class SeguimientoOk:
    """Marca una zona para publicar un único ok tras espera_s sin detecciones."""

    def __init__(self, espera_s: float = 60.0):
        self.espera_s = espera_s
        self._ultima_alerta: dict[str, float] = {}

    def registrar_alerta(self, zona: str, ahora: float) -> None:
        self._ultima_alerta[zona] = ahora

    def zonas_para_ok(self, ahora: float) -> list[str]:
        listas = [z for z, t in self._ultima_alerta.items() if ahora - t >= self.espera_s]
        for zona in listas:
            del self._ultima_alerta[zona]
        return sorted(listas)

    def en_alerta(self) -> list[str]:
        return sorted(self._ultima_alerta)
