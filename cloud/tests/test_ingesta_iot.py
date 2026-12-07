"""Lambda ingesta_iot (modo lambda de las reglas de IoT)."""
import json
import re
from datetime import datetime, timezone

from falsos import Registro


def test_separar_quita_los_campos_de_control(ingesta):
    datos, destino, nodo = ingesta.separar(
        {"zona": "valle", "fogguard_topico": "fogguard/fog-b/resumen", "fogguard_destino": "resumenes"})
    assert datos == {"zona": "valle"} and destino == "resumenes" and nodo == "fog-b"


def test_nodo_raro_no_entra_en_la_clave(ingesta):
    _, _, nodo = ingesta.separar({"fogguard_topico": "fogguard/../x/resumen"})
    assert nodo == "desconocido"


def test_clave_s3_como_la_regla_directa(ingesta):
    clave = ingesta.clave_s3("eventos", "fog-a", datetime(2026, 12, 4, tzinfo=timezone.utc))
    assert re.fullmatch(r"eventos/dt=2026-12-04/fog-a-[0-9a-f-]{36}\.json", clave)


def test_handler_s3_y_sns(ingesta, monkeypatch):
    s3, sns = Registro(), Registro()
    monkeypatch.setitem(ingesta._clientes, "s3", s3)
    monkeypatch.setitem(ingesta._clientes, "sns", sns)
    ingesta.handler({"zona": "valle", "fogguard_topico": "fogguard/fog-a/resumen",
                     "fogguard_destino": "resumenes"}, None)
    _, kwargs = s3.llamadas[0]
    assert kwargs["Key"].startswith("resumenes/dt=")
    assert json.loads(kwargs["Body"]) == {"zona": "valle"}

    ingesta.handler({"nivel": "critica", "fogguard_topico": "fogguard/fog-a/eventos",
                     "fogguard_destino": "sns"}, None)
    assert json.loads(sns.llamadas[0][1]["Message"]) == {"nivel": "critica"}

    assert ingesta.handler({"x": 1}, None) == {"destino": None}
