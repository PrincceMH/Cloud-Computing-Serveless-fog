# FogGuard

Monitoreo agrícola para un **fundo** con dos sectores, *valle* y *altura*: alerta temprana de
**fuego, calor y humedad anómalos y helada**, y vigilancia de la **red** del fundo con un SVM.

## Caso de uso

**Cliente:** un fundo agrícola con dos sectores. Cada sector tiene su DHT22 en el ESP32; el
sensor de llama vigila el valle.

**Problema:**

- **Heladas** en la altura, **incendios** cerca de los cultivos, **calor y humedad** que dañan la
  producción.
- **Internet inestable en el campo.** Un sistema que depende de la nube deja de avisar justo
  cuando más falta.
- **Equipos IoT expuestos en la red local.** Un dispositivo infectado o un intruso en la WiFi
  puede inundar el broker o suplantar sensores.

**Por qué fog local + serverless:**

- **El fog decide en el fundo.** Corre en una laptop dentro de la misma WiFi que el ESP32: recibe
  las lecturas, decide los actuadores (rociadores, ventilación, deshumidificador) en **2-4 ms** y
  sigue funcionando **sin internet** (guarda lo pendiente en un buffer y lo envía al volver).
  Con el fog en EC2 la ida y vuelta era de ~400 ms y sin internet no había alertas.
- **El fog vigila la red.** Mide el tráfico MQTT en ventanas de 5 s y un **SVM** decide si es
  normal o anómalo.
- **La nube guarda, avisa y aprende.** AWS IoT Core lleva los datos a S3 y DynamoDB, SNS avisa por
  correo, el dashboard muestra todo y Step Functions **reentrena el SVM cada hora** con el tráfico
  real; solo despliega el modelo nuevo (por Device Shadow) si es mejor.

## Arquitectura

```
 RED WiFi LOCAL                                     │ AWS (serverless)
                                                    │
 ESP32 (2 DHT22, llama, LCD, LEDs, buzzer)          │
   │ MQTT 1883 (lecturas, "lat")    ▲ órdenes       │
   ▼                                │ 2-4 ms        │
 Laptop = nodo fog  (iniciar_fog.bat)               │
   broker amqtt + monitor de tráfico (5 s)          │
   fog.py: limpieza, reglas, alertas, buffer        │
   puente: decide actuadores                        │
   SVM de tráfico (numpy)                           │
   │ MQTT TLS 8883 con certificado X.509 ───────────┼─► AWS IoT Core (+ Device Shadow fog-a)
                                                    │     reglas → S3 → SQS → Lambda → DynamoDB
                                                    │     regla crítica → SNS → correo
                                                    │     regla tráfico → S3 trafico/
                                                    │     regla métricas → CloudWatch
                                                    │     regla decisión → Lambda decision-nube
                                                    │   EventBridge (cada 1 h) → Step Functions
                                                    │     entrenar → evaluar → desplegar → avisar
                                                    │   EventBridge diario → reporte (Gemini) → SNS
                                                    │   Cognito + S3 (dashboard) → API Gateway → Lambda API
```

| Capa | Dónde corre | Qué hace |
|---|---|---|
| Borde | ESP32 (`firmware/esp32_hivemq`) | Lee sensores cada 2 s, publica con la marca `lat` y obedece las órdenes |
| Fog | Laptop (`fog_local/`, `fog/fog_service/`, `fog/puente/`) | Broker, limpieza, reglas, alertas, actuadores, buffer offline, SVM de tráfico, comparación fog vs. nube |
| Nube | AWS (`cloud/template.yaml`) | Guarda, avisa, consulta, reporta y reentrena el SVM |

**Funciones Lambda:**

