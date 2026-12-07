"""Lambda reporte_diario: estadísticas, plantilla, Gemini y caída elegante a la plantilla."""
import io
import json
import logging
import urllib.error
from decimal import Decimal

import pytest

from falsos import ErrorAws, Registro

CRUDOS = {
    "horas": 24,
    "eventos": [
        {"zona": "valle", "tipo": "fuego", "nivel": "critica", "ts": "2026-12-04T17:00:05Z",
         "mensaje": "Llama detectada"},
        {"zona": "valle", "tipo": "calor_rapido", "nivel": "advertencia", "ts": "2026-12-04T16:00:00Z"},
        {"zona": "valle", "tipo": "calor_rapido", "nivel": "advertencia", "ts": "2026-12-04T16:10:00Z"},
    ],
    "resumenes": {
        "valle": [{"nodo": "fog-a", "temp_avg": Decimal("20"), "temp_min": Decimal("18"),
                   "temp_max": Decimal("22"), "hum_avg": Decimal("60"), "llama_max": 1},
                  {"nodo": "fog-a", "temp_avg": Decimal("22"), "temp_min": Decimal("21"),
                   "temp_max": Decimal("30"), "hum_avg": Decimal("70"), "llama_max": 0}],
        "altura": [],
    },
}


def test_estadisticas(reporte):
    st = reporte.estadisticas(CRUDOS["resumenes"]["valle"])
    assert st == {"resumenes": 2, "temp_media": 21.0, "temp_min": 18.0, "temp_max": 30.0,
                  "hum_media": 65.0, "minutos_con_llama": 0.5, "nodos": ["fog-a"]}
    vacio = reporte.estadisticas([])
    assert vacio["temp_media"] is None and vacio["resumenes"] == 0


def test_armar_datos_cuenta_eventos(reporte):
    datos = reporte.armar_datos(CRUDOS)
    assert datos["total_eventos"] == 3
    assert datos["eventos_por_tipo"][0] == {"zona": "valle", "tipo": "calor_rapido",
                                           "nivel": "advertencia", "cantidad": 2}
    assert datos["ultimos_criticos"][0]["tipo"] == "fuego"


def test_plantilla(reporte):
    texto = reporte.plantilla(reporte.armar_datos(CRUDOS), "2026-12-05")
    assert texto.startswith("FogGuard - reporte diario 2026-12-05")
    assert "valle" in texto and "altura: temperatura media sin datos" in texto
    assert "2 x calor_rapido (advertencia) en valle" in texto
    sin_eventos = reporte.plantilla(reporte.armar_datos(CRUDOS | {"eventos": []}), "2026-12-05")
    assert "Sin alertas" in sin_eventos


CLAVE = "clave-de-prueba-123"   # No es una key real


def ssm_con(valor=None, error=None):
    if error is not None:
        return Registro(get_parameter=error)
    return Registro(get_parameter={"Parameter": {"Value": valor}})


def respuesta_gemini(texto="Todo en orden en valle y altura.", **extra):
    return {"candidates": [{"content": {"parts": [{"text": texto}], "role": "model"},
                            "finishReason": "STOP"}], **extra}


@pytest.fixture
def gemini(reporte, monkeypatch):
    """Reemplaza la llamada HTTP: guarda las peticiones y devuelve lo configurado."""
    peticiones = []
    estado = {"respuesta": respuesta_gemini()}

    def post_json(url, cuerpo, cabeceras, timeout):
        peticiones.append({"url": url, "cuerpo": cuerpo, "cabeceras": cabeceras,
                           "timeout": timeout})
        r = estado["respuesta"]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(reporte, "_post_json", post_json)
    estado["peticiones"] = peticiones
    return estado


def test_plantilla_termina_con_redactado_por_plantilla(reporte, monkeypatch, gemini):
    monkeypatch.setitem(reporte._clientes, "ssm", ssm_con(error=ErrorAws("ParameterNotFound")))
    texto, redactor = reporte.redactar(reporte.armar_datos(CRUDOS), "2026-12-05")
    assert redactor == "plantilla"
    assert texto.rstrip().endswith("Redactado por: plantilla")
    assert gemini["peticiones"] == []


@pytest.mark.parametrize("valor", ["ninguna", "NINGUNA", "", "  "])
def test_parametro_sin_key_usa_la_plantilla_sin_llamar_a_gemini(reporte, monkeypatch, gemini,
                                                                valor):
    monkeypatch.setitem(reporte._clientes, "ssm", ssm_con(valor))
    _, redactor = reporte.redactar(reporte.armar_datos(CRUDOS), "2026-12-05")
    assert redactor == "plantilla" and gemini["peticiones"] == []


def test_error_leyendo_ssm_usa_la_plantilla(reporte, monkeypatch, gemini):
    monkeypatch.setitem(reporte._clientes, "ssm", ssm_con(error=ErrorAws("AccessDeniedException")))
    assert reporte.redactar(reporte.armar_datos(CRUDOS), "2026-12-05")[1] == "plantilla"


