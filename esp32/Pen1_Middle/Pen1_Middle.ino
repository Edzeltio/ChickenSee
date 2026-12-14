/*
  Pen1_Middle.ino — Wireless ESP32 DevKit Sensor Node (Pen 1 — Middle)
  ChickenSee Poultry Sensor Logger

  Before uploading:
    1. Set WIFI_SSID and WIFI_PASSWORD (2.4 GHz Wi-Fi).
    2. Set SERVER_URL to your OptiPlex static LAN IP.

  Wiring (Generic ESP32 DevKit — ADC1 pins only):
    DHT11  VCC -> 3V3 | DATA -> GPIO 4 (bare 4-pin needs 10k pull-up to 3V3) | GND -> GND
    MQ-135 VCC -> 5V  | AOUT -> GPIO 34 via 10k/20k divider (<= 3.3V max)    | GND -> GND
    KY-038 +   -> 3V3 | AO   -> GPIO 35 (use AO, not DO; tune blue pot mid)  | G   -> GND
*/

#include <WiFi.h>
#include <HTTPClient.h>
#include <DHT.h>

static const char* NODE_ID       = "Pen1_Middle_2";
#if __has_include("esp32_secrets.h")
#include "esp32_secrets.h"
#else
static const char* WIFI_SSID     = "YOUR_WIFI_SSID";
static const char* WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";
static const char* SERVER_URL    = "http://192.168.1.50:8080/api/readings";
#endif

#define DHT_PIN              4
#define DHT_TYPE             DHT11
#define MQ135_PIN            34
#define SOUND_PIN            35

#define SAMPLE_INTERVAL_MS   2000UL
#define MQ135_WARMUP_MS      300000UL
#define HTTP_TIMEOUT_MS      3000
#define MQ135_SAMPLES        16
#define SOUND_SAMPLES        800
// KY-038 has no audio pre-amp (unlike LM386), so its AC swing is small.
// Increase SOUND_GAIN if claps barely move the dB; decrease if quiet rooms read too high.
#define SOUND_GAIN           12.0

DHT dht(DHT_PIN, DHT_TYPE);

unsigned long bootAt = 0;
unsigned long lastSampleAt = 0;
unsigned long lastWifiAttemptAt = 0;

const char* wifiStatusText(wl_status_t st) {
  switch (st) {
    case WL_CONNECTED:       return "CONNECTED";
    case WL_NO_SSID_AVAIL:   return "NO_SSID_AVAIL (check 2.4GHz / SSID spelling)";
    case WL_CONNECT_FAILED:  return "CONNECT_FAILED (check password / WPA2)";
    case WL_CONNECTION_LOST: return "CONNECTION_LOST";
    case WL_DISCONNECTED:    return "DISCONNECTED";
    default:                 return "IDLE/CONNECTING";
  }
}

void startWiFi(bool waitInitial) {
  if (WiFi.status() == WL_CONNECTED) return;

  unsigned long now = millis();
  if (!waitInitial && lastWifiAttemptAt != 0 && (now - lastWifiAttemptAt < 20000UL)) {
    return;
  }
  lastWifiAttemptAt = now;

  Serial.printf("[%s] Connecting to Wi-Fi '%s' ...\n", NODE_ID, WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.persistent(false);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  WiFi.disconnect(false, false);
  delay(100);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  if (waitInitial) {
    unsigned long t0 = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000UL) {
      delay(500);
      Serial.print('.');
    }
    Serial.println();
    if (WiFi.status() == WL_CONNECTED) {
      Serial.printf("[%s] Wi-Fi connected! IP: %s  RSSI: %d dBm\n",
                    NODE_ID, WiFi.localIP().toString().c_str(), WiFi.RSSI());
    } else {
      Serial.printf("[%s] Wi-Fi not connected yet: %s (code %d)\n",
                    NODE_ID, wifiStatusText(WiFi.status()), (int)WiFi.status());
    }
  }
}

