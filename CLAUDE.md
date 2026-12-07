# Plan de acción: FogGuard (fog + serverless + cloud en AWS)

> **Instrucciones para Claude Code:** este documento es la especificación completa del proyecto. Impleméntalo por fases, en el orden indicado. Al terminar cada fase, cumple sus **criterios de aceptación** antes de pasar a la siguiente. Todo el código, los comentarios, los logs y la documentación van **en español**. Si algo de este plan choca con una restricción real de AWS Academy Learner Lab, adapta la solución, documenta el cambio en `docs/decisiones.md` y continúa.

---

## 1. Contexto

Sistema de monitoreo ambiental con alerta temprana de **fuego, calor anómalo y helada** en dos zonas ("valle" y "altura"). Tiene tres capas:

1. **Borde (IoT):** un ESP32 real con sensores, más estaciones simuladas en EC2.
2. **Fog computing:** 2 nodos en EC2 (uno por zona de disponibilidad) que **deciden en el borde**: limpian los datos, detectan anomalías con ML, disparan alertas locales en milisegundos, guardan en un buffer offline (store & forward) y se respaldan entre sí (failover).
3. **Serverless (AWS):** guarda, avisa, consulta, reporta y aprende (MLOps), con pago por uso.

### Diagrama (resumen textual)

```
ESP32 / simuladores ──MQTT TLS 8883──► Nodo fog A (AZ a) ◄─respaldo mutuo─► Nodo fog B (AZ b)
                                        │ Mosquitto → Limpieza+ML → Motor de alertas → Buffer offline
   Panel/sirena local ◄── alerta local (ms) ┘                                       │
                                                                                    ▼ (MQTT con certificados X.509)
                                                                              AWS IoT Core (+ Device Shadow)
  GUARDA:   IoT rule → S3 (resúmenes + eventos) → evento S3 → SQS (+DLQ) → Lambda procesa → DynamoDB
  AVISA:    IoT rule (alerta crítica) → SNS → correo/SMS
  CONSULTA: Usuario (Cognito) → Dashboard (S3+CloudFront) → API Gateway → Lambda API → DynamoDB / Athena (Glue)
  REPORTA:  EventBridge diario → Lambda reporte → Bedrock (redacta) → SNS
  APRENDE:  EventBridge semanal → Step Functions [entrenar → evaluar → canary en 1 fog → todos] → S3 models/ (versionado)
  VIGILA:   CloudWatch + X-Ray, AWS Budgets
```

### Decisiones ya tomadas

- **Cuenta:** AWS Academy **Learner Lab**, región `us-east-1`.
- **Nodos fog:** **2 instancias EC2** (fog-a en `us-east-1a`, fog-b en `us-east-1b`) más **1 EC2 simuladora** (SG iot), todas con Docker.
- El ESP32 se conecta por internet a la **Elastic IP** del nodo fog, puerto **8883 con TLS**.

---

## 2. Restricciones de AWS Academy Learner Lab (obligatorias)

- **No se pueden crear roles IAM.** Todo servicio que necesite rol usa el rol existente:
  `arn:aws:iam::${AWS::AccountId}:role/LabRole`. Las EC2 usan el perfil de instancia **`LabInstanceProfile`**.
  La plantilla **no** debe tener recursos `AWS::IAM::*`, así que no hace falta `CAPABILITY_IAM`.
- Las sesiones duran unas 4 h. Al terminar, las EC2 **se detienen** y vuelven a arrancar con la siguiente sesión. Por eso:
  - se usan **Elastic IPs** para que la IP del fog no cambie;
  - un servicio **systemd** levanta los contenedores en cada arranque.
- Las credenciales de la CLI cambian en cada sesión. Para desplegar se usa **CloudShell**, o la CLI local con las credenciales de "AWS Details".
- Key pair disponible: `vockey`.
- **Servicios dudosos en Learner Lab** (deben fallar con elegancia, nunca romper el despliegue):
  - **Bedrock:** si falla la llamada, el reporte se arma con una plantilla de texto.
  - **AWS Budgets:** se crea solo si el parámetro `CrearBudget=true` (por defecto `false`).
  - **Reglas IoT con `LabRole`:** si `iot.amazonaws.com` no puede asumir `LabRole`, documenta la alternativa (acción Lambda en lugar de S3/SNS directo) en `docs/decisiones.md`.
