"""Lambda mlops_evaluar: precisión, recall, F1 y matriz de confusión del candidato y del actual."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

import mlops_comun as comun
import svm_trafico as svm

SEMILLA_PRUEBA = 2026   # Mismos ataques sintéticos para el candidato y el actual
V0 = Path(__file__).with_name("modelo_svm_v0.json")


def modelo_actual() -> dict:
    """El desplegado (models/svm/actual.json) o el v0 que trae el fog."""
    return comun.leer_json(comun.CLAVE_ACTUAL) or json.loads(V0.read_text(encoding="utf-8"))


def es_mejor(cand: dict, actual: dict, version_actual: str) -> tuple[bool, str]:
    """Mejor F1; con F1 igual, menos falsas alarmas. El primer modelo real reemplaza al v0 si no empeora."""
    f1c, f1a = cand["f1"] or 0.0, actual["f1"] or 0.0
    if f1c > f1a:
        return True, f"F1 {f1c} > {f1a} del modelo actual"
    if f1c == f1a and cand["fp"] < actual["fp"]:
        return True, f"mismo F1 ({f1c}) con menos falsas alarmas ({cand['fp']} < {actual['fp']})"
    if f1c == f1a and cand["fp"] == actual["fp"] and version_actual == "v0":
        return True, f"igual que el v0 sintético (F1 {f1c}) pero entrenado con tráfico real"
    return False, f"no mejora al actual {version_actual}: F1 {f1c} vs {f1a}, falsas alarmas " \
                  f"{cand['fp']} vs {actual['fp']}"


def evaluar(e: dict) -> dict:
    candidato = comun.leer_json(e["candidato"]["clave"])
    actual = modelo_actual()
    prueba = comun.leer_json(e["prueba"]) or {"X": []}
    X, y = svm.conjunto_prueba(prueba["X"], np.random.default_rng(SEMILLA_PRUEBA))
    m_cand = svm.metricas(y, svm.ModeloSVM(candidato).predecir(X))
    m_act = svm.metricas(y, svm.ModeloSVM(actual).predecir(X))
    version_actual = str(actual.get("version"))
    mejor, motivo = es_mejor(m_cand, m_act, version_actual)
    candidato["metricas"] = m_cand
    comun.guardar_json(e["candidato"]["clave"], candidato)
    comun.actualizar_modelo_item(e["candidato"]["version"], metricas=m_cand,
                                 metricas_actual=m_act, version_actual=version_actual,
                                 mejor=mejor, motivo=motivo, n_prueba=int(len(y)))
    return {**e, "mejor": mejor, "motivo": motivo, "metricas_candidato": m_cand,
            "metricas_actual": m_act, "version_actual": version_actual}


ACCIONES = {"evaluar": evaluar}


def handler(event, _context):
    return comun.ejecutar(event, ACCIONES)
