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
#define MQ135_PIN            33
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
volatile uint8_t lastDisconnectReason = 0;
bool wifiEventRegistered = false;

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

const char* wifiReasonText(uint8_t reason) {
  switch (reason) {
    case 0:   return "NONE";
    case 2:   return "AUTH_EXPIRE (check WPA2 vs WPA3)";
    case 5:   return "ASSOC_TOOMANY (hotspot client limit reached)";
    case 15:  return "4WAY_HANDSHAKE_TIMEOUT (wrong password or WPA3/PMF)";
    case 16:  return "GROUP_KEY_UPDATE_TIMEOUT";
    case 200: return "BEACON_TIMEOUT (weak signal or power sag)";
    case 201: return "NO_AP_FOUND (not found on 2.4GHz — check SSID/band)";
    case 202: return "AUTH_FAIL (wrong password or WPA2/WPA3 mismatch)";
    case 203: return "ASSOC_FAIL (hotspot rejected client)";
    case 204: return "HANDSHAKE_TIMEOUT (wrong password or WPA2/WPA3)";
    case 205: return "CONNECTION_FAIL (AP refused — check password/WPA2)";
    default:  return "OTHER";
  }
}

const char* authModeText(int mode) {
  switch (mode) {
    case 0:  return "OPEN";
    case 1:  return "WEP";
    case 2:  return "WPA";
    case 3:  return "WPA2";
    case 4:  return "WPA/WPA2";
    case 5:  return "WPA2-ENT";
    case 6:  return "WPA3";
    case 7:  return "WPA2/WPA3";
    default: return "OTHER";
  }
}

void onWiFiEvent(WiFiEvent_t event, WiFiEventInfo_t info) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 2
  if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
    lastDisconnectReason = info.wifi_sta_disconnected.reason;
  } else if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP) {
    lastDisconnectReason = 0;
  }
#else
  if (event == SYSTEM_EVENT_STA_DISCONNECTED) {
    lastDisconnectReason = info.disconnected.reason;
  } else if (event == SYSTEM_EVENT_STA_GOT_IP) {
    lastDisconnectReason = 0;
  }
#endif
}

void diagnoseTargetNetwork() {
  WiFi.disconnect(false, false);
  delay(100);
  Serial.printf("[%s] Scanning 2.4GHz networks for '%s' ...\n", NODE_ID, WIFI_SSID);
  int n = WiFi.scanNetworks(false, true);
  if (n < 0) {
    Serial.printf("[%s] Wi-Fi scan failed (code %d)\n", NODE_ID, n);
  } else {
    bool found = false;
    for (int i = 0; i < n; i++) {
      if (WiFi.SSID(i) == WIFI_SSID) {
        found = true;
        int auth = (int)WiFi.encryptionType(i);
        Serial.printf("[%s] Found '%s': ch=%d  RSSI=%d dBm  auth=%s (%d)\n",
                      NODE_ID, WIFI_SSID, WiFi.channel(i), WiFi.RSSI(i),
                      authModeText(auth), auth);
      }
    }
    if (!found) {
      Serial.printf("[%s] '%s' NOT found in %d nearby 2.4GHz AP(s) (is hotspot 5GHz or hidden?)\n",
                    NODE_ID, WIFI_SSID, n);
    }
    WiFi.scanDelete();
  }
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
}