- Presupuesto bajo: instancias `t3.micro` y nada de NAT Gateway (subredes públicas).

---

## 3. Hardware (ya comprado)

| # | Material | Cant. |
|---|---|---|
| 1 | ESP32 DevKit V1, 30 pines (WROOM-32) | 1 |
| 2 | Cable USB de datos | 1 |
| 3 | Módulo DHT22 (3 pines con placa) | 2 |
| 4 | Módulo sensor de llama IR de 4 pines (VCC, GND, DO, AO) | 1 |
| 5 | LCD 1602 con módulo I2C | 1 |
| 6 | Conversor de nivel lógico bidireccional de 4 canales | 1 |
| 7 | Módulo buzzer activo (3 pines) | 2 (1 de repuesto) |
| 8 | Condensador electrolítico 470 µF 16 V | 2 |
| 9 | LED rojo 5 mm | 2 (1 de repuesto) |
| 10 | LED verde 5 mm | 2 (1 de repuesto) |
| 11 | Resistencias de 220 Ω | 6 |
| 12 | Resistencias de 10 kΩ (pull-up, solo si un DHT22 viene sin placa) | 2 |
| 13–14 | Cables Dupont M-H y M-M | — |
| — | Protoboard, destornillador pequeño, cargador de 2 A | — |

### Pines (fijos, no cambiarlos)

| Componente | Pin ESP32 | Alimentación | Zona lógica |
|---|---|---|---|
| DHT22 #1 | GPIO 4 | 3V3 | **valle** |
| DHT22 #2 | GPIO 16 | 3V3 | **altura** |
| Sensor de llama (DO) | GPIO 33 | 3V3 | **valle** (configurable con `ZONA_LLAMA`) |
| LCD SDA / SCL (vía conversor) | GPIO 21 / GPIO 22 | LCD a 5 V (VIN) | — |
| LED verde (+220 Ω) | GPIO 25 | — | — |
| LED rojo (+220 Ω) | GPIO 26 | — | — |
| Buzzer (I/O) | GPIO 32 | **3V3** | — |

### Notas de cableado (escribirlas en `docs/cableado.md`)

- **Conversor de nivel:** LV = 3V3, HV = 5V (VIN), GND común. LV1↔GPIO21 y HV1↔SDA del LCD; LV2↔GPIO22 y HV2↔SCL del LCD.
- **Condensadores de 470 µF:** uno entre 5V y GND y otro entre 3V3 y GND, en los rieles de la protoboard. Respetar la polaridad (franja = GND). Absorben los picos de consumo del WiFi.
- **Buzzer a 3V3:** muchos módulos se activan en BAJO (`BUZZER_ACTIVO_BAJO`). Si se alimentan a 5 V con lógica de 3,3 V, pueden quedarse sonando.
- **Sensor de llama:** DO suele ser activo en BAJO (`LLAMA_ACTIVA_BAJO`). La sensibilidad se ajusta con el potenciómetro (destornillador).
- **LCD:** detectar la dirección I2C automáticamente (0x27 o 0x3F).

---

## 4. Contratos (respetarlos en todos los componentes)

### 4.1 Tópicos MQTT locales (Mosquitto en cada fog)

| Tópico | Quién publica | Quién se suscribe | Payload |
|---|---|---|---|
| `fogguard/lecturas/{zona}` | estaciones | fog | `{"estacion":"esp32-01","zona":"valle","temp":23.4,"hum":65.0,"llama":0,"seq":12,"rssi":-60,"ts":1764866400}` (`ts` es opcional, epoch en segundos) |
| `fogguard/estado/{estacion}` | estaciones (LWT retenido) | fog | `"online"` / `"offline"` |
| `fogguard/cmd/{estacion}` | fog | estación | `{"intervalo_ms":2000}`: **muestreo adaptativo** (2000 ms con anomalía, 10000 ms normal; rango permitido 2000–60000) |
| `fogguard/alertas/local/{zona}` | fog | estaciones/panel | `{"zona","nivel":"critica\|advertencia\|ok","tipo","mensaje","nodo","ts"}` |
| `fogguard/sim/escenario` | operador | simulador | `{"zona":"altura","tipo":"helada\|calor\|fuego\|normal","duracion_s":120}` |

