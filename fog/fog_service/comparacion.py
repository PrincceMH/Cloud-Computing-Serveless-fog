"""Fog local vs. nube: la misma decisión en el fog y en la Lambda fogguard-decision-nube, con sus tiempos."""
from __future__ import annotations

import threading
import time
from collections import deque


def _ms(t: float) -> int:
    return int(round(t * 1000))


def _numero(valor) -> float | None:
    if isinstance(valor, bool) or not isinstance(valor, (int, float)) or valor < 0:
        return None
    return float(valor)


def _promedio(valores: list[float]) -> float | None:
    return round(sum(valores) / len(valores), 1) if valores else None


class Comparador:
    """Guarda la latencia que mide el ESP32 y cada cierto tiempo pide la misma decisión a la nube."""

    def __init__(self, nodo: str, publicar, cada_s: float = 10.0, reloj=time.time):
        self.nodo = nodo
        self.publicar = publicar          # (tópico, dict) -> bool
        self.cada_s = cada_s
        self.reloj = reloj
        self._candado = threading.Lock()
        self._pendientes: dict[str, dict] = {}
        self._ultimo_envio = 0.0
        self.fog: deque = deque(maxlen=120)
        self.nube: deque = deque(maxlen=60)
        self.sin_respuesta = 0

    @property
    def topico_respuesta(self) -> str:
        return f"fogguard/{self.nodo}/decision/respuesta"

    def decision_local(self, datos: dict, comando: dict, previo: dict, t_recibe: float,
                       t_decide: float, t_publica: float) -> None:
        """La pasarela del fog ya respondió al ESP32: se anota y, si toca, se repite en la nube."""
        lat = _numero(datos.get("lat"))
        with self._candado:
            self.fog.append({"t": t_recibe, "lat_ms": lat,
                             "decision_ms": round((t_decide - t_recibe) * 1000, 2)})
            if t_recibe - self._ultimo_envio < self.cada_s:
                return
            self._ultimo_envio = t_recibe
        ident = f"{_ms(t_recibe)}-{datos.get('seq', 0)}"
        solicitud = {"id": ident, "nodo": self.nodo, "seq": datos.get("seq"),
                     **{k: datos.get(k) for k in ("t1", "h1", "t2", "h2", "llama")},
                     "previo": previo, "comando_fog": comando,
                     "t_fog_recibe": _ms(t_recibe), "t_fog_decide": _ms(t_decide),
                     "t_fog_publica": _ms(self.reloj())}
        if self.publicar(f"fogguard/{self.nodo}/decision/solicitud", solicitud):
            with self._candado:
                self._pendientes[ident] = solicitud
                self._expirar()

    def _expirar(self) -> None:
        limite = _ms(self.reloj()) - 30000
        for ident in [i for i, s in self._pendientes.items() if s["t_fog_publica"] < limite]:
            self._pendientes.pop(ident, None)
            self.sin_respuesta += 1

    def respuesta(self, datos: dict) -> dict | None:
        """Respuesta de la Lambda: tiempo de cada salto y de la ida y vuelta."""
        llega = _ms(self.reloj())
        with self._candado:
            solicitud = self._pendientes.pop(str(datos.get("id") or ""), None)
        if solicitud is None:
            return None
        iot = datos.get("t_iot_recibe")
        lam = datos.get("t_lambda_decide")
        saltos = [
            ("fog recibe → fog decide", solicitud["t_fog_decide"] - solicitud["t_fog_recibe"]),
            ("fog decide → fog publica", solicitud["t_fog_publica"] - solicitud["t_fog_decide"]),
            ("fog publica → IoT Core recibe", iot - solicitud["t_fog_publica"] if iot else None),
            ("IoT Core → Lambda decide", lam - iot if iot and lam else None),
            ("Lambda decide → fog recibe la respuesta", llega - lam if lam else None),
        ]
        muestra = {"t": llega / 1000, "ida_vuelta_ms": llega - solicitud["t_fog_publica"],
                   "saltos": [{"salto": s, "ms": v} for s, v in saltos],
                   "coincide": datos.get("comando") == {k: solicitud["comando_fog"].get(k) for k in
                                                       ("rociadores", "ventilacion",
                                                        "deshumidificador")}}
        with self._candado:
            self.nube.append(muestra)
        return muestra

    def resumen(self, ahora: float | None = None, ventana_s: float = 300) -> dict:
        """Promedios de los últimos 5 min y la serie para el gráfico del dashboard."""
        ahora = ahora or self.reloj()
        with self._candado:
            fog = [m for m in self.fog if ahora - m["t"] <= ventana_s]
            nube = [m for m in self.nube if ahora - m["t"] <= ventana_s]
            ultima = self.nube[-1] if self.nube else None
        lat = _promedio([m["lat_ms"] for m in fog if m["lat_ms"] is not None])
        rtt = _promedio([m["ida_vuelta_ms"] for m in nube])
        return {
            "fog_ms": lat,
            "fog_decision_ms": _promedio([m["decision_ms"] for m in fog]),
            "nube_ida_vuelta_ms": rtt,
            "nube_total_ms": round(rtt + (lat or 0), 1) if rtt is not None else None,
            "muestras_fog": len(fog), "muestras_nube": len(nube),
            "sin_respuesta": self.sin_respuesta,
            "ultima_nube": ultima,
        }