def test_con_gemini(reporte, monkeypatch, gemini, caplog):
    monkeypatch.setitem(reporte._clientes, "ssm", ssm_con(CLAVE))
    with caplog.at_level(logging.INFO):
        texto, redactor = reporte.redactar(reporte.armar_datos(CRUDOS), "2026-12-05")
    assert redactor == "Gemini"
    assert texto.startswith("FogGuard - reporte diario 2026-12-05")
    assert "Todo en orden en valle y altura." in texto
    assert texto.rstrip().endswith("Redactado por: Gemini")
    assert "Redactado por: Gemini" in caplog.text

    (peticion,) = gemini["peticiones"]
    assert peticion["url"] == ("https://generativelanguage.googleapis.com/v1beta/models/"
                               f"{reporte.GEMINI_MODELO}:generateContent")
    assert peticion["cabeceras"] == {"x-goog-api-key": CLAVE}
    assert CLAVE not in peticion["url"] and CLAVE not in caplog.text
    pregunta = peticion["cuerpo"]["contents"][0]["parts"][0]["text"]
    assert "valle" in pregunta and '"total_eventos": 3' in pregunta
    assert "español" in peticion["cuerpo"]["systemInstruction"]["parts"][0]["text"]


def test_ssm_se_lee_con_descifrado(reporte, monkeypatch, gemini):
    ssm = ssm_con(CLAVE)
    monkeypatch.setitem(reporte._clientes, "ssm", ssm)
    reporte.redactar(reporte.armar_datos(CRUDOS), "2026-12-05")
    assert ssm.llamadas == [("get_parameter", {"Name": "/fogguard/gemini_api_key",
                                               "WithDecryption": True})]


def test_ignora_las_partes_de_razonamiento(reporte):
    respuesta = {"candidates": [{"content": {"parts": [
        {"text": "pensando...", "thought": True}, {"text": "Informe final."}]}}]}
    assert reporte.extraer_texto(respuesta) == "Informe final."


def error_http(codigo, estado, mensaje):
    cuerpo = json.dumps({"error": {"code": codigo, "status": estado, "message": mensaje}})
    return urllib.error.HTTPError("https://generativelanguage.googleapis.com/x", codigo, estado,
                                  {}, io.BytesIO(cuerpo.encode()))


@pytest.mark.parametrize("falla,motivo", [
    (error_http(429, "RESOURCE_EXHAUSTED", "Quota exceeded"), "HTTP 429 RESOURCE_EXHAUSTED"),
    (error_http(400, "INVALID_ARGUMENT", "API key not valid"), "HTTP 400 INVALID_ARGUMENT"),
    (error_http(404, "NOT_FOUND", "models/x is not found"), "HTTP 404 NOT_FOUND"),
    (urllib.error.URLError("timed out"), "sin respuesta de Gemini"),
    (TimeoutError("lectura"), "sin respuesta de Gemini"),
    ({"candidates": []}, "sin candidatos"),
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "respuesta bloqueada (SAFETY)"),
    ({"candidates": [{"content": {"parts": []}, "finishReason": "MAX_TOKENS"}]},
     "texto vacío (finishReason=MAX_TOKENS)"),
])
def test_si_gemini_falla_usa_la_plantilla(reporte, monkeypatch, gemini, caplog, falla, motivo):
    monkeypatch.setitem(reporte._clientes, "ssm", ssm_con(CLAVE))
    gemini["respuesta"] = falla
    with caplog.at_level(logging.INFO):
        texto, redactor = reporte.redactar(reporte.armar_datos(CRUDOS), "2026-12-05")
    assert redactor == "plantilla"
    assert texto.rstrip().endswith("Redactado por: plantilla")
    assert motivo in caplog.text and "Redactado por: plantilla" in caplog.text
    assert CLAVE not in caplog.text


def test_la_key_nunca_aparece_en_el_log(reporte, monkeypatch, gemini, caplog):
    monkeypatch.setitem(reporte._clientes, "ssm", ssm_con(CLAVE))
    gemini["respuesta"] = RuntimeError(f"algo raro con {CLAVE}")
    with caplog.at_level(logging.INFO):
        reporte.redactar(reporte.armar_datos(CRUDOS), "2026-12-05")
    assert CLAVE not in caplog.text and "***" in caplog.text


def test_handler_publica_con_el_asunto_del_plan(reporte, monkeypatch, caplog):
    sns = Registro()
    monkeypatch.setitem(reporte._clientes, "sns", sns)
    monkeypatch.setattr(reporte, "leer_datos", lambda horas, ahora: CRUDOS)
    with caplog.at_level(logging.INFO):
        salida = reporte.handler({"forzar_plantilla": True}, None)
    _, kwargs = sns.llamadas[0]
    assert kwargs["Subject"] == f"FogGuard - reporte diario {salida['fecha']}"
    assert kwargs["Message"].rstrip().endswith("Redactado por: plantilla")
    assert salida["redactado_por"] == "plantilla" and salida["eventos"] == 3
    assert "redactado por: plantilla" in caplog.text


def test_handler_con_gemini(reporte, monkeypatch, gemini):
    sns = Registro()
    monkeypatch.setitem(reporte._clientes, "sns", sns)
    monkeypatch.setitem(reporte._clientes, "ssm", ssm_con(CLAVE))
    monkeypatch.setattr(reporte, "leer_datos", lambda horas, ahora: CRUDOS)
    salida = reporte.handler({}, None)
    assert salida["redactado_por"] == "Gemini"
    assert sns.llamadas[0][1]["Message"].rstrip().endswith("Redactado por: Gemini")