void startWiFi(bool waitInitial) {
  if (WiFi.status() == WL_CONNECTED) return;

  unsigned long now = millis();
  if (!waitInitial && lastWifiAttemptAt != 0 && (now - lastWifiAttemptAt < 20000UL)) {
    return;
  }
  lastWifiAttemptAt = now;

  if (!wifiEventRegistered) {
    WiFi.onEvent(onWiFiEvent);
    wifiEventRegistered = true;
  }

  lastDisconnectReason = 0;
  Serial.printf("[%s] Connecting to Wi-Fi '%s' ...\n", NODE_ID, WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.persistent(false);
  if (waitInitial) {
    // Clear stale NVS Wi-Fi state on boot before connecting.
    WiFi.disconnect(true, true);
    delay(150);
    WiFi.mode(WIFI_STA);
  } else {
    WiFi.disconnect(false, false);
    delay(100);
  }
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  WiFi.setTxPower(WIFI_POWER_15dBm);  // Reduces peak TX current on USB-powered DevKits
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
      uint8_t reason = lastDisconnectReason;
      Serial.printf("[%s] Wi-Fi not connected yet: %s (code %d) | reason=%u (%s)\n",
                    NODE_ID, wifiStatusText(WiFi.status()), (int)WiFi.status(),
                    reason, wifiReasonText(reason));
      diagnoseTargetNetwork();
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

// Measure AC RMS in full 12-bit ADC resolution (0..4095) and convert to dB.
// GPIO 35 is input-only (no internal pull-down), so an unconnected pin drifts
// to 0V and repeatedly hits 0, whereas a connected KY-038 AO pin is biased
// above 0V by its pull-up resistor.
#define SOUND_MIDPOINT_MIN   20.0
#define SOUND_DB_MIN         40.0
#define SOUND_DB_MAX         90.0

float readSoundDb() {
  double sum = 0.0;
  double sumSq = 0.0;
  int zeroHits = 0;
  uint16_t minRaw = 4095;
  uint16_t maxRaw = 0;
  for (int i = 0; i < SOUND_SAMPLES; i++) {
    uint16_t raw = analogRead(SOUND_PIN);
    if (raw <= 10) zeroHits++;
    if (raw < minRaw) minRaw = raw;
    if (raw > maxRaw) maxRaw = raw;
    double s = (double)raw;
    sum += s;
    sumSq += s * s;
  }
  double midpoint = sum / SOUND_SAMPLES;
  double variance = (sumSq / SOUND_SAMPLES) - (midpoint * midpoint);
  if (variance < 0.0) variance = 0.0;
  double rms12 = sqrt(variance);

  if (midpoint < SOUND_MIDPOINT_MIN || zeroHits > SOUND_SAMPLES / 10) {
    Serial.printf("[%s] Sound not detected (mid=%.0f min=%u max=%u zeroHits=%d rms=%.1f)\n",
                  NODE_ID, midpoint, minRaw, maxRaw, zeroHits, rms12);
    return NAN;
  }
  double scaled = rms12 * SOUND_GAIN;
  if (scaled > 1023.0) scaled = 1023.0;
  return (float)(SOUND_DB_MIN + (scaled / 1023.0) * (SOUND_DB_MAX - SOUND_DB_MIN));
}

void sendReading(float temperature, float humidity, uint16_t ammoniaRaw,
                 float soundDb, bool warming) {
  char tempBuf[16];
  char humBuf[16];
  char soundBuf[16];
  if (isnan(temperature)) strcpy(tempBuf, "null");
  else snprintf(tempBuf, sizeof(tempBuf), "%.1f", temperature);

  if (isnan(humidity)) strcpy(humBuf, "null");
  else snprintf(humBuf, sizeof(humBuf), "%.1f", humidity);

  if (isnan(soundDb)) strcpy(soundBuf, "null");
  else snprintf(soundBuf, sizeof(soundBuf), "%.1f", soundDb);

  char payload[220];
  snprintf(
      payload, sizeof(payload),
      "{\"node_id\":\"%s\",\"temperature\":%s,\"humidity\":%s,"
      "\"mq135_raw\":%u,\"sound_db\":%s,\"warming\":%d}",
      NODE_ID, tempBuf, humBuf, ammoniaRaw, soundBuf, warming ? 1 : 0);

  Serial.println(payload);

  if (WiFi.status() != WL_CONNECTED) {
    uint8_t reason = lastDisconnectReason;
    Serial.printf("[%s] Wi-Fi offline (%s | reason=%u: %s) — skipping POST\n",
                  NODE_ID, wifiStatusText(WiFi.status()),
                  reason, wifiReasonText(reason));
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
  uint16_t ammoniaRaw = readMQ135Raw();
  float soundDb       = readSoundDb();
  float temperature   = dht.readTemperature();
  float humidity      = dht.readHumidity();

  sendReading(temperature, humidity, ammoniaRaw, soundDb, warming);
}
