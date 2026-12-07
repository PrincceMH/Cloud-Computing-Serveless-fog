"""Lambda mlops_desplegar: copia el candidato a actual.json y lo manda al fog por Device Shadow."""
from __future__ import annotations

import json
import os

import mlops_comun as comun
from mlops_comun import log

THING = os.environ.get("THING", "fog-a")
URL_EXPIRA_S = int(os.environ.get("URL_EXPIRA_S", "21600"))


def desplegar(e: dict) -> dict:
    """Sin credenciales de AWS en el fog: el shadow lleva una URL prefirmada de S3."""
    clave = e["candidato"]["clave"]
    version = e["candidato"]["version"]
    s3 = comun.cliente("s3")
    s3.copy_object(Bucket=comun.MODELS_BUCKET, Key=comun.CLAVE_ACTUAL,
                   CopySource={"Bucket": comun.MODELS_BUCKET, "Key": clave},
                   ContentType="application/json", MetadataDirective="REPLACE")
    url = s3.generate_presigned_url("get_object", ExpiresIn=URL_EXPIRA_S,
                                    Params={"Bucket": comun.MODELS_BUCKET, "Key": clave})
    deseado = {"state": {"desired": {"svm": {"version": version, "clave": clave, "url": url},
                                     "modelo": None}}}
    comun.cliente("iot-data").update_thing_shadow(thingName=THING,
                                                  payload=json.dumps(deseado).encode())
    comun.actualizar_modelo_item(version, estado="desplegado", desplegado=comun.ahora_iso(),
                                 thing=THING)
    log.info("[MLOPS] %s en el shadow de %s (URL válida %d s)", version, THING, URL_EXPIRA_S)
    return {**e, "desplegado_en": THING, "resultado": "desplegado"}


ACCIONES = {"desplegar": desplegar}


def handler(event, _context):
    return comun.ejecutar(event, ACCIONES)
