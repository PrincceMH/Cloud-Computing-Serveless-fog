import time
from datetime import datetime
import paho.mqtt.client as mqtt

BROKER = "broker.hivemq.com"
PUERTO = 1883
TOPICO_DATOS = "unsa/meral/fog/datos"
LIMITE_SIN_DATOS = 6

estado = {"ultimo": None, "avisado": False}


def al_conectar(cliente, userdata, flags, reason_code, properties):
    print(f"conectado al broker {BROKER} (codigo {reason_code})")
    print(f"esperando datos en {TOPICO_DATOS}...")
    cliente.subscribe(TOPICO_DATOS)


def al_recibir(cliente, userdata, msg):
    hora = datetime.now().strftime("%H:%M:%S")
    if estado["avisado"]:
        print(f"[{hora}] el esp32 volvio a enviar datos")
        estado["avisado"] = False
    estado["ultimo"] = time.time()
    print(f"[{hora}] {msg.payload.decode()}")


cliente = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"consumidor-meral-{int(time.time())}")
cliente.on_connect = al_conectar
cliente.on_message = al_recibir
cliente.connect(BROKER, PUERTO, 60)
cliente.loop_start()

try:
    while True:
        time.sleep(1)
        if estado["ultimo"] and not estado["avisado"] and time.time() - estado["ultimo"] > LIMITE_SIN_DATOS:
            hora = datetime.now().strftime("%H:%M:%S")
            print(f"[{hora}] sin datos del esp32 hace mas de {LIMITE_SIN_DATOS} s")
            estado["avisado"] = True
except KeyboardInterrupt:
    cliente.loop_stop()
    print("consumidor detenido")