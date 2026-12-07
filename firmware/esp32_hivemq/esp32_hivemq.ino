// Referencia del firmware del ESP32 del equipo en modo HiveMQ, sin las credenciales WiFi reales
#include <WiFi.h>
#include <PubSubClient.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <DHT.h>

const char* WIFI_SSID = "TU_WIFI";
const char* WIFI_PASS = "TU_CLAVE";

// false = fog local en la laptop (misma red WiFi); true = plan B por HiveMQ
const bool MODO_REMOTO = false;
const char* BROKER_REMOTO = "broker.hivemq.com";
// IP de la laptop que muestra iniciar_fog.bat (o ipconfig → Adaptador de LAN inalámbrica → IPv4)
const char* BROKER_LOCAL = "192.168.1.50";
const int BROKER_PUERTO = 1883;

const char* TOPICO_DATOS = "unsa/meral/fog/datos";
const char* TOPICO_COMANDOS = "unsa/meral/fog/comandos";
const char* ID_NODO = "nodo1";

#define PIN_DHT1 4
#define PIN_DHT2 16
#define PIN_LLAMA 33
#define LED_NORMAL 25
#define LED_ROCIADORES 26
#define LED_VENTILACION 27
#define LED_DESHUMIDIFICADOR 14
#define PIN_BUZZER 32

const unsigned long INTERVALO_DHT = 2000;
const unsigned long INTERVALO_ENVIO = 2000;
// Sin comandos en 6 s, el fog se da por caído y se apagan las medidas
const unsigned long FOG_TIMEOUT = 6000;
// Mantiene la llama activa 3 s para no perder detecciones breves
const unsigned long MANTENER_FUEGO = 3000;
const bool BUZZER_INVERTIDO = false;

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);
DHT dht1(PIN_DHT1, DHT22);
DHT dht2(PIN_DHT2, DHT22);
LiquidCrystal_I2C* lcd = nullptr;

float t1 = NAN, h1 = NAN, t2 = NAN, h2 = NAN;
bool fuego = false;
bool llamaVista = false;
unsigned long tUltimaLlama = 0;
bool cmdRociadores = false, cmdVentilacion = false, cmdDeshum = false;
bool rociadores = false, ventilacion = false, deshum = false;
bool prevFuego = false, prevRoc = false, prevVent = false, prevDes = false, prevFog = false;
bool fogActivo = false;
unsigned long tUltimoComando = 0;
long latencia = -1;
unsigned long seq = 0;
unsigned long envios[16];
unsigned long tDht = 0, tEnvio = 0, tPantalla = 0, tSerial = 0, tBuzzer = 0, tPagina = 0, tWifi = 0, tMqtt = 0, tParpadeo = 0;
bool buzzerOn = false, verdeOn = false;
int pagina = 0;

void buzzer(bool on) {
  digitalWrite(PIN_BUZZER, (on != BUZZER_INVERTIDO) ? HIGH : LOW);
}

bool valido(float t, float h) {
  if (isnan(t) || isnan(h)) return false;
  if (t == 0.0 && h == 0.0) return false;
  return t > -40 && t < 80 && h >= 0 && h <= 100;
}

void escribir(int fila, const char* texto) {
  if (!lcd) return;
  char buf[17];
  snprintf(buf, sizeof(buf), "%-16s", texto);
  lcd->setCursor(0, fila);
  lcd->print(buf);
}

void leerSensores() {
  float a = dht1.readTemperature();
  float b = dht1.readHumidity();
  if (valido(a, b)) {
    t1 = a;
    h1 = b;
  } else {
    t1 = NAN;
    h1 = NAN;
  }
  float c = dht2.readTemperature();
  float d = dht2.readHumidity();
  if (valido(c, d)) {
    t2 = c;
    h2 = d;
  } else {
    t2 = NAN;
    h2 = NAN;
  }
}

