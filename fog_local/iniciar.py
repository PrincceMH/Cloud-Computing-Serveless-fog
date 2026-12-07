"""Nodo fog local en la laptop: broker MQTT, servicio fog, pasarela del ESP32 y monitor de tráfico."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

AQUI = Path(__file__).resolve().parent
RAIZ = AQUI.parent
for carpeta in (RAIZ / "fog" / "fog_service", RAIZ / "fog" / "puente", AQUI):
    sys.path.insert(0, str(carpeta))

log = logging.getLogger("fog")
CERTS = ("cert.pem", "private.key", "AmazonRootCA1.pem")


def ip_local() -> str:
    """IP de la laptop en la WiFi (no envía nada: solo elige la interfaz de salida)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "sin red"
    finally:
        s.close()


def leer_config(carpeta: Path) -> dict | None:
    """fog_local.json y los certificados X.509 que deja deploy.sh en fog_local_config.zip."""
    ruta = carpeta / "fog_local.json"
    if not ruta.is_file():
        return None
    datos = json.loads(ruta.read_text(encoding="utf-8"))
    faltan = [c for c in CERTS if not (carpeta / c).is_file()]
    if faltan:
        raise SystemExit(f"faltan certificados en {carpeta}: {', '.join(faltan)}")
    return datos


def preparar_entorno(args, config: dict | None) -> str:
    nodo = (config or {}).get("nodo", "fog-a")
    datos = AQUI / "datos"
    datos.mkdir(exist_ok=True)
    os.environ.update({
        "NODE_ID": nodo, "MQTT_LOCAL_HOST": "127.0.0.1", "MQTT_LOCAL_PORT": str(args.puerto_mqtt),
        "MQTT_LOCAL_USER": "fog", "MQTT_LOCAL_PASS": "local", "DATA_DIR": str(datos),
        "HTTP_PORT": str(args.puerto_http), "RESUMEN_S": "60", "PEER_IP": "",
        "PYTHONUTF8": "1",
        # Pasarela del ESP32 dentro del mismo proceso
        "MQTT_HOST": "127.0.0.1", "MQTT_PORT": str(args.puerto_mqtt), "MQTT_TLS": "0",
        "MQTT_USER": "estacion", "MQTT_PASS": "local", "FOG_A_HOST": "", "FOG_B_HOST": "",
        "HIVEMQ_HOST": "broker.hivemq.com" if args.hivemq else "127.0.0.1",
        "HIVEMQ_PORT": "1883" if args.hivemq else str(args.puerto_mqtt),
    })
    if config and not args.sin_nube:
        os.environ.update({"AWS_DESHABILITADO": "0", "IOT_ENDPOINT": config["iot_endpoint"],
                           "AWS_REGION": config.get("region", "us-east-1"),
                           "AWS_CERT_DIR": str(args.config)})
    else:
        os.environ["AWS_DESHABILITADO"] = "1"
    return nodo


def arrancar_broker(puerto: int, listo: threading.Event, error: list) -> None:
    """amqtt en 0.0.0.0: el ESP32 se conecta directo por la WiFi, sin usuario (red local)."""
    from amqtt.broker import Broker

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    config = {
        "listeners": {"default": {"type": "tcp", "bind": f"0.0.0.0:{puerto}"}},
        "plugins": {"amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": True},
                    "plugin_trafico.PluginTrafico": {}},
    }
    try:
        broker = Broker(config, loop=loop)
        loop.run_until_complete(broker.start())
    except Exception as exc:  # noqa: BLE001
        error.append(exc)
        listo.set()
        return
    listo.set()
    loop.run_forever()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--hivemq", action="store_true",
                   help="plan B: el ESP32 sigue en broker.hivemq.com y la pasarela lo trae aquí")
    p.add_argument("--sin-nube", action="store_true", help="no conecta con AWS IoT Core")
    p.add_argument("--puerto-mqtt", type=int, default=1883)
    p.add_argument("--puerto-http", type=int, default=8080)
    p.add_argument("--config", type=Path, default=AQUI / "config")
    args = p.parse_args()

    (AQUI / "datos").mkdir(exist_ok=True)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(AQUI / "datos" / "fog.log", encoding="utf-8")])
    for ruidoso in ("amqtt", "transitions", "asyncio"):
        logging.getLogger(ruidoso).setLevel(logging.WARNING)

    config = leer_config(args.config)
    nodo_id = preparar_entorno(args, config)

    import fog
    import plugin_trafico
    import puente_hivemq
    import trafico

    monitor = trafico.MonitorTrafico(internos=(f"{nodo_id}-local", "puente-hivemq-",
                                               "fogguard-puente-"))
    plugin_trafico.MONITOR = monitor

    listo, error = threading.Event(), []
    threading.Thread(target=arrancar_broker, args=(args.puerto_mqtt, listo, error),
                     name="broker", daemon=True).start()
    listo.wait(15)
    if error:
        raise SystemExit(f"no se pudo abrir el broker en el puerto {args.puerto_mqtt}: {error[0]} "
                         "(¿otro programa lo usa?)")

    nodo = fog.NodoFog(fog.Config())
    nodo.trafico = monitor
    pasarela = puente_hivemq.Puente()
    pasarela.al_decidir = nodo.comparador.decision_local

    def parar(*_):
        nodo.detener.set()
        pasarela.detener.set()

    signal.signal(signal.SIGINT, parar)
    signal.signal(signal.SIGTERM, parar)
    hilos = [threading.Thread(target=nodo.ejecutar, name="fog"),
             threading.Thread(target=pasarela.ejecutar, name="pasarela")]
    for hilo in hilos:
        hilo.start()

    ip = ip_local()
    print("\n" + "=" * 70)
    print(f" FogGuard · nodo fog local ({nodo_id}) en marcha")
    print(f" Broker MQTT:  {ip}:{args.puerto_mqtt}  → en el firmware: BROKER_LOCAL = \"{ip}\"")
    print(f" Página local: http://localhost:{args.puerto_http}")
    print(f" ESP32:        {'plan B por broker.hivemq.com' if args.hivemq else 'directo por la WiFi'}")
    print(f" AWS IoT Core: {'deshabilitado' if os.environ['AWS_DESHABILITADO'] == '1' else config['iot_endpoint']}")
    print(" Ctrl+C para detener")
    print("=" * 70 + "\n", flush=True)
    while any(h.is_alive() for h in hilos):
        time.sleep(0.5)


if __name__ == "__main__":
    main()
