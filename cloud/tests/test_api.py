"""Lambda api: validación de parámetros, rutas, serialización y ayudante de Athena."""
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from falsos import ErrorAws, Registro


def evento(ruta, camino=None, params=None):
    return {"routeKey": ruta, "pathParameters": camino, "queryStringParameters": params}


@pytest.mark.parametrize("zona", ["valle", "altura", "zona_1", "a-b", "x" * 32])
def test_zonas_validas(api, zona):
    assert api.validar_zona(zona) == zona


@pytest.mark.parametrize("zona", [None, "", "Valle", "a b", "x" * 33, "valle'--", "../etc"])
def test_zonas_invalidas(api, zona):
    with pytest.raises(api.ErrorCliente):
        api.validar_zona(zona)


def test_entero_se_acota_al_rango(api):
    assert api.entero(None, 7, 1, 90, "dias") == 7
    assert api.entero("0", 7, 1, 90, "dias") == 1
    assert api.entero("500", 7, 1, 90, "dias") == 90
    with pytest.raises(api.ErrorCliente):
        api.entero("diez", 7, 1, 90, "dias")


def test_ruta_desconocida_404(api):
    r = api.handler(evento("GET /nada"), None)
    assert r["statusCode"] == 404


def test_zona_invalida_400(api):
    r = api.handler(evento("GET /zonas/{zona}/ultimas", {"zona": "DROP TABLE"}), None)
    assert r["statusCode"] == 400
    assert "zona" in json.loads(r["body"])["error"]


def test_historico_pasa_parametros_acotados_a_athena(api, monkeypatch):
    capturado = {}

    def consultar(sql, parametros):
        capturado["sql"], capturado["parametros"] = sql, parametros
        return [{"hora": "2026-12-04T17:00:00.000Z", "temp_avg": 21.5}]

    monkeypatch.setattr(api.consulta_athena, "consultar", consultar)
    r = api.handler(evento("GET /historico", params={"zona": "valle", "dias": "365"}), None)
    cuerpo = json.loads(r["body"])
    assert r["statusCode"] == 200 and cuerpo["dias"] == 90
    assert capturado["parametros"][0] == "'valle'"
    assert "?" in capturado["sql"] and "valle" not in capturado["sql"]
    assert cuerpo["por_hora"][0]["temp_avg"] == 21.5


def test_parametros_historico(api):
    ahora = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    assert api.parametros_historico("altura", 7, ahora) == ["'altura'", "'2026-11-28'"]


def test_timeout_de_athena_504(api, monkeypatch):
    def lento(*_a, **_k):
        raise TimeoutError("lento")

    monkeypatch.setattr(api.consulta_athena, "consultar", lento)
    r = api.handler(evento("GET /historico", params={"zona": "valle"}), None)
    assert r["statusCode"] == 504


def test_estado_y_ultimas_con_tabla_falsa(api, monkeypatch):
    def query(pk, limite, descendente=True):
        if pk == "ULTIMO":
            return [{"pk": "ULTIMO", "sk": "valle", "temp_avg": Decimal("23.4"), "n": Decimal("15")}]
        return [{"pk": pk, "sk": "2", "ts": "2", "expira": Decimal(1)},
                {"pk": pk, "sk": "1", "ts": "1", "expira": Decimal(1)}]

    monkeypatch.setattr(api, "_query", query)
    estado = json.loads(api.handler(evento("GET /estado"), None)["body"])
    assert estado["zonas"] == [{"sk": "valle", "zona": "valle", "temp_avg": 23.4, "n": 15}]
    ultimas = json.loads(api.handler(evento("GET /zonas/{zona}/ultimas", {"zona": "valle"},
                                            {"limite": "2"}), None)["body"])
    assert [x["ts"] for x in ultimas["lecturas"]] == ["1", "2"]  # Cronológico
    assert all("expira" not in x and "pk" not in x for x in ultimas["lecturas"])