void leerLlama() {
  if (digitalRead(PIN_LLAMA) == LOW) {
    tUltimaLlama = millis();
    llamaVista = true;
  }
  fuego = llamaVista && millis() - tUltimaLlama < MANTENER_FUEGO;
}

// Lee un entero con strtol: true o false valdrían 0
long campo(const char* json, const char* clave) {
  char patron[40];
  snprintf(patron, sizeof(patron), "\"%s\":", clave);
  const char* p = strstr(json, patron);
  if (!p) return -1;
  p += strlen(patron);
  while (*p == ' ') p++;
  return strtol(p, nullptr, 10);
}

void alRecibir(char* topico, byte* payload, unsigned int largo) {
  char msg[256];
  unsigned int n = largo < 255 ? largo : 255;
  memcpy(msg, payload, n);
  msg[n] = 0;
  long r = campo(msg, "rociadores");
  long v = campo(msg, "ventilacion");
  long d = campo(msg, "deshumidificador");
  long s = campo(msg, "seq");
  if (r < 0 && v < 0 && d < 0) return;
  if (r >= 0) cmdRociadores = (r == 1);
  if (v >= 0) cmdVentilacion = (v == 1);
  if (d >= 0) cmdDeshum = (d == 1);
  tUltimoComando = millis();
  if (s >= 0) {
    unsigned long enviado = envios[s % 16];
    if (enviado > 0) latencia = (long)(millis() - enviado);
  }
  Serial.printf("comando del fog: rociadores=%ld ventilacion=%ld deshumidificador=%ld | latencia: %ld ms\n", r, v, d, latencia);
}

void conectarMqtt() {
  if (mqtt.connected() || millis() - tMqtt < 5000) return;
  tMqtt = millis();
  String cid = String("esp32-") + ID_NODO + "-" + String((uint32_t)ESP.getEfuseMac(), HEX);
  Serial.printf("conectando a mqtt %s...\n", MODO_REMOTO ? BROKER_REMOTO : BROKER_LOCAL);
  if (mqtt.connect(cid.c_str())) {
    Serial.println("mqtt conectado");
    mqtt.subscribe(TOPICO_COMANDOS);
  } else {
    Serial.printf("mqtt fallo, estado %d\n", mqtt.state());
  }
}

void numero(char* buf, size_t n, float v) {
  if (isnan(v)) snprintf(buf, n, "null");
  else snprintf(buf, n, "%.1f", v);
}

void enviarDatos() {
  if (!mqtt.connected()) return;
  seq++;
  char a[12], b[12], c[12], d[12];
  numero(a, sizeof(a), t1);
  numero(b, sizeof(b), h1);
  numero(c, sizeof(c), t2);
  numero(d, sizeof(d), h2);
  char json[220];
  // "lat": ida y vuelta ESP32 → fog → ESP32 del último comando, en ms (-1 si aún no hay)
  snprintf(json, sizeof(json), "{\"id\":\"%s\",\"seq\":%lu,\"t1\":%s,\"h1\":%s,\"t2\":%s,\"h2\":%s,\"llama\":%d,\"lat\":%ld}", ID_NODO, seq, a, b, c, d, fuego ? 1 : 0, latencia);
  envios[seq % 16] = millis();
  mqtt.publish(TOPICO_DATOS, json);
}

void decidir() {
  fogActivo = mqtt.connected() && tUltimoComando > 0 && millis() - tUltimoComando < FOG_TIMEOUT;
  rociadores = fogActivo && cmdRociadores;
  ventilacion = fogActivo && cmdVentilacion;
  deshum = fogActivo && cmdDeshum;
}

