"""Lambda de respaldo de las reglas IoT, solo si iot.amazonaws.com no puede asumir LabRole."""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone

log = logging.getLogger()
log.setLevel(logging.INFO)

DATA_BUCKET = os.environ.get("DATA_BUCKET", "")
TOPIC_ARN = os.environ.get("TOPIC_ARN", "")
RE_NODO = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_clientes: dict = {}


def _cliente(nombre: str):
    if nombre not in _clientes:
        import boto3  # Diferido: los tests no necesitan AWS

        _clientes[nombre] = boto3.client(nombre)
    return _clientes[nombre]


def separar(evento: dict) -> tuple[dict, str, str]:
    """Quita los campos de control que agrega la regla y devuelve (datos, destino, nodo)."""
    datos = dict(evento)
    topico = str(datos.pop("fogguard_topico", ""))
    destino = str(datos.pop("fogguard_destino", ""))
    partes = topico.split("/")
    nodo = partes[1] if len(partes) >= 3 and RE_NODO.match(partes[1]) else "desconocido"
    return datos, destino, nodo


def clave_s3(destino: str, nodo: str, ahora: datetime | None = None) -> str:
    ahora = ahora or datetime.now(timezone.utc)
    return f"{destino}/dt={ahora.strftime('%Y-%m-%d')}/{nodo}-{uuid.uuid4()}.json"


def handler(event, _context):
    """Hace lo mismo que la acción directa de la regla: guarda en S3 o publica en SNS."""
    datos, destino, nodo = separar(event if isinstance(event, dict) else {})
    cuerpo = json.dumps(datos, ensure_ascii=False, separators=(",", ":"))
    if destino in ("resumenes", "eventos", "trafico"):
        clave = clave_s3(destino, nodo)
        _cliente("s3").put_object(Bucket=DATA_BUCKET, Key=clave, Body=cuerpo.encode("utf-8"),
                                  ContentType="application/json")
        log.info("s3://%s/%s", DATA_BUCKET, clave)
        return {"destino": destino, "clave": clave}
    if destino == "sns":
        _cliente("sns").publish(TopicArn=TOPIC_ARN, Message=cuerpo)
        return {"destino": destino}
    log.warning("Mensaje sin destino conocido (%r): se ignora", destino)
    return {"destino": None}