uint16_t readMQ135Raw() {
  uint32_t sum = 0;
  for (int i = 0; i < MQ135_SAMPLES; i++) {
    sum += analogRead(MQ135_PIN);
    delay(3);
  }
  uint16_t avg12 = (uint16_t)((sum + MQ135_SAMPLES / 2) / MQ135_SAMPLES);
  return avg12 >> 2;
}

// Measure AC RMS in full 12-bit ADC resolution (0..4095) and scale for KY-038.
uint16_t readSoundRmsRaw() {
  double sum = 0.0;
  double sumSq = 0.0;
  for (int i = 0; i < SOUND_SAMPLES; i++) {
    double s = (double)analogRead(SOUND_PIN);
    sum += s;
    sumSq += s * s;
  }
  double midpoint = sum / SOUND_SAMPLES;
  double variance = (sumSq / SOUND_SAMPLES) - (midpoint * midpoint);
  if (variance < 0.0) variance = 0.0;
  double rms12 = sqrt(variance);
  double scaled = rms12 * SOUND_GAIN;
  if (scaled > 1023.0) scaled = 1023.0;
  return (uint16_t)(scaled + 0.5);
}

void sendReading(float temperature, float humidity, uint16_t ammoniaRaw,
                 uint16_t soundRmsRaw, bool warming) {
  char tempBuf[16];
  char humBuf[16];
  if (isnan(temperature)) strcpy(tempBuf, "null");
  else snprintf(tempBuf, sizeof(tempBuf), "%.1f", temperature);

  if (isnan(humidity)) strcpy(humBuf, "null");
  else snprintf(humBuf, sizeof(humBuf), "%.1f", humidity);

  char payload[220];
  snprintf(
      payload, sizeof(payload),
      "{\"node_id\":\"%s\",\"temperature\":%s,\"humidity\":%s,"
      "\"mq135_raw\":%u,\"sound_rms\":%u,\"warming\":%d}",
      NODE_ID, tempBuf, humBuf, ammoniaRaw, soundRmsRaw, warming ? 1 : 0);

  Serial.println(payload);

  if (WiFi.status() != WL_CONNECTED) {
    Serial.printf("[%s] Wi-Fi offline (%s) — skipping POST\n",
                  NODE_ID, wifiStatusText(WiFi.status()));
    startWiFi(false);
    return;
  }

  HTTPClient http;
  http.setTimeout(HTTP_TIMEOUT_MS);
  http.begin(SERVER_URL);
  http.addHeader("Content-Type", "application/json");
  int code = http.POST((uint8_t*)payload, strlen(payload));
  if (code <= 0) {
    Serial.printf("[%s] POST failed: %s\n", NODE_ID, http.errorToString(code).c_str());
  } else if (code != 200) {
    Serial.printf("[%s] POST HTTP %d\n", NODE_ID, code);
  }
  http.end();
}

void setup() {
  Serial.begin(115200);
  delay(200);
  analogReadResolution(12);
  analogSetPinAttenuation(MQ135_PIN, ADC_11db);
  analogSetPinAttenuation(SOUND_PIN, ADC_11db);
  dht.begin();
  bootAt = millis();
  lastSampleAt = bootAt;
  startWiFi(true);
  delay(2000);
  Serial.printf("[%s] ESP32 sensor node ready.\n", NODE_ID);
}

void loop() {
  unsigned long now = millis();
  if (now - lastSampleAt < SAMPLE_INTERVAL_MS) return;
  lastSampleAt = now;

  bool warming = (unsigned long)(now - bootAt) < MQ135_WARMUP_MS;
  uint16_t ammoniaRaw  = readMQ135Raw();
  uint16_t soundRmsRaw = readSoundRmsRaw();
  float temperature    = dht.readTemperature();
  float humidity       = dht.readHumidity();

  sendReading(temperature, humidity, ammoniaRaw, soundRmsRaw, warming);
}