def test_respuesta_serializa_decimal(api):
    cuerpo = json.loads(api.respuesta(200, {"a": Decimal("1.5"), "b": Decimal("3")})["body"])
    assert cuerpo == {"a": 1.5, "b": 3}
    assert isinstance(cuerpo["b"], int)


def test_filas_de_resultado_de_athena(api):
    meta = {"ColumnInfo": [{"Name": "hora", "Type": "varchar"},
                           {"Name": "temp_avg", "Type": "double"},
                           {"Name": "resumenes", "Type": "bigint"},
                           {"Name": "peer_ok", "Type": "boolean"}]}

    def fila(*valores):
        return {"Data": [{} if v is None else {"VarCharValue": v} for v in valores]}

    paginas = [
        {"ResultSet": {"ResultSetMetadata": meta, "Rows": [
            fila("hora", "temp_avg", "resumenes", "peer_ok"), fila("h1", "20.5", "3", "true")]}},
        {"ResultSet": {"ResultSetMetadata": meta, "Rows": [fila("h2", None, "4", "false")]}},
    ]
    assert api.consulta_athena.filas_de_resultado(paginas) == [
        {"hora": "h1", "temp_avg": 20.5, "resumenes": 3, "peer_ok": True},
        {"hora": "h2", "temp_avg": None, "resumenes": 4, "peer_ok": False},
    ]


# Solo datos reales: el simulador queda fuera

def test_filtra_datos_del_simulador(api, monkeypatch):
    def query(pk, limite, descendente=True):
        return {
            "ULTIMO": [{"pk": "ULTIMO", "sk": "valle", "estaciones": "nodo1"},
                       {"pk": "ULTIMO", "sk": "altura", "estaciones": "sim-altura-1"}],
            "NODO": [{"pk": "NODO", "sk": "fog-a", "metricas": {"atiende": ["nodo1", "sim-valle-1"]},
                      "estaciones_estado": {"nodo1": {"estado": "online"},
                                            "sim-valle-1": {"estado": "offline"}}}],
            "LAT#sns": [{"pk": "LAT#sns", "sk": "1", "estacion": "sim-valle-1"},
                        {"pk": "LAT#sns", "sk": "2", "estacion": "nodo1", "latencia_ms": 900}],
            "EVT": [{"pk": "EVT", "sk": "1", "estacion": "sim-valle-1"},
                    {"pk": "EVT", "sk": "2", "estacion": "nodo1"}],
            "RES#valle": [{"pk": "RES#valle", "sk": "2", "estaciones": "nodo1,sim-valle-1"},
                          {"pk": "RES#valle", "sk": "1", "estaciones": "nodo1"}],
        }[pk]

    monkeypatch.setattr(api, "_query", query)
    estado = json.loads(api.handler(evento("GET /estado"), None)["body"])
    assert [z["zona"] for z in estado["zonas"]] == ["valle"]
    nodo, = estado["nodos"]
    assert nodo["nodo"] == "fog-a" and nodo["metricas"]["atiende"] == ["nodo1"]
    assert list(nodo["estaciones_estado"]) == ["nodo1"]
    assert [x["latencia_ms"] for x in estado["latencias_sns"]] == [900]
    eventos = json.loads(api.handler(evento("GET /eventos"), None)["body"])["eventos"]
    assert [e["sk"] for e in eventos] == ["2"]
    ultimas = json.loads(api.handler(evento("GET /zonas/{zona}/ultimas", {"zona": "valle"}),
                                     None)["body"])["lecturas"]
    assert [x["sk"] for x in ultimas] == ["1"]


def test_historico_excluye_el_simulador(api):
    assert "regexp_like(coalesce(estaciones, ''), '(^|,)sim-')" in api.SQL_HISTORICO


# GET /metricas desde CloudWatch

