// Estación ESP32 de FogGuard: lecturas por MQTT con TLS y failover, y panel local de alertas
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <DHT.h>
#include <LiquidCrystal_I2C.h>
#include <time.h>

#include "config.h"  // Lo genera deploy.sh o se copia de config.h.example

// Pines fijos del montaje
const uint8_t PIN_DHT_VALLE  = 4;
const uint8_t PIN_DHT_ALTURA = 16;
const uint8_t PIN_LLAMA      = 33;
const uint8_t PIN_SDA        = 21;
const uint8_t PIN_SCL        = 22;
const uint8_t PIN_LED_VERDE  = 25;
const uint8_t PIN_LED_ROJO   = 26;
const uint8_t PIN_BUZZER     = 32;

// Tiempos
const uint32_t INTERVALO_DEFECTO_MS = 10000;
const uint32_t INTERVALO_MIN_MS     = 2000;   // Límite del DHT22
const uint32_t INTERVALO_MAX_MS     = 60000;
const uint32_t REINTENTO_MQTT_MS    = 5000;
const uint32_t EXPIRA_ALERTA_MS     = 35000;
const uint32_t ALTERNA_LCD_MS       = 2000;
const uint32_t REINTENTO_WIFI_MS    = 30000;

enum Nivel : uint8_t { NIVEL_NINGUNO = 0, NIVEL_ADVERTENCIA = 1, NIVEL_CRITICA = 2 };

// Zonas: índice 0 = valle (DHT #1), 1 = altura (DHT #2)
const uint8_t NUM_ZONAS = 2;
const char *NOMBRE_ZONA[NUM_ZONAS] = {"valle", "altura"};
const char LETRA_ZONA[NUM_ZONAS] = {'V', 'A'};
DHT dhtValle(PIN_DHT_VALLE, DHT22);
DHT dhtAltura(PIN_DHT_ALTURA, DHT22);
DHT *sensores[NUM_ZONAS] = {&dhtValle, &dhtAltura};
float temperatura[NUM_ZONAS] = {NAN, NAN};
float humedad[NUM_ZONAS] = {NAN, NAN};
int zonaLlama = 0;

// Estado compartido entre loop() y la tarea del panel
volatile bool g_llama = false;         // Estado filtrado del sensor de llama
volatile bool g_llamaCambio = false;   // Cambio pendiente de publicar
volatile bool g_mqttConectado = false;
volatile uint8_t g_nivelZona[NUM_ZONAS] = {NIVEL_NINGUNO, NIVEL_NINGUNO};
volatile uint32_t g_alertaDesde[NUM_ZONAS] = {0, 0};
char tipoAlerta[NUM_ZONAS][24] = {"", ""};  // Solo lo usa loop() para el LCD

// Conexión MQTT
WiFiClientSecure red;
PubSubClient mqtt(red);
const char *BROKERS[2] = {FOG_A_HOST, FOG_B_HOST};
uint8_t brokerActual = 0;              // 0 = fog A (preferido), 1 = fog B
uint8_t fallosSeguidos = 0;
uint32_t ultimoIntentoMqtt = 0;
bool primerIntento = true;
uint32_t ultimoIntentoWifi = 0;
bool wifiAnterior = false;
char topicoEstado[64];
char topicoCmd[64];

// Muestreo adaptativo
uint32_t intervaloMs = INTERVALO_DEFECTO_MS;
uint32_t ultimaPublicacion = 0;
uint32_t secuencia = 0;

// LCD I2C
LiquidCrystal_I2C *lcd = nullptr;
char lcdPrevio[2][17] = {"", ""};
uint32_t ultimoLcd = 0;

// Utilidades de hardware
void buzzer(bool encendido) {
  bool alto = BUZZER_ACTIVO_BAJO ? !encendido : encendido;
  digitalWrite(PIN_BUZZER, alto ? HIGH : LOW);
}

bool llamaCruda() {
  int valor = digitalRead(PIN_LLAMA);
  return LLAMA_ACTIVA_BAJO ? (valor == LOW) : (valor == HIGH);
}

