"""Lambda procesa_lecturas: items de DynamoDB, latencias, latidos, SNS y fallos parciales."""
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from falsos import ErrorAws, Registro, cuerpo

RESUMEN = {"nodo": "fog-a", "zona": "valle", "ts": "2026-12-04T17:00:00Z", "n": 15,
           "temp_avg": 23.4, "temp_min": 22.0, "temp_max": 25.1, "hum_avg": 60.0,
           "hum_min": 58.0, "hum_max": 62.0, "llama_max": 0, "estaciones": "esp32-01",
           "peer_ok": True, "modelo_version": "v0"}
EVENTO = {"nodo": "fog-a", "zona": "valle", "ts": "2026-12-04T17:00:05Z", "tipo": "fuego",
          "nivel": "critica", "mensaje": "Llama detectada", "valor": 1, "estacion": "esp32-01",
          "modelo_version": "v0"}
EPOCH = int(datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc).timestamp())


def test_resumen_genera_res_y_ultimo(procesa):
    items = dict(procesa.items_para("resumenes/dt=2026-12-04/fog-a-x.json", RESUMEN))
    res, ult = items["resumen"], items["ultimo"]
    assert res["pk"] == "RES#valle" and res["sk"] == "2026-12-04T17:00:00Z#fog-a"
    assert res["expira"] == EPOCH + 30 * 86400
    assert ult["pk"] == "ULTIMO" and ult["sk"] == "valle"
    assert "expira" not in ult
    assert ult["temp_avg"] == 23.4 and ult["nodo"] == "fog-a"


def test_evento_genera_evt_y_evt_zona(procesa):
    items = procesa.items_para("eventos/dt=2026-12-04/fog-a-y.json", EVENTO)
    assert [i["pk"] for _, i in items] == ["EVT", "EVT#valle"]
    assert {i["sk"] for _, i in items} == {"2026-12-04T17:00:05Z#valle#fuego"}
    assert all(i["expira"] == EPOCH + 5 + 30 * 86400 for _, i in items)


def test_nulos_no_se_guardan(procesa):
    datos = RESUMEN | {"temp_avg": None, "temp_min": None, "temp_max": None}
    _, res = procesa.items_para("resumenes/a.json", datos)[0]
    assert "temp_avg" not in res and res["hum_avg"] == 60.0


def test_ts_invalido_usa_la_hora_de_proceso(procesa):
    ahora = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
    _, res = procesa.items_para("resumenes/a.json", RESUMEN | {"ts": "ayer"}, ahora)[0]
    assert res["ts"] == "2026-12-05T10:00:00Z"


@pytest.mark.parametrize("zona", ["", "Valle", "a b", "x" * 33, "valle#1"])
def test_zona_invalida(procesa, zona):
    with pytest.raises(ValueError):
        procesa.items_para("resumenes/a.json", RESUMEN | {"zona": zona})


def test_evento_sin_tipo_es_invalido(procesa):
    with pytest.raises(ValueError):
        procesa.items_para("eventos/a.json", EVENTO | {"tipo": ""})


def test_leer_json_usa_decimal_y_acepta_varias_lineas(procesa):
    objetos = procesa.leer_json('{"a": 1.5, "b": NaN}\n{"a": 2}\n')
    assert objetos == [{"a": Decimal("1.5"), "b": None}, {"a": 2}]
    assert isinstance(objetos[0]["a"], Decimal)


def test_notificacion_s3_y_evento_de_prueba(procesa):
    assert procesa.notificaciones_s3(json.dumps({"Event": "s3:TestEvent"})) == []
    cuerpo = {"Records": [{"s3": {"bucket": {"name": "datos"},
                                  "object": {"key": "resumenes/dt%3D2026-12-04/fog-a+1.json"}}}]}
    assert procesa.notificaciones_s3(json.dumps(cuerpo)) == \
        [("datos", "resumenes/dt=2026-12-04/fog-a 1.json", None)]
    cuerpo["Records"][0]["eventTime"] = "2026-12-04T17:00:00.250Z"
    assert procesa.notificaciones_s3(json.dumps(cuerpo))[0][2] == EPOCH * 1000 + 250