void aplicarMedidas() {
  bool alguna = rociadores || ventilacion || deshum;
  if (fogActivo) {
    digitalWrite(LED_NORMAL, alguna ? LOW : HIGH);
  } else if (millis() - tParpadeo >= 500) {
    tParpadeo = millis();
    verdeOn = !verdeOn;
    digitalWrite(LED_NORMAL, verdeOn ? HIGH : LOW);
  }
  digitalWrite(LED_ROCIADORES, rociadores ? HIGH : LOW);
  digitalWrite(LED_VENTILACION, ventilacion ? HIGH : LOW);
  digitalWrite(LED_DESHUMIDIFICADOR, deshum ? HIGH : LOW);
  if (rociadores) {
    if (millis() - tBuzzer >= 250) {
      tBuzzer = millis();
      buzzerOn = !buzzerOn;
      buzzer(buzzerOn);
    }
  } else if (buzzerOn) {
    buzzerOn = false;
    buzzer(false);
  }
}

void avisarCambios() {
  bool cambio = false;
  if (fuego != prevFuego) {
    Serial.println(fuego ? "sensor: llama detectada, enviando al fog" : "sensor: llama desaparecio");
    tEnvio = 0;
    cambio = true;
  }
  if (rociadores != prevRoc) {
    Serial.printf("medida: rociadores %s\n", rociadores ? "activados por el fog" : "apagados");
    cambio = true;
  }
  if (ventilacion != prevVent) {
    Serial.printf("medida: ventilacion %s\n", ventilacion ? "activada por el fog" : "apagada");
    cambio = true;
  }
  if (deshum != prevDes) {
    Serial.printf("medida: deshumidificador %s\n", deshum ? "activado por el fog" : "apagado");
    cambio = true;
  }
  if (fogActivo != prevFog) {
    Serial.println(fogActivo ? "fog conectado: el fog decide las medidas" : "sin respuesta del fog: medidas apagadas, esperando al fog");
    cambio = true;
  }
  if (cambio) tPantalla = 0;
  prevFuego = fuego;
  prevRoc = rociadores;
  prevVent = ventilacion;
  prevDes = deshum;
  prevFog = fogActivo;
}

void textoSensor(char* buf, size_t n, const char* nombre, float t, float h) {
  if (isnan(t)) snprintf(buf, n, "%s sin datos", nombre);
  else snprintf(buf, n, "%s t:%.1f h:%.0f%%", nombre, t, h);
}

void actualizarPantalla() {
  int activas = rociadores + ventilacion + deshum;
  char l1[17];
  char l2[17];
  if (activas == 0) {
    if (pagina == 0) {
      textoSensor(l1, sizeof(l1), "s1", t1, h1);
      textoSensor(l2, sizeof(l2), "s2", t2, h2);
    } else {
      if (fogActivo) snprintf(l1, sizeof(l1), "fog: conectado");
      else if (mqtt.connected()) snprintf(l1, sizeof(l1), "fog: sin resp.");
      else if (WiFi.status() == WL_CONNECTED) snprintf(l1, sizeof(l1), "mqtt: sin conex.");
      else snprintf(l1, sizeof(l1), "wifi: sin red");
      if (fogActivo && latencia >= 0) snprintf(l2, sizeof(l2), "latencia:%ldms", latencia);
      else snprintf(l2, sizeof(l2), "esperando fog");
    }
  } else if (activas == 1) {
    if (rociadores) {
      snprintf(l1, sizeof(l1), "alerta: fuego");
      snprintf(l2, sizeof(l2), "rociadores on");
    } else if (ventilacion) {
      snprintf(l1, sizeof(l1), "alerta: temp");
      snprintf(l2, sizeof(l2), "ventilacion on");
    } else {
      snprintf(l1, sizeof(l1), "alerta: humedad");
      snprintf(l2, sizeof(l2), "deshumidif. on");
    }
  } else {
    snprintf(l1, sizeof(l1), "alerta multiple");
    snprintf(l2, sizeof(l2), "%s%s%s", rociadores ? "roc " : "", ventilacion ? "vent " : "", deshum ? "desh" : "");
  }
  escribir(0, l1);
  escribir(1, l2);
}

