"""Funciones comunes de las Lambdas de MLOps del SVM de tráfico (copia idéntica en cada carpeta)."""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

log = logging.getLogger()
log.setLevel(logging.INFO)

MODELS_BUCKET = os.environ.get("MODELS_BUCKET", "")
DATA_BUCKET = os.environ.get("DATA_BUCKET", "")
TABLA = os.environ.get("TABLA", "")
PREFIJO_SVM = "models/svm/"
CLAVE_ACTUAL = "models/svm/actual.json"

_clientes: dict = {}


def cliente(nombre: str):
    """Cliente de boto3 reutilizable. "iot-data" usa el endpoint ATS de la cuenta."""
    if nombre not in _clientes:
        import boto3  # Diferido: los tests no necesitan AWS

        if nombre == "iot-data":
            endpoint = boto3.client("iot").describe_endpoint(
                endpointType="iot:Data-ATS")["endpointAddress"]
            _clientes[nombre] = boto3.client("iot-data", endpoint_url=f"https://{endpoint}")
        else:
            _clientes[nombre] = boto3.client(nombre)
    return _clientes[nombre]


def codigo_error(exc: Exception) -> str:
    return str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))


def ahora() -> datetime:
    return datetime.now(timezone.utc)


def ahora_iso() -> str:
    return ahora().strftime("%Y-%m-%dT%H:%M:%SZ")


def leer_json(clave: str, bucket: str | None = None) -> dict | None:
    """Objeto JSON de S3, o None si no existe."""
    try:
        cuerpo = cliente("s3").get_object(Bucket=bucket or MODELS_BUCKET, Key=clave)["Body"].read()
    except Exception as exc:  # noqa: BLE001
        if codigo_error(exc) in ("NoSuchKey", "404", "NotFound"):
            return None
        raise
    return json.loads(cuerpo)


def guardar_json(clave: str, datos: dict) -> None:
    cliente("s3").put_object(Bucket=MODELS_BUCKET, Key=clave, ContentType="application/json",
                             Body=json.dumps(datos, ensure_ascii=False).encode("utf-8"))


def a_dynamo(datos):
    """Floats a Decimal para DynamoDB."""
    from decimal import Decimal

    return json.loads(json.dumps(datos), parse_float=Decimal)


def actualizar_modelo_item(sk: str, **campos) -> None:
    """Crea o actualiza el item MODELO de una versión; sin TABLA no hace nada."""
    if not TABLA or not sk:
        return
    import boto3

    nombres = {f"#c{i}": k for i, k in enumerate(campos)}
    valores = {f":v{i}": a_dynamo(v) for i, v in enumerate(campos.values())}
    boto3.resource("dynamodb").Table(TABLA).update_item(
        Key={"pk": "MODELO", "sk": sk},
        UpdateExpression="SET " + ", ".join(f"#c{i} = :v{i}" for i in range(len(campos))),
        ExpressionAttributeNames=nombres, ExpressionAttributeValues=valores)


def ejecutar(event, acciones: dict) -> dict:
    """Despacha event["accion"] a una de `acciones` y devuelve el estado acumulado."""
    accion = (event or {}).get("accion")
    if accion not in acciones:
        raise ValueError(f"acción desconocida: {accion!r} (válidas: {', '.join(acciones)})")
    entrada = dict((event or {}).get("entrada") or {})
    log.info("[MLOPS] acción %s", accion)
    estado = acciones[accion](entrada)
    estado["ultima_accion"] = accion
    return estado