**Mosquitto:**
- `allow_anonymous false`, archivo de contraseñas y ACL.
- Listener interno en 1883 (solo en la red de Docker, sin publicar en el host).
- Listener **8883 TLS** publicado en el host.
- Usuarios:
  - `fog`: readwrite `fogguard/#`.
  - `estacion`: write `fogguard/lecturas/#` y `fogguard/estado/#`; read `fogguard/cmd/#` y `fogguard/alertas/local/#`; readwrite `fogguard/sim/#`.

### 4.2 Tópicos hacia AWS IoT Core (fog → nube)

| Tópico | Payload |
|---|---|
| `fogguard/{nodo}/resumen` | Cada 30 s por zona: `{"nodo":"fog-a","zona":"valle","ts":"2026-12-04T17:00:00Z","n":15,"temp_avg","temp_min","temp_max","hum_avg","hum_min","hum_max","llama_max":0,"estaciones":"esp32-01,sim-valle-1","peer_ok":true,"modelo_version":"v0"}` |
| `fogguard/{nodo}/eventos` | Por alerta: `{"nodo","zona","ts","tipo","nivel","mensaje","valor","estacion","modelo_version"}` |
| `$aws/things/{fog-a\|fog-b}/shadow/...` | Device Shadow: `desired.modelo = {"key":"models/v20261204.json","version":"20261204..."}`. El fog descarga el modelo, lo carga y reporta `reported.modelo`. |

**Valores de `tipo`:** `fuego`, `temp_critica`, `calor_rapido`, `anomalia_temp`, `anomalia_hum`, `helada`.
**Niveles:** `critica` o `advertencia`.

### 4.3 Formato del modelo ML (`models/*.json`)

```json
{
  "version": "v0",
  "umbral_z": 3.0,
  "temp_critica": 50.0,
  "subida_rapida_c": 5.0,
  "ventana_subida_s": 60,
  "helada": {"temp_max": 2.0, "hum_min": 80.0, "temp_critica": 0.0},
  "zonas": {
    "valle":  {"temp": {"media": 20.0, "std": 5.0}, "hum": {"media": 60.0, "std": 15.0}},
    "altura": {"temp": {"media": 14.0, "std": 5.0}, "hum": {"media": 70.0, "std": 15.0}}
  }
}
```

### 4.4 Reglas de detección en el fog

| Condición | Resultado |
|---|---|
| `llama == 1` | **critica** `fuego` |
| `temp >= temp_critica` | **critica** `temp_critica` |
| `temp − mín(temp en los últimos ventana_subida_s) >= subida_rapida_c` | advertencia `calor_rapido` (esta es la demo con la secadora) |
| `\|z\| > umbral_z` usando la media/std de la zona (std mínima 0,5) | advertencia `anomalia_temp` / `anomalia_hum` |
| `temp <= helada.temp_max` y `hum >= helada.hum_min` | advertencia `helada` (si `temp <= helada.temp_critica`, pasa a **critica**) |

**Limpieza:**
- descartar `NaN` y valores fuera de rango (temp −40..80, hum 0..100);
- descartar saltos de más de 25 °C en menos de 5 s respecto a la lectura anterior de la misma estación y zona (ruido del sensor);
- normalizar `llama` a 0/1.

**Motor de alertas:**
- antirrebote de 30 s por `(zona, tipo)`;
- publica **primero** la alerta local (milisegundos) y después encola el evento hacia la nube;
- si una zona pasa 60 s sin alertas, publica `nivel:"ok"`.

### 4.5 Diseño de DynamoDB (`fogguard-historial`, `pk`/`sk` de tipo string, TTL en `expira` a 30 días)

| Item | pk | sk |
|---|---|---|
| Resumen | `RES#{zona}` | `ts` |
| Último por zona | `ULTIMO` | `{zona}` |
| Evento | `EVT` y también `EVT#{zona}` | `{ts}#{zona}#{tipo}` |

---

## 5. Estructura del repositorio