void imprimirEstado() {
  char s1[40];
  char s2[40];
  char lat[20];
  if (isnan(t1)) snprintf(s1, sizeof(s1), "s1: sin datos");
  else snprintf(s1, sizeof(s1), "s1: %.1f c %.1f %%", t1, h1);
  if (isnan(t2)) snprintf(s2, sizeof(s2), "s2: sin datos");
  else snprintf(s2, sizeof(s2), "s2: %.1f c %.1f %%", t2, h2);
  if (fogActivo && latencia >= 0) snprintf(lat, sizeof(lat), "%ld ms", latencia);
  else snprintf(lat, sizeof(lat), "sin fog");
  String medidas = "";
  if (rociadores) medidas += "rociadores ";
  if (ventilacion) medidas += "ventilacion ";
  if (deshum) medidas += "deshumidificador ";
  if (medidas == "") medidas = "ninguna";
  Serial.printf("%s | %s | llama: %s | fog: %s | medidas: %s | latencia: %s\n", s1, s2, fuego ? "si" : "no", fogActivo ? "conectado" : "sin respuesta", medidas.c_str(), lat);
}

void setup() {
  Serial.begin(115200);
  pinMode(PIN_LLAMA, INPUT);
  int leds[] = {LED_NORMAL, LED_ROCIADORES, LED_VENTILACION, LED_DESHUMIDIFICADOR};
  for (int p : leds) {
    pinMode(p, OUTPUT);
    digitalWrite(p, LOW);
  }
  pinMode(PIN_BUZZER, OUTPUT);
  buzzer(false);
  memset(envios, 0, sizeof(envios));
  dht1.begin();
  dht2.begin();
  Wire.begin(21, 22);
  byte dir = 0;
  for (byte d : {0x27, 0x3F}) {
    Wire.beginTransmission(d);
    if (Wire.endTransmission() == 0) dir = d;
  }
  if (dir) {
    lcd = new LiquidCrystal_I2C(dir, 16, 2);
    lcd->init();
    lcd->backlight();
  }
  Serial.println("=== sistema de proteccion - modo fog ===");
  escribir(0, "sistema fog");
  escribir(1, "conectando wifi");
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  for (int i = 0; i < 20 && WiFi.status() != WL_CONNECTED; i++) {
    delay(500);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf("wifi conectado, ip del esp32: %s\n", WiFi.localIP().toString().c_str());
    escribir(1, "wifi ok");
  } else {
    Serial.println("wifi no conectado, reintentando");
    escribir(1, "wifi: sin red");
  }
  tWifi = millis();
  mqtt.setServer(MODO_REMOTO ? BROKER_REMOTO : BROKER_LOCAL, BROKER_PUERTO);
  mqtt.setCallback(alRecibir);
  mqtt.setBufferSize(512);
  for (int p : leds) {
    digitalWrite(p, HIGH);
    delay(200);
    digitalWrite(p, LOW);
  }
  buzzer(true);
  delay(150);
  buzzer(false);
  leerSensores();
  tDht = millis();
}

void loop() {
  unsigned long ahora = millis();
  if (WiFi.status() != WL_CONNECTED) {
    if (ahora - tWifi >= 10000) {
      tWifi = ahora;
      Serial.println("reconectando wifi...");
      WiFi.disconnect();
      WiFi.begin(WIFI_SSID, WIFI_PASS);
    }
  } else {
    conectarMqtt();
  }
  mqtt.loop();
  if (ahora - tDht >= INTERVALO_DHT) {
    tDht = ahora;
    leerSensores();
  }
  leerLlama();
  decidir();
  aplicarMedidas();
  avisarCambios();
  if (tEnvio == 0 || ahora - tEnvio >= INTERVALO_ENVIO) {
    tEnvio = ahora;
    enviarDatos();
  }
  if (ahora - tPagina >= 3000) {
    tPagina = ahora;
    pagina = 1 - pagina;
    tPantalla = 0;
  }
  if (tPantalla == 0 || ahora - tPantalla >= 1000) {
    tPantalla = ahora;
    actualizarPantalla();
  }
  if (ahora - tSerial >= 2000) {
    tSerial = ahora;
    imprimirEstado();
  }
  delay(10);
}
