"""Genera fog/fog_service/modelo_svm_v0.json: SVM entrenado con tráfico sintético del ESP32."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ / "fog" / "fog_service"))

import svm_trafico as svm  # noqa: E402

ORIGEN = ("v0 sintético: tráfico normal que imita al ESP32 (1 mensaje cada 2 s) y ataques "
          "sintéticos; se reemplaza cuando la nube entrena con tráfico real")


def construir(semilla: int = 7) -> dict:
    rng = np.random.default_rng(semilla)
    normales = svm.normales_sinteticas(1500, rng)
    ataques = svm.ataques_sinteticos(1500, rng)
    X = np.vstack([normales, ataques])
    y = [0] * len(normales) + [1] * len(ataques)
    modelo = svm.entrenar(X, y, "v0", ORIGEN)
    Xp, yp = svm.conjunto_prueba([], np.random.default_rng(semilla + 1))
    modelo["metricas"] = svm.metricas(yp, svm.ModeloSVM(modelo).predecir(Xp))
    return modelo


def main() -> None:
    modelo = construir()
    destino = RAIZ / "fog" / "fog_service" / "modelo_svm_v0.json"
    destino.write_bytes((json.dumps(modelo, ensure_ascii=False) + "\n").encode("utf-8"))
    m = modelo["metricas"]
    print(f"{destino.name}: {len(modelo['svm']['vectores'])} vectores de soporte, "
          f"precisión {m['precision']}, recall {m['recall']}, F1 {m['f1']}")


if __name__ == "__main__":
    main()
