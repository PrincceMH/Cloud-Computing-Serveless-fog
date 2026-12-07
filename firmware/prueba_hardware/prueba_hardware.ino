// Prueba de hardware sin red: I2C, DHT22, sensor de llama, LEDs, buzzer y LCD
#include <Wire.h>
#include <DHT.h>
#include <LiquidCrystal_I2C.h>

// Pines fijos, no cambiarlos
const uint8_t PIN_DHT_VALLE  = 4;
const uint8_t PIN_DHT_ALTURA = 16;
const uint8_t PIN_LLAMA      = 33;
const uint8_t PIN_SDA        = 21;
const uint8_t PIN_SCL        = 22;
const uint8_t PIN_LED_VERDE  = 25;
const uint8_t PIN_LED_ROJO   = 26;
const uint8_t PIN_BUZZER     = 32;

// Polaridad de los módulos: 0 si el módulo es activo en ALTO
#define BUZZER_ACTIVO_BAJO 1   // Si el buzzer no para de sonar, cambia este valor
#define LLAMA_ACTIVA_BAJO  1   // La salida DO del sensor de llama suele ser activa en BAJO

const unsigned long PERIODO_LECTURA_MS = 2000;

DHT dhtValle(PIN_DHT_VALLE, DHT22);
DHT dhtAltura(PIN_DHT_ALTURA, DHT22);
LiquidCrystal_I2C *lcd = nullptr;
uint8_t direccionLcd = 0;
unsigned long ultimaLectura = 0;
bool llamaAnterior = false;

void buzzer(bool encendido) {
  bool alto = BUZZER_ACTIVO_BAJO ? !encendido : encendido;
  digitalWrite(PIN_BUZZER, alto ? HIGH : LOW);
}

bool hayLlama() {
  int valor = digitalRead(PIN_LLAMA);
  return LLAMA_ACTIVA_BAJO ? (valor == LOW) : (valor == HIGH);
}

// Dirección del LCD (prefiere 0x27 o 0x3F; acepta cualquier PCF8574), o 0 si no hay
uint8_t escanearI2C() {
  Serial.println(F("[I2C] escaneando el bus..."));
  uint8_t elegida = 0;
  int total = 0;
  for (uint8_t dir = 1; dir < 127; dir++) {
    Wire.beginTransmission(dir);
    if (Wire.endTransmission() == 0) {
      total++;
      Serial.printf("[I2C] dispositivo encontrado en 0x%02X\n", dir);
      bool esPcf = (dir >= 0x20 && dir <= 0x27) || (dir >= 0x38 && dir <= 0x3F);
      if (dir == 0x27 || dir == 0x3F) {
        elegida = dir;
      } else if (elegida == 0 && esPcf) {
        elegida = dir;
      }
    }
  }
  if (total == 0) {
    Serial.println(F("[I2C] no hay dispositivos: revisa SDA/SCL, el conversor de nivel "
                     "(LV=3V3, HV=5V) y que el LCD reciba 5 V"));
  }
  return elegida;
}

void lcdLinea(uint8_t fila, const char *texto) {
  if (lcd == nullptr) return;
  char linea[17];
  snprintf(linea, sizeof(linea), "%-16s", texto);  // Rellena con espacios
  lcd->setCursor(0, fila);
  lcd->print(linea);
}

void formatearZona(char *destino, size_t largo, char letra, float t, float h) {
  if (isnan(t) || isnan(h)) {
    snprintf(destino, largo, "%c--.- --%%", letra);
  } else {
    snprintf(destino, largo, "%c%.1f %.0f%%", letra, t, h);
  }
}

