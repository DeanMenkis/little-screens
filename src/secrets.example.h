// Template for secrets.h. Copy this file to src/secrets.h and fill in
// your real values. src/secrets.h is gitignored so it never gets committed.
#pragma once

#include <Arduino.h>

struct WifiCred { const char* ssid; const char* password; };

// Networks tried in order, 8 s each. Add every network the clock will live on.
const WifiCred WIFI_NETWORKS[] = {
  { "YOUR_SSID_1", "YOUR_PASS_1" },
  { "YOUR_SSID_2", "YOUR_PASS_2" },
};

// Weather location (Open-Meteo), shown on the TIME screen.
const float WEATHER_LAT = 0.0f;
const float WEATHER_LON = 0.0f;

// Remote link — MQTT over TLS to a cloud broker. This is how the clocks get
// messages, GIFs, mode changes and firmware updates. Free broker: HiveMQ
// Cloud Serverless (console.hivemq.cloud) -> create a cluster -> Access
// Management -> add a credential. Leave MQTT_URI undefined to disable it.
// #define MQTT_URI   "mqtts://YOUR-CLUSTER.s1.eu.hivemq.cloud:8883"
// #define MQTT_USER  "YOUR_DEVICE_USERNAME"
// #define MQTT_PASS  "YOUR_DEVICE_PASSWORD"
// Optional: topic namespace (default "displayhub") and a root CA other than
// ISRG Root X1 (Let's Encrypt, used by HiveMQ Cloud) — see src/mqtt_ca.h.
// #define MQTT_TOPIC_ROOT "displayhub"
// #define MQTT_ROOT_CA    "-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----\n"
// End-to-end encryption key (AES-256-GCM) shared by both clocks and the web
// page, so the broker can't read anything. Exactly 64 hex chars. Required
// for remote firmware updates. Generate with:
//   python3 -c "import secrets;print(secrets.token_hex(32))"
// With a key set the clock REJECTS unencrypted payloads; without one it
// accepts plaintext (dev/test). An invalid key is logged and treated as unset.
// #define PAIR_KEY_HEX "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