| Nombre | Qué hace |
|---|---|
| `fogguard-procesa-lecturas` | Lee los eventos de S3 desde SQS y guarda en DynamoDB |
| `fogguard-api` | API del dashboard y el botón "Simular tráfico anómalo" |
| `fogguard-reporte-diario` | Reporte diario por SNS, redactado por Gemini (o una plantilla) |
| `fogguard-decision-nube` | Decide los actuadores en la nube con la misma regla que el fog, para comparar latencias |
| `fogguard-mlops-entrenar` | Entrena el SVM con las ventanas de tráfico reales de S3 |
| `fogguard-mlops-evaluar` | Precisión, recall, F1 y matriz de confusión del candidato y del actual |
| `fogguard-mlops-desplegar` | Copia el candidato a `models/svm/actual.json` y lo manda al fog por Device Shadow |
| `fogguard-mlops-avisar` | Avisa por SNS si se desplegó o por qué se descartó |

`fogguard-ingesta-iot` solo se crea si `LabRole` no deja a IoT Core escribir en S3/SNS
(`MODO_REGLAS_IOT=lambda`).

Más detalle: [docs/INFORME_ARQUITECTURA.md](docs/INFORME_ARQUITECTURA.md) (componente por
componente), [docs/decisiones.md](docs/decisiones.md) (decisiones y pendientes) y
[docs/demo.md](docs/demo.md) (guion de la demo).

## Índice

