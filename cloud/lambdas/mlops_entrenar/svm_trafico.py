"""SVM de tráfico anómalo de red: features por ventana, datos sintéticos, entrenamiento y modelo JSON."""
from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np

# Copia idéntica en cloud/lambdas/mlops_entrenar y mlops_evaluar (lo comprueba un test)
FEATURES = ("msgs_s", "bytes_s", "tam_medio", "var_intervalo", "conexiones", "invalidos",
            "seq_anomalos")
NOMBRES = {"msgs_s": "mensajes por segundo", "bytes_s": "bytes por segundo",
           "tam_medio": "tamaño medio del mensaje", "var_intervalo": "variación del intervalo",
           "conexiones": "conexiones nuevas", "invalidos": "mensajes inválidos",
           "seq_anomalos": "seq repetidos o saltados"}
VENTANA_S = 5.0
FORMATO = "fogguard-svm-1"
ATAQUES = ("inundacion", "gigantes", "malformados", "conexiones", "seq")
TAM_ESP32 = 100.0   # Bytes de un mensaje del ESP32 con t1, h1, t2, h2, llama, seq y lat
PERIODO_ESP32 = 2.0


def transformar(X) -> np.ndarray:
    """log1p: las features de conteo y bytes abarcan varios órdenes de magnitud."""
    return np.log1p(np.clip(np.asarray(X, dtype=float), 0, None))


def _fila(cuenta: float, tam: float, var: float, con: float, inv: float, seq: float) -> list:
    cuenta = max(cuenta, 0.0)
    return [cuenta / VENTANA_S, cuenta * tam / VENTANA_S, tam if cuenta else 0.0,
            var if cuenta >= 2 else 0.0, con, min(inv, cuenta), min(seq, cuenta)]


def _esp32(rng: np.random.Generator) -> tuple[int, float, float]:
    """Tráfico de fondo de 0 a 3 ESP32 publicando cada 2 s: (mensajes, tamaño, variación)."""
    r = rng.random()
    dispositivos = 0 if r < 0.1 else (1 if r < 0.8 else int(rng.integers(2, 4)))
    cuenta = sum(int(rng.choice([2, 3])) for _ in range(dispositivos))
    if dispositivos and rng.random() < 0.1:
        cuenta += int(rng.choice([-1, 1]))
    tam = float(np.clip(rng.normal(TAM_ESP32, 10), 60, 160))
    var = float(rng.uniform(0, 0.4)) if dispositivos == 1 else float(rng.uniform(0.2, 1.0))
    return max(cuenta, 0), tam, var


def normales_sinteticas(n: int, rng: np.random.Generator) -> np.ndarray:
    """Ventanas normales que imitan al ESP32 (1 mensaje cada 2 s), con reconexiones ocasionales."""
    filas = []
    for _ in range(n):
        cuenta, tam, var = _esp32(rng)
        reconexion = cuenta > 0 and rng.random() < 0.03
        filas.append(_fila(cuenta, tam, var, 1 if reconexion else 0,
                           1 if cuenta and rng.random() < 0.005 else 0,
                           1 if reconexion or (cuenta and rng.random() < 0.01) else 0))
    return np.array(filas, dtype=float)


def ataque_sintetico(tipo: str, rng: np.random.Generator, sutil: bool = False) -> list:
    """Una ventana de ataque sobre el tráfico de fondo; sutil = cerca del límite con lo normal."""
    cuenta, tam, var = _esp32(rng)
    con = inv = seq = 0.0
    if tipo == "inundacion":
        extra = rng.uniform(3, 15) if sutil else rng.uniform(15, 400)
        extra *= VENTANA_S
        tam = (cuenta * tam + extra * rng.uniform(40, 400)) / (cuenta + extra)
        cuenta += extra
        var = rng.uniform(0.0005, 0.05)
    elif tipo == "gigantes":
        extra = rng.integers(1, 30)
        grande = rng.uniform(1000, 3000) if sutil else rng.uniform(3000, 100000)
        tam = (cuenta * tam + extra * grande) / (cuenta + extra)
        cuenta += extra
        var = rng.uniform(0.01, 1.0)
    elif tipo == "malformados":
        extra = rng.integers(2, 4) if sutil else rng.integers(3, 100)
        inv = float(extra)
        tam = (cuenta * tam + extra * rng.uniform(5, 500)) / (cuenta + extra)
        cuenta += extra
        var = rng.uniform(0.01, 0.8)
    elif tipo == "conexiones":
        con = float(rng.integers(3, 6) if sutil else rng.integers(6, 120))
        cuenta += int(con * rng.uniform(0, 1))
        var = rng.uniform(0.01, 0.8)
    elif tipo == "seq":
        seq = float(rng.integers(2, 4) if sutil else rng.integers(4, 30))
        cuenta += int(seq)
        var = rng.uniform(0.01, 0.8)
    else:
        raise ValueError(f"tipo de ataque desconocido: {tipo}")
    return _fila(float(cuenta), float(tam), float(var), con, inv, seq)


def ataques_sinteticos(n: int, rng: np.random.Generator, sutiles: float = 0.2) -> np.ndarray:
    return np.array([ataque_sintetico(ATAQUES[i % len(ATAQUES)], rng, rng.random() < sutiles)
                     for i in range(n)], dtype=float)


