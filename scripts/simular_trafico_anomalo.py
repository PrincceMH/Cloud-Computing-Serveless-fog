"""Respaldo del botón del dashboard: pide al fog local ~30 s de tráfico anómalo y muestra si lo detectó."""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def pedir(url: str, metodo: str = "GET") -> dict:
    peticion = urllib.request.Request(url, method=metodo, data=b"" if metodo == "POST" else None)
    with urllib.request.urlopen(peticion, timeout=10) as r:  # noqa: S310 - fog local
        return json.loads(r.read().decode("utf-8") or "{}")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--fog", default="http://127.0.0.1:8080", help="URL del fog local")
    p.add_argument("--espera", type=int, default=90, help="segundos máximos de espera")
    args = p.parse_args()
    sys.stdout.reconfigure(errors="replace")  # Consolas de Windows en cp1252
    base = args.fog.rstrip("/")
    try:
        antes = (pedir(f"{base}/health").get("ultima_simulacion") or {}).get("id")
        print(pedir(f"{base}/trafico", "POST").get("detalle") or "simulación pedida")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"no se pudo hablar con el fog en {base}: {exc} (¿está corriendo iniciar_fog.bat?)")
        return 2
    fin = time.time() + args.espera
    while time.time() < fin:
        time.sleep(3)
        ultima = pedir(f"{base}/health").get("ultima_simulacion") or {}
        if ultima.get("id") and ultima.get("id") != antes and ultima.get("estado") != "en_curso":
            print(ultima.get("detalle") or json.dumps(ultima, ensure_ascii=False))
            return 0 if (ultima.get("resultado") or {}).get("detectado") else 1
        print("  generando tráfico anómalo y evaluándolo...")
    print("el fog no terminó la simulación a tiempo")
    return 3


if __name__ == "__main__":
    sys.exit(main())