int indiceZona(const char *nombre) {
  for (uint8_t i = 0; i < NUM_ZONAS; i++) {
    if (strcmp(nombre, NOMBRE_ZONA[i]) == 0) return i;
  }
  return -1;
}

// Nivel de una zona, con la expiración de 35 s
uint8_t nivelVigente(uint8_t zona, uint32_t ahora) {
  uint8_t nivel = g_nivelZona[zona];
  if (nivel != NIVEL_NINGUNO && (ahora - g_alertaDesde[zona]) >= EXPIRA_ALERTA_MS) {
    return NIVEL_NINGUNO;
  }
  return nivel;
}

// Modo autónomo: con llama y sin MQTT, el panel da la alarma crítica por su cuenta
bool modoAutonomo() {
  return g_llama && !g_mqttConectado;
}

// Tarea del panel (núcleo 0): sensor de llama, LEDs y buzzer cada 10 ms
void tareaPanel(void *parametro) {
  (void)parametro;
  bool candidato = false;
  uint8_t estables = 0;
  for (;;) {
    uint32_t ahora = millis();

    // Antirrebote de la llama: 3 lecturas iguales seguidas (30 ms)
    bool lectura = llamaCruda();
    if (lectura == candidato) {
      if (estables < 3) estables++;
    } else {
      candidato = lectura;
      estables = 1;
    }
    if (estables >= 3 && candidato != g_llama) {
      g_llama = candidato;
      g_llamaCambio = true;
    }

    // Nivel efectivo del panel
    uint8_t nivel = NIVEL_NINGUNO;
    for (uint8_t z = 0; z < NUM_ZONAS; z++) {
      uint8_t n = nivelVigente(z, ahora);
      if (n > nivel) nivel = n;
    }
    if (modoAutonomo()) nivel = NIVEL_CRITICA;

    bool rojo = false, verde = false, sonar = false;
    if (nivel == NIVEL_CRITICA) {
      rojo = true;                                   // Rojo fijo
      sonar = ((ahora / 200) % 2) == 0;              // Buzzer intermitente de 200 ms
    } else if (nivel == NIVEL_ADVERTENCIA) {
      rojo = ((ahora / 500) % 2) == 0;               // Rojo parpadeando
      sonar = (ahora % 2000) < 100;                  // Pitido corto cada 2 s
    } else if (g_mqttConectado) {
      verde = true;                                  // Ok: verde fijo
    } else {
      verde = ((ahora / 1000) % 2) == 0;             // Sin conexión: verde lento
    }
    digitalWrite(PIN_LED_ROJO, rojo ? HIGH : LOW);
    digitalWrite(PIN_LED_VERDE, verde ? HIGH : LOW);
    buzzer(sonar);

    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

// MQTT
const char *etiquetaTipo(const char *tipo) {
  if (strcmp(tipo, "fuego") == 0) return "FUEGO";
  if (strcmp(tipo, "temp_critica") == 0) return "TEMP CRITICA";
  if (strcmp(tipo, "calor_rapido") == 0) return "CALOR RAPIDO";
  if (strcmp(tipo, "anomalia_temp") == 0) return "ANOM TEMP";
  if (strcmp(tipo, "anomalia_hum") == 0) return "ANOM HUM";
  if (strcmp(tipo, "helada") == 0) return "HELADA";
  return "ALERTA";
}

void alRecibir(char *topico, byte *payload, unsigned int largo) {
  JsonDocument doc;
  DeserializationError error = deserializeJson(doc, payload, largo);
  if (error) {
    Serial.printf("[MQTT] JSON inválido en %s: %s\n", topico, error.c_str());
    return;
  }

  if (strcmp(topico, topicoCmd) == 0) {
    long pedido = doc["intervalo_ms"] | 0L;
    if (pedido <= 0) return;
    uint32_t nuevo = constrain((uint32_t)pedido, INTERVALO_MIN_MS, INTERVALO_MAX_MS);
    if (nuevo != intervaloMs) {
      Serial.printf("[CMD] intervalo %lu -> %lu ms\n", (unsigned long)intervaloMs,
                    (unsigned long)nuevo);
      intervaloMs = nuevo;
    }
    return;
  }

  if (strncmp(topico, "fogguard/alertas/local/", 23) == 0) {
    const char *zonaDelTopico = topico + 23;
    const char *zonaTxt = doc["zona"] | zonaDelTopico;
    int zona = indiceZona(zonaTxt);
    if (zona < 0) return;
    const char *nivel = doc["nivel"] | "";
    const char *tipo = doc["tipo"] | "";
    if (strcmp(nivel, "ok") == 0) {
      g_nivelZona[zona] = NIVEL_NINGUNO;
      tipoAlerta[zona][0] = '\0';
      Serial.printf("[ALERTA] %s vuelve a la normalidad\n", NOMBRE_ZONA[zona]);
      return;
    }
    uint8_t n = (strcmp(nivel, "critica") == 0) ? NIVEL_CRITICA : NIVEL_ADVERTENCIA;
    uint32_t ahora = millis();
    // Una advertencia no rebaja una crítica que sigue vigente en la misma zona
    if (n >= nivelVigente(zona, ahora)) {
      strncpy(tipoAlerta[zona], tipo, sizeof(tipoAlerta[zona]) - 1);
      tipoAlerta[zona][sizeof(tipoAlerta[zona]) - 1] = '\0';
      g_nivelZona[zona] = n;
    }
    g_alertaDesde[zona] = ahora;
    Serial.printf("[ALERTA] %s %s en %s (nodo %s): %s\n", nivel, tipo, NOMBRE_ZONA[zona],
                  (const char *)(doc["nodo"] | "?"), (const char *)(doc["mensaje"] | ""));
  }
}

bool publicarZona(uint8_t zona) {
  if (!mqtt.connected()) return false;
  JsonDocument doc;
  doc["estacion"] = STATION_ID;
  doc["zona"] = NOMBRE_ZONA[zona];
  if (isnan(temperatura[zona]) || isnan(humedad[zona])) {
    doc["temp"] = nullptr;
    doc["hum"] = nullptr;
  } else {
    doc["temp"] = serialized(String(temperatura[zona], 1));
    doc["hum"] = serialized(String(humedad[zona], 1));
  }
  doc["llama"] = (zona == zonaLlama && g_llama) ? 1 : 0;
  doc["seq"] = ++secuencia;
  doc["rssi"] = WiFi.RSSI();
  time_t ahora = time(nullptr);
  if (ahora > 1700000000) doc["ts"] = (uint32_t)ahora;  // Solo si el NTP ya sincronizó

  char buffer[256];
  size_t n = serializeJson(doc, buffer, sizeof(buffer));
  char topico[64];
  snprintf(topico, sizeof(topico), "fogguard/lecturas/%s", NOMBRE_ZONA[zona]);
  bool ok = mqtt.publish(topico, (const uint8_t *)buffer, n, false);
  Serial.printf("[LECTURA] %s %s\n", ok ? "->" : "FALLO", buffer);
  return ok;
}

void leerSensores() {
  for (uint8_t z = 0; z < NUM_ZONAS; z++) {
    float t = sensores[z]->readTemperature();
    float h = sensores[z]->readHumidity();
    temperatura[z] = t;
    humedad[z] = h;
    if (isnan(t) || isnan(h)) {
      Serial.printf("[DHT22] lectura fallida en %s (revisa el cable)\n", NOMBRE_ZONA[z]);
    }
  }
}

void publicarTodo() {
  leerSensores();
  for (uint8_t z = 0; z < NUM_ZONAS; z++) publicarZona(z);
  ultimaPublicacion = millis();
}

void intentarConectarMqtt() {
  const char *host = BROKERS[brokerActual];
  Serial.printf("[MQTT] conectando a fog %c (%s:%d)...\n", brokerActual == 0 ? 'A' : 'B',
                host, MQTT_PORT);
  mqtt.setServer(host, MQTT_PORT);
  bool ok = mqtt.connect(STATION_ID, MQTT_USER, MQTT_PASS, topicoEstado, 1, true, "offline");
  if (ok) {
    fallosSeguidos = 0;
    g_mqttConectado = true;
    Serial.printf("[MQTT] conectado a fog %c\n", brokerActual == 0 ? 'A' : 'B');
    mqtt.publish(topicoEstado, "online", true);
    mqtt.subscribe(topicoCmd, 1);
    mqtt.subscribe("fogguard/alertas/local/#", 1);
    g_llamaCambio = false;
    publicarTodo();  // Estado actual inmediato al reconectar
  } else {
    fallosSeguidos++;
    char errorTls[96] = "";
    red.lastError(errorTls, sizeof(errorTls));
    Serial.printf("[MQTT] fallo %d (estado %d) %s\n", (int)fallosSeguidos, mqtt.state(),
                  errorTls);
    if (fallosSeguidos >= 2) {
      brokerActual ^= 1;
      fallosSeguidos = 0;
      Serial.printf("[FAILOVER] cambio a fog %c\n", brokerActual == 0 ? 'A' : 'B');
    }
  }
}

void gestionarConexion() {
  uint32_t ahora = millis();
  bool wifiOk = WiFi.status() == WL_CONNECTED;
  if (wifiOk != wifiAnterior) {
    wifiAnterior = wifiOk;
    if (wifiOk) {
      Serial.printf("[WIFI] conectado, IP %s, RSSI %d\n", WiFi.localIP().toString().c_str(),
                    WiFi.RSSI());
    } else {
      Serial.println(F("[WIFI] desconectado"));
    }
  }
  if (!wifiOk) {
    g_mqttConectado = false;
    if (ahora - ultimoIntentoWifi >= REINTENTO_WIFI_MS) {
      ultimoIntentoWifi = ahora;
      WiFi.disconnect();
      WiFi.begin(WIFI_SSID, WIFI_PASS);
    }
    return;
  }
  if (mqtt.connected()) {
    g_mqttConectado = true;
    return;
  }
  if (g_mqttConectado) {
    g_mqttConectado = false;
    Serial.println(F("[MQTT] conexión perdida"));
    primerIntento = true;  // Reintento inmediato con el mismo broker
  }
  if (primerIntento || ahora - ultimoIntentoMqtt >= REINTENTO_MQTT_MS) {
    primerIntento = false;
    intentarConectarMqtt();
    ultimoIntentoMqtt = millis();
  }
}

// LCD
uint8_t detectarLcd() {
  uint8_t elegida = 0;
  for (uint8_t dir = 0x20; dir <= 0x3F; dir++) {
    bool esPcf = (dir <= 0x27) || (dir >= 0x38);
    if (!esPcf) continue;
    Wire.beginTransmission(dir);
    if (Wire.endTransmission() == 0) {
      if (dir == 0x27 || dir == 0x3F) return dir;
      if (elegida == 0) elegida = dir;
    }
  }
  return elegida;
}

void lcdLinea(uint8_t fila, const char *texto) {
  if (lcd == nullptr) return;
  char linea[17];
  snprintf(linea, sizeof(linea), "%-16s", texto);
  if (strcmp(linea, lcdPrevio[fila]) == 0) return;  // Evita parpadeos y tráfico I2C
  strcpy(lcdPrevio[fila], linea);
  lcd->setCursor(0, fila);
  lcd->print(linea);
}

void textoZona(char *destino, size_t largo, uint8_t zona) {
  if (isnan(temperatura[zona]) || isnan(humedad[zona])) {
    snprintf(destino, largo, "%c--.- --%%", LETRA_ZONA[zona]);
  } else {
    snprintf(destino, largo, "%c%.1f %.0f%%", LETRA_ZONA[zona], temperatura[zona],
             humedad[zona]);
  }
}

void actualizarLcd() {
  uint32_t ahora = millis();
  if (ahora - ultimoLcd < 250) return;
  ultimoLcd = ahora;

  // Línea 1: "V23.4 65% fA"
  char zona[17];
  char linea[17];
  const char *broker;
  if (g_mqttConectado) {
    broker = brokerActual == 0 ? "fA" : "fB";
  } else if (WiFi.status() == WL_CONNECTED) {
    broker = "f?";
  } else {
    broker = "--";
  }
  textoZona(zona, sizeof(zona), 0);
  snprintf(linea, sizeof(linea), "%-12s %s", zona, broker);
  lcdLinea(0, linea);

  // Línea 2: "A22.1 60%", alternando cada 2 s con la alerta activa
  if (modoAutonomo()) {
    lcdLinea(1, "FUEGO sin red");
    return;
  }
  int zonaAlerta = -1;
  uint8_t peor = NIVEL_NINGUNO;
  for (uint8_t z = 0; z < NUM_ZONAS; z++) {
    uint8_t n = nivelVigente(z, ahora);
    if (n > peor) {
      peor = n;
      zonaAlerta = z;
    }
  }
  bool mostrarAlerta = zonaAlerta >= 0 && ((ahora / ALTERNA_LCD_MS) % 2) == 1;
  if (mostrarAlerta) {
    snprintf(linea, sizeof(linea), "!%s %c", etiquetaTipo(tipoAlerta[zonaAlerta]),
             LETRA_ZONA[zonaAlerta]);
    lcdLinea(1, linea);
  } else {
    textoZona(zona, sizeof(zona), 1);
    lcdLinea(1, zona);
  }
}

// setup y loop
void setup() {
  pinMode(PIN_BUZZER, OUTPUT);
  buzzer(false);  // Primero, para que no suene al arrancar
  pinMode(PIN_LED_VERDE, OUTPUT);
  pinMode(PIN_LED_ROJO, OUTPUT);
  pinMode(PIN_LLAMA, INPUT_PULLUP);

  Serial.begin(115200);
  delay(200);
  Serial.printf("\n===== FogGuard %s =====\n", STATION_ID);

  zonaLlama = indiceZona(ZONA_LLAMA);
  if (zonaLlama < 0) zonaLlama = 0;
  snprintf(topicoEstado, sizeof(topicoEstado), "fogguard/estado/%s", STATION_ID);
  snprintf(topicoCmd, sizeof(topicoCmd), "fogguard/cmd/%s", STATION_ID);

  Wire.begin(PIN_SDA, PIN_SCL);
  uint8_t direccion = detectarLcd();
  if (direccion != 0) {
    lcd = new LiquidCrystal_I2C(direccion, 16, 2);
    lcd->init();
    lcd->backlight();
    Serial.printf("[LCD] dirección 0x%02X\n", direccion);
    lcdLinea(0, "FogGuard");
    lcdLinea(1, STATION_ID);
  } else {
    Serial.println(F("[LCD] no encontrado (se sigue sin pantalla)"));
  }

  dhtValle.begin();
  dhtAltura.begin();

  // Panel y llama en el núcleo 0: el handshake TLS y los reintentos no los bloquean
  xTaskCreatePinnedToCore(tareaPanel, "panel", 4096, nullptr, 2, nullptr, 0);

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);  // No bloquea: el estado se revisa en loop()
  ultimoIntentoWifi = millis();

  configTime(0, 0, "pool.ntp.org", "time.google.com");  // NTP opcional, no bloquea

  red.setCACert(CA_CERT);
  red.setHandshakeTimeout(8);  // En segundos
  mqtt.setBufferSize(512);
  mqtt.setKeepAlive(15);
  mqtt.setSocketTimeout(5);
  mqtt.setCallback(alRecibir);

  ultimaPublicacion = millis();
}

void loop() {
  gestionarConexion();
  mqtt.loop();

  // Un cambio de llama se publica de inmediato
  if (g_llamaCambio && g_mqttConectado) {
    g_llamaCambio = false;
    Serial.printf("[LLAMA] %s\n", g_llama ? "DETECTADA" : "apagada");
    publicarZona(zonaLlama);
  }

  if (millis() - ultimaPublicacion >= intervaloMs) {
    publicarTodo();
  }

  actualizarLcd();
  delay(2);  // Cede tiempo al sistema sin esperas largas en loop()
}