1. [Requisitos](#1-requisitos)
2. [Armar el circuito y probar el hardware](#2-armar-el-circuito-y-probar-el-hardware)
3. [Desplegar la nube desde CloudShell](#3-desplegar-la-nube-desde-cloudshell)
4. [Preparar la laptop (nodo fog)](#4-preparar-la-laptop-nodo-fog)
5. [Cargar el firmware del ESP32](#5-cargar-el-firmware-del-esp32)
6. [Entrar al dashboard](#6-entrar-al-dashboard)
7. [Reentreno del SVM](#7-reentreno-del-svm)
8. [Plan B: el fog en EC2](#8-plan-b-el-fog-en-ec2)
9. [Costos y limpieza](#9-costos-y-limpieza)
10. [Solución de problemas](#10-solución-de-problemas)
11. [Referencia](#11-referencia)

---

## 1. Requisitos

- **Hardware:** lista y cableado en [docs/cableado.md](docs/cableado.md).
- **Arduino IDE 2** con la placa **esp32 by Espressif Systems** ("ESP32 Dev Module") y las
  librerías **DHT sensor library** (Adafruit) + **Adafruit Unified Sensor**, **LiquidCrystal I2C**
  (Frank de Brabander), **PubSubClient** (Nick O'Leary) y **ArduinoJson** 7.x.
- **Laptop con Windows** y **Python 3.12** ([python.org](https://www.python.org/downloads/),
  marca "Add python.exe to PATH" al instalar).
- **AWS Academy Learner Lab** (región `us-east-1`). En la laptop **no** van credenciales de AWS
  (caducan cada 4 h): la laptop habla con AWS solo con su certificado de IoT.
- Opcional: una **API key de Google Gemini** para el reporte diario
  ([Google AI Studio](https://aistudio.google.com/apikey)). Sin key se usa una plantilla.

## 2. Armar el circuito y probar el hardware

1. Arma el circuito según [docs/cableado.md](docs/cableado.md). Los pines son fijos.
2. Abre `firmware/prueba_hardware/prueba_hardware.ino`, elige **ESP32 Dev Module** y el puerto
   COM, y pulsa **Subir** (si no sube, mantén **BOOT** cuando aparezca `Connecting...`).
3. En el **Monitor Serie** (115200 baudios) revisa la dirección del LCD, los 2 DHT22 cada 2 s
   (`nan` = cable suelto), el sensor de llama, los LEDs y el pitido inicial.

## 3. Desplegar la nube desde CloudShell

1. **En tu PC**, dentro de `fogguard`, arma el zip (sin secretos y con finales de línea Linux):

   ```bash
   python scripts/empaquetar.py      # crea ../fogguard.zip
   ```

2. En AWS Academy: **Start Lab**, espera el círculo **verde** y pulsa **AWS**. Región
   **N. Virginia (us-east-1)**. Abre **CloudShell** (ícono `>_`).
3. En CloudShell: **Actions → Upload file** → `fogguard.zip`, y luego:

   ```bash
   unzip -o fogguard.zip
   cd fogguard
   ./deploy.sh tu-correo@ejemplo.com
   ```

4. La primera vez te pide la **API key de Gemini** (no se ve al escribir; vacía = plantilla). Se
   guarda solo en SSM (`/fogguard/gemini_api_key`, SecureString); nunca en archivos, el zip ni la
   plantilla. Para cambiarla: `CAMBIAR_GEMINI=1 ./deploy.sh tu-correo@ejemplo.com`.
5. Confirma el correo **"AWS Notification - Subscription Confirmation"** (pulsa *Confirm
   subscription*). Sin eso no llegan alertas ni reportes.
6. Descarga el paquete de la laptop: **Actions → Download file** con la ruta que muestra el
   resumen, por ejemplo `/home/cloudshell-user/fogguard/fogguard_fog_local.zip`.

`deploy.sh` es idempotente: vuelve a ejecutarlo cuando cambies el código. Pasos principales:

| Paso | Qué hace |
|---|---|
| 1 | API key de Gemini en SSM (solo si falta) |
| 2-3 | Bucket de artefactos, capa de scikit-learn y stack `fogguard` (CloudFormation). Si Learner Lab niega una función opcional (CloudFront, X-Ray, Budget, capa, monitor), reintenta sin ella |
| 4 | Lee las salidas del stack |
| 5 | Certificados TLS de Mosquitto (solo si existen las EC2 del plan B) |
| 6 | Things y certificados X.509 de AWS IoT (`fog-a`, `fog-b`) y `fogguard_fog_local.zip` para la laptop |
| 7 | Sube el código al bucket de configuración y **deja las EC2 detenidas** (o las arranca con `PLAN_B=1`) |
| 8 | Modelos iniciales: SVM `models/svm/v0.json` (sintético) y Device Shadow |
| 9 | Dashboard en el bucket web público (`config.js` incluido) |
| 10 | `config.h` del firmware del plan B (solo con EC2) |
| 11 | Tu usuario de Cognito (llega una contraseña temporal por correo) |
| 12 | Verifica el mapeo SQS y muestra el resumen con los próximos pasos |

**Variables de `deploy.sh`:**

| Variable | Por defecto | Qué hace |
|---|---|---|
| `FRECUENCIA_REENTRENO` | `rate(1 hour)` | Cada cuánto reentrena el SVM (en producción, por ejemplo `rate(7 days)`) |
| `MIN_VENTANAS` | `360` | Ventanas reales de 5 s necesarias para entrenar (360 = **30 min** de fog encendido) |
| `PLAN_B` | `0` | `1` arranca las EC2 del plan B; `0` las deja detenidas |
| `CREAR_EC2` | `true` | `false` **elimina** las EC2 y sus IP (los things y certificados se mantienen) |
| `MODO_REGLAS_IOT` | `auto` | `directo`, `lambda` o `auto` |
| `USAR_CLOUDFRONT`, `XRAY`, `CREAR_BUDGET` | `false`, `auto`, `false` | Funciones opcionales |
| `CAPA_SKLEARN`, `MONITOR_CW`, `LATENCIA_SNS` | `true` | Si Learner Lab las niega, se reintenta sin ellas |
| `GEMINI_MODELO` | `gemini-3.8-flash` | Modelo que redacta el reporte |
| `STACK`, `AWS_REGION` | `fogguard`, `us-east-1` | Stack y región |

Si el stack queda en `ROLLBACK_COMPLETE`, la siguiente ejecución borra **solo ese stack** y lo
vuelve a crear; en otros estados de error no borra nada.

> **Guarda `secretos/`** (claves y certificados). `deploy.sh` deja un respaldo privado en
> `s3://fogguard-config-<cuenta>/respaldo-secretos/`. Al subir un zip nuevo, descomprímelo
> **encima** (`unzip -o`).

## 4. Preparar la laptop (nodo fog)

1. Copia la carpeta `fogguard` a la laptop (o usa la misma de tu PC).
2. Descomprime `fogguard_fog_local.zip` **dentro de `fog_local\`**. Debe quedar:

   ```
   fogguard\fog_local\config\fog_local.json
   fogguard\fog_local\config\cert.pem
   fogguard\fog_local\config\private.key
   fogguard\fog_local\config\AmazonRootCA1.pem
   ```

3. Conecta la laptop a la **misma WiFi** que usará el ESP32 (el hotspot del celular sirve) y
   marca esa red como **privada** (Configuración → Red e Internet → la red → *Red privada*).
4. Permite el puerto MQTT en el Firewall (una sola vez, en PowerShell **como administrador**):

   ```powershell
   netsh advfirewall firewall add rule name="FogGuard MQTT" dir=in action=allow protocol=TCP localport=1883 profile=private
   ```

5. Doble clic en **`iniciar_fog.bat`**. La primera vez crea `fog_local\venv` e instala las
   dependencias (1-2 min). Luego muestra:

   ```
   Broker MQTT:  192.168.x.x:1883  → en el firmware: BROKER_LOCAL = "192.168.x.x"
   Página local: http://localhost:8080
   AWS IoT Core: xxxxxxxx-ats.iot.us-east-1.amazonaws.com
   ```

   Anota la IP. Si no aparece, `ipconfig` → "Dirección IPv4" del adaptador WiFi.

Opciones: `iniciar_fog.bat --sin-nube` (sin AWS), `--hivemq` (ESP32 por broker.hivemq.com),
`--puerto-mqtt` y `--puerto-http`. Sin `fog_local\config\` el fog arranca igual, sin nube.

## 5. Cargar el firmware del ESP32

1. Abre `firmware/esp32_hivemq/esp32_hivemq.ino` en el Arduino IDE.
2. Cambia solo estas líneas al inicio:

   ```cpp
   const char* WIFI_SSID = "TU_WIFI";          // nombre de la WiFi (la misma de la laptop)
   const char* WIFI_PASS = "TU_CLAVE";         // su contraseña
   const bool MODO_REMOTO = false;             // false = fog local en la laptop
   const char* BROKER_LOCAL = "192.168.x.x";   // la IP que mostró iniciar_fog.bat
   ```

3. Placa **ESP32 Dev Module**, puerto COM, **Subir**.
4. En el Monitor Serie (115200) debe salir `conectando a mqtt 192.168.x.x...` y luego las
   lecturas. En la ventana de `iniciar_fog.bat` aparecen las lecturas y los comandos.

No subas el `.ino` con tu WiFi real a ningún repositorio.

## 6. Entrar al dashboard

Abre la **URL del dashboard** del resumen de `deploy.sh` (termina en `index.html`), entra con tu
correo y la contraseña temporal, y define una nueva. Tiene 6 bloques:

1. **Estado:** fog local, ESP32 y nube.
2. **Sectores:** temperatura, humedad, llama y actuadores de valle y altura.
3. **Fog vs. nube:** latencia de la decisión en el fog local frente a la Lambda
   `fogguard-decision-nube`, con el tiempo de cada salto.
4. **Seguridad de la red:** veredicto del SVM, versión del modelo y el único botón,
   **"Simular tráfico anómalo"** (en ~45 s muestra si lo detectó, con precisión y recall).
5. **Alertas** recientes.
6. **Historial** de temperatura y humedad.

"Detalles técnicos" (plegado) tiene los reentrenos, métricas de CloudWatch y alarmas.

## 7. Reentreno del SVM

- Cada `FRECUENCIA_REENTRENO` (1 h por defecto) Step Functions ejecuta
  `entrenar → ¿hay datos? → evaluar → ¿es mejor? → desplegar → avisar`.
- Hacen falta **360 ventanas reales (30 min con el fog encendido)**. Si faltan, la ejecución
  termina bien con "faltan datos: n de 360" y el fog sigue con su modelo.
- Mientras tanto el fog usa el **v0 sintético** (`fog/fog_service/modelo_svm_v0.json`).
- El candidato se despliega solo si tiene mejor F1 (o el mismo F1 con menos falsos positivos).
  Llega un correo SNS en cada despliegue o error.
- A mano: consola de **Step Functions** → `fogguard-mlops` → **Start execution** → `{}`.
- Las ventanas simuladas (botón) no se usan para entrenar.

El reporte diario se puede invocar a mano:

```bash
aws lambda invoke --function-name fogguard-reporte-diario /dev/stdout
```

## 8. Plan B: el fog en EC2

Las EC2 (`fog-a`, `fog-b` y la pasarela) quedan **detenidas** por defecto. Úsalas si la laptop
falla:

```bash
PLAN_B=1 ./deploy.sh tu-correo@ejemplo.com    # arranca las EC2 con el código actual
```

Luego en el firmware pon `MODO_REMOTO = true` (el ESP32 publica en HiveMQ y la pasarela de EC2
lo lleva a los fog). Para volver: `./deploy.sh tu-correo@ejemplo.com` (las detiene).

Si la red del lugar aísla los equipos pero la laptop funciona: `MODO_REMOTO = true` y
`iniciar_fog.bat --hivemq` (la laptop trae los datos desde HiveMQ).

Para **eliminar** las EC2 (las IP elásticas dejan de cobrar; things y certificados se
mantienen): `CREAR_EC2=false ./deploy.sh tu-correo@ejemplo.com`.

## 9. Costos y limpieza

| Recurso | Costo aproximado |
|---|---|
| EC2 detenidas | Solo discos e IP elásticas: ~US$0.014/h |
| Sin EC2 (`CREAR_EC2=false`) | 0 |
| IoT Core, Lambda, S3, DynamoDB, SQS, SNS, Step Functions, CloudWatch | centavos al mes |
| Gemini (nivel gratuito) | 0 |

El reentreno cada hora son 24 ejecuciones de Step Functions al día: unos centavos al mes.

Al terminar el curso, en CloudShell: `cd ~/fogguard && scripts/limpiar.sh` (pide escribir
`BORRAR`; borra certificados de IoT, buckets, stack, registros, el parámetro de Gemini y los
archivos generados).

## 10. Solución de problemas

| Síntoma | Causa probable y solución |
|---|---|
| El ESP32 no conecta (`conectando a mqtt` en bucle) | IP mal escrita en `BROKER_LOCAL`, la laptop en otra red, red marcada como pública o falta la regla del Firewall (paso 4). Algunas redes aíslan los equipos: usa el hotspot del celular |
| `iniciar_fog.bat`: "No se encontró Python 3.12" | Instala Python 3.12 desde python.org con "Add to PATH" |
| `AWS IoT Core: deshabilitado` | Falta `fog_local\config\fog_local.json`: descomprime `fogguard_fog_local.zip` dentro de `fog_local\` |
| Bloque 1: "Fog local" sin reportar | Sin internet en la laptop o certificado incorrecto: vuelve a ejecutar `deploy.sh` y descarga el zip nuevo |
| El botón dice "¿está encendida la laptop?" | El fog no respondió: revisa la ventana de `iniciar_fog.bat` |
| Bloque 4 sigue con "v0" | Aún no hay 30 min de tráfico real o el candidato no fue mejor (ver "Detalles técnicos") |
| LCD encendido sin texto | Gira el potenciómetro de contraste del módulo I2C |
| El buzzer no para | Invierte el nivel activo del buzzer en el firmware |
| `deploy.sh`: `ExpiredToken` | La sesión de Learner Lab expiró: Start Lab y CloudShell nueva |
| `$'\r': command not found` | Arma el zip con `python scripts/empaquetar.py` |
| Dashboard 403 `AccessDenied` | Falta `index.html` en la URL, o la cuenta bloquea buckets públicos (`deploy.sh` muestra el comando) |
| Cognito `redirect_mismatch` | Usa exactamente la URL del resumen de `deploy.sh` |
| Reporte "Redactado por: plantilla" | `aws logs tail /aws/lambda/fogguard-reporte-diario --since 1h \| grep REPORTE`. Sin key: `CAMBIAR_GEMINI=1`; 429: cuota, se recupera sola |
| "Métricas de CloudWatch no disponibles" | `LabRole` no permite `GetMetricData`; el resto funciona |
| El ESP32 recibe comandos repetidos | Hay dos fog respondiendo (laptop y plan B, o dos `iniciar_fog.bat`): deja uno |

## 11. Referencia

### Estructura del repositorio

```
fogguard/
├── README.md, deploy.sh, iniciar_fog.bat
├── docs/                 cableado.md, decisiones.md, demo.md, INFORME_ARQUITECTURA.md
├── firmware/
│   ├── prueba_hardware/  sketch sin red para probar cada componente
│   ├── esp32_hivemq/     firmware del ESP32 (fog local o HiveMQ)
│   └── fogguard_esp32/   firmware TLS del plan B (deploy.sh genera config.h)
├── fog_local/            iniciar.py (arranca todo en la laptop), plugin_trafico.py, requirements.txt
├── fog/
│   ├── fog_service/      fog.py, ml.py, trafico.py, svm_trafico.py, comparacion.py, ordenes.py,
│   │                     buffer.py, metricas.py, modelo_inicial.json, modelo_svm_v0.json, tests/
│   ├── puente/           puente_hivemq.py: decide los actuadores del ESP32
│   ├── arrancar.sh, docker-compose*.yml, mosquitto/, simulador/   plan B en EC2
├── cloud/
│   ├── template.yaml     CloudFormation (sin recursos IAM: todo usa LabRole)
│   ├── lambdas/          api, procesa_lecturas, reporte_diario, decision_nube, mlops_*, ingesta_iot
│   ├── capa_sklearn/     capa de scikit-learn para el entrenamiento
│   ├── dashboard/        index.html, app.js
│   └── tests/
└── scripts/              empaquetar.py, limpiar.sh, simular_trafico_anomalo.py, generar_svm_v0.py,
                          crear_things_iot.sh, generar_certs_mqtt.sh, probar_local.sh, ...
```

### Pruebas

```bash
pip install -r fog_local/requirements.txt pytest
python -m pytest fog cloud/tests
```

Cubren la limpieza y las reglas del fog, el buffer, las métricas, el SVM de tráfico (features,
v0, detección de la simulación), la decisión de actuadores (fog y Lambda dan lo mismo), las
Lambdas con AWS simulado (MLOps, API, reporte, procesa-lecturas) y la plantilla.

Prueba del fog sin hardware ni AWS: `iniciar_fog.bat --sin-nube` y, en otra terminal,
`python scripts/simular_trafico_anomalo.py`.

### API HTTP del fog local (`http://localhost:8080`)

| Método y ruta | Qué hace |
|---|---|
| `GET /` | Página de estado local |
| `GET /health` | Estado del nodo: nube, cola del buffer, modelos, SVM, última simulación, comparación fog vs. nube |
| `POST /trafico` | Genera ~30 s de tráfico anómalo simulado y lo evalúa con el SVM |
| `POST /corte?activo=1\|0` | Simula la caída del enlace con AWS (buffer offline) |

### API del dashboard (Cognito, `Authorization: Bearer <id_token>`)

| Ruta | Respuesta |
|---|---|
| `GET /estado` | Último estado de sectores, fog, ESP32, SVM, comparación y alarmas |
| `GET /metricas` | CloudWatch de la última hora |
| `GET /demo` | Últimas simulaciones y reentrenos |
| `POST /demo/trafico` | Pide al fog la simulación de tráfico anómalo (espera mínima 45 s) |
| `GET /zonas/{zona}/ultimas`, `GET /eventos`, `GET /historico` | Historial de resúmenes y eventos |