@pytest.fixture
def entorno_metricas(api, monkeypatch):
    monkeypatch.setenv("FUNCIONES", "fogguard-api,fogguard-procesa-lecturas")
    monkeypatch.setenv("API_ID", "abc123")
    monkeypatch.setenv("COLAS", "fogguard-lecturas,fogguard-lecturas-dlq")
    monkeypatch.setenv("INSTANCIAS", "fog-a=i-1,fog-b=i-2,pasarela=i-3")
    monkeypatch.setenv("REGLAS_IOT", "fogguard_resumenes")
    monkeypatch.delitem(api._clientes, "cache_metricas", raising=False)
    yield
    api._clientes.pop("cache_metricas", None)
    api._clientes.pop("cloudwatch", None)


def test_definicion_cubre_todos_los_servicios(api, entorno_metricas):
    rutas = [r for r, _ in api.definir_metricas()]
    assert ("lambdas", "fogguard-api", "invocaciones") in rutas
    assert ("api", "latencia_ms") in rutas and ("iot", "mensajes_entrantes") in rutas
    assert ("iot", "reglas", "fogguard_resumenes") in rutas
    assert ("sqs", "fogguard-lecturas-dlq", "visibles") in rutas
    assert ("ec2", "pasarela", "cpu_pct") in rutas
    stats = dict(api.definir_metricas())
    cpu = stats[("ec2", "fog-a", "cpu_pct")]
    assert cpu["Metric"]["Dimensions"] == [{"Name": "InstanceId", "Value": "i-1"}]
    assert cpu["Period"] == 300 and cpu["Stat"] == "Average"


def test_acumular_segun_la_estadistica(api):
    assert api.acumular([1, 2, 3], "Sum") == 6
    assert api.acumular([1, 2, 3], "Maximum") == 3
    assert api.acumular([1, 2], "Average") == 1.5
    assert api.acumular([], "Sum") is None


def test_metricas_arma_la_respuesta_y_marca_sin_datos(api, entorno_metricas, monkeypatch):
    t1 = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 6, 12, 5, tzinfo=timezone.utc)
    definiciones = api.definir_metricas()
    ids = {ruta: f"m{i}" for i, (ruta, _) in enumerate(definiciones)}
    llamadas = []

    def get_metric_data(**kwargs):
        llamadas.append(kwargs)
        return {"MetricDataResults": [
            {"Id": ids[("lambdas", "fogguard-api", "invocaciones")],
             "Timestamps": [t2, t1], "Values": [4.0, 6.0]},
            {"Id": ids[("ec2", "fog-a", "cpu_pct")], "Timestamps": [t1, t2], "Values": [10.0, 20.0]},
        ]}

    monkeypatch.setitem(api._clientes, "cloudwatch", Registro(get_metric_data=get_metric_data))
    r = api.handler(evento("GET /metricas"), None)
    cuerpo = json.loads(r["body"])
    assert r["statusCode"] == 200 and cuerpo["disponible"] is True
    inv = cuerpo["lambdas"]["fogguard-api"]["invocaciones"]
    assert inv["valor"] == 10 and inv["ultimo"] == 4
    assert inv["serie"][0] == ["2026-12-06T12:00:00Z", 6.0]
    assert cuerpo["ec2"]["fog-a"]["cpu_pct"] == {
        "valor": 15.0, "ultimo": 20.0,
        "serie": [["2026-12-06T12:00:00Z", 10.0], ["2026-12-06T12:05:00Z", 20.0]]}
    # Sin puntos no se inventa un cero
    assert cuerpo["sqs"]["fogguard-lecturas-dlq"]["visibles"]["valor"] is None
    assert cuerpo["api"]["latencia_ms"]["ultimo"] is None
    consulta = llamadas[0]
    assert consulta["EndTime"] - consulta["StartTime"] == api.CW_VENTANA
    assert len(consulta["MetricDataQueries"]) == len(definiciones)


def test_sin_permiso_de_cloudwatch_responde_sin_metricas(api, entorno_metricas, monkeypatch):
    monkeypatch.setitem(api._clientes, "cloudwatch",
                        Registro(get_metric_data=ErrorAws("AccessDenied")))
    r = api.handler(evento("GET /metricas"), None)
    cuerpo = json.loads(r["body"])
    assert r["statusCode"] == 200
    assert cuerpo["disponible"] is False and "LabRole" in cuerpo["motivo"]