def test_handler_devuelve_solo_los_mensajes_fallidos(procesa, monkeypatch):
    def procesar_objeto(bucket, clave, llegada_ms=None):
        if "malo" in clave:
            raise RuntimeError("objeto corrupto")
        return 2

    monkeypatch.setattr(procesa, "procesar_objeto", procesar_objeto)

    def mensaje(mid, clave):
        return {"messageId": mid, "body": json.dumps(
            {"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": clave}}}]})}

    evento = {"Records": [mensaje("1", "resumenes/bueno.json"), mensaje("2", "eventos/malo.json"),
                          {"messageId": "3", "body": json.dumps({"Event": "s3:TestEvent"})},
                          {"messageId": "4", "body": "no es json"}]}
    assert procesa.handler(evento, None) == {
        "batchItemFailures": [{"itemIdentifier": "2"}, {"itemIdentifier": "4"}]}


def test_ultimo_atrasado_no_pisa_uno_nuevo(procesa, monkeypatch):
    tabla = Registro(put_item=ErrorAws("ConditionalCheckFailedException"))
    monkeypatch.setitem(procesa._clientes, "tabla", tabla)
    procesa.guardar("ultimo", {"pk": "ULTIMO", "sk": "valle", "ts": "2026-12-04T17:00:00Z"})
    _, kwargs = tabla.llamadas[0]
    assert kwargs["ConditionExpression"] == "attribute_not_exists(ts) OR ts <= :ts"


def test_otros_errores_de_dynamodb_se_propagan(procesa, monkeypatch):
    monkeypatch.setitem(procesa._clientes, "tabla",
                        Registro(put_item=ErrorAws("ProvisionedThroughputExceededException")))
    with pytest.raises(ErrorAws):
        procesa.guardar("ultimo", {"pk": "ULTIMO", "sk": "valle", "ts": "x"})


# Latencias, estado de los nodos y alertas de SNS

METRICAS = {"cpu_pct": Decimal("12.5"), "ram_pct": None, "lecturas": 15, "atiende": ["nodo1"]}
ESTADOS = {"nodo1": {"estado": "online", "hace_s": 2}}


def test_latencia_fog_nube_en_resumen_y_nodo(procesa):
    datos = RESUMEN | {"ts_ms": EPOCH * 1000, "metricas": METRICAS,
                       "estaciones_estado": ESTADOS}
    items = procesa.items_para("resumenes/a.json", datos, llegada_ms=EPOCH * 1000 + 840)
    tipos = [tipo for tipo, _ in items]
    assert tipos == ["resumen", "ultimo", "nodo"]
    res, ult, nodo = (i for _, i in items)
    assert res["latencia_nube_ms"] == 840 and ult["latencia_nube_ms"] == 840
    assert "estaciones_estado" not in res and res["metricas"] == METRICAS
    assert nodo["pk"] == "NODO" and nodo["sk"] == "fog-a"
    assert nodo["metricas"] == METRICAS and nodo["estaciones_estado"] == ESTADOS
    assert nodo["latencia_nube_ms"] == 840 and "expira" not in nodo


def test_sin_ts_ms_o_con_relojes_desfasados_no_hay_latencia(procesa):
    sin_ts = dict(procesa.items_para("resumenes/a.json", RESUMEN, llegada_ms=EPOCH * 1000))
    assert "latencia_nube_ms" not in sin_ts["resumen"]
    negativa = dict(procesa.items_para("resumenes/a.json", RESUMEN | {"ts_ms": EPOCH * 1000},
                                       llegada_ms=EPOCH * 1000 - 5))
    assert "latencia_nube_ms" not in negativa["resumen"]


def test_resumen_sin_metricas_tambien_actualiza_el_nodo(procesa):
    items = procesa.items_para("resumenes/a.json", RESUMEN)
    assert [t for t, _ in items] == ["resumen", "ultimo", "nodo"]
    assert items[2][1]["sk"] == RESUMEN["nodo"] and "metricas" not in items[2][1]


def test_svm_trafico_y_comparacion_solo_van_al_nodo(procesa):
    extra = {"modelo_svm": {"version": "v0", "entrenado": "2026-12-06T00:00:00Z"},
             "trafico": {"anomalo": False, "puntaje": 0.01},
             "comparacion": {"fog_ms": 12.5, "nube_total_ms": 410.0}, "codigo": "x"}
    items = dict(procesa.items_para("resumenes/a.json", {**RESUMEN, **extra}))
    for clave, valor in extra.items():
        assert items["nodo"][clave] == valor
        if clave != "codigo":
            assert clave not in items["resumen"] and clave not in items["ultimo"]


def test_si_falla_el_nodo_no_se_reintenta_el_resumen(procesa, monkeypatch):
    guardados = []

    def guardar(tipo, item):
        if tipo == "nodo":
            raise RuntimeError("DynamoDB caído")
        guardados.append(tipo)

    monkeypatch.setattr(procesa, "guardar", guardar)
    monkeypatch.setattr(procesa, "_s3", lambda: Registro(get_object=cuerpo(RESUMEN)))
    assert procesa.procesar_objeto("b", "resumenes/a.json") == 2
    assert guardados == ["resumen", "ultimo"]


