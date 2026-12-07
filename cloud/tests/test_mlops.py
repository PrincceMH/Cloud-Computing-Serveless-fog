"""Las 4 Lambdas de MLOps del SVM de tráfico: entrenar, evaluar, desplegar (Device Shadow) y avisar."""
import io
import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from falsos import LAMBDAS, RAIZ, ErrorAws, Registro

CARPETAS_MLOPS = ("mlops_entrenar", "mlops_evaluar", "mlops_desplegar", "mlops_avisar")
FOG = RAIZ / "fog" / "fog_service"


# Copias que deben ser idénticas
@pytest.mark.parametrize("carpeta", CARPETAS_MLOPS[1:])
def test_mlops_comun_identico_en_las_4_lambdas(carpeta):
    assert (LAMBDAS / carpeta / "mlops_comun.py").read_bytes() == \
        (LAMBDAS / "mlops_entrenar" / "mlops_comun.py").read_bytes(), \
        f"copia cloud/lambdas/mlops_entrenar/mlops_comun.py a {carpeta}/"


@pytest.mark.parametrize("carpeta,archivo", [
    ("mlops_entrenar", "svm_trafico.py"), ("mlops_evaluar", "svm_trafico.py"),
    ("mlops_evaluar", "modelo_svm_v0.json")])
def test_svm_del_fog_copiado_identico(carpeta, archivo):
    assert (LAMBDAS / carpeta / archivo).read_bytes() == (FOG / archivo).read_bytes(), \
        f"copia fog/fog_service/{archivo} a cloud/lambdas/{carpeta}/"


def _fijadas(ruta) -> dict:
    return dict(linea.split("==") for linea in ruta.read_text(encoding="utf-8").splitlines()
                if "==" in linea and not linea.startswith("#"))


def test_capa_de_lambda_y_laptop_con_las_mismas_versiones():
    capa = _fijadas(RAIZ / "cloud" / "capa_sklearn" / "requirements.txt")
    laptop = _fijadas(RAIZ / "fog_local" / "requirements.txt")
    assert set(capa) == {"scikit-learn", "numpy", "scipy", "joblib", "threadpoolctl"}
    assert capa == {k: v for k, v in laptop.items() if k in capa}
    assert _fijadas(FOG / "requirements.txt")["numpy"] == capa["numpy"]


@pytest.mark.parametrize("carpeta,acciones", [
    ("entrenar", {"entrenar"}), ("evaluar", {"evaluar"}), ("desplegar", {"desplegar"}),
    ("avisar", {"avisar_ok", "avisar_descartado"})])
def test_cada_lambda_tiene_solo_sus_acciones(request, carpeta, acciones):
    assert set(request.getfixturevalue(carpeta).ACCIONES) == acciones


def test_accion_desconocida_falla(entrenar):
    with pytest.raises(ValueError):
        entrenar.handler({"accion": "canary", "entrada": {}}, None)


# S3 falso con listado por prefijo
class S3Falso:
    def __init__(self):
        self.objetos: dict[tuple, tuple] = {}
        self.llamadas = []

    def poner(self, bucket, clave, datos, cuando=None):
        cuerpo = datos if isinstance(datos, bytes) else json.dumps(datos).encode()
        self.objetos[(bucket, clave)] = (cuerpo, cuando or datetime.now(timezone.utc))

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objetos:
            raise ErrorAws("NoSuchKey")
        return {"Body": io.BytesIO(self.objetos[(Bucket, Key)][0])}

    def put_object(self, Bucket, Key, Body, **_):
        self.llamadas.append(("put_object", Key))
        self.poner(Bucket, Key, Body)

    def copy_object(self, Bucket, Key, CopySource, **_):
        self.llamadas.append(("copy_object", Key, CopySource["Key"]))
        self.poner(Bucket, Key, self.objetos[(CopySource["Bucket"], CopySource["Key"])][0])

    def generate_presigned_url(self, metodo, Params, ExpiresIn):
        return f"https://s3.falso/{Params['Key']}?expira={ExpiresIn}"

    def get_paginator(self, _nombre):
        s3 = self

        class Paginador:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k, "LastModified": c}
                                      for (b, k), (_, c) in sorted(s3.objetos.items())
                                      if b == Bucket and k.startswith(Prefix)]}]
        return Paginador()


@pytest.fixture
def s3(comun, monkeypatch):
    falso = S3Falso()
    monkeypatch.setattr(comun, "MODELS_BUCKET", "modelos")
    monkeypatch.setattr(comun, "DATA_BUCKET", "datos")
    monkeypatch.setattr(comun, "TABLA", "")
    monkeypatch.setitem(comun._clientes, "s3", falso)
    return falso


def subir_ventanas(s3, svm, n, sim=0, dias_atras=0):
    """Lotes como los de la regla fogguard_trafico: 12 ventanas por objeto."""
    rng = np.random.default_rng(1)
    X = svm.normales_sinteticas(n, rng)
    cuando = datetime.now(timezone.utc) - timedelta(days=dias_atras)
    for i in range(0, n, 12):
        ventanas = [{"ts": 0, "x": list(x), "sim": j < sim} for j, x in enumerate(X[i:i + 12])]
        s3.poner("datos", f"trafico/dt={cuando.date().isoformat()}/fog-a-{i}.json",
                 {"nodo": "fog-a", "ventanas": ventanas}, cuando)