void setup() {
  // Buzzer en reposo antes que nada, para que no suene al arrancar
  pinMode(PIN_BUZZER, OUTPUT);
  buzzer(false);
  pinMode(PIN_LED_VERDE, OUTPUT);
  pinMode(PIN_LED_ROJO, OUTPUT);
  pinMode(PIN_LLAMA, INPUT_PULLUP);

  Serial.begin(115200);
  delay(300);
  Serial.println();
  Serial.println(F("===== FogGuard: prueba de hardware ====="));

  Wire.begin(PIN_SDA, PIN_SCL);
  direccionLcd = escanearI2C();
  if (direccionLcd != 0) {
    Serial.printf("[LCD] usando la dirección 0x%02X\n", direccionLcd);
    lcd = new LiquidCrystal_I2C(direccionLcd, 16, 2);
    lcd->init();
    lcd->backlight();
    lcdLinea(0, "FogGuard prueba");
    char linea[17];
    snprintf(linea, sizeof(linea), "LCD en 0x%02X", direccionLcd);
    lcdLinea(1, linea);
  } else {
    Serial.println(F("[LCD] no encontrado: se sigue sin pantalla"));
  }

  dhtValle.begin();
  dhtAltura.begin();

  // Prueba de LEDs: 3 parpadeos alternados
  Serial.println(F("[LED] parpadeo de prueba (verde/rojo)"));
  for (int i = 0; i < 3; i++) {
    digitalWrite(PIN_LED_VERDE, HIGH);
    digitalWrite(PIN_LED_ROJO, LOW);
    delay(200);
    digitalWrite(PIN_LED_VERDE, LOW);
    digitalWrite(PIN_LED_ROJO, HIGH);
    delay(200);
  }
  digitalWrite(PIN_LED_ROJO, LOW);

  // Prueba del buzzer: 200 ms
  Serial.println(F("[BUZZER] pitido de 200 ms"));
  buzzer(true);
  delay(200);
  buzzer(false);

  Serial.println(F("Listo. Acerca un encendedor o un control remoto (IR) al sensor de llama."));
  delay(1500);  // El DHT22 necesita ~2 s tras encenderse
}

void loop() {
  unsigned long ahora = millis();

  // La llama se revisa en cada vuelta para reaccionar al instante
  bool llama = hayLlama();
  if (llama != llamaAnterior) {
    llamaAnterior = llama;
    Serial.printf("[LLAMA] %s\n", llama ? "DETECTADA" : "sin llama");
  }
  digitalWrite(PIN_LED_ROJO, llama ? HIGH : LOW);
  digitalWrite(PIN_LED_VERDE, llama ? LOW : HIGH);
  buzzer(llama && ((ahora / 200) % 2 == 0));  // Intermitente de 200 ms con llama

  if (ahora - ultimaLectura >= PERIODO_LECTURA_MS) {
    ultimaLectura = ahora;
    float tValle = dhtValle.readTemperature();
    float hValle = dhtValle.readHumidity();
    float tAltura = dhtAltura.readTemperature();
    float hAltura = dhtAltura.readHumidity();

    Serial.printf("[DHT22 #1 valle ] temp=%.1f C  hum=%.1f %%%s\n", tValle, hValle,
                  isnan(tValle) ? "  <- ERROR: revisa el cable de GPIO 4" : "");
    Serial.printf("[DHT22 #2 altura] temp=%.1f C  hum=%.1f %%%s\n", tAltura, hAltura,
                  isnan(tAltura) ? "  <- ERROR: revisa el cable de GPIO 16" : "");
    Serial.printf("[LLAMA] %d   [LCD] 0x%02X\n", llama ? 1 : 0, direccionLcd);

    char linea[17];
    char zona[17];
    formatearZona(zona, sizeof(zona), 'V', tValle, hValle);
    snprintf(linea, sizeof(linea), "%s L%d", zona, llama ? 1 : 0);
    lcdLinea(0, linea);
    formatearZona(zona, sizeof(zona), 'A', tAltura, hAltura);
    snprintf(linea, sizeof(linea), "%s %02X", zona, direccionLcd);
    lcdLinea(1, linea);
  }
  delay(10);
}
