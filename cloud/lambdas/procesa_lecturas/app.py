"""Lambda procesa_lecturas: lleva a DynamoDB lo que llega por SQS desde S3 y desde SNS."""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal

log = logging.getLogger()
log.setLevel(logging.INFO)

TABLA = os.environ.get("TABLA", "fogguard-historial")
DIAS_TTL = int(os.environ.get("DIAS_TTL", "30"))
RE_ZONA = re.compile(r"^[a-z0-9_-]{1,32}$")
FORMATO_TS = "%Y-%m-%dT%H:%M:%SZ"

_clientes: dict = {}


def _s3():
    if "s3" not in _clientes:
        import boto3  # Diferido: los tests no necesitan AWS

        _clientes["s3"] = boto3.client("s3")
    return _clientes["s3"]


def _tabla():
    if "tabla" not in _clientes:
        import boto3

        _clientes["tabla"] = boto3.resource("dynamodb").Table(TABLA)
    return _clientes["tabla"]


def _codigo_error(exc: Exception) -> str:
    return str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))


# Lógica pura, probada en cloud/tests
def epoch_de(ts: str) -> int | None:
    try:
        return int(datetime.strptime(str(ts), FORMATO_TS).replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


def ms_de_iso(texto) -> int | None:
    """Epoch en ms de una fecha ISO 8601 como la de S3 o SNS (2026-12-06T13:00:00.123Z)."""
    try:
        fecha = datetime.fromisoformat(str(texto).replace("Z", "+00:00"))
    except ValueError:
        return None
    if fecha.tzinfo is None:
        fecha = fecha.replace(tzinfo=timezone.utc)
    return int(fecha.timestamp() * 1000)


def latencia_ms(desde_ms, hasta_ms) -> int | None:
    """Diferencia en ms; None si falta un extremo o sale negativa (relojes desfasados)."""
    try:
        diferencia = int(hasta_ms) - int(desde_ms)
    except (TypeError, ValueError):
        return None
    return diferencia if diferencia >= 0 else None


def leer_json(texto: str) -> list[dict]:
    """Uno o varios objetos JSON por línea; números como Decimal y NaN/Infinity como None."""
    opciones = {"parse_float": Decimal, "parse_constant": lambda _c: None}
    try:
        datos = json.loads(texto, **opciones)
        objetos = datos if isinstance(datos, list) else [datos]
    except json.JSONDecodeError:
        objetos = [json.loads(linea, **opciones) for linea in texto.splitlines() if linea.strip()]
    return [o for o in objetos if isinstance(o, dict)]


def _sin_nulos(datos: dict) -> dict:
    return {k: v for k, v in datos.items() if v is not None and v != ""}


def item_nodo(datos: dict, ts: str, latencia: int | None) -> dict:
    """Último estado y métricas de un nodo fog, para el diagrama y las métricas del dashboard."""
    item = {k: datos[k] for k in ("ts_ms", "metricas", "estaciones_estado", "peer_ok",
                                  "aws_conectado", "modelo_version", "codigo", "modelo_svm",
                                  "trafico", "comparacion", "cloudwatch")
            if datos.get(k) is not None}
    item.update({"pk": "NODO", "sk": str(datos.get("nodo") or "desconocido"), "ts": ts})
    if latencia is not None:
        item["latencia_nube_ms"] = latencia
    return item


def items_para(clave: str, datos: dict, ahora: datetime | None = None,
               llegada_ms: int | None = None) -> list[tuple[str, dict]]:
    """Items de la sección 4.5 para un objeto de S3, como pares (tipo, item)."""
    ahora = ahora or datetime.now(timezone.utc)
    zona = str(datos.get("zona") or "")
    # Fog → nube: desde que el fog generó el mensaje hasta que el objeto llegó a S3
    latencia = latencia_ms(datos.get("ts_ms"), llegada_ms)
    if clave.startswith("resumenes/") and not zona and datos.get("latido"):
        ts = str(datos.get("ts") or "")
        if epoch_de(ts) is None:
            ts = ahora.strftime(FORMATO_TS)
        return [("nodo", item_nodo(datos, ts, latencia))]
    if not RE_ZONA.match(zona):
        raise ValueError(f"zona inválida: {zona!r}")
    ts = str(datos.get("ts") or "")
    epoch = epoch_de(ts)
    if epoch is None:  # Sin ts válido se usa la hora de proceso
        ts = ahora.strftime(FORMATO_TS)
        epoch = int(ahora.timestamp())
    expira = epoch + DIAS_TTL * 86400
    base = dict(_sin_nulos(datos))
    base["ts"] = ts
    if latencia is not None:
        base["latencia_nube_ms"] = latencia
    nodo = str(datos.get("nodo") or "desconocido")

    if clave.startswith("resumenes/"):
        resumen = {k: v for k, v in base.items()
                   if k not in ("estaciones_estado", "modelo_svm", "trafico", "comparacion")}
        items = [
            ("resumen", {**resumen, "pk": f"RES#{zona}", "sk": f"{ts}#{nodo}", "expira": expira}),
            ("ultimo", {**resumen, "pk": "ULTIMO", "sk": zona}),
        ]
        if datos.get("nodo"):
            items.append(("nodo", item_nodo(datos, ts, latencia)))
        return items
    if clave.startswith("eventos/"):
        tipo = str(datos.get("tipo") or "")
        if not tipo:
            raise ValueError("evento sin 'tipo'")
        sk = f"{ts}#{zona}#{tipo}"
        return [
            ("evento", {**base, "pk": "EVT", "sk": sk, "expira": expira}),
            ("evento", {**base, "pk": f"EVT#{zona}", "sk": sk, "expira": expira}),
        ]
    raise ValueError(f"prefijo desconocido: {clave}")


def notificaciones_s3(cuerpo_sqs: str) -> list[tuple[str, str, int | None]]:
    """(bucket, clave, llegada en ms) de cada objeto creado. [] si es s3:TestEvent."""
    cuerpo = json.loads(cuerpo_sqs)
    if cuerpo.get("Event") == "s3:TestEvent":
        return []
    salida = []
    for registro in cuerpo.get("Records") or []:
        s3 = registro.get("s3") or {}
        bucket = (s3.get("bucket") or {}).get("name")
        clave = (s3.get("object") or {}).get("key")
        if bucket and clave:
            salida.append((bucket, urllib.parse.unquote_plus(clave),
                           ms_de_iso(registro.get("eventTime"))))
    return salida


def es_sns(cuerpo: dict) -> bool:
    return cuerpo.get("Type") == "Notification" and "TopicArn" in cuerpo


def item_latencia_sns(cuerpo: dict, entregado_ms, ahora: datetime | None = None) -> dict | None:
    """Latencia de SNS para una alerta crítica del fog; None si el mensaje no es una alerta."""
    try:
        evento = json.loads(cuerpo.get("Message") or "", parse_float=Decimal)
    except (TypeError, ValueError):
        return None
    if not isinstance(evento, dict) or evento.get("ts_ms") is None:
        return None
    zona, tipo = str(evento.get("zona") or ""), str(evento.get("tipo") or "")
    total = latencia_ms(evento.get("ts_ms"), entregado_ms)
    if not RE_ZONA.match(zona) or not tipo or total is None:
        return None
    ahora = ahora or datetime.now(timezone.utc)
    ts = str(evento.get("ts") or "")
    epoch = epoch_de(ts)
    if epoch is None:
        ts, epoch = ahora.strftime(FORMATO_TS), int(ahora.timestamp())
    item = {"pk": "LAT#sns", "sk": f"{ts}#{zona}#{tipo}", "ts": ts, "zona": zona, "tipo": tipo,
            "nodo": str(evento.get("nodo") or "desconocido"),
            "estacion": str(evento.get("estacion") or ""), "latencia_ms": total,
            "expira": epoch + DIAS_TTL * 86400}
    publicada = latencia_ms(evento.get("ts_ms"), ms_de_iso(cuerpo.get("Timestamp")))
    if publicada is not None:
        item["hasta_publicar_ms"] = publicada
    return item


# Escritura en DynamoDB
def guardar(tipo: str, item: dict) -> None:
    tabla = _tabla()
    if tipo not in ("ultimo", "nodo"):
        tabla.put_item(Item=item)
        return
    # ULTIMO y NODO solo avanzan: un resumen atrasado del buffer offline no pisa uno nuevo
    try:
        tabla.put_item(Item=item,
                       ConditionExpression="attribute_not_exists(ts) OR ts <= :ts",
                       ExpressionAttributeValues={":ts": item["ts"]})
    except Exception as exc:  # noqa: BLE001
        if _codigo_error(exc) != "ConditionalCheckFailedException":
            raise
        log.info("%s/%s no se actualiza: ya hay un resumen más reciente", item["pk"], item["sk"])


def procesar_objeto(bucket: str, clave: str, llegada_ms: int | None = None) -> int:
    cuerpo = _s3().get_object(Bucket=bucket, Key=clave)["Body"].read().decode("utf-8")
    escritos = 0
    for datos in leer_json(cuerpo):
        for tipo, item in items_para(clave, datos, llegada_ms=llegada_ms):
            if tipo == "nodo":
                # El estado del nodo es secundario: si falla no se reintenta todo el resumen
                try:
                    guardar(tipo, item)
                except Exception:  # noqa: BLE001
                    log.exception("No se pudo guardar NODO/%s", item.get("sk"))
                    continue
            else:
                guardar(tipo, item)
            escritos += 1
    return escritos


def procesar_sns(cuerpo: dict, mensaje_sqs: dict) -> None:
    """Guarda la latencia de una alerta de SNS; nunca falla, para no llenar la DLQ."""
    try:
        entregado = (mensaje_sqs.get("attributes") or {}).get("SentTimestamp")
        item = item_latencia_sns(cuerpo, entregado)
        if item is None:
            log.info("Mensaje de SNS sin datos de latencia: se ignora")
            return
        guardar("latencia", item)
        log.info("Latencia de SNS %s/%s: %s ms", item["zona"], item["tipo"], item["latencia_ms"])
    except Exception:  # noqa: BLE001
        log.exception("No se pudo guardar la latencia de SNS")


def handler(event, _context):
    """Devuelve los mensajes fallidos para que SQS los reintente y luego los mande a la DLQ."""
    fallos = []
    for mensaje in event.get("Records") or []:
        mid = mensaje.get("messageId")
        try:
            cuerpo = mensaje.get("body") or "{}"
            datos = json.loads(cuerpo)
            if isinstance(datos, dict) and es_sns(datos):
                procesar_sns(datos, mensaje)
                continue
            for bucket, clave, llegada_ms in notificaciones_s3(cuerpo):
                n = procesar_objeto(bucket, clave, llegada_ms)
                log.info("s3://%s/%s → %d items", bucket, clave, n)
        except Exception:  # noqa: BLE001
            log.exception("No se pudo procesar el mensaje %s", mid)
            fallos.append({"itemIdentifier": mid})
    return {"batchItemFailures": fallos}