def test_entrenar_sin_datos_suficientes_no_falla_y_espera(entrenar, s3, monkeypatch):
    monkeypatch.setattr(entrenar, "MIN_VENTANAS", 360)
    subir_ventanas(s3, entrenar.svm, 120)
    r = entrenar.handler({"accion": "entrenar", "entrada": {}}, None)
    assert r["entrenado"] is False and r["n_ventanas"] == 120
    assert "faltan datos" in r["motivo"] and "10 de 30 min" in r["motivo"]
    assert not [c for c in s3.llamadas if c[0] == "put_object"]


def test_entrenar_ignora_ventanas_simuladas_y_viejas(entrenar, s3):
    subir_ventanas(s3, entrenar.svm, 48, sim=3)
    subir_ventanas(s3, entrenar.svm, 24, dias_atras=3)
    assert len(entrenar.leer_ventanas(24)) == 48 - 4 * 3


def test_ciclo_entrenar_evaluar_desplegar_avisar(entrenar, evaluar, desplegar, avisar, s3,
                                                 comun, monkeypatch):
    monkeypatch.setattr(entrenar, "MIN_VENTANAS", 120)
    subir_ventanas(s3, entrenar.svm, 240)
    e = entrenar.handler({"accion": "entrenar", "entrada": {}}, None)
    assert e["entrenado"] is True and e["candidato"]["clave"].startswith("models/svm/v")
    modelo = json.loads(s3.objetos[("modelos", e["candidato"]["clave"])][0])
    entrenar.svm.validar(modelo)
    assert modelo["datos"]["reales"] > 0 and "ventanas reales" in modelo["origen"]

    # Sin actual.json se compara contra el v0 que trae el fog
    v = evaluar.handler({"accion": "evaluar", "entrada": e}, None)
    for clave in ("vp", "fp", "fn", "vn", "precision", "recall", "f1"):
        assert clave in v["metricas_candidato"] and clave in v["metricas_actual"]
    assert v["version_actual"] == "v0" and v["metricas_candidato"]["recall"] >= 0.9
    assert v["mejor"] is True, v["motivo"]

    iot = Registro()
    monkeypatch.setitem(comun._clientes, "iot-data", iot)
    d = desplegar.handler({"accion": "desplegar", "entrada": v}, None)
    assert ("copy_object", comun.CLAVE_ACTUAL, e["candidato"]["clave"]) in s3.llamadas
    metodo, kw = iot.llamadas[0]
    assert metodo == "update_thing_shadow" and kw["thingName"] == "fog-a"
    deseado = json.loads(kw["payload"])["state"]["desired"]
    assert deseado["svm"]["version"] == e["candidato"]["version"]
    assert deseado["svm"]["url"].startswith("https://") and deseado["modelo"] is None

    sns = Registro()
    monkeypatch.setitem(comun._clientes, "sns", sns)
    monkeypatch.setattr(avisar, "TOPIC_ARN", "arn:aws:sns:us-east-1:1:fogguard-alertas")
    a = avisar.handler({"accion": "avisar_ok", "entrada": d}, None)
    assert a["avisado"] is True
    asunto = sns.llamadas[0][1]["Subject"]
    assert asunto.isascii() and len(asunto) < 100 and e["candidato"]["version"] in asunto
    assert "precisión" in sns.llamadas[0][1]["Message"]


@pytest.mark.parametrize("cand,actual,version,mejor", [
    ({"f1": 0.95, "fp": 3}, {"f1": 0.9, "fp": 1}, "v1", True),
    ({"f1": 0.9, "fp": 1}, {"f1": 0.9, "fp": 4}, "v1", True),
    ({"f1": 0.9, "fp": 2}, {"f1": 0.9, "fp": 2}, "v0", True),
    ({"f1": 0.9, "fp": 2}, {"f1": 0.9, "fp": 2}, "v1", False),
    ({"f1": 0.8, "fp": 0}, {"f1": 0.9, "fp": 5}, "v1", False),
    ({"f1": None, "fp": 0}, {"f1": 0.5, "fp": 5}, "v1", False),
])
def test_es_mejor_solo_si_mejora(evaluar, cand, actual, version, mejor):
    assert evaluar.es_mejor(cand, actual, version)[0] is mejor


def test_avisar_descartado_sin_error_no_manda_correo(avisar, comun, monkeypatch):
    sns = Registro()
    monkeypatch.setitem(comun._clientes, "sns", sns)
    monkeypatch.setattr(avisar, "TOPIC_ARN", "arn:tema")
    r = avisar.handler({"accion": "avisar_descartado", "entrada": {"motivo": "no mejora"}}, None)
    assert r["resultado"] == "descartado" and not sns.llamadas


def test_avisar_descartado_con_error_avisa_en_ascii(avisar, comun, monkeypatch):
    sns = Registro()
    monkeypatch.setitem(comun._clientes, "sns", sns)
    monkeypatch.setattr(avisar, "TOPIC_ARN", "arn:tema")
    monkeypatch.setattr(comun, "TABLA", "")
    error = {"Error": "States.TaskFailed", "Cause": "falta la capa de scikit-learn"}
    r = avisar.handler({"accion": "avisar_descartado", "entrada": {"error": error}}, None)
    assert r["resultado"] == "error" and r["avisado"] is True
    asunto = sns.llamadas[0][1]["Subject"]
    assert asunto.isascii() and "scikit-learn" in sns.llamadas[0][1]["Message"]