def test_metricas_se_guardan_un_minuto(api, entorno_metricas, monkeypatch):
    cw = Registro(get_metric_data={"MetricDataResults": []})
    monkeypatch.setitem(api._clientes, "cloudwatch", cw)
    api.handler(evento("GET /metricas"), None)
    primera = len(cw.llamadas)  # GetMetricData y, como no hubo puntos, el respaldo SEARCH
    api.handler(evento("GET /metricas"), None)
    assert primera == 2 and len(cw.llamadas) == primera


def test_search_completa_las_lambdas_sin_puntos(api, entorno_metricas, monkeypatch):
    t1 = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

    def get_metric_data(**kwargs):
        consultas = kwargs["MetricDataQueries"]
        if "Expression" not in consultas[0]:
            return {"MetricDataResults": []}
        ids = {q["Expression"].split("MetricName=")[1].split('"')[1]: q["Id"] for q in consultas}
        return {"MetricDataResults": [
            {"Id": ids["Invocations"], "Label": "fogguard-api", "Timestamps": [t1], "Values": [7.0]},
            {"Id": ids["Invocations"], "Label": "otra-funcion", "Timestamps": [t1], "Values": [1.0]},
            {"Id": ids["Count"], "Label": "abc123", "Timestamps": [t1], "Values": [30.0]}]}

    monkeypatch.setitem(api._clientes, "cloudwatch", Registro(get_metric_data=get_metric_data))
    cuerpo = api.metricas()
    assert cuerpo["lambdas"]["fogguard-api"]["invocaciones"]["valor"] == 7
    assert cuerpo["lambdas"]["fogguard-api"]["invocaciones"]["fuente"] == "SEARCH"
    assert "otra-funcion" not in cuerpo["lambdas"]
    assert cuerpo["api"]["peticiones"]["valor"] == 30
    assert "lambdas/fogguard-api/invocaciones" in cuerpo["diagnostico"]["completadas_con_search"]
    busqueda = cw_consultas = [q for q in api._clientes["cloudwatch"].llamadas[1][1]
                               ["MetricDataQueries"]]
    assert all(q["Label"].startswith("${PROP('Dim.") for q in busqueda) and cw_consultas


def test_metricas_del_fog_local_sin_dimensiones(api, entorno_metricas):
    stats = dict(api.definir_metricas())
    latido = stats[("fog", "local", "Heartbeat")]
    assert latido["Metric"]["Namespace"] == "FogGuard" and latido["Period"] == 60
    assert latido["Metric"]["Dimensions"] == []  # La acción cloudwatchMetric de IoT no las admite
    for m in ("LatenciaEsp32Ms", "LatenciaNubeMs", "TraficoAnomalo"):
        assert ("fog", "local", m) in stats


# Mapeo SQS → procesa-lecturas y alarmas
@pytest.fixture
def sin_caches(api):
    for clave in ("cache_mapeo", "cache_alarmas", "lambda", "cloudwatch"):
        api._clientes.pop(clave, None)
    yield
    for clave in ("cache_mapeo", "cache_alarmas", "lambda", "cloudwatch"):
        api._clientes.pop(clave, None)


def test_mapeo_deshabilitado_se_reactiva_una_vez(api, sin_caches, monkeypatch):
    monkeypatch.setenv("MAPEO_SQS", "uuid-1")
    lam = Registro(get_event_source_mapping={"State": "Disabled",
                                             "StateTransitionReason": "USER_INITIATED"})
    monkeypatch.setitem(api._clientes, "lambda", lam)
    datos = api.revisar_mapeo()
    assert datos["reactivado"] is True and datos["estado"] == "Enabling"
    assert ("update_event_source_mapping", {"UUID": "uuid-1", "Enabled": True}) in lam.llamadas
    api.revisar_mapeo()
    assert len(lam.llamadas) == 2  # El minuto siguiente usa la caché