```
fogguard/
├── README.md                     # guía paso a paso (en español)
├── docs/
│   ├── cableado.md
│   ├── decisiones.md             # cambios respecto a este plan
│   └── demo.md                   # guion de la demostración
├── firmware/
│   ├── prueba_hardware/prueba_hardware.ino   # sin red: prueba cada componente
│   └── fogguard_esp32/
│       ├── fogguard_esp32.ino
│       └── config.h.example      # deploy.sh genera config.h (ignorado en git)
├── fog/
│   ├── arrancar.sh               # se ejecuta en cada arranque de la EC2 (systemd)
│   ├── docker-compose.yml        # rol fog: mosquitto + fog_service
│   ├── docker-compose.sim.yml    # rol simulador
│   ├── mosquitto/{mosquitto.conf, acl}
│   ├── fog_service/{Dockerfile, requirements.txt, fog.py, ml.py, buffer.py, modelo_inicial.json}
│   ├── fog_service/tests/test_ml.py
│   └── simulador/{Dockerfile, simulador.py}
├── cloud/
│   ├── template.yaml             # CloudFormation (con rutas locales para `aws cloudformation package`)
│   ├── lambdas/{procesa_lecturas, api, reporte_diario, mlops}/app.py
│   └── dashboard/{index.html, app.js, config.js.example}
├── scripts/
│   ├── generar_certs_mqtt.sh     # CA propia + cert de servidor por nodo (CN y SAN = Elastic IP)
│   ├── crear_things_iot.sh       # certificados X.509 de AWS IoT para fog-a y fog-b
│   ├── probar_local.sh           # levanta mosquitto + fog + simulador en local, sin AWS
│   └── limpiar.sh                # borra el stack y vacía los buckets
├── deploy.sh                     # despliegue de un solo comando
└── .gitignore                    # secretos/, config.h, packaged.yaml
```

---

## 6. Fases de implementación

### Fase 0: Esqueleto del repo
- Crea la estructura, `.gitignore`, `README.md` con un índice y `docs/decisiones.md`.
- **Aceptación:** existe el árbol de carpetas y git está inicializado.

### Fase 1: Firmware de prueba de hardware (sin red)
`firmware/prueba_hardware/prueba_hardware.ino`:
- escanea I2C y muestra la dirección del LCD;
- lee los 2 DHT22 cada 2 s;
- lee el sensor de llama;
- hace parpadear los LEDs y suena el buzzer 200 ms al iniciar;
- imprime todo por Serial a 115200 baudios y en el LCD.

