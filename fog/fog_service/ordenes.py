"""Orden del dashboard por AWS IoT Core: simular tráfico anómalo contra el broker del fog."""
from __future__ import annotations

import logging
import re
import threading
import time

import svm_trafico as svm
import trafico

log = logging.getLogger("fog")

ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
ANTES_S = 30.0   # Ventanas normales previas que entran en la matriz de confusión


class Ordenes:
    def __init__(self, app):
        self.app = app
        self._candado = threading.Lock()
        self.en_curso: dict | None = None
        self.ultima: dict | None = None

    def recibir(self, orden: dict) -> None:
        ident = str(orden.get("id") or "")
        if not ID_RE.match(ident):
            log.warning("[ORDEN] id inválido: %r", orden.get("id"))
            return
        accion = str(orden.get("accion") or "")
        if accion != "trafico":
            self.app.responder({"id": ident, "accion": accion[:30], "estado": "error",
                                "detalle": f"este fog solo atiende 'trafico' (llegó {accion!r})"},
                               directo=True)
            return
        self.trafico(ident, origen="dashboard", inicio=orden.get("ts"))

    def trafico(self, ident: str, origen: str = "dashboard", inicio=None) -> dict:
        """~30 s de tráfico anómalo y la evaluación del SVM con esas ventanas."""
        base = {"id": ident, "accion": "trafico", "origen": origen,
                "inicio": int(inicio or time.time())}
        with self._candado:
            if self.en_curso is not None:
                ocupado = base | {"estado": "error", "detalle": "ya hay una simulación en curso"}
                self.app.responder(ocupado, directo=True)
                return ocupado
            if self.app.trafico is None:
                sin_monitor = base | {"estado": "error", "detalle":
                                      "este fog no tiene monitor de tráfico (solo el fog local)"}
                self.app.responder(sin_monitor, directo=True)
                return sin_monitor
            self.en_curso = base
        try:
            self.app.responder(base | {"estado": "en_curso", "detalle":
                                       "el fog lanza ~30 s de tráfico anómalo contra su broker"},
                               directo=True)
            log.warning("[TRAFICO] simulación %s: inundación, payloads gigantes o malformados y "
                        "ráfaga de conexiones (~30 s)", ident)
            t0 = time.time()
            cfg = self.app.cfg
            sim = trafico.simular(cfg.mqtt_host, cfg.mqtt_port, usuario=cfg.mqtt_user,
                                  clave=cfg.mqtt_pass, detener=self.app.detener)
            self.app.detener.wait(svm.VENTANA_S * 2 + 1)
            r = trafico.evaluar(self.app.trafico.entre(t0 - ANTES_S, time.time()))
            r.update(mensajes=sim["mensajes"], conexiones=sim["conexiones"],
                     bytes=sim["bytes"], duracion_s=round(sim["fin"] - sim["inicio"], 1),
                     modelo=self.app.svm_version)
            resultado = base | {"estado": "ok", "detalle": trafico.explicar(r), "resultado": r}
        except Exception as exc:  # noqa: BLE001
            log.exception("[TRAFICO] la simulación falló")
            resultado = base | {"estado": "error", "detalle": f"falló la simulación: {exc}"}
        finally:
            with self._candado:
                self.en_curso = None
        self.ultima = resultado
        self.app.responder(resultado, directo=True)
        log.warning("[TRAFICO] %s", resultado["detalle"])
        return resultado
