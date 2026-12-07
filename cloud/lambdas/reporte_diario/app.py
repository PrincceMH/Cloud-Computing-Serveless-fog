"""Lambda reporte_diario: resume 24 h, lo redacta Gemini o una plantilla y lo publica en SNS."""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal

log = logging.getLogger()
log.setLevel(logging.INFO)

TABLA = os.environ.get("TABLA", "fogguard-historial")
TOPIC_ARN = os.environ.get("TOPIC_ARN", "")
GEMINI_MODELO = os.environ.get("GEMINI_MODELO", "gemini-3.8-flash")
GEMINI_PARAM = os.environ.get("GEMINI_PARAM", "/fogguard/gemini_api_key")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
GEMINI_TIMEOUT_S = 30   # Por intento; con un reintento cabe en el timeout de 120 s de la Lambda
GEMINI_INTENTOS = 2
SIN_CLAVE = "ninguna"   # Valor del parámetro cuando se eligió usar solo la plantilla
ZONA_HORARIA = timezone(timedelta(hours=-5), "Lima")
FORMATO_TS = "%Y-%m-%dT%H:%M:%SZ"
MAX_ITEMS = 2000

_clientes: dict = {}


def _cliente(nombre: str):
    if nombre not in _clientes:
        import boto3  # Diferido: los tests no necesitan AWS

        if nombre == "tabla":
            _clientes[nombre] = boto3.resource("dynamodb").Table(TABLA)
        else:
            _clientes[nombre] = boto3.client(nombre)
    return _clientes[nombre]


def _num(valor) -> float | None:
    if isinstance(valor, (int, float, Decimal)) and not isinstance(valor, bool):
        return float(valor)
    return None