def test_latido_solo_actualiza_el_nodo(procesa):
    latido = {"nodo": "fog-b", "ts": "2026-12-04T17:00:00Z", "ts_ms": EPOCH * 1000,
              "latido": True, "metricas": METRICAS, "peer_ok": True}
    (tipo, item), = procesa.items_para("resumenes/b.json", latido, llegada_ms=EPOCH * 1000 + 99)
    assert tipo == "nodo" and item["sk"] == "fog-b" and item["latencia_nube_ms"] == 99
    assert item["ts"] == "2026-12-04T17:00:00Z" and item["peer_ok"] is True


def test_resumen_sin_zona_que_no_es_latido_sigue_siendo_invalido(procesa):
    with pytest.raises(ValueError):
        procesa.items_para("resumenes/a.json", RESUMEN | {"zona": None})


def test_evento_con_latencia_local_y_de_nube(procesa):
    datos = EVENTO | {"ts_ms": EPOCH * 1000, "latencia_local_ms": Decimal("1.8")}
    items = procesa.items_para("eventos/a.json", datos, llegada_ms=EPOCH * 1000 + 1200)
    assert all(i["latencia_nube_ms"] == 1200 and i["latencia_local_ms"] == Decimal("1.8")
               for _, i in items)


def test_nodo_solo_avanza(procesa, monkeypatch):
    tabla = Registro(put_item=ErrorAws("ConditionalCheckFailedException"))
    monkeypatch.setitem(procesa._clientes, "tabla", tabla)
    procesa.guardar("nodo", {"pk": "NODO", "sk": "fog-a", "ts": "2026-12-04T17:00:00Z"})
    assert "ConditionExpression" in tabla.llamadas[0][1]


def sns(mensaje, timestamp="2026-12-04T17:00:01.000Z"):
    return {"Type": "Notification", "MessageId": "m1", "TopicArn": "arn:aws:sns:x:1:fogguard",
            "Message": mensaje if isinstance(mensaje, str) else json.dumps(mensaje),
            "Timestamp": timestamp}


def test_latencia_sns_desde_la_llegada_al_fog(procesa):
    evento = EVENTO | {"ts_ms": EPOCH * 1000}
    item = procesa.item_latencia_sns(sns(evento), str(EPOCH * 1000 + 1500))
    assert item["pk"] == "LAT#sns" and item["sk"] == "2026-12-04T17:00:05Z#valle#fuego"
    assert item["latencia_ms"] == 1500 and item["hasta_publicar_ms"] == 1000
    assert item["estacion"] == "esp32-01" and item["expira"] == EPOCH + 5 + 30 * 86400


@pytest.mark.parametrize("mensaje", ["FogGuard - reporte diario: todo normal", "[1, 2]",
                                     json.dumps(EVENTO)])
def test_mensajes_de_sns_que_no_son_alertas_se_ignoran(procesa, mensaje):
    assert procesa.item_latencia_sns(sns(mensaje), "1") is None


def test_handler_nunca_falla_con_mensajes_de_sns(procesa, monkeypatch):
    guardados = []
    monkeypatch.setattr(procesa, "guardar", lambda tipo, item: guardados.append(item))
    evento = EVENTO | {"ts_ms": EPOCH * 1000}
    registros = [
        {"messageId": "1", "body": json.dumps(sns(evento)),
         "attributes": {"SentTimestamp": str(EPOCH * 1000 + 700)}},
        {"messageId": "2", "body": json.dumps(sns("texto del reporte")), "attributes": {}},
        {"messageId": "3", "body": json.dumps(sns(evento)), "attributes": {}},
    ]
    assert procesa.handler({"Records": registros}, None) == {"batchItemFailures": []}
    assert [i["latencia_ms"] for i in guardados] == [700]


def test_error_al_guardar_latencia_sns_no_reintenta(procesa, monkeypatch):
    def falla(_tipo, _item):
        raise RuntimeError("DynamoDB caído")

    monkeypatch.setattr(procesa, "guardar", falla)
    registro = {"messageId": "1", "body": json.dumps(sns(EVENTO | {"ts_ms": EPOCH * 1000})),
                "attributes": {"SentTimestamp": str(EPOCH * 1000 + 1)}}
    assert procesa.handler({"Records": [registro]}, None) == {"batchItemFailures": []}
