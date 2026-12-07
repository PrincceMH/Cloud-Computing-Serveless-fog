"""Decide en la nube lo mismo que el fog (actuadores) y responde por IoT Core para medir la diferencia."""
from __future__ import annotations

import json
import logging
import math
import re
import time

log = logging.getLogger()
log.setLevel(logging.INFO)

RE_NODO = re.compile(r"^[a-z0-9-]{1,32}$")
# Mismas reglas que fog/puente/puente_hivemq.py: ventilación 30/29 °C, deshumidificador 65/62 %
VENT_ENCENDER, VENT_APAGAR = 30.0, 29.0
DESH_ENCENDER, DESH_APAGAR = 65.0, 62.0
_clientes: dict = {}


def _cliente_iot():
    if "iot-data" not in _clientes:
        import boto3

        endpoint = boto3.client("iot").describe_endpoint(
            endpointType="iot:Data-ATS")["endpointAddress"]
        _clientes["iot-data"] = boto3.client("iot-data", endpoint_url=f"https://{endpoint}")
    return _clientes["iot-data"]


def _numero(valor, minimo: float, maximo: float) -> float | None:
    if valor is None or isinstance(valor, bool):
        return None
    try:
        n = float(valor)
    except (TypeError, ValueError):
        return None
    return n if not math.isnan(n) and minimo <= n <= maximo else None


def histeresis(activo: int, valores: list, encender: float, apagar: float) -> int:
    validos = [v for v in valores if v is not None]
    if not validos:
        return 1 if activo else 0
    if activo:
        return 0 if all(v < apagar for v in validos) else 1
    return 1 if any(v > encender for v in validos) else 0


def decidir(sol: dict) -> dict:
    """Rociadores con llama; ventilación y deshumidificador con histéresis desde el estado previo."""
    previo = sol.get("previo") or {}
    temps = [_numero(sol.get(k), -40, 80) for k in ("t1", "t2")]
    hums = [_numero(sol.get(k), 0, 100) for k in ("h1", "h2")]
    llama = sol.get("llama")
    return {"rociadores": 1 if str(llama).strip() in ("1", "1.0", "True") else 0,
            "ventilacion": histeresis(int(previo.get("ventilacion") or 0), temps,
                                      VENT_ENCENDER, VENT_APAGAR),
            "deshumidificador": histeresis(int(previo.get("deshumidificador") or 0), hums,
                                           DESH_ENCENDER, DESH_APAGAR)}


def handler(event, _context):
    """La regla fogguard_decision agrega t_iot_recibe (reloj de AWS IoT) al mensaje del fog."""
    nodo = str(event.get("nodo") or "")
    if not RE_NODO.match(nodo) or not event.get("id"):
        log.warning("solicitud inválida: %s", json.dumps(event)[:300])
        return {"ok": False}
    comando = decidir(event)
    respuesta = {"id": str(event["id"])[:64], "nodo": nodo, "comando": comando,
                 "t_iot_recibe": event.get("t_iot_recibe"),
                 "t_lambda_decide": int(time.time() * 1000)}
    _cliente_iot().publish(topic=f"fogguard/{nodo}/decision/respuesta", qos=0,
                           payload=json.dumps(respuesta).encode())
    return {"ok": True, **respuesta}