# Lectura de DynamoDB
def _query_desde(pk: str, desde: str | None) -> list[dict]:
    from boto3.dynamodb.conditions import Key

    condicion = Key("pk").eq(pk)
    if desde:  # DynamoDB no acepta "" en una condición de clave
        condicion = condicion & Key("sk").gte(desde)
    items: list[dict] = []
    argumentos = {"KeyConditionExpression": condicion}
    while len(items) < MAX_ITEMS:
        r = _cliente("tabla").query(**argumentos)
        items.extend(r.get("Items", []))
        if "LastEvaluatedKey" not in r:
            break
        argumentos["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    return items[:MAX_ITEMS]


PREFIJOS_SIMULADOS = ("sim-", "atacante-", "prueba-")


def es_simulado(item: dict) -> bool:
    """True si viene del simulador o de un ataque de la demo: el reporte usa solo datos reales."""
    estaciones = str(item.get("estaciones") or "").split(",")
    return bool(item.get("simulacion")) or str(item.get("estacion") or "").startswith(
        PREFIJOS_SIMULADOS) or any(e.strip().startswith(PREFIJOS_SIMULADOS) for e in estaciones)


def leer_datos(horas: int, ahora: datetime) -> dict:
    desde = (ahora - timedelta(hours=horas)).strftime(FORMATO_TS)
    zonas = sorted({str(i["sk"]) for i in _query_desde("ULTIMO", None)})
    return {
        "horas": horas,
        "eventos": [e for e in _query_desde("EVT", desde) if not es_simulado(e)],
        "resumenes": {zona: [r for r in _query_desde(f"RES#{zona}", desde) if not es_simulado(r)]
                      for zona in zonas},
    }


# Lógica pura, probada en cloud/tests
def estadisticas(resumenes: list[dict]) -> dict:
    temps_avg = [t for t in (_num(r.get("temp_avg")) for r in resumenes) if t is not None]
    hums_avg = [h for h in (_num(r.get("hum_avg")) for r in resumenes) if h is not None]
    temps_min = [t for t in (_num(r.get("temp_min")) for r in resumenes) if t is not None]
    temps_max = [t for t in (_num(r.get("temp_max")) for r in resumenes) if t is not None]
    llamas = [int(_num(r.get("llama_max")) or 0) for r in resumenes]
    nodos = sorted({str(r.get("nodo")) for r in resumenes if r.get("nodo")})
    return {
        "resumenes": len(resumenes),
        "temp_media": round(sum(temps_avg) / len(temps_avg), 1) if temps_avg else None,
        "temp_min": round(min(temps_min), 1) if temps_min else None,
        "temp_max": round(max(temps_max), 1) if temps_max else None,
        "hum_media": round(sum(hums_avg) / len(hums_avg), 1) if hums_avg else None,
        "minutos_con_llama": round(sum(1 for x in llamas if x) * 0.5, 1),  # Cada resumen cubre 30 s
        "nodos": nodos,
    }


def armar_datos(crudos: dict) -> dict:
    eventos = crudos["eventos"]
    conteo = Counter((str(e.get("zona")), str(e.get("tipo")), str(e.get("nivel"))) for e in eventos)
    criticos = [e for e in eventos if e.get("nivel") == "critica"]
    criticos.sort(key=lambda e: str(e.get("ts")))
    return {
        "horas": crudos["horas"],
        "total_eventos": len(eventos),
        "eventos_por_tipo": [
            {"zona": z, "tipo": t, "nivel": n, "cantidad": c}
            for (z, t, n), c in sorted(conteo.items(), key=lambda x: (-x[1], x[0]))
        ],
        "ultimos_criticos": [
            {"ts": str(e.get("ts")), "zona": str(e.get("zona")), "tipo": str(e.get("tipo")),
             "mensaje": str(e.get("mensaje", ""))} for e in criticos[-5:]
        ],
        "zonas": {z: estadisticas(rs) for z, rs in sorted(crudos["resumenes"].items())},
    }


def _fmt(valor, unidad: str) -> str:
    return "sin datos" if valor is None else f"{valor}{unidad}"


def plantilla(datos: dict, fecha: str) -> str:
    lineas = [f"FogGuard - reporte diario {fecha} (últimas {datos['horas']} h)", "",
              "Estimado administrador del fundo:", "",
              "Este es el estado de los sectores del fundo (valle y altura).", ""]
    if not datos["zonas"]:
        lineas.append("No hay resúmenes en este periodo: ¿están encendidos los nodos fog?")
    for zona, st in datos["zonas"].items():
        lineas.append(
            f"- {zona}: temperatura media {_fmt(st['temp_media'], ' °C')} "
            f"(mín {_fmt(st['temp_min'], ' °C')}, máx {_fmt(st['temp_max'], ' °C')}), "
            f"humedad media {_fmt(st['hum_media'], ' %')}, "
            f"{st['resumenes']} resúmenes, nodos: {', '.join(st['nodos']) or '-'}"
            + (f", llama detectada ~{st['minutos_con_llama']} min" if st["minutos_con_llama"]
               else ""))
    lineas.append("")
    if datos["total_eventos"] == 0:
        lineas.append("Sin alertas en el periodo.")
    else:
        lineas.append(f"Alertas: {datos['total_eventos']} en total.")
        for e in datos["eventos_por_tipo"][:10]:
            lineas.append(f"- {e['cantidad']} x {e['tipo']} ({e['nivel']}) en {e['zona']}")
        if datos["ultimos_criticos"]:
            lineas.append("")
            lineas.append("Últimas alertas críticas:")
            for e in datos["ultimos_criticos"]:
                lineas.append(f"- {e['ts']} {e['zona']}: {e['tipo']} - {e['mensaje']}")
    return "\n".join(lineas)


INSTRUCCIONES = (
    "Eres el asistente de monitoreo agrícola de FogGuard en un fundo con dos sectores: valle "
    "(cultivos del valle) y altura (cultivos de altura, con riesgo de helada). Redacta en español "
    "un informe diario breve (máximo 180 palabras) dirigido al administrador del fundo; empieza "
    "con \"Estimado administrador del fundo:\". Incluye el estado general, la situación de cada "
    "sector, las alertas relevantes y una recomendación concreta para el campo. Usa solo los "
    "datos entregados; no inventes cifras. Texto plano, sin Markdown."
)


class ErrorGemini(RuntimeError):
    """Gemini no devolvió un informe utilizable."""


def leer_clave_gemini() -> str | None:
    """API key de SSM, o None si no hay (parámetro ausente, "ninguna" o error de lectura)."""
    try:
        valor = _cliente("ssm").get_parameter(Name=GEMINI_PARAM, WithDecryption=True)
    except Exception as exc:  # noqa: BLE001
        codigo = str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))
        if codigo == "ParameterNotFound":
            log.info("[REPORTE] no existe el parámetro %s", GEMINI_PARAM)
        else:
            log.warning("[REPORTE] no se pudo leer %s (%s)", GEMINI_PARAM,
                        codigo or type(exc).__name__)
        return None
    clave = str(valor["Parameter"]["Value"]).strip()
    if not clave or clave.lower() == SIN_CLAVE:
        return None
    return clave