# Entrenamiento (solo donde hay scikit-learn: Lambda, scripts y pruebas)
def entrenar(X, y, version: str, origen: str, C: float = 10.0) -> dict:
    """StandardScaler + SVC con kernel RBF sobre log1p(X); devuelve el modelo como JSON."""
    import sklearn
    from sklearn.preprocessing import StandardScaler
    from sklearn.svm import SVC

    Z = transformar(X)
    escalador = StandardScaler().fit(Z)
    svc = SVC(kernel="rbf", C=C, gamma="scale", class_weight="balanced")
    svc.fit(escalador.transform(Z), np.asarray(y, dtype=int))
    y = np.asarray(y, dtype=int)
    return {
        "formato": FORMATO, "version": version, "origen": origen,
        "entrenado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sklearn": sklearn.__version__, "features": list(FEATURES), "transformacion": "log1p",
        "escalador": {"media": _redondear(escalador.mean_), "escala": _redondear(escalador.scale_)},
        "svm": {"kernel": "rbf", "C": C, "gamma": float(svc._gamma),
                "vectores": [_redondear(v) for v in svc.support_vectors_],
                "coef": _redondear(svc.dual_coef_[0]), "intercepto": float(svc.intercept_[0])},
        "umbral": 0.0,
        "datos": {"normales": int((y == 0).sum()), "ataques": int((y == 1).sum())},
    }


def _redondear(valores) -> list:
    return [round(float(v), 6) for v in valores]


def validar(modelo: dict) -> None:
    """Lanza ValueError si el JSON no es un modelo SVM utilizable."""
    if not isinstance(modelo, dict) or modelo.get("formato") != FORMATO:
        raise ValueError("no es un modelo fogguard-svm-1")
    if list(modelo.get("features") or []) != list(FEATURES):
        raise ValueError("las features no coinciden con las del fog")
    svm = modelo.get("svm") or {}
    vectores, coef = svm.get("vectores") or [], svm.get("coef") or []
    if not vectores or len(vectores) != len(coef) or any(len(v) != len(FEATURES) for v in vectores):
        raise ValueError("vectores de soporte inválidos")
    esc = modelo.get("escalador") or {}
    if len(esc.get("media") or []) != len(FEATURES) or len(esc.get("escala") or []) != len(FEATURES):
        raise ValueError("escalador inválido")
    if not str(modelo.get("version") or ""):
        raise ValueError("falta la versión")


class ModeloSVM:
    """Evalúa el SVM exportado con numpy (sin scikit-learn ni pickle en el fog)."""

    def __init__(self, modelo: dict):
        validar(modelo)
        self.datos = modelo
        self.version = str(modelo["version"])
        self.media = np.array(modelo["escalador"]["media"], dtype=float)
        self.escala = np.array(modelo["escalador"]["escala"], dtype=float)
        self.escala[self.escala == 0] = 1.0
        svm = modelo["svm"]
        self.gamma = float(svm["gamma"])
        self.vectores = np.array(svm["vectores"], dtype=float)
        self.coef = np.array(svm["coef"], dtype=float)
        self.intercepto = float(svm["intercepto"])
        self.umbral = float(modelo.get("umbral", 0.0))

    def decision(self, X) -> np.ndarray:
        Z = (transformar(np.atleast_2d(X)) - self.media) / self.escala
        distancias = ((Z[:, None, :] - self.vectores[None, :, :]) ** 2).sum(axis=2)
        return np.exp(-self.gamma * distancias) @ self.coef + self.intercepto

    def predecir(self, X) -> np.ndarray:
        return (self.decision(X) > self.umbral).astype(int)

    def puntuar(self, x) -> dict:
        """Puntaje 0-1 (logística de la decisión) y si la ventana es anómala."""
        d = float(self.decision(x)[0])
        return {"puntaje": round(1.0 / (1.0 + math.exp(-max(min(d, 50.0), -50.0))), 3),
                "anomalo": d > self.umbral, "decision": round(d, 4)}

    def info(self) -> dict:
        return {k: self.datos.get(k) for k in ("version", "entrenado", "origen", "sklearn",
                                                "datos", "metricas")}


def metricas(y_real, y_pred) -> dict:
    """Matriz de confusión, precisión, recall y F1; None donde no hay con qué calcular."""
    y_real = [int(v) for v in y_real]
    y_pred = [int(v) for v in y_pred]
    vp = sum(1 for r, p in zip(y_real, y_pred) if r and p)
    fp = sum(1 for r, p in zip(y_real, y_pred) if not r and p)
    fn = sum(1 for r, p in zip(y_real, y_pred) if r and not p)
    vn = sum(1 for r, p in zip(y_real, y_pred) if not r and not p)
    precision = vp / (vp + fp) if vp + fp else None
    recall = vp / (vp + fn) if vp + fn else None
    f1 = (2 * precision * recall / (precision + recall)
          if precision is not None and recall is not None and precision + recall else
          (0.0 if precision is not None and recall is not None else None))
    return {"vp": vp, "fp": fp, "fn": fn, "vn": vn,
            "precision": None if precision is None else round(precision, 3),
            "recall": None if recall is None else round(recall, 3),
            "f1": None if f1 is None else round(f1, 3)}


def conjunto_prueba(normales_reales, rng: np.random.Generator, ataques_por_tipo: int = 40):
    """Normales reales (o sintéticas si no hay) más ataques sintéticos de cada tipo."""
    normales = np.asarray(normales_reales, dtype=float).reshape(-1, len(FEATURES))
    if len(normales) == 0:
        normales = normales_sinteticas(200, rng)
    ataques = ataques_sinteticos(ataques_por_tipo * len(ATAQUES), rng)
    X = np.vstack([normales, ataques])
    y = np.array([0] * len(normales) + [1] * len(ataques))
    return X, y
