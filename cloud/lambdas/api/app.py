"""Lambda api: backend del dashboard detrás de API Gateway HTTP con JWT de Cognito."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import consulta_athena

log = logging.getLogger()
log.setLevel(logging.INFO)

TABLA = os.environ.get("TABLA", "fogguard-historial")
RE_ZONA = re.compile(r"^[a-z0-9_-]{1,32}$")
DIAS_MIN, DIAS_MAX = 1, 90

SQL_HISTORICO = """
SELECT to_iso8601(date_trunc('hour', try(from_iso8601_timestamp(ts)))) AS hora,
       round(avg(temp_avg), 2) AS temp_avg,
       round(min(temp_min), 2) AS temp_min,
       round(max(temp_max), 2) AS temp_max,
       round(avg(hum_avg), 2)  AS hum_avg,
       max(llama_max)          AS llama_max,
       count(*)                AS resumenes
FROM resumenes
WHERE zona = ? AND dt >= ? AND try(from_iso8601_timestamp(ts)) IS NOT NULL
  AND NOT regexp_like(coalesce(estaciones, ''), '(^|,)sim-')
GROUP BY 1
ORDER BY 1
"""

PREFIJO_SIM = "sim-"      # Estaciones del simulador: el dashboard muestra solo datos reales
CW_PERIODO_S = 300        # Las EC2 publican cada 5 min en CloudWatch (monitoreo básico)
CW_VENTANA = timedelta(hours=1)
CW_CACHE_S = 60           # Varias pestañas abiertas no multiplican las consultas a CloudWatch
ERRORES_PERMISO = ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation",
                   "UnrecognizedClientException", "AuthorizationError")
CW_PERIODO_FOG_S = 60     # Los fog publican en el namespace FogGuard cada minuto
# Respaldo si GetMetricData con dimensiones exactas no devuelve nada: SEARCH por esquema
CW_BUSQUEDAS = (
    ("lambdas", "invocaciones", "{AWS/Lambda,FunctionName} MetricName=\"Invocations\"", "Sum",
     "Dim.FunctionName"),
    ("lambdas", "errores", "{AWS/Lambda,FunctionName} MetricName=\"Errors\"", "Sum",
     "Dim.FunctionName"),
    ("lambdas", "duracion_ms", "{AWS/Lambda,FunctionName} MetricName=\"Duration\"", "Average",
     "Dim.FunctionName"),
    ("api", "peticiones", "{AWS/ApiGateway,ApiId} MetricName=\"Count\"", "Sum", "Dim.ApiId"),
    ("api", "latencia_ms", "{AWS/ApiGateway,ApiId} MetricName=\"Latency\"", "Average",
     "Dim.ApiId"),
)
MAPEO_CACHE_S = 60
ALARMAS_CACHE_S = 20

# Único botón: "Simular tráfico anómalo" (espera mínima entre clics en s y grupo de bloqueo)
ACCIONES_DEMO = {"trafico": (45, "trafico")}
NODO_FRESCO_S = 120       # Un nodo cuenta como activo si reportó en los últimos 2 min
DEMO_EXPIRA_S = 7 * 86400

_clientes: dict = {}


class ErrorCliente(ValueError):
    """Error en la petición: se responde 400."""


def _tabla():
    if "tabla" not in _clientes:
        import boto3  # Diferido: los tests no necesitan AWS

        _clientes["tabla"] = boto3.resource("dynamodb").Table(TABLA)
    return _clientes["tabla"]


def _cloudwatch():
    if "cloudwatch" not in _clientes:
        import boto3

        _clientes["cloudwatch"] = boto3.client("cloudwatch")
    return _clientes["cloudwatch"]


def _cliente(nombre: str):
    """Cliente de boto3 reutilizable; "iot-data" usa el endpoint ATS de la cuenta."""
    if nombre not in _clientes:
        import boto3

        if nombre == "iot-data":
            endpoint = boto3.client("iot").describe_endpoint(
                endpointType="iot:Data-ATS")["endpointAddress"]
            _clientes[nombre] = boto3.client("iot-data", endpoint_url=f"https://{endpoint}")
        else:
            _clientes[nombre] = boto3.client(nombre)
    return _clientes[nombre]


def _codigo_error(exc: Exception) -> str:
    return str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))


# Utilidades
def _json_default(valor):
    if isinstance(valor, Decimal):
        return int(valor) if valor == valor.to_integral_value() else float(valor)
    if isinstance(valor, set):
        return sorted(valor)
    raise TypeError(f"no serializable: {type(valor).__name__}")


def _iso_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch_iso(texto) -> float | None:
    try:
        return datetime.strptime(str(texto), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def respuesta(codigo: int, cuerpo) -> dict:
    return {
        "statusCode": codigo,
        "headers": {"content-type": "application/json; charset=utf-8", "cache-control": "no-store"},
        "body": json.dumps(cuerpo, default=_json_default, ensure_ascii=False),
    }


def validar_zona(zona) -> str:
    zona = str(zona or "")
    if not RE_ZONA.match(zona):
        raise ErrorCliente("zona inválida: usa minúsculas, números, '_' o '-' (máx. 32)")
    return zona


def entero(valor, defecto: int, minimo: int, maximo: int, nombre: str) -> int:
    """Entero acotado a [minimo, maximo]. Sin valor → defecto. Texto no numérico → 400."""
    if valor is None or valor == "":
        return defecto
    try:
        numero = int(str(valor))
    except ValueError:
        raise ErrorCliente(f"'{nombre}' debe ser un número entero") from None
    return max(minimo, min(maximo, numero))


def _query(pk: str, limite: int, descendente: bool = True) -> list[dict]:
    from boto3.dynamodb.conditions import Key

    r = _tabla().query(KeyConditionExpression=Key("pk").eq(pk),
                       ScanIndexForward=not descendente, Limit=limite)
    return r.get("Items", [])


def _limpiar_item(item: dict) -> dict:
    return {k: v for k, v in item.items() if k not in ("pk", "expira")}


def es_simulado(item: dict) -> bool:
    """True si el item viene del simulador o mezcla datos simulados con reales."""
    estaciones = str(item.get("estaciones") or "").split(",")
    return str(item.get("estacion") or "").startswith(PREFIJO_SIM) or any(
        e.strip().startswith(PREFIJO_SIM) for e in estaciones)


def _reales(items: list[dict]) -> list[dict]:
    return [_limpiar_item(i) for i in items if not es_simulado(i)]


def limpiar_nodo(item: dict) -> dict:
    """Estado de un nodo fog sin las estaciones simuladas."""
    nodo = _limpiar_item(item) | {"nodo": item["sk"]}
    estados = nodo.get("estaciones_estado")
    if isinstance(estados, dict):
        nodo["estaciones_estado"] = {e: v for e, v in estados.items()
                                     if not e.startswith(PREFIJO_SIM)}
    medidas = nodo.get("metricas")
    if isinstance(medidas, dict) and isinstance(medidas.get("atiende"), list):
        nodo["metricas"] = medidas | {"atiende": [e for e in medidas["atiende"]
                                                  if not str(e).startswith(PREFIJO_SIM)]}
    return nodo


# Mapeo SQS → procesa-lecturas: si alguien (o la sesión del lab) lo deshabilita, se reactiva
def revisar_mapeo() -> dict | None:
    uuid = os.environ.get("MAPEO_SQS", "")
    if not uuid:
        return None
    ahora = time.time()
    guardado = _clientes.get("cache_mapeo")
    if guardado and ahora - guardado[0] < MAPEO_CACHE_S:
        return guardado[1]
    try:
        cliente = _cliente("lambda")
        mapeo = cliente.get_event_source_mapping(UUID=uuid)
        estado_mapeo = mapeo.get("State")
        datos = {"estado": estado_mapeo, "motivo": mapeo.get("StateTransitionReason"),
                 "reactivado": False}
        if estado_mapeo == "Disabled":
            cliente.update_event_source_mapping(UUID=uuid, Enabled=True)
            log.warning("[MAPEO] SQS → procesa-lecturas estaba Disabled (%s): reactivado",
                        mapeo.get("StateTransitionReason"))
            datos.update(estado="Enabling", reactivado=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("[MAPEO] no se pudo revisar el mapeo SQS: %s", exc)
        datos = {"estado": None, "error": _codigo_error(exc) or type(exc).__name__}
    _clientes["cache_mapeo"] = (ahora, datos)
    return datos


def estado_alarmas() -> dict:
    """Estado de las alarmas de CloudWatch del proyecto (lista ALARMAS)."""
    nombres = _lista("ALARMAS")
    if not nombres:
        return {"disponible": False, "motivo": "sin alarmas configuradas"}
    ahora = time.time()
    guardado = _clientes.get("cache_alarmas")
    if guardado and ahora - guardado[0] < ALARMAS_CACHE_S:
        return guardado[1]
    try:
        r = _cloudwatch().describe_alarms(AlarmNames=nombres)
        datos = {"disponible": True, "alarmas": [
            {"nombre": a["AlarmName"], "estado": a.get("StateValue"),
             "motivo": a.get("StateReason"),
             "desde": _iso(a["StateUpdatedTimestamp"]) if a.get("StateUpdatedTimestamp") else None}
            for a in r.get("MetricAlarms", [])]}
        encontradas = {a["nombre"] for a in datos["alarmas"]}
        datos["faltan"] = [n for n in nombres if n not in encontradas]
    except Exception as exc:  # noqa: BLE001
        codigo = _codigo_error(exc) or type(exc).__name__
        datos = {"disponible": False,
                 "motivo": ("LabRole no permite cloudwatch:DescribeAlarms" if codigo in
                            ERRORES_PERMISO else f"no se pudo leer las alarmas ({codigo})")}
    _clientes["cache_alarmas"] = (ahora, datos)
    return datos


# Rutas
def estado() -> dict:
    zonas = [_limpiar_item(i) | {"zona": i["sk"]} for i in _query("ULTIMO", 50, descendente=False)
             if not es_simulado(i)]
    return {"zonas": zonas,
            "nodos": [limpiar_nodo(i) for i in _query("NODO", 20, descendente=False)],
            "latencias_sns": _reales(_query("LAT#sns", 20)),
            "mapeo_sqs": revisar_mapeo(),
            "alarmas": estado_alarmas(),
            "ahora": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def ultimas(zona: str, limite: int) -> dict:
    items = _query(f"RES#{zona}", limite)
    items.reverse()  # Orden cronológico para el gráfico
    return {"zona": zona, "lecturas": _reales(items)}


def eventos(zona: str | None, limite: int) -> dict:
    items = _query(f"EVT#{zona}" if zona else "EVT", limite)
    return {"zona": zona, "eventos": _reales(items)}


def parametros_historico(zona: str, dias: int, ahora: datetime | None = None) -> list[str]:
    ahora = ahora or datetime.now(timezone.utc)
    desde = (ahora - timedelta(days=dias)).strftime("%Y-%m-%d")
    # Literales SQL para ExecutionParameters; la zona ya pasó por RE_ZONA
    return [f"'{zona}'", f"'{desde}'"]


def historico(zona: str, dias: int) -> dict:
    filas = consulta_athena.consultar(SQL_HISTORICO, parametros_historico(zona, dias))
    return {"zona": zona, "dias": dias, "por_hora": filas}


# Métricas de la nube desde CloudWatch
def _lista(nombre: str) -> list[str]:
    return [x.strip() for x in os.environ.get(nombre, "").split(",") if x.strip()]


def definir_metricas() -> list[tuple[tuple, dict]]:
    """(ruta en la respuesta, MetricStat) de cada métrica que muestra el dashboard."""
    definiciones = []

    def agregar(ruta, espacio, metrica, dimensiones, estadistica, periodo=CW_PERIODO_S):
        definiciones.append((ruta, {
            "Metric": {"Namespace": espacio, "MetricName": metrica,
                       "Dimensions": [{"Name": k, "Value": v} for k, v in dimensiones]},
            "Period": periodo, "Stat": estadistica}))

    for f in _lista("FUNCIONES"):
        dim = [("FunctionName", f)]
        agregar(("lambdas", f, "invocaciones"), "AWS/Lambda", "Invocations", dim, "Sum")
        agregar(("lambdas", f, "errores"), "AWS/Lambda", "Errors", dim, "Sum")
        agregar(("lambdas", f, "duracion_ms"), "AWS/Lambda", "Duration", dim, "Average")
        agregar(("lambdas", f, "duracion_max_ms"), "AWS/Lambda", "Duration", dim, "Maximum")
    api_id = os.environ.get("API_ID", "")
    if api_id:
        dim = [("ApiId", api_id)]
        agregar(("api", "latencia_ms"), "AWS/ApiGateway", "Latency", dim, "Average")
        agregar(("api", "latencia_max_ms"), "AWS/ApiGateway", "Latency", dim, "Maximum")
        agregar(("api", "peticiones"), "AWS/ApiGateway", "Count", dim, "Sum")
        agregar(("api", "errores_5xx"), "AWS/ApiGateway", "5xx", dim, "Sum")
    agregar(("iot", "mensajes_entrantes"), "AWS/IoT", "PublishIn.Success",
            [("Protocol", "MQTT")], "Sum")
    for regla in _lista("REGLAS_IOT"):
        agregar(("iot", "reglas", regla), "AWS/IoT", "TopicMatch", [("RuleName", regla)], "Sum")
    for cola in _lista("COLAS"):
        dim = [("QueueName", cola)]
        agregar(("sqs", cola, "enviados"), "AWS/SQS", "NumberOfMessagesSent", dim, "Sum")
        agregar(("sqs", cola, "visibles"), "AWS/SQS", "ApproximateNumberOfMessagesVisible", dim,
                "Maximum")
    for par in _lista("INSTANCIAS"):
        nombre, _, instancia = par.partition("=")
        if nombre and instancia:
            dim = [("InstanceId", instancia)]
            agregar(("ec2", nombre, "cpu_pct"), "AWS/EC2", "CPUUtilization", dim, "Average")
            agregar(("ec2", nombre, "cpu_max_pct"), "AWS/EC2", "CPUUtilization", dim, "Maximum")
    # Fog local: la regla fogguard_metricas de IoT publica sin dimensiones (un solo nodo)
    for metrica, estadistica in (("Heartbeat", "Sum"), ("LatenciaAlertaLocalMs", "Average"),
                                 ("DatosValidosPct", "Average"), ("MensajesPorMinuto", "Average"),
                                 ("CpuPct", "Average"), ("RamPct", "Average"),
                                 ("ColaBuffer", "Maximum"), ("TraficoAnomalo", "Sum"),
                                 ("LatenciaEsp32Ms", "Average"), ("LatenciaNubeMs", "Average")):
        agregar(("fog", "local", metrica), "FogGuard", metrica, [], estadistica, CW_PERIODO_FOG_S)
    return definiciones


def acumular(valores: list[float], estadistica: str) -> float | None:
    """Valor de la hora a partir de los puntos de 5 min; None si no hay ninguno."""
    if not valores:
        return None
    if estadistica == "Sum":
        return round(sum(valores), 2)
    if estadistica == "Maximum":
        return round(max(valores), 2)
    return round(sum(valores) / len(valores), 2)


def _iso(fecha: datetime) -> str:
    return fecha.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _consultar_cw(consultas: list[dict], desde: datetime, hasta: datetime,
                  diagnostico: list) -> dict[tuple, list]:
    """GetMetricData paginado; devuelve {(Id, Label): [(ts, valor)]} y anota avisos."""
    puntos: dict[tuple, list] = {}
    for inicio in range(0, len(consultas), 500):
        token = None
        while True:
            argumentos = {"MetricDataQueries": consultas[inicio:inicio + 500],
                          "StartTime": desde, "EndTime": hasta, "ScanBy": "TimestampAscending"}
            if token:
                argumentos["NextToken"] = token
            r = _cloudwatch().get_metric_data(**argumentos)
            for res in r.get("MetricDataResults", []):
                puntos.setdefault((res["Id"], res.get("Label", "")), []).extend(
                    zip(res.get("Timestamps", []), res.get("Values", [])))
                if res.get("StatusCode") not in (None, "Complete") or res.get("Messages"):
                    diagnostico.append({"id": res["Id"], "estado": res.get("StatusCode"),
                                        "mensajes": [m.get("Value") for m in
                                                     res.get("Messages") or []]})
            for m in r.get("Messages") or []:
                diagnostico.append({"mensaje": m.get("Value"), "codigo": m.get("Code")})
            token = r.get("NextToken")
            if not token:
                break
    return puntos


def _hoja(serie: list, estadistica: str) -> dict:
    serie = sorted(serie, key=lambda p: p[0])
    valores = [float(v) for _, v in serie]
    return {"valor": acumular(valores, estadistica),
            "ultimo": round(valores[-1], 2) if valores else None,
            "serie": [[_iso(t), round(float(v), 2)] for t, v in serie]}


def _rellenar_con_busqueda(salida: dict, desde: datetime, hasta: datetime,
                           diagnostico: list) -> list[str]:
    """Completa con SEARCH las Lambdas y la API que quedaron sin puntos; devuelve qué completó."""
    funciones, api_id = _lista("FUNCIONES"), os.environ.get("API_ID", "")
    vacias = [b for b in CW_BUSQUEDAS
              if (b[0] == "lambdas" and any(salida.get("lambdas", {}).get(f, {}).get(b[1], {})
                                            .get("valor") is None for f in funciones))
              or (b[0] == "api" and api_id and salida.get("api", {}).get(b[1], {})
                  .get("valor") is None)]
    if not vacias:
        return []
    consultas = [{"Id": f"s{i}", "ReturnData": True,
                  "Expression": f"SEARCH('{expresion}', '{estadistica}', {CW_PERIODO_S})",
                  "Label": "${PROP('" + propiedad + "')}"}
                 for i, (_, _, expresion, estadistica, propiedad) in enumerate(vacias)]
    puntos = _consultar_cw(consultas, desde, hasta, diagnostico)
    completadas = []
    for i, (grupo, hoja, _, estadistica, _) in enumerate(vacias):
        for (ident, etiqueta), serie in puntos.items():
            if ident != f"s{i}" or not serie:
                continue
            if grupo == "lambdas" and etiqueta in funciones:
                destino = salida.setdefault("lambdas", {}).setdefault(etiqueta, {})
            elif grupo == "api" and etiqueta == api_id:
                destino = salida.setdefault("api", {})
            else:
                continue
            if destino.get(hoja, {}).get("valor") is None:
                destino[hoja] = _hoja(serie, estadistica) | {"fuente": "SEARCH"}
                completadas.append(f"{grupo}/{etiqueta}/{hoja}")
    return completadas


def metricas_nube(ahora: datetime | None = None) -> dict:
    """Lee la última hora de CloudWatch con GetMetricData y la arma por servicio."""
    hasta = (ahora or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
    desde = hasta - CW_VENTANA
    definiciones = definir_metricas()
    consultas = [{"Id": f"m{i}", "MetricStat": stat, "ReturnData": True}
                 for i, (_, stat) in enumerate(definiciones)]
    diagnostico: list = []
    puntos: dict[str, list] = {}
    for (ident, _), serie in _consultar_cw(consultas, desde, hasta, diagnostico).items():
        puntos.setdefault(ident, []).extend(serie)
    salida = {"disponible": True, "desde": _iso(desde), "hasta": _iso(hasta),
              "periodo_s": CW_PERIODO_S}
    for i, (ruta, stat) in enumerate(definiciones):
        destino = salida
        for parte in ruta[:-1]:
            destino = destino.setdefault(parte, {})
        destino[ruta[-1]] = _hoja(puntos.get(f"m{i}", []), stat["Stat"])
    try:
        completadas = _rellenar_con_busqueda(salida, desde, hasta, diagnostico)
    except Exception as exc:  # noqa: BLE001
        log.warning("SEARCH de CloudWatch falló: %s", exc)
        completadas = []
        diagnostico.append({"mensaje": f"SEARCH falló: {_codigo_error(exc) or exc}"})
    sin_puntos = sorted("/".join(r) for i, (r, _) in enumerate(definiciones)
                        if not puntos.get(f"m{i}") and r[0] in ("lambdas", "api"))
    salida["diagnostico"] = {"sin_puntos": sin_puntos[:40], "completadas_con_search": completadas,
                             "avisos": diagnostico[:20]}
    if sin_puntos:
        log.info("[CLOUDWATCH] sin puntos con dimensiones exactas: %s; con SEARCH: %s",
                 sin_puntos, completadas)
    return salida


def metricas() -> dict:
    """Métricas de CloudWatch; si LabRole no lo permite responde sin ellas y explica por qué."""
    ahora = time.time()
    guardado = _clientes.get("cache_metricas")
    if guardado and ahora - guardado[0] < CW_CACHE_S:
        return guardado[1]
    try:
        datos = metricas_nube()
    except Exception as exc:  # noqa: BLE001
        codigo = _codigo_error(exc) or type(exc).__name__
        log.warning("No se pudo leer CloudWatch: %s", exc)
        if codigo in ERRORES_PERMISO:
            motivo = ("LabRole no permite leer CloudWatch (cloudwatch:GetMetricData); "
                      "el resto del dashboard funciona igual")
        else:
            motivo = f"no se pudo leer CloudWatch ({codigo})"
        datos = {"disponible": False, "motivo": motivo}
    _clientes["cache_metricas"] = (ahora, datos)
    return datos


# Botón "Simular tráfico anómalo": orden al fog local por AWS IoT Core
class Ocupado(Exception):
    """La acción está en su tiempo de espera: se responde 429."""


def nuevo_id(ahora: float) -> str:
    return datetime.fromtimestamp(ahora, timezone.utc).strftime("%Y%m%dT%H%M%S") + \
        "-" + secrets.token_hex(2)


def instancias() -> dict[str, str]:
    return dict(p.partition("=")[::2] for p in _lista("INSTANCIAS") if "=" in p)


def nodo_activo(nodos: list[dict], ahora: float) -> str | None:
    """Fog que atiende al ESP32 (o, si no, el más fresco con preferencia por fog-a)."""
    frescos = []
    for n in sorted(nodos, key=lambda n: str(n.get("sk") or n.get("nodo"))):
        epoch = _epoch_iso(n.get("ts"))
        if epoch is not None and ahora - epoch <= NODO_FRESCO_S:
            frescos.append(n)
    atienden = [n for n in frescos
                if any(not str(e).startswith(("sim-", "atacante-", "prueba-"))
                       for e in ((n.get("metricas") or {}).get("atiende") or []))]
    for lista in (atienden, frescos):
        if lista:
            return str(lista[0].get("sk") or lista[0].get("nodo"))
    return None


def bloquear(grupo: str, segundos: int, ahora: float) -> None:
    """Espera mínima entre clics con un put condicional (item BLOQUEO)."""
    try:
        _tabla().put_item(
            Item={"pk": "BLOQUEO", "sk": grupo, "hasta": int(ahora + segundos),
                  "expira": int(ahora) + 86400},
            ConditionExpression="attribute_not_exists(pk) OR hasta < :ahora",
            ExpressionAttributeValues={":ahora": int(ahora)})
    except Exception as exc:  # noqa: BLE001
        if _codigo_error(exc) != "ConditionalCheckFailedException":
            raise
        item = _tabla().get_item(Key={"pk": "BLOQUEO", "sk": grupo}).get("Item") or {}
        faltan = max(int(item.get("hasta", ahora)) - int(ahora), 1)
        raise Ocupado(f"espera {faltan} s antes de repetir '{grupo}'") from None


def _guardar_demo(item: dict) -> None:
    _tabla().put_item(Item=item)


def _actualizar_demo(sk: str, **campos) -> None:
    nombres = {f"#c{i}": k for i, k in enumerate(campos)}
    valores = {f":v{i}": v for i, v in enumerate(campos.values())}
    _tabla().update_item(
        Key={"pk": "DEMO", "sk": sk},
        UpdateExpression="SET " + ", ".join(f"#c{i} = :v{i}" for i in range(len(campos))),
        ExpressionAttributeNames=nombres, ExpressionAttributeValues=valores)


def publicar_orden(nodo: str, orden: dict) -> None:
    """API → AWS IoT Core → fogguard/{nodo}/ordenes → cliente AWS del fog."""
    _cliente("iot-data").publish(topic=f"fogguard/{nodo}/ordenes", qos=1,
                                 payload=json.dumps(orden).encode())


def leer_cuerpo(event: dict) -> dict:
    texto = event.get("body") or ""
    if event.get("isBase64Encoded") and texto:
        texto = base64.b64decode(texto).decode("utf-8", "replace")
    if not texto:
        return {}
    try:
        datos = json.loads(texto)
    except ValueError:
        raise ErrorCliente("el cuerpo no es JSON") from None
    if not isinstance(datos, dict):
        raise ErrorCliente("el cuerpo debe ser un objeto JSON")
    return datos


def usuario_de(event: dict) -> str:
    claims = (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}) \
        .get("claims") or {}
    return str(claims.get("email") or claims.get("cognito:username") or "desconocido")[:80]


def demo_post(accion: str, cuerpo: dict, usuario: str, ahora: float | None = None) -> dict:
    """Dashboard → API → IoT Core → fog local: el fog genera ~30 s de tráfico anómalo y lo evalúa."""
    if accion not in ACCIONES_DEMO:
        raise ErrorCliente(f"acción desconocida: {accion}")
    ahora = ahora or time.time()
    espera, grupo = ACCIONES_DEMO[accion]
    nodo = nodo_activo(_query("NODO", 20, descendente=False), ahora)
    if nodo is None:
        raise ErrorCliente("el fog local no reportó en los últimos 2 min: ¿está encendida la laptop?")
    bloquear(grupo, espera, ahora)
    ident = nuevo_id(ahora)
    item = {"pk": "DEMO", "sk": ident, "accion": accion, "estado": "enviada", "nodo": nodo,
            "ts": _iso_epoch(ahora), "inicio": int(ahora), "usuario": usuario,
            "detalle": f"orden enviada a {nodo} por AWS IoT Core",
            "expira": int(ahora) + DEMO_EXPIRA_S}
    log.info("[DEMO] %s por %s → %s (id %s)", accion, usuario, nodo, ident)
    try:
        _guardar_demo(item)
        publicar_orden(nodo, {"id": ident, "accion": accion, "ts": int(ahora)})
        return _limpiar_item(item)
    except Exception as exc:  # noqa: BLE001
        log.exception("[DEMO] %s falló", accion)
        detalle = f"falló: {_codigo_error(exc) or type(exc).__name__}"
        try:
            _actualizar_demo(ident, estado="error", detalle=detalle)
        except Exception:  # noqa: BLE001
            log.exception("[DEMO] no se pudo marcar el error")
        return _limpiar_item(item | {"estado": "error", "detalle": detalle})


def demo_get(ahora: float | None = None) -> dict:
    ahora = ahora or time.time()
    acciones = [_limpiar_item(i) | {"id": i["sk"]} for i in _query("DEMO", 10)]
    bloqueos = {i["sk"]: int(i["hasta"]) - int(ahora) for i in _query("BLOQUEO", 10)
                if int(i.get("hasta", 0)) > ahora}
    return {"acciones": acciones, "bloqueos": bloqueos,
            "modelos": [_limpiar_item(i) for i in _query("MODELO", 8)],
            "ahora": _iso_epoch(ahora)}


def handler(event, _context):
    """Enruta por routeKey; los errores de validación responden 400."""
    ruta = event.get("routeKey", "")
    camino = event.get("pathParameters") or {}
    params = event.get("queryStringParameters") or {}
    try:
        if ruta == "GET /estado":
            return respuesta(200, estado())
        if ruta == "GET /zonas/{zona}/ultimas":
            return respuesta(200, ultimas(validar_zona(camino.get("zona")),
                                          entero(params.get("limite"), 60, 1, 500, "limite")))
        if ruta == "GET /eventos":
            zona = validar_zona(params["zona"]) if params.get("zona") else None
            return respuesta(200, eventos(zona, entero(params.get("limite"), 50, 1, 200, "limite")))
        if ruta == "GET /historico":
            return respuesta(200, historico(validar_zona(params.get("zona")),
                                            entero(params.get("dias"), 7, DIAS_MIN, DIAS_MAX,
                                                   "dias")))
        if ruta == "GET /metricas":
            return respuesta(200, metricas())
        if ruta == "GET /demo":
            return respuesta(200, demo_get())
        if ruta == "POST /demo/{accion}":
            return respuesta(200, demo_post(str(camino.get("accion") or ""), leer_cuerpo(event),
                                            usuario_de(event)))
        return respuesta(404, {"error": f"ruta no encontrada: {ruta}"})
    except ErrorCliente as exc:
        return respuesta(400, {"error": str(exc)})
    except Ocupado as exc:
        return respuesta(429, {"error": str(exc)})
    except TimeoutError as exc:
        log.warning("Athena tardó demasiado: %s", exc)
        return respuesta(504, {"error": "La consulta a Athena tardó demasiado; reintenta."})
    except Exception:  # noqa: BLE001
        log.exception("Error en %s", ruta)
        return respuesta(500, {"error": "error interno"})