def test_mapeo_sin_permiso_no_rompe_el_estado(api, sin_caches, monkeypatch):
    monkeypatch.setenv("MAPEO_SQS", "uuid-1")
    monkeypatch.setitem(api._clientes, "lambda",
                        Registro(get_event_source_mapping=ErrorAws("AccessDeniedException")))
    assert api.revisar_mapeo() == {"estado": None, "error": "AccessDeniedException"}


def test_alarmas_estado_y_faltantes(api, sin_caches, monkeypatch):
    monkeypatch.setenv("ALARMAS", "fogguard-fog-sin-reportar,fogguard-dlq-con-mensajes")
    t = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setitem(api._clientes, "cloudwatch", Registro(describe_alarms={"MetricAlarms": [
        {"AlarmName": "fogguard-fog-sin-reportar", "StateValue": "ALARM",
         "StateReason": "Threshold Crossed", "StateUpdatedTimestamp": t}]}))
    datos = api.estado_alarmas()
    assert datos["alarmas"][0]["estado"] == "ALARM" and datos["alarmas"][0]["desde"] == \
        "2026-12-06T12:00:00Z"
    assert datos["faltan"] == ["fogguard-dlq-con-mensajes"]


# Panel Demo
AHORA = datetime(2026, 12, 6, 22, 0, tzinfo=timezone.utc).timestamp()


def nodo(nombre, hace_s, atiende=()):
    ts = datetime.fromtimestamp(AHORA - hace_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"pk": "NODO", "sk": nombre, "ts": ts, "metricas": {"atiende": list(atiende)}}


def test_nodo_activo_prefiere_el_que_atiende_al_esp32(api):
    nodos = [nodo("fog-a", 20), nodo("fog-b", 10, ["nodo1"])]
    assert api.nodo_activo(nodos, AHORA) == "fog-b"
    assert api.nodo_activo([nodo("fog-a", 20), nodo("fog-b", 10)], AHORA) == "fog-a"
    assert api.nodo_activo([nodo("fog-a", 500, ["nodo1"]), nodo("fog-b", 30)], AHORA) == "fog-b"
    assert api.nodo_activo([nodo("fog-a", 20, ["atacante-01"]), nodo("fog-b", 10)], AHORA) == "fog-a"
    assert api.nodo_activo([nodo("fog-a", 500)], AHORA) is None


class TablaDemo:
    """Tabla falsa con lo que usa el panel Demo: put/update/get condicionales y query."""

    def __init__(self, nodos):
        self.items = {("NODO", n["sk"]): n for n in nodos}
        self.historial = []

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        clave = (Item["pk"], Item["sk"])
        if ConditionExpression and clave in self.items and \
                self.items[clave]["hasta"] >= ExpressionAttributeValues[":ahora"]:
            raise ErrorAws("ConditionalCheckFailedException")
        self.items[clave] = dict(Item)
        self.historial.append(("put", dict(Item)))

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames,
                    ExpressionAttributeValues):
        item = self.items.setdefault((Key["pk"], Key["sk"]), dict(Key))
        for i, nombre in enumerate(ExpressionAttributeNames.values()):
            item[nombre] = ExpressionAttributeValues[f":v{i}"]
        self.historial.append(("update", dict(item)))

    def get_item(self, Key):
        return {"Item": self.items.get((Key["pk"], Key["sk"]))}

    def query(self, KeyConditionExpression, ScanIndexForward, Limit):
        pk = KeyConditionExpression.get_expression()["values"][1]
        items = sorted((v for (p, _), v in self.items.items() if p == pk), key=lambda i: i["sk"],
                       reverse=not ScanIndexForward)
        return {"Items": items[:Limit]}