Librerías (documentar en el README): Adafruit DHT sensor library + Adafruit Unified Sensor, LiquidCrystal_I2C (Frank de Brabander), PubSubClient (Nick O'Leary), ArduinoJson v7. Placa: "ESP32 Dev Module".

- **Aceptación:** compila con `arduino-cli compile --fqbn esp32:esp32:esp32` (si se puede instalar el core). Si no, revisa la sintaxis a mano y deja las instrucciones para el IDE.

### Fase 2: Firmware final del ESP32
`fogguard_esp32.ino` + `config.h.example` (WIFI_SSID, WIFI_PASS, FOG_A_HOST, FOG_B_HOST, MQTT_PORT=8883, MQTT_USER, MQTT_PASS, STATION_ID, ZONA_LLAMA, BUZZER_ACTIVO_BAJO, LLAMA_ACTIVA_BAJO y el CA en PROGMEM).

- WiFi + `WiFiClientSecure.setCACert(CA)` + PubSubClient (buffer de 512).
- LWT retenido `fogguard/estado/{id}` = `offline`.
- NTP opcional, sin bloquear.
- **Failover:** el broker preferido es fog A. Tras 2 intentos fallidos seguidos, cambia al otro broker. Los reintentos son cada 5 s sin bloquear la lectura del sensor de llama.
- Publica DHT1 como zona `valle` y DHT2 como `altura` cada `intervalo_ms` (por defecto 10000, mínimo 2000 por el DHT22). El sensor de llama se lee en cada `loop()`: **si cambia de estado, publica de inmediato**.
- Se suscribe a `fogguard/cmd/{id}` y a `fogguard/alertas/local/#`.
- **Panel local:**
  - `ok`: LED verde fijo.
  - `advertencia`: LED rojo parpadeando y un pitido corto cada 2 s.
  - `critica`: LED rojo fijo y buzzer intermitente de 200 ms.
  - Las alertas expiran a los 35 s si no se reciben más, o al llegar `ok`.
- **LCD:**
  - Línea 1: `V23.4 65% fA` (zona valle, humedad y broker activo, `fA` o `fB`).
  - Línea 2: `A22.1 60%`, alternando cada 2 s con el mensaje de alerta si hay una activa.
- **Modo autónomo:** si hay llama y **no** hay conexión MQTT, activa la alarma crítica localmente y muestra `FUEGO sin red`.
- **Aceptación:** compila; el código no usa `delay()` largos dentro de `loop()`.

### Fase 3: Servicio fog (Python 3.12, paho-mqtt 2.x, boto3)
- **`ml.py`:** funciones puras `limpiar()`, `evaluar(lectura, historial, modelo)` y `tasa_anomalias(filas, modelo)`. Las comparte con la Lambda de MLOps (copiar el archivo está bien).
- **`buffer.py`:** cola SQLite (`/data/buffer.db`) segura entre hilos, con prioridad (los eventos críticos salen primero).
- **`fog.py`:**
  - Cliente local: se conecta a `mosquitto:1883` como `fog`.
  - Cliente AWS: se conecta al endpoint ATS con certificados (`/certs/aws/`), con `client_id` = nombre del thing y reconexión automática.
  - Hilo emisor: vacía el buffer con QoS 1 (`wait_for_publish`) y solo borra lo que se publicó con éxito.
  - Hilo de resumen: cada 30 s agrega por zona y encola el resumen.
  - Muestreo adaptativo por estación.
  - **Device Shadow:** al conectar pide el shadow (`get`) y escucha `update/delta`. Descarga el modelo de `MODELS_BUCKET` (credenciales de la instancia por IMDS), lo guarda en `/data/modelo.json` y reporta la versión. Si no hay modelo, usa `modelo_inicial.json`.
  - **Respaldo mutuo:** consulta `http://PEER_IP:8080/health` cada 10 s e incluye `peer_ok` en el resumen.
  - **Servidor HTTP en :8080:**
    - `GET /health` → `{nodo, ok, aws_conectado, cola, modelo_version, peer_ok}`.
    - `POST /corte?activo=1|0` → simula la caída del enlace con la nube (desconecta el cliente AWS y pausa la reconexión) para demostrar el buffer offline.
  - Logs claros en español: `[ALERTA LOCAL]`, `[BUFFER]`, `[NUBE]`, `[MODELO]`.
- **`tests/test_ml.py`:** pytest para fuego, calor rápido, helada, z-score, limpieza y antirrebote.
- **Aceptación:** pasan los tests y `scripts/probar_local.sh` (docker compose local sin TLS ni AWS, con `AWS_DESHABILITADO=1`) muestra alertas locales al publicar un escenario de fuego.

### Fase 4: Simulador
`simulador.py`:
- 2 estaciones: `sim-valle-1` (prefiere fog A) y `sim-altura-1` (prefiere fog B);
- ciclo diurno con ruido;
- failover entre las dos IP con TLS (CA propia, verificando la IP por SAN);
- respeta `fogguard/cmd/{id}`;
- escenarios por `fogguard/sim/escenario`.
- **Aceptación:** funciona dentro de `probar_local.sh`.

### Fase 5: Infraestructura (`cloud/template.yaml`)

**Parámetros:** `EmailAlertas`, `KeyName` (vockey), `SshCidr` (0.0.0.0/0), `LatestAmiId` (SSM de AL2023 x86_64), `TipoInstancia` (t3.micro), `EsperaCanarySeg` (120), `BedrockModelId` (amazon.nova-micro-v1:0), `CrearBudget` (false), `LimiteBudgetUSD` (20).

**Recursos:**

1. **Red:**
   - VPC `fogguard-vpc` 10.0.0.0/16, IGW y 2 subredes públicas: 10.0.1.0/24 (AZ index 0) y 10.0.2.0/24 (AZ index 1), con su tabla de rutas.
   - **SG fog:** 8883 desde 0.0.0.0/0; 22 y 8080 desde `SshCidr`; 8080 desde el propio SG.
   - **SG iot:** solo salida.
2. **Cómputo:**
   - LaunchTemplate con `LabInstanceProfile` y MetadataOptions (`HttpTokens: required`, `HttpPutResponseHopLimit: 2`, para que los contenedores lleguen al IMDS).
   - EC2 `fog-a` (IP privada fija 10.0.1.10), `fog-b` (10.0.2.10) y `simulador` (10.0.1.20).
   - **Elastic IP** para fog-a y fog-b.
   - **UserData mínimo:** instala docker y el plugin compose v2 (binario de GitHub), escribe `/opt/fogguard/nodo.env` (ROL, NODE_ID, PEER_IP, CONFIG_BUCKET, MODELS_BUCKET, AWS_REGION) y crea un servicio systemd que, en cada arranque, espera a que exista `s3://config/fog/arrancar.sh` y lo ejecuta.
3. **Buckets** (el nombre lleva `${AWS::AccountId}`):
   - `fogguard-datos-*` (lifecycle de 7 días para `athena-resultados/`; notificaciones a SQS para `resumenes/` y `eventos/`, con `DependsOn` a la QueuePolicy y la SourceArn construida como texto para evitar la dependencia circular);
   - `fogguard-modelos-*` (**versionado**);
   - `fogguard-config-*` (privado);
   - `fogguard-web-*` (privado, con OAC).
4. **IoT:**
   - `AWS::IoT::Thing` fog-a y fog-b;
   - `AWS::IoT::Policy` `fogguard-fog-policy` (connect `client/fog-*`; publish/subscribe/receive en `fogguard/*` y `$aws/things/fog-*/shadow/*`);
   - **3 TopicRules** con `LabRole`:
     - resumen → S3 en `resumenes/dt=${parse_time("yyyy-MM-dd", timestamp(), "UTC")}/${topic(2)}-${newuuid()}.json`;
     - eventos → S3 en `eventos/dt=.../`;
     - `WHERE nivel = 'critica'` → SNS (RAW).
5. **Mensajería:** SNS `fogguard-alertas` con suscripción de correo; SQS con DLQ (`maxReceiveCount` 3, visibilidad de 120 s).
6. **Datos:** DynamoDB `fogguard-historial` (on-demand, TTL); Glue DB `fogguard_db` con las tablas `resumenes` y `eventos` (JSON SerDe, **partition projection** sobre `dt`, sin crawler); WorkGroup de Athena `fogguard-wg` con salida a `s3://datos/athena-resultados/`.
7. **Lambdas** (python3.12, `Role: LabRole`, `Tracing: Active`):
   - `procesa_lecturas` (trigger SQS, `ReportBatchItemFailures`);
   - `api`;
   - `reporte_diario`;
   - `mlops` (despacha según `event.accion`).
8. **API:** HTTP API (API Gateway v2) con CORS y autorizador **JWT de Cognito** (audiencia = client id, se usa el id_token). Rutas:
   - `GET /estado`
   - `GET /zonas/{zona}/ultimas`
   - `GET /eventos`
   - `GET /historico?zona=&dias=` (Athena, consulta por hora)
   - Validar `zona` con `^[a-z0-9_-]{1,32}$` y limitar `dias` a 1..90.
9. **Auth y web:**
   - Cognito UserPool (solo el admin crea usuarios), Client (flujo implícito, scopes openid y email, callback = URL de CloudFront) y Domain `fogguard-${AccountId}`;
   - CloudFront con OAC, `CachingDisabled` y `index.html` como raíz.
10. **Orquestación:**
    - Step Functions `fogguard-mlops` (rol `LabRole`);
    - EventBridge semanal `cron(0 8 ? * SUN *)` → máquina de estados;
    - EventBridge diario `cron(0 13 * * ? *)` (8:00 en Lima) → `reporte_diario`.
11. **Vigilancia:** alarma de la DLQ (> 0 mensajes) y alarma de errores de `procesa_lecturas` hacia SNS; Budget condicional.

**Outputs:** FogAIp, FogBIp, ConfigBucket, ModelsBucket, DataBucket, WebBucket, ApiUrl, UserPoolId, ClientId, CognitoDomain, DashboardUrl, DistributionId, TopicArn, StateMachineArn.

**Aceptación:** `cfn-lint cloud/template.yaml` pasa sin errores y no hay ningún recurso `AWS::IAM::*`.

### Fase 6: Lambdas

**`procesa_lecturas`:**
- lee el evento de S3 dentro del mensaje SQS e ignora `s3:TestEvent`;
- `get_object` con `parse_float=Decimal`;
- escribe los items de la sección 4.5;
- devuelve los fallos parciales del lote.

**`api`:** enruta por `routeKey`, serializa los Decimal y usa un helper de Athena (start → poll → results).

**`reporte_diario`:**
- toma los eventos de las últimas 24 h y estadísticas por zona sacadas de DynamoDB;
- pide a Bedrock con `converse()` un informe corto en español para el equipo;
- si Bedrock falla, usa una plantilla;
- publica en SNS con el asunto `FogGuard - reporte diario {fecha}`.

**`mlops`** (cada acción recibe `{"accion", "entrada"}` y devuelve el estado acumulado):

| Acción | Qué hace |
|---|---|
| `entrenar` | Athena con 30 días de `resumenes` → media y std por zona (mínimo 20 muestras; si no las hay, conserva la zona del modelo actual) → `models/v{timestamp}.json`; agrega `espera` (desde la variable de entorno). |
| `evaluar` | Con las últimas 48 h, compara la tasa de anomalías del candidato contra la del modelo actual. `mejor = tasa_cand <= max(1.5 × tasa_actual, 0.02)` y std ≤ 15. Si no hay modelo actual, `mejor = true`. Si hay menos de 10 filas y sí existe un modelo actual, `mejor = false` ("sin datos para evaluar"). |
| `canary` | Actualiza `desired.modelo` **solo en fog-a**. El endpoint se obtiene con `iot.describe_endpoint(endpointType='iot:Data-ATS')`. |
| `verificar_canary` | Lee el shadow de fog-a: `canary_ok = reported.modelo.version == version`. |
| `desplegar_todos` | Actualiza el shadow de fog-b y copia el candidato a `models/actual.json`. |
| `revertir` | Devuelve fog-a al modelo actual y avisa. |
| `avisar_ok` / `avisar_descartado` | Mensaje SNS con las métricas. |

**Máquina de estados:**
`Entrenar → Evaluar → ¿mejor?`
- no → `AvisarDescartado` → fin.
- sí → `Canary → Wait(SecondsPath $.espera) → VerificarCanary → ¿ok?`
  - sí → `DesplegarTodos → AvisarOk` → fin.
  - no → `Revertir` → fin.

Cada Task usa `arn:aws:states:::lambda:invoke` con `OutputPath $.Payload` y reintentos ante errores del servicio Lambda.

**Aceptación:** `python -m py_compile` sobre todas las Lambdas y tests unitarios de la lógica de `evaluar`.

### Fase 7: Dashboard
`index.html` + `app.js` (Chart.js por CDN):
- si no hay `id_token`, redirige al Hosted UI de Cognito (`response_type=token`); lee el token del hash y lo guarda en `sessionStorage`;
- tarjetas por zona (temperatura, humedad, llama, nodo que atiende, estado del peer);
- gráfico de las últimas lecturas, refrescando cada 5 s (polling; en `docs/decisiones.md` se anota que el WebSocket del diagrama se reemplaza por polling para simplificar);
- tabla de eventos;
- botón "Histórico (Athena)";
- botón de cerrar sesión.

`config.js` lo genera `deploy.sh`.

### Fase 8: Scripts y despliegue de un solo comando
**`deploy.sh <correo>`** (idempotente, pensado para CloudShell, `set -euo pipefail`):
1. Crea el bucket de artefactos `fogguard-artefactos-{cuenta}`.
2. Ejecuta `aws cloudformation package` y luego `deploy` (`--s3-bucket`, `--no-fail-on-empty-changeset`).
3. Lee los outputs.
4. Ejecuta `scripts/generar_certs_mqtt.sh IP_A IP_B` dentro de `secretos/`, sin regenerar si ya existen con las mismas IP:
   - genera una CA (`basicConstraints=critical,CA:TRUE`) y un certificado RSA 2048 por nodo con CN = IP y SAN = `IP:<ip>`;
   - genera contraseñas aleatorias para `fog` y `estacion`.
5. Ejecuta `scripts/crear_things_iot.sh`: `create-keys-and-certificate`, `attach-policy`, `attach-thing-principal` y descarga AmazonRootCA1.pem (sin repetir si ya existen).
6. Sube `fog/` a `s3://config/fog/` y los secretos a `s3://config/certs/{fog-a|fog-b|simulador}/`, y crea el marcador `s3://config/listo`.
7. Si `models/actual.json` no existe, sube `modelo_inicial.json` como `models/v0.json` y `models/actual.json`, y fija el shadow `desired` de fog-a y fog-b.
8. Escribe `config.js`, sincroniza el dashboard con el bucket web e invalida CloudFront.
9. Genera `firmware/fogguard_esp32/config.h` con las IP, la contraseña de `estacion` y el CA (usar python3 para la plantilla).
10. Crea el usuario de Cognito con el correo si no existe (Cognito le envía una contraseña temporal).
11. Muestra un resumen con la URL del dashboard, las IP, los próximos pasos y la nota "confirma la suscripción SNS en tu correo".

**`fog/arrancar.sh`** (en la EC2, en cada arranque):
1. Espera a que exista `listo`.
2. Sincroniza el código y los certificados.
3. Obtiene el endpoint de IoT.
4. Genera `fog.env`.
5. Crea el `passwd` de Mosquitto con `docker run eclipse-mosquitto:2 mosquitto_passwd` y le hace `chown 1883:1883`.
6. Ejecuta `docker compose up -d --build` con el compose que corresponde al ROL.

**`scripts/limpiar.sh`:** vacía todos los buckets (incluidas las versiones del bucket de modelos), borra el stack, desvincula y borra los certificados de IoT, y elimina `secretos/`.

### Fase 9: Documentación
**`README.md`** paso a paso para un estudiante:
1. Requisitos.
2. Armar el circuito y cargar `prueba_hardware`.
3. Iniciar Learner Lab y abrir CloudShell.
4. Subir el repo (zip) y ejecutar `./deploy.sh correo`.
5. Confirmar el correo de SNS.
6. Verificar los nodos con `curl http://IP:8080/health`.
7. Cargar el firmware final.
8. Entrar al dashboard.
9. Ejecutar MLOps a mano desde la consola de Step Functions.
10. Invocar el reporte a mano.
11. Costos y limpieza.
12. Solución de problemas: puerto 8883 bloqueado en la red de la universidad (usar el hotspot del celular), LCD sin texto (girar el potenciómetro de contraste del módulo I2C), buzzer que no para (invertir `BUZZER_ACTIVO_BAJO`), certificado TLS rechazado (la IP cambió, volver a ejecutar `deploy.sh`), sesión de Learner Lab expirada.

Para actualizar los nodos fog: `aws ec2 reboot-instances`.

**`docs/demo.md`** (guion de unos 10 minutos):

| # | Prueba | Qué debe pasar |
|---|---|---|
| 1 | Normal | Todo en verde en el LCD y el dashboard. |
| 2 | **Secadora** acercada al DHT22 #1 | `calor_rapido` solo en valle, mientras altura sigue normal; el muestreo baja a 2 s. |
| 3 | **Aliento** sobre un sensor | Sube la humedad (anomalía si cruza el umbral). |
| 4 | **Control remoto o encendedor** frente al sensor de llama | Alarma crítica en milisegundos en el panel y correo SNS en segundos. |
| 5 | **Failover:** detener la EC2 fog-a | El ESP32 muestra `fB` y sigue alertando. |
| 6 | **Buffer offline:** `POST /corte?activo=1` en fog-b | Generar eventos y ver crecer `cola` en `/health`; con `activo=0` se vacía y los datos llegan a S3/DynamoDB. |
| 7 | **Helada:** escenario del simulador en altura | Alerta de helada. |
| 8 | **MLOps** | Ejecutar la máquina de estados y ver el canary en el shadow de fog-a y después en fog-b. |
| 9 | **Reporte** | Invocar la Lambda y recibir el informe redactado por correo. |

### Fase 10: Verificación final (obligatoria antes de dar por terminado)
- `pytest fog/fog_service/tests` pasa.
- `cfn-lint` sin errores; `shellcheck` en los scripts `.sh` sin errores graves.
- `python -m py_compile` en todo el código Python.
- `scripts/probar_local.sh` funciona de punta a punta en local.
- Compilación del firmware con `arduino-cli`, o, si no hay red para instalar el core, una revisión manual documentada.
- Lista de lo que **no se pudo probar sin la cuenta AWS real**, escrita en `docs/decisiones.md`.

---

## 7. Orden de trabajo sugerido para la persona (no para Claude Code)

1. Pedirle a Claude Code las fases 0–4 y probar en local (`probar_local.sh`) y el hardware con `prueba_hardware`.
2. Fases 5–8 → ejecutar `deploy.sh` en CloudShell de Learner Lab.
3. Cargar el firmware final y ensayar la demo (fase 9).
4. Al terminar el curso: `scripts/limpiar.sh`.
