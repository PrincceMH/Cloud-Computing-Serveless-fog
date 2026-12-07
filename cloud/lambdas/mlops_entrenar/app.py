"""Lambda mlops_entrenar: SVM de tráfico con las ventanas reales de S3 trafico/ y ataques sintéticos."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import numpy as np

import mlops_comun as comun
import svm_trafico as svm
from mlops_comun import log

HORAS_DATOS = int(os.environ.get("HORAS_DATOS", "24"))
MIN_VENTANAS = int(os.environ.get("MIN_VENTANAS", "360"))   # 30 min de tráfico real
MAX_ENTRENAMIENTO = 3000
MAX_PRUEBA = 600


def _claves(desde, hasta) -> list[str]:
    """Objetos de trafico/dt=AAAA-MM-DD/ escritos entre desde y hasta."""
    s3 = comun.cliente("s3")
    claves, dia = [], desde.date()
    while dia <= hasta.date():
        paginas = s3.get_paginator("list_objects_v2").paginate(
            Bucket=comun.DATA_BUCKET, Prefix=f"trafico/dt={dia.isoformat()}/")
        for pagina in paginas:
            claves += [o["Key"] for o in pagina.get("Contents", []) if o["LastModified"] >= desde]
        dia += timedelta(days=1)
    return claves


def _leer(clave: str) -> list:
    try:
        lote = comun.leer_json(clave, comun.DATA_BUCKET) or {}
    except (ValueError, json.JSONDecodeError):
        return []
    return [v["x"] for v in lote.get("ventanas") or []
            if isinstance(v, dict) and not v.get("sim") and isinstance(v.get("x"), list)
            and len(v["x"]) == len(svm.FEATURES)]


def leer_ventanas(horas: int = HORAS_DATOS) -> np.ndarray:
    """Ventanas reales (sin las del tráfico simulado) de las últimas `horas`."""
    hasta = comun.ahora()
    claves = _claves(hasta - timedelta(hours=horas), hasta)
    with ThreadPoolExecutor(16) as grupo:
        filas = [x for lote in grupo.map(_leer, claves) for x in lote]
    log.info("[MLOPS] %d ventanas reales en %d objetos de trafico/", len(filas), len(claves))
    return np.array(filas, dtype=float).reshape(-1, len(svm.FEATURES))


def entrenar(e: dict) -> dict:
    reales = leer_ventanas()
    n = len(reales)
    minutos = round(n * svm.VENTANA_S / 60)
    if n < MIN_VENTANAS:
        motivo = (f"faltan datos: {n} de {MIN_VENTANAS} ventanas reales de 5 s ({minutos} de "
                  f"{round(MIN_VENTANAS * svm.VENTANA_S / 60)} min); se reintenta en la próxima "
                  "ejecución")
        log.info("[MLOPS] %s", motivo)
        comun.actualizar_modelo_item("espera", estado="esperando_datos", motivo=motivo,
                                     n_ventanas=n, ts=comun.ahora_iso())
        return {**e, "entrenado": False, "motivo": motivo, "n_ventanas": n}
    rng = np.random.default_rng()
    reales = reales[rng.permutation(n)]
    n_prueba = min(max(n // 4, 50), MAX_PRUEBA)
    prueba, entreno = reales[:n_prueba], reales[n_prueba:n_prueba + MAX_ENTRENAMIENTO]
    normales = np.vstack([entreno, svm.normales_sinteticas(300, rng)])
    ataques = svm.ataques_sinteticos(len(normales), rng)
    version = "v" + comun.ahora().strftime("%Y%m%d%H%M")
    modelo = svm.entrenar(np.vstack([normales, ataques]), [0] * len(normales) + [1] * len(ataques),
                          version, f"{len(entreno)} ventanas reales de tráfico normal de las "
                                   f"últimas {HORAS_DATOS} h, 300 normales y {len(ataques)} "
                                   "ataques sintéticos")
    modelo["datos"]["reales"] = int(len(entreno))
    clave = f"{comun.PREFIJO_SVM}{version}.json"
    clave_prueba = f"{comun.PREFIJO_SVM}prueba/{version}.json"
    comun.guardar_json(clave, modelo)
    comun.guardar_json(clave_prueba, {"version": version, "X": prueba.tolist()})
    comun.actualizar_modelo_item(version, estado="entrenado", entrenado=modelo["entrenado"],
                                 n_ventanas=n, minutos_datos=minutos, origen=modelo["origen"])
    log.info("[MLOPS] candidato %s: %d vectores de soporte", version,
             len(modelo["svm"]["vectores"]))
    return {**e, "entrenado": True, "candidato": {"version": version, "clave": clave},
            "prueba": clave_prueba, "n_ventanas": n, "minutos_datos": minutos}


ACCIONES = {"entrenar": entrenar}


def handler(event, _context):
    return comun.ejecutar(event, ACCIONES)