@pytest.fixture
def demo(api, monkeypatch):
    tabla = TablaDemo([nodo("fog-a", 15, ["nodo1"]), nodo("fog-b", 15)])
    iot = Registro()
    clientes = {"tabla": tabla, "iot-data": iot, "stepfunctions": Registro(
        start_execution={"executionArn": "arn:ejecucion"}), "lambda": Registro(), "ec2": Registro()}
    for nombre, cliente in clientes.items():
        monkeypatch.setitem(api._clientes, nombre, cliente)
    monkeypatch.setenv("INSTANCIAS", "fog-a=i-a,fog-b=i-b")
    monkeypatch.setenv("MAQUINA_MLOPS", "arn:maquina")
    return clientes


def test_trafico_va_al_fog_local_y_deja_el_item_antes_de_publicar(api, demo):
    item = api.demo_post("trafico", {}, "yo@x", AHORA)
    assert item["estado"] == "enviada" and item["nodo"] == "fog-a" and item["accion"] == "trafico"
    (metodo, kwargs), = demo["iot-data"].llamadas
    assert metodo == "publish" and kwargs["topic"] == "fogguard/fog-a/ordenes"
    assert json.loads(kwargs["payload"]) == {"id": item["sk"], "accion": "trafico", "ts": int(AHORA)}
    assert demo["tabla"].historial[1][1]["pk"] == "DEMO"  # Antes de la orden: la respuesta no lo pisa


def test_solo_existe_el_boton_de_trafico(api, demo):
    for accion in ("ataque", "entrenar", "reporte", "corte", "failover"):
        r = api.handler({"routeKey": "POST /demo/{accion}", "pathParameters": {"accion": accion},
                         "body": "{}"}, None)
        assert r["statusCode"] == 400, accion
    assert set(api.ACCIONES_DEMO) == {"trafico"}


def test_espera_entre_clics_responde_429(api, demo, monkeypatch):
    monkeypatch.setattr(api.time, "time", lambda: AHORA + 5)
    api.demo_post("trafico", {}, "yo@x", AHORA)
    r = api.handler({"routeKey": "POST /demo/{accion}", "pathParameters": {"accion": "trafico"},
                     "body": "{}"}, None)
    assert r["statusCode"] == 429 and "espera" in json.loads(r["body"])["error"]


def test_sin_fog_local_reportando_responde_400(api, demo):
    demo["tabla"].items.clear()
    with pytest.raises(api.ErrorCliente, match="laptop"):
        api.demo_post("trafico", {}, "yo@x", AHORA)


def test_get_demo_lista_acciones_bloqueos_y_modelos(api, demo, monkeypatch):
    monkeypatch.setattr(api.time, "time", lambda: AHORA + 1)
    api.demo_post("trafico", {}, "yo@x", AHORA)
    demo["tabla"].items[("MODELO", "v9")] = {"pk": "MODELO", "sk": "v9", "version": "v9"}
    r = json.loads(api.handler({"routeKey": "GET /demo"}, None)["body"])
    assert r["acciones"][0]["accion"] == "trafico" and r["acciones"][0]["id"]
    assert r["bloqueos"]["trafico"] > 0 and r["modelos"][0]["version"] == "v9"


def test_cuerpo_en_base64_y_usuario_del_token(api):
    import base64

    evento_post = {"body": base64.b64encode(b'{"tipo": "replay"}').decode(),
                   "isBase64Encoded": True,
                   "requestContext": {"authorizer": {"jwt": {"claims": {"email": "a@b.c"}}}}}
    assert api.leer_cuerpo(evento_post) == {"tipo": "replay"}
    assert api.usuario_de(evento_post) == "a@b.c"
    with pytest.raises(api.ErrorCliente):
        api.leer_cuerpo({"body": "[1, 2]"})


def test_metricas_sigue_el_next_token(api, entorno_metricas, monkeypatch):
    respuestas = [{"MetricDataResults": [], "NextToken": "t"}, {"MetricDataResults": []}]
    cw = Registro(get_metric_data=lambda **_k: respuestas.pop(0))
    monkeypatch.setitem(api._clientes, "cloudwatch", cw)
    assert api.metricas()["disponible"] is True
    assert cw.llamadas[1][1]["NextToken"] == "t"