def _post_json(url: str, cuerpo: dict, cabeceras: dict, timeout: float) -> dict:
    peticion = urllib.request.Request(
        url, data=json.dumps(cuerpo, ensure_ascii=False).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", **cabeceras})
    with urllib.request.urlopen(peticion, timeout=timeout) as respuesta:  # noqa: S310 - URL fija
        return json.loads(respuesta.read().decode("utf-8"))


def _detalle_http(exc: urllib.error.HTTPError) -> str:
    """Estado y mensaje del error de Google ({"error": {"status", "message"}})."""
    try:
        error = json.loads(exc.read().decode("utf-8", "replace")).get("error") or {}
        return f"{error.get('status', '')} {str(error.get('message', ''))[:200]}".strip()
    except Exception:  # noqa: BLE001
        return str(exc.reason)


def extraer_texto(respuesta: dict) -> str:
    """Texto del primer candidato (sin las partes de razonamiento)."""
    candidatos = respuesta.get("candidates") or []
    if not candidatos:
        bloqueo = (respuesta.get("promptFeedback") or {}).get("blockReason")
        raise ErrorGemini(f"respuesta bloqueada ({bloqueo})" if bloqueo else "sin candidatos")
    candidato = candidatos[0]
    partes = (candidato.get("content") or {}).get("parts") or []
    texto = "".join(str(p.get("text", "")) for p in partes if not p.get("thought")).strip()
    if not texto:
        raise ErrorGemini(f"texto vacío (finishReason={candidato.get('finishReason')})")
    return texto


def redactar_con_gemini(datos: dict, fecha: str, clave: str) -> str:
    """Cuerpo del informe redactado por Gemini. Lanza ErrorGemini si algo falla."""
    cuerpo = {
        "systemInstruction": {"parts": [{"text": INSTRUCCIONES}]},
        "contents": [{"role": "user", "parts": [{"text": (
            f"Fecha: {fecha}. Datos de las últimas {datos['horas']} h en JSON:\n"
            + json.dumps(datos, ensure_ascii=False))}]}],
    }
    url = GEMINI_URL.format(modelo=urllib.parse.quote(GEMINI_MODELO, safe=""))
    for intento in range(1, GEMINI_INTENTOS + 1):
        try:
            # La key va en la cabecera y no en la URL, para que no quede en ningún log
            respuesta = _post_json(url, cuerpo, {"x-goog-api-key": clave}, GEMINI_TIMEOUT_S)
            break
        except urllib.error.HTTPError as exc:
            error = ErrorGemini(f"HTTP {exc.code} {_detalle_http(exc)}")
            if exc.code < 500 and exc.code != 429:
                raise error from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            error = ErrorGemini(f"sin respuesta de Gemini ({type(exc).__name__}: {exc})")
        if intento == GEMINI_INTENTOS:
            raise error
        log.warning("[REPORTE] Gemini falló (%s): reintento %d de %d", error, intento + 1,
                    GEMINI_INTENTOS)
    return extraer_texto(respuesta)


def pie(redactor: str) -> str:
    return f"Redactado por: {redactor}"


def redactar(datos: dict, fecha: str, forzar_plantilla: bool = False) -> tuple[str, str]:
    """Devuelve (texto del correo, redactor) con redactor = "Gemini" o "plantilla"."""
    if forzar_plantilla:
        motivo = "forzar_plantilla"
    else:
        clave = leer_clave_gemini()
        if clave is None:
            motivo = "sin API key de Gemini"
        else:
            try:
                informe = redactar_con_gemini(datos, fecha, clave)
                log.info("[REPORTE] Redactado por: Gemini (modelo %s)", GEMINI_MODELO)
                return (f"FogGuard - reporte diario {fecha}\n\n{informe}\n\n{pie('Gemini')}",
                        "Gemini")
            except Exception as exc:  # noqa: BLE001
                motivo = str(exc).replace(clave, "***")  # La key nunca debe llegar al log
                log.warning("[REPORTE] Gemini falló (%s): se usa la plantilla", motivo)
    log.info("[REPORTE] Redactado por: plantilla (%s)", motivo)
    _clientes["motivo_plantilla"] = motivo
    return f"{plantilla(datos, fecha)}\n\n{pie('plantilla')}", "plantilla"


def asunto(fecha: str) -> str:
    return f"FogGuard - reporte diario {fecha}"


def marcar_demo(demo_id, **campos) -> None:
    """Resultado para el botón "Generar reporte ahora" (item DEMO); nunca hace fallar el reporte."""
    if not demo_id:
        return
    try:
        nombres = {f"#c{i}": k for i, k in enumerate(campos)}
        valores = {f":v{i}": v for i, v in enumerate(campos.values())}
        _cliente("tabla").update_item(
            Key={"pk": "DEMO", "sk": str(demo_id)},
            UpdateExpression="SET " + ", ".join(f"#c{i} = :v{i}" for i in range(len(campos))),
            ExpressionAttributeNames=nombres, ExpressionAttributeValues=valores)
    except Exception:  # noqa: BLE001
        log.exception("[REPORTE] no se pudo actualizar el item DEMO %s", demo_id)


def handler(event, _context):
    """Evento opcional: {"horas": 24, "forzar_plantilla": false, "demo_id": "..."}."""
    event = event if isinstance(event, dict) else {}
    try:
        resultado = generar(event)
    except Exception as exc:
        marcar_demo(event.get("demo_id"), estado="error",
                    detalle=f"el reporte falló: {type(exc).__name__}")
        raise
    detalle = f"enviado por SNS; redactado por {resultado['redactado_por']}"
    if resultado["redactado_por"] == "plantilla":
        detalle += f" ({_clientes.get('motivo_plantilla', 'Gemini no disponible')})"
    marcar_demo(event.get("demo_id"), estado="ok", detalle=detalle,
                redactado_por=resultado["redactado_por"], eventos=resultado["eventos"])
    return resultado


def generar(event: dict) -> dict:
    horas = max(1, min(168, int(event.get("horas") or 24)))
    ahora = datetime.now(timezone.utc)
    fecha = ahora.astimezone(ZONA_HORARIA).strftime("%Y-%m-%d")
    datos = armar_datos(leer_datos(horas, ahora))
    texto, redactor = redactar(datos, fecha, bool(event.get("forzar_plantilla")))
    _cliente("sns").publish(TopicArn=TOPIC_ARN, Subject=asunto(fecha), Message=texto)
    log.info("[REPORTE] reporte %s enviado por SNS (redactado por: %s, %d eventos)", fecha,
             redactor, datos["total_eventos"])
    return {"fecha": fecha, "redactado_por": redactor, "eventos": datos["total_eventos"],
            "zonas": list(datos["zonas"])}
