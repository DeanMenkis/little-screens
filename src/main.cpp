/*
 * Little Screens — firmware for a paired pair of little OLED clocks.
 *
 * Hardware:
 *   ESP32 DevKit v1 + 1.3" SH1106 I2C OLED (128x64, monochrome)
 *   VCC -> VIN, GND -> GND, SCL -> GPIO18, SDA -> GPIO19
 *
 * Behaviour summary:
 *   Three exclusive screen modes, sticky across reboots (persisted to NVS):
 *     TIME     - date + big clock + weather. The default.
 *     GIF      - plays the last GIF sent over the remote link, from the
 *                LittleFS cache (/clip.bin); three dots if there is none.
 *     MESSAGE  - the last message sent over the remote link; three dots if
 *                there is none.
 *
 *   Everything arrives over the remote link (section 10): an outbound TLS
 *   MQTT connection to a cloud broker. The sender is the web page in web/,
 *   and payloads are end-to-end encrypted with the pairing key. Firmware
 *   updates arrive the same way (see REMOTE FIRMWARE UPDATE).
 *
 *   Pressing the BOOT button (GPIO0) toggles the display on/off.
 *
 * Code layout (top to bottom):
 *   1. CONFIG          - timezone settings
 *   2. DISPLAY         - pin mapping, layout constants, the display object
 *   3. STATE           - shared structs, mutex, mode/clip/message state
 *   4. TEXT SANITIZE   - UTF-8 -> Latin-1 the GFX fonts can render
 *   5. WIFI            - multi-network connect helper
 *   6. WEATHER API     - Open-Meteo current conditions
 *   7. DRAWING HELPERS - text measuring, dots, word wrap
 *   8. CLIP STORAGE    - LittleFS init + decoder hookup + swap handshake
 *  10. REMOTE LINK     - MQTT over TLS: GIFs, messages, modes, encryption
 *  11. SCREENS         - drawTimeScreen / drawGifScreen
 *  12. BRIGHTNESS      - time-of-day contrast schedule
 *      SELF-RESTART / REMOTE FIRMWARE UPDATE / NETWORK TASK
 *  16. SETUP / LOOP    - boot sequence + render dispatch on core 1
 *
 * Concurrency model:
 *   networkTask (core 0) does Wi-Fi upkeep, weather, firmware updates and
 *   the restart policy. esp-mqtt runs its own task for the remote link.
 *   loop() (core 1) snapshots shared state under stateMutex, then renders.
 *   The ClipDecoder is touched ONLY by the render loop — the MQTT task
 *   writes /clip.tmp, renames it onto /clip.bin, then sets a flag the
 *   render loop reads and re-opens the file from.
 */

#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SH110X.h>
#include <Fonts/FreeSansBold9pt7b.h>
#include <Fonts/FreeSansBold12pt7b.h>
#include <time.h>
#include <LittleFS.h>
#include <Preferences.h>

// All sensitive config (Wi-Fi creds, broker login, pairing key, location)
// lives in secrets.h, which is gitignored. Use secrets.example.h as a template.
#include "secrets.h"

// RLE/PackBits + XOR-delta clip decoder. Port of tools/rle_codec.py.
#include "rle_decoder.h"

// esp-mqtt (ships inside arduino-esp32) for the remote link, plus the
// default root CA it verifies the broker against. See section 10.
#include "mqtt_client.h"
#include "mbedtls/gcm.h"
#include "esp_system.h"   // esp_fill_random
#include "mqtt_ca.h"
// Remote firmware update (see section "REMOTE FIRMWARE UPDATE").
#include <Update.h>
#include "esp_ota_ops.h"

// Set by tools/fw_version.py (git describe) at build time.
#ifndef FW_VERSION
#define FW_VERSION "unknown"
#endif

// Remote-link settings are optional macros in secrets.h, so an older
// secrets.h without them still builds — with the remote link disabled.
#ifndef MQTT_URI
#define MQTT_URI ""
#endif
#ifndef MQTT_USER
#define MQTT_USER ""
#endif
#ifndef MQTT_PASS
#define MQTT_PASS ""
#endif
#ifndef MQTT_TOPIC_ROOT
#define MQTT_TOPIC_ROOT "displayhub"
#endif
#ifndef MQTT_ROOT_CA
#define MQTT_ROOT_CA DEFAULT_ROOT_CAS_PEM
#endif
// 64 hex chars = 32-byte AES-256-GCM pairing key. Empty/invalid = plaintext.
#ifndef PAIR_KEY_HEX
#define PAIR_KEY_HEX ""
#endif

// ============================================================
// 1. CONFIG — edit these to match your environment
// ============================================================

const int WIFI_NETWORK_COUNT = sizeof(WIFI_NETWORKS) / sizeof(WIFI_NETWORKS[0]);

const char* WEATHER_TZ  = "auto";

// Timezone for clock display. BC uses permanent daylight savings (UTC-7),
// so the offset is baked in and DAYLIGHT_OFFSET_SEC is zero (no DST flip).
const long  GMT_OFFSET_SEC      = -7 * 3600;
const int   DAYLIGHT_OFFSET_SEC = 0;
const char* NTP_SERVER          = "pool.ntp.org";

// ============================================================
// 2. DISPLAY — pin map, layout constants, display object
// ============================================================

#define SCREEN_WIDTH  128
#define SCREEN_HEIGHT  64
#define I2C_ADDRESS  0x3C
#define SDA_PIN        19
#define SCL_PIN        18
#define BUTTON_PIN      0  // BOOT button — short press toggles display sleep

// Adafruit GFX rotation: 0 = default, 1 = 90° CW, 2 = 180° (flipped),
// 3 = 270° CW. The display is mounted upside-down in the case, so 2.
#define DISPLAY_ROTATION 2

// The single display driver instance. SH1106 is the controller in the 1.3"
// modules; SSD1306 is for 0.96" modules (different driver).
Adafruit_SH1106G display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, -1);

// Pixel advance of the default 5x7 font at size 1 (5px glyph + 1px gap).
static constexpr int  DEFAULT_FONT_W = 6;
// Degree symbol byte in CP437 — used by the default font once cp437(true).
static constexpr char DEGREE_CP437   = 0xF8;

#define FRAME_BYTES (SCREEN_WIDTH * SCREEN_HEIGHT / 8)   // 1024

// Path of the clip cache on LittleFS and the staging file used for atomic
// writes. The temp file is renamed onto /clip.bin once the download
// completes; if the download fails, the temp file is deleted and the
// previously-cached clip is preserved.
#define CLIP_PATH "/clip.bin"
#define CLIP_TMP  "/clip.tmp"

// ============================================================
// 3. STATE — structs, mutex, globals
// ============================================================
// Snapshot of current weather from Open-Meteo.
struct Weather {
  bool  valid       = false;
  float temperature = 0.0f;       // celsius
  int   code        = 0;          // WMO weather code; map via weatherText()
};

// User-facing screen modes. See the file-header comment for behaviour.
// The numeric values are persisted to NVS so DO NOT renumber. 2 and 3 were
// SPOTIFY and CLAUDE in earlier firmware; a board that boots with either
// stored falls back to TIME.
enum ScreenMode : uint8_t {
  MODE_GIF     = 0,
  MODE_TIME    = 1,
  MODE_MESSAGE = 4,
};

// Latest message left via the remote link (MODE_MESSAGE). Written by the
// MQTT task, snapshotted by the render loop; guarded by stateMutex. Also
// persisted to NVS so it survives a reboot.
struct MessageState {
  String text;
};
MessageState sharedMessage;

// Shared between the network task (core 0) and the render loop (core 1).
// All accesses MUST take stateMutex.
SemaphoreHandle_t stateMutex = nullptr;
Weather           sharedWeather;

// Current screen mode. Mutated by:
//   - boot: loaded from NVS (default MODE_TIME)
//   - MQTT task: a remote mode command, GIF or message (applyMode)
// Reads happen from both cores; protected by stateMutex.
volatile ScreenMode screenMode = MODE_TIME;

// Set true by the network task after a fresh /clip.bin has been written.
// The render loop sees it, re-opens the decoder, and clears the flag.
// Protected by stateMutex.
volatile bool clipRefreshed = false;

// Set by the BOOT-button handler in loop(). When true, render is skipped
// and the OLED is dimmed to zero contrast.
volatile bool displayAsleep = false;

// Playback rate of the GIF in /clip.bin, sent with it over the remote link
// and persisted (rg_fps). Written by the MQTT task, read by the render loop
// -- a single aligned word, so no lock.
volatile uint16_t clipFps        = 20;
volatile uint16_t clipFrameCount = 0;   // informational; set when the clip opens

// NVS-backed persistent settings. Earlier firmware also used clip_id, srv,
// srv_dm, srv_seq and rg_on; they are simply ignored now.
Preferences prefs;
static constexpr const char* NVS_NS         = "displayhub";
static constexpr const char* NVS_KEY_MODE   = "mode";
static constexpr const char* NVS_KEY_DEVID  = "dev_id"; // auto-derived device identity
// Remote link (section 10).
static constexpr const char* NVS_KEY_CMDTS  = "cmd_ts";   // ts of the newest remote command applied
static constexpr const char* NVS_KEY_GIFTS  = "gif_ts";   // ts of the remote GIF in /clip.bin
static constexpr const char* NVS_KEY_MSGTS  = "msg_ts";   // ts of the stored message
static constexpr const char* NVS_KEY_MSG    = "msg_txt";
static constexpr const char* NVS_KEY_OTATS  = "ota_ts";   // ts of the newest firmware-update command acted on
static constexpr const char* NVS_KEY_RGFPS  = "rg_fps";   // that GIF's playback rate

// Serialises applyMode() so the value persisted to NVS is always the final
// screenMode (two tasks can call it). Created in setup().
SemaphoreHandle_t modeApplyMutex = nullptr;

// This device's identity, used everywhere a display needs to identify
// itself: its MQTT topics and client id, and the WiFi hostname. No longer a secrets.h constant — see "Automatic
// device identity" design doc. Derived once in setup() (before connectWifi()
// sets the WiFi hostname) from NVS if present, else from the chip's factory
// MAC, and persisted.
String deviceId;

// Fixed 12-entry "old-timey" name pool used to derive a friendly device
// identity from the factory MAC. Order matters — it's part of the
// deterministic derivation (nameIndex = sum of MAC bytes % 12), so it must
// never be reordered or resized.
static const char* const DEVICE_NAMES[12] = {
  "Alfred", "Mabel", "Cornelius", "Gertrude", "Bartholomew", "Edith",
  "Percival", "Mildred", "Reginald", "Beatrice", "Wilbur", "Agnes"
};

// Render-loop-owned decoder. Touched only from core 1 (loop()).
ClipDecoder gClip;
bool        gClipReady = false;   // mirrors gClip.isOpen() — set after open() succeeds

// Clip-swap handshake between the network task (core 0) and the render loop
// (core 1). Before replacing /clip.bin the network task must get the render
// loop to release gClip: LittleFS can't remove an open file, and the partition
// only has room for ONE full-size clip — the old one must be freed before the
// new one is streamed, or lfs_alloc() divide-by-zero-crashes when the FS fills
// mid-download. core 0 raises clipSwapPending; core 1 closes the decoder and
// acks via clipDecoderIdle.
volatile bool clipSwapPending = false;   // core0 -> core1: release the decoder
volatile bool clipDecoderIdle = false;   // core1 -> core0: decoder closed, safe to replace

// Render frame budget.
const unsigned long FRAME_MS = 16;   // ~60 FPS render quantum

// ============================================================
// 4. UTF-8 SANITIZE
// ============================================================

// Adafruit GFX fonts only support Latin-1 (codepoints 0x00-0xFF). Text typed
// on a phone often contains unicode like curly quotes ('), em-dashes (—), and
// the ellipsis char (…) which would render as garbage glyph blanks.
//
// This function decodes UTF-8 and:
//   - passes ASCII through unchanged
//   - maps Latin-1 codepoints (e.g. é, ñ) through unchanged
//   - replaces common typographic chars with ASCII equivalents
//   - replaces anything else with '?'
//
// Called from fetchNowPlaying() before storing title/artist.
String sanitizeText(const String& in) {
  String out;
  out.reserve(in.length());
  size_t i = 0;
  while (i < in.length()) {
    uint8_t b = (uint8_t)in[i];
    if (b < 0x80) {
      // 1-byte: plain ASCII
      out += (char)b;
      i++;
    } else if ((b & 0xE0) == 0xC0 && i + 1 < in.length()) {
      // 2-byte UTF-8: covers Latin-1 supplement (codepoints up to 0x7FF)
      uint16_t cp = ((b & 0x1F) << 6) | ((uint8_t)in[i+1] & 0x3F);
      if      (cp == 0xA0)  out += ' ';            // non-breaking space → space
      else if (cp <  0x100) out += (char)cp;       // Latin-1 — passes through
      else                  out += '?';
      i += 2;
    } else if ((b & 0xF0) == 0xE0 && i + 2 < in.length()) {
      // 3-byte UTF-8: most common typographic chars live here
      uint32_t cp = ((b & 0x0F) << 12)
                  | (((uint8_t)in[i+1] & 0x3F) << 6)
                  |  ((uint8_t)in[i+2] & 0x3F);
      switch (cp) {
        case 0x2018: case 0x2019: out += '\''; break;   // ' '
        case 0x201C: case 0x201D: out += '"';  break;   // " "
        case 0x2013: case 0x2014: out += '-';  break;   // – —
        case 0x2026:              out += "..."; break;  // …
        default:                  out += '?';  break;
      }
      i += 3;
    } else if ((b & 0xF8) == 0xF0 && i + 3 < in.length()) {
      // 4-byte UTF-8: emoji and the like — skip
      out += '?';
      i += 4;
    } else {
      i++;  // invalid UTF-8 — skip the byte
    }
  }
  return out;
}

// Mode <-> string helpers used by the remote link and its status topic.
const char* modeToStr(ScreenMode m) {
  switch (m) {
    case MODE_GIF:     return "GIF";
    case MODE_TIME:    return "TIME";
    case MODE_MESSAGE: return "MESSAGE";
  }
  return "TIME";
}
bool parseMode(const char* s, ScreenMode* out) {
  if (!s) return false;
  if      (!strcmp(s, "GIF"))     { *out = MODE_GIF;     return true; }
  else if (!strcmp(s, "TIME"))    { *out = MODE_TIME;    return true; }
  else if (!strcmp(s, "MESSAGE")) { *out = MODE_MESSAGE; return true; }
  return false;
}

// ============================================================
// 5. WIFI
// ============================================================

// Defined in the SCREENS section below; forward-declared here so the WiFi
// connect loop can keep the dots bounce animating while it waits.
void drawDots();

// Try each network in WIFI_NETWORKS in order, with an 8-second timeout per
// network. Returns true on first successful connect. Called once from
// setup(); reconnect on disconnect happens in the network task.
bool connectWifi() {
  WiFi.setHostname(deviceId.c_str());
  for (int i = 0; i < WIFI_NETWORK_COUNT; i++) {
    Serial.printf("WiFi: trying %s\n", WIFI_NETWORKS[i].ssid);
    WiFi.begin(WIFI_NETWORKS[i].ssid, WIFI_NETWORKS[i].password);
    unsigned long start = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - start < 8000) {
      drawDots();        // keep the boot bounce animating while we connect
      delay(33);
    }
    if (WiFi.status() == WL_CONNECTED) {
      Serial.printf("WiFi: connected to %s, IP=%s\n",
                    WIFI_NETWORKS[i].ssid, WiFi.localIP().toString().c_str());
      return true;
    }
    WiFi.disconnect();
  }
  return false;
}

// ============================================================
// 7. WEATHER (Open-Meteo)
// ============================================================

// Fetch current weather. Open-Meteo is public so no auth or HTTPS is
// required. Returns true on success; fills `out` with celsius temp + WMO
// weather code.
//
// Two non-obvious bits:
//   - useHTTP10(true): forces HTTP/1.0, which disables chunked transfer
//     encoding. ArduinoJson's stream parser was returning InvalidInput
//     because Open-Meteo responds chunked by default.
//   - getString(): same reason — buffer the whole body before parsing.
bool fetchWeather(Weather& out) {
  WiFiClient client;
  HTTPClient http;
  String url = "http://api.open-meteo.com/v1/forecast?latitude=";
  url += String(WEATHER_LAT, 4);
  url += "&longitude="; url += String(WEATHER_LON, 4);
  url += "&current=temperature_2m,weather_code";
  url += "&temperature_unit=celsius&timezone="; url += WEATHER_TZ;

  if (!http.begin(client, url)) return false;
  http.useHTTP10(true);
  http.addHeader("Accept", "application/json");

  int code = http.GET();
  if (code != 200) { Serial.printf("Weather HTTP %d\n", code); http.end(); return false; }

  String body = http.getString();
  http.end();

  if (body.length() == 0) { Serial.println("Weather: empty body"); return false; }

  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, body);
  if (err) {
    Serial.printf("Weather JSON err: %s\n", err.c_str());
    Serial.printf("  body[0..120]: %s\n", body.substring(0, 120).c_str());
    return false;
  }

  if (doc["current"].isNull()) { Serial.println("Weather: no 'current' key"); return false; }
  out.temperature = doc["current"]["temperature_2m"] | 0.0f;
  out.code        = doc["current"]["weather_code"]   | 0;
  out.valid       = true;
  Serial.printf("Weather: %.1fC code=%d\n", out.temperature, out.code);
  return true;
}

// Map a WMO weather code to a short human-readable string. Used by
// drawTimeScreen() to render the bottom row of the home screen.
const char* weatherText(int code) {
  if (code == 0)              return "Clear";
  if (code <= 3)              return "Cloudy";
  if (code <= 48)             return "Fog";
  if (code <= 57)             return "Drizzle";
  if (code <= 67)             return "Rain";
  if (code <= 77)             return "Snow";
  if (code <= 86)             return "Showers";
  if (code <= 99)             return "Storm";
  return "?";
}

// ============================================================
// 8. DRAWING HELPERS
// ============================================================
// Full glyph-bounds result from Adafruit GFX's getTextBounds, bundled so
// callers that need more than just the width (e.g. drawTimeScreen's cursor
// offset from the glyph's left bearing) don't repeat the
// setFont/setTextSize/getTextBounds boilerplate.
struct TextBounds { int16_t x, y; uint16_t w, h; };
TextBounds measureBounds(const String& text, const GFXfont* font, int size) {
  display.setFont(font);
  display.setTextSize(size);
  TextBounds b;
  display.getTextBounds(text, 0, 0, &b.x, &b.y, &b.w, &b.h);
  return b;
}

// Pixel width of `text` rendered with the given font/size.
int measureWidth(const String& text, const GFXfont* font, int size) {
  return measureBounds(text, font, size).w;
}

// Centre a NUL-terminated string horizontally using the default 5x7 font.
// `y` is the glyph top.
//
// setTextWrap(false) matters here specifically: Adafruit_GFX defaults wrap
// to ON, and this helper is centred assuming ONE line. A string too wide
// for the panel would otherwise wrap onto a second line at y+8 — which for
// a caller near the bottom of the screen (MODE_CLAUDE's status line) lands
// on or past the last visible row, so the wrapped remainder is effectively
// invisible. Disabling wrap turns "silently unreadable second line" into
// "runs off one edge," which is a smaller and more honest failure.
void drawCenteredDefault(const char* s, int y, int jitter = 0) {
  display.setFont();
  display.setTextSize(1);
  display.setTextWrap(false);
  int w = (int)strlen(s) * DEFAULT_FONT_W;
  display.setCursor((SCREEN_WIDTH - w) / 2 + jitter, y);
  display.print(s);
}

// Anti-burn-in: returns a small +/- pixel offset that cycles once per
// minute through {0, +1, 0, -1}. Applied to centred text on the home
// screen so static elements rotate through neighbouring pixels.
int burninOffset() {
  unsigned long m = millis() / 60000UL;
  static const int o[] = { 0, 1, 0, -1 };
  return o[m % 4];
}

// Centred "..." placeholder — used wherever we need to show "we're not
// ready / nothing to display". Replaces the old splash + idle fallbacks.
//   - During WiFi connect / LittleFS mount
//   - MODE_GIF when no clip is cached
//   - MODE_SPOTIFY when no track is currently playing
//
// Three filled dots bobbing in a gentle, staggered sine wave — a friendly
// "thinking" bounce. Each call renders the frame for the current millis(), so
// callers can hit it every render iteration (or inside a wait loop) and it
// self-paces to ~30 FPS to avoid flooding the I2C bus with 1 KB transfers.
void drawDots() {
  static unsigned long lastPaintAt = 0;
  unsigned long now = millis();
  if (lastPaintAt != 0 && now - lastPaintAt < 33) return;   // ~30 FPS cap
  lastPaintAt = now;

  display.clearDisplay();

  const int   N        = 3;        // number of dots
  const int   r        = 4;        // dot radius, px
  const int   gap      = 14;       // centre-to-centre spacing, px
  const float amp      = 4.0f;     // bounce height, px
  const float periodMs = 1100.0f;  // time for one full bob

  int totalW = (N - 1) * gap;
  int cx0    = (SCREEN_WIDTH - totalW) / 2;          // leftmost dot centre
  int baseY  = SCREEN_HEIGHT / 2;                    // bob around the middle

  float t = ((float)now / periodMs) * 2.0f * PI;
  for (int i = 0; i < N; i++) {
    // Stagger each dot by 120° so the bounce ripples across the row.
    float ang = t - i * (2.0f * PI / 3.0f);
    int   dy  = (int)lroundf(-amp * sinf(ang));      // negative = upward
    display.fillCircle(cx0 + i * gap, baseY + dy, r, SH110X_WHITE);
  }
  display.display();
}

// Word-wrap `text` into up to `maxLines` lines that each fit within
// `maxWidth` px in `font` (nullptr = the default 5x7 font), breaking on
// spaces where possible. If the text is too long to fit even after
// `maxLines`, the last line is trimmed and given a trailing "..." so the
// truncation is visible rather than silent. Returns true if it all fit.
// Used by drawMessageScreen().
bool wrapText(const String& text, int maxWidth, int maxLines,
              String outLines[], int* lineCount, const GFXfont* font = nullptr) {
  *lineCount = 0;
  int start = 0;
  int n = text.length();
  while (start < n && *lineCount < maxLines) {
    int end = start;
    int lastSpace = -1;
    while (end < n) {
      String candidate = text.substring(start, end + 1);
      if (measureWidth(candidate, font, 1) > maxWidth) break;
      if (text[end] == ' ') lastSpace = end;
      end++;
    }
    if (end >= n) {
      outLines[*lineCount] = text.substring(start, n);
      (*lineCount)++;
      start = n;
    } else if (lastSpace >= start) {
      outLines[*lineCount] = text.substring(start, lastSpace);
      (*lineCount)++;
      start = lastSpace + 1;
    } else {
      // A single "word" wider than the box — hard break mid-word.
      outLines[*lineCount] = text.substring(start, end);
      (*lineCount)++;
      start = end;
    }
  }
  // More text remained after filling maxLines — mark the truncation.
  if (start < n && *lineCount > 0) {
    String& last = outLines[*lineCount - 1];
    while (last.length() > 0 && measureWidth(last + "...", font, 1) > maxWidth) {
      last.remove(last.length() - 1);
    }
    last += "...";
    return false;
  }
  return true;
}

// ============================================================
// 9. CLIP STORAGE — LittleFS init, atomic download, decoder hookup
// ============================================================

// Mount LittleFS, formatting once on failure. Returns true on success.
// Called from setup() before anything tries to open /clip.bin.
bool mountLittleFS() {
  if (LittleFS.begin(false)) return true;
  Serial.println("LittleFS: mount failed; formatting and retrying");
  if (!LittleFS.begin(true)) {                  // begin(formatOnFail=true)
    Serial.println("LittleFS: format+mount FAILED — giving up");
    return false;
  }
  return true;
}

// Open the cached clip into the global decoder. Idempotent — safe to call
// repeatedly. Returns false if no valid clip is present. Called from:
//   - setup() at boot (if NVS says mode == GIF, or even otherwise so the
//     decoder is warm by the time the user flips to GIF)
//   - the render loop when clipRefreshed flips true
bool openCachedClip() {
  if (gClip.isOpen()) gClip.close();
  gClipReady = false;
  if (!LittleFS.exists(CLIP_PATH)) {
    Serial.println("Clip: no cached file");
    return false;
  }
  if (!gClip.open(CLIP_PATH)) {
    Serial.println("Clip: open/validate failed");
    return false;
  }
  Serial.printf("Clip: opened — %u frames, kf=%u, fps=%u\n",
                gClip.frameCount(), gClip.kfInterval(), (unsigned)clipFps);
  if (clipFrameCount == 0) clipFrameCount = gClip.frameCount();
  gClipReady = true;
  return true;
}

// Ask the render loop (core 1) to close its decoder handle on /clip.bin so the
// network task can delete + replace the file. LittleFS can't remove an open
// file, and freeing the old clip first is what makes room for the new one.
// Blocks until the render loop acks via clipDecoderIdle, or ~2 s elapses (the
// render loop runs at ~60 FPS so it acks within a frame or two). Pairs with the
// clipSwapPending handling in loop().
void requestClipRelease() {
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
    clipDecoderIdle = false;
    clipSwapPending = true;
    xSemaphoreGive(stateMutex);
  }
  unsigned long deadline = millis() + 2000UL;
  while (!clipDecoderIdle && millis() < deadline) {
    vTaskDelay(10 / portTICK_PERIOD_MS);
  }
}

// Ends the clip-swap handshake started by requestClipRelease(): drops the
// latch and asks the render loop to re-open /clip.bin. Re-opening is
// harmless when the swap failed — openCachedClip() just finds no file and
// the GIF screen shows dots.
void finishClipSwap() {
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
    clipSwapPending = false;
    clipRefreshed   = true;
    xSemaphoreGive(stateMutex);
  }
}

// ============================================================
// 10. REMOTE LINK — MQTT over TLS to a cloud broker
// ============================================================
//
// Lets a display be reached from anywhere, with no port forwarding: the board makes an outbound TLS connection to a
// broker (HiveMQ Cloud's free tier by default) and subscribes to its own
// topics. The sender is web/index.html, which connects to the same broker
// over WebSockets. See docs/remote-link-design.md.
//
// Topics, under <MQTT_TOPIC_ROOT>/<deviceId>/ :
//   gif     retained  binary  "DHG1" | ts u64 LE | fps u16 LE | from_len u8
//                             | from | RLEX blob (tools/rle_codec.py)
//   msg     retained  JSON    {"ts":<ms>,"from":"..","text":".."}
//   mode    retained  JSON    {"ts":<ms>,"mode":"TIME"|"GIF"|"MESSAGE"|..}
//   status  retained  JSON    published by the board; LWT {"online":false}
//
// Every command is retained so a board that was unplugged gets it when it
// comes back — the broker is the mailbox. That means every reconnect
// replays them all, so each carries the sender's timestamp `ts` (ms since
// epoch) and the board ignores anything not newer than what it already
// has. A GIF or message is stored if it's newer than the stored one, and
// switches the screen only if it's newer than the last command applied
// (cmd_ts), so replays arriving in any order still land on the most
// recent intent.
//
// esp-mqtt runs its own task; everything in this section except
// startRemoteLink() runs on it. Large GIFs arrive as
// several MQTT_EVENT_DATA fragments and are streamed straight to
// /clip.tmp, never buffered whole in RAM.

#define REMOTE_GIF_MAGIC      "DHG1"
#define REMOTE_GIF_FIXED_HDR  15                    // magic 4 + ts 8 + fps 2 + from_len 1
#define REMOTE_GIF_MAX_BYTES  (900UL * 1024UL)      // must fit the ~1.4 MB LittleFS partition
#define REMOTE_MSG_MAX_CHARS  200

esp_mqtt_client_handle_t mqttClient = nullptr;
volatile bool mqttConnected = false;
String topicGif, topicMsg, topicMode, topicStatus, topicOta;

// Remote firmware update request, handed from the MQTT task to the network
// task (which does the download). Fields are written under stateMutex, then
// otaReqPending is raised.
struct OtaRequest {
  char     url[200] = "";
  char     ver[48]  = "";
  uint32_t size     = 0;
  uint64_t ts       = 0;
};
static OtaRequest otaReq;
static volatile bool otaReqPending = false;
uint64_t otaTs = 0;                       // NVS ota_ts; MQTT task + network task, under stateMutex
volatile int otaProgressPct = -1;         // >= 0 while a remote update is being written; loop() shows it

// E2E pairing key (PAIR_KEY_HEX), parsed once in startRemoteLink().
// haveKey false = plaintext mode.
static uint8_t pairKey[32];
static bool    haveKey = false;

// Newest-applied timestamps (see the section comment). Written only by the
// MQTT task (after setup() loads them from NVS), always under stateMutex so
// publishStatus() can read a consistent set from another task.
uint64_t lastCmdTs   = 0;
uint64_t remoteGifTs = 0;
uint64_t remoteMsgTs = 0;

// Remote timestamps are the sender's ms-since-epoch. A command stamped far in
// the future would win every ts comparison forever and wedge the board, so
// when SNTP has the real time, refuse anything > 24 h ahead of it. If the
// clock isn't synced yet there is nothing to compare against: accept.
bool remoteTsPlausible(uint64_t ts, const char* what) {
  time_t nowS = time(nullptr);
  if (nowS > 1700000000L && ts > ((uint64_t)nowS + 86400ULL) * 1000ULL) {
    Serial.printf("Remote: ignoring %s with ts %llu (more than 24 h in the future)\n",
                  what, (unsigned long long)ts);
    return false;
  }
  return true;
}

// Retained status: online flag, current mode, and the ts of the GIF and
// message the board holds, so the sender can show "delivered".
//
// esp_mqtt_client_publish() takes the client's api lock, which the MQTT task
// holds while it receives -- for a big GIF that is the whole transfer. So no
// task calls it directly: publishStatus() only raises a flag, and
// statusPublisherTask() (whose only job is to wait on that lock) publishes.
// (esp_mqtt_client_enqueue() is documented as the non-blocking variant, but
// IDF 4.4 ships no source here to confirm it skips the api lock, so a
// dedicated task is the option that is safe regardless.)
volatile bool statusDirty = false;

void publishStatus() { statusDirty = true; }

static void publishStatusNow() {
  ScreenMode m = MODE_TIME;
  uint64_t gifTs = 0, msgTs = 0, cmdTs = 0, oTs = 0;
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
    m     = screenMode;
    gifTs = remoteGifTs;
    msgTs = remoteMsgTs;
    cmdTs = lastCmdTs;
    oTs   = otaTs;
    xSemaphoreGive(stateMutex);
  }
  char buf[256];
  snprintf(buf, sizeof(buf),
           "{\"online\":true,\"mode\":\"%s\",\"gif_ts\":%llu,\"msg_ts\":%llu,\"cmd_ts\":%llu,"
           "\"fw\":\"%s\",\"ota_ts\":%llu}",
           modeToStr(m), (unsigned long long)gifTs, (unsigned long long)msgTs,
           (unsigned long long)cmdTs, FW_VERSION, (unsigned long long)oTs);
  if (!haveKey) {
    esp_mqtt_client_publish(mqttClient, topicStatus.c_str(), buf, 0, 1, 1);
    return;
  }
  // DHE1 envelope, AAD = status topic. Only statusPublisherTask gets here,
  // so the static buffers are not shared.
  static uint8_t env[4 + 12 + 256 + 16];
  int n = strlen(buf);
  memcpy(env, "DHE1", 4);
  esp_fill_random(env + 4, 12);
  mbedtls_gcm_context c;
  mbedtls_gcm_init(&c);
  int rc = mbedtls_gcm_setkey(&c, MBEDTLS_CIPHER_ID_AES, pairKey, 256);
  if (rc == 0)
    rc = mbedtls_gcm_crypt_and_tag(&c, MBEDTLS_GCM_ENCRYPT, n, env + 4, 12,
                                   (const uint8_t*)topicStatus.c_str(), topicStatus.length(),
                                   (const uint8_t*)buf, env + 16, 16, env + 16 + n);
  mbedtls_gcm_free(&c);
  if (rc != 0) { Serial.println("Remote: status encrypt failed"); return; }
  esp_mqtt_client_publish(mqttClient, topicStatus.c_str(), (const char*)env, 16 + n + 16, 1, 1);
}

static void statusPublisherTask(void*) {
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(100));
    if (statusDirty && mqttClient != nullptr && mqttConnected) {
      statusDirty = false;   // cleared first: a change during the publish re-raises it
      publishStatusNow();
    }
  }
}

// Switch screens and persist. The one place mode changes, whoever asked --
// a mode command, a GIF or a message. modeApplyMutex serialises the whole
// change+persist so the byte written to NVS is the final screenMode even
// when the MQTT and network tasks race.
void applyMode(ScreenMode m) {
  if (modeApplyMutex) xSemaphoreTake(modeApplyMutex, portMAX_DELAY);
  bool changed = false;
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
    changed    = (screenMode != m);
    screenMode = m;
    xSemaphoreGive(stateMutex);
  }
  if (changed) {
    prefs.putUChar(NVS_KEY_MODE, (uint8_t)m);
    Serial.printf("Mode -> %s\n", modeToStr(m));
    publishStatus();
  }
  if (modeApplyMutex) xSemaphoreGive(modeApplyMutex);
}

// A remote command stamped `ts` wants mode `m`. Ignored if a newer command
// already won.
void applyRemoteMode(ScreenMode m, uint64_t ts) {
  if (ts <= lastCmdTs) return;   // MQTT task is the only writer: lock-free read is safe
  prefs.putULong64(NVS_KEY_CMDTS, ts);
  applyMode(m);
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
    lastCmdTs = ts;
    xSemaphoreGive(stateMutex);
  }
  publishStatus();   // even when the mode didn't change: cmd_ts is the "delivered" ack
}

// Latin-1 0xC0-0xFF folded to plain ASCII (the GFX fonts have no glyphs above
// 0x7E and the 5x7 font would show CP437 junk); everything else >= 0x80 -> '?'.
static const char LATIN1_FOLD[] =
    "AAAAAAACEEEEIIII"   // C0-CF
    "DNOOOOO?OUUUUY?s"   // D0-DF
    "aaaaaaaceeeeiiii"   // E0-EF
    "dnooooo?ouuuuy?y";  // F0-FF

static String foldToAscii(const String& in) {
  String out;
  out.reserve(in.length());
  for (size_t i = 0; i < in.length(); i++) {
    uint8_t c = (uint8_t)in[i];
    if (c >= 0x20 && c < 0x7F)  out += (char)c;
    else if (c < 0x20)          out += ' ';                 // tabs etc.
    else if (c >= 0xC0)         out += LATIN1_FOLD[c - 0xC0];
    else                        out += '?';                 // 0x7F-0xBF
  }
  return out;
}

// Copies a sender-supplied string into something the fonts can draw:
// UTF-8 -> Latin-1 via sanitizeText(), then folded to ASCII, newlines
// flattened (the wrapper handles line breaks), length capped.
String cleanRemoteText(const char* s, unsigned maxChars) {
  String out = foldToAscii(sanitizeText(String(s ? s : "")));
  out.trim();
  if (out.length() > maxChars) out = out.substring(0, maxChars);
  return out;
}

void handleRemoteMessage(const char* data, int len) {
  JsonDocument doc;
  if (deserializeJson(doc, data, len)) return;   // malformed -- drop silently
  uint64_t ts = doc["ts"] | (uint64_t)0;
  if (ts == 0 || ts <= remoteMsgTs) return;      // replay of what we have
  if (!remoteTsPlausible(ts, "message")) return;
  String text = cleanRemoteText(doc["text"] | "", REMOTE_MSG_MAX_CHARS);

  prefs.putULong64(NVS_KEY_MSGTS, ts);
  prefs.putString(NVS_KEY_MSG, text);
  ScreenMode cur = MODE_TIME;
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
    remoteMsgTs        = ts;
    sharedMessage.text = text;
    cur                = screenMode;
    xSemaphoreGive(stateMutex);
  }
  Serial.printf("Remote: message (%u chars)\n", text.length());
  if (text.length() > 0) {
    applyRemoteMode(MODE_MESSAGE, ts);
  } else if (cur == MODE_MESSAGE) {
    // An empty message is "clear": stored, but nothing to show, so leave
    // the MESSAGE screen (if that's where we are) for the clock.
    applyRemoteMode(MODE_TIME, ts);
  }
  publishStatus();
}

void handleRemoteModeCmd(const char* data, int len) {
  JsonDocument doc;
  if (deserializeJson(doc, data, len)) return;
  uint64_t   ts = doc["ts"] | (uint64_t)0;
  ScreenMode m;
  if (ts == 0 || !parseMode(doc["mode"] | "", &m)) return;
  if (!remoteTsPlausible(ts, "mode command")) return;
  applyRemoteMode(m, ts);
}

// <root>/<id>/ota  {"ts":<ms>,"url":"https://...","ver":"<git describe>","size":<bytes>}
// Only reached with a pairing key set and the envelope authenticated (see
// handleMqttData). The download itself happens on the network task.
void handleRemoteOtaCmd(const char* data, int len) {
  JsonDocument doc;
  if (deserializeJson(doc, data, len)) return;
  uint64_t    ts   = doc["ts"] | (uint64_t)0;
  const char* url  = doc["url"] | "";
  const char* ver  = doc["ver"] | "";
  uint32_t    size = doc["size"] | (uint32_t)0;
  uint64_t    have = 0;
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) { have = otaTs; xSemaphoreGive(stateMutex); }
  if (ts == 0 || ts <= have) return;               // retained replay of one already handled
  if (!remoteTsPlausible(ts, "firmware update")) return;

  if (strcmp(ver, FW_VERSION) == 0) {
    // Already running it (e.g. flashed over USB): just record it.
    Serial.printf("Update: already on %s\n", ver);
    if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) { otaTs = ts; xSemaphoreGive(stateMutex); }
    prefs.putULong64(NVS_KEY_OTATS, ts);
    publishStatus();
    return;
  }
  if (strncmp(url, "https://", 8) != 0 || strlen(url) >= sizeof(otaReq.url) ||
      strlen(ver) >= sizeof(otaReq.ver) || size <= 32) {
    Serial.println("Update: malformed command, ignored");
    return;
  }
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
    strcpy(otaReq.url, url);
    strcpy(otaReq.ver, ver);
    otaReq.size = size;
    otaReq.ts   = ts;
    xSemaphoreGive(stateMutex);
  }
  otaReqPending = true;
  Serial.printf("Update: %s -> %s queued\n", FW_VERSION, ver);
}

// ---- End-to-end encryption (DHE1) ----------------------------------------
// With PAIR_KEY_HEX set every payload is "DHE1" | nonce 12 | AES-256-GCM
// ciphertext | tag 16, AAD = the full topic string. See the v2 section of the
// design doc. Without a key payloads are plaintext as before.

#define DHE_MAGIC    "DHE1"
#define DHE_OVERHEAD 32          // magic 4 + nonce 12 + tag 16

static int hexNibble(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

static bool parseKeyHex(const char* h, uint8_t out[32]) {
  if (strlen(h) != 64) return false;
  for (int i = 0; i < 32; i++) {
    int hi = hexNibble(h[2 * i]), lo = hexNibble(h[2 * i + 1]);
    if (hi < 0 || lo < 0) return false;
    out[i] = (uint8_t)((hi << 4) | lo);
  }
  return true;
}

// Constant-time: no early exit on the first differing byte.
static bool ctEqual(const uint8_t* a, const uint8_t* b, size_t n) {
  uint8_t d = 0;
  for (size_t i = 0; i < n; i++) d |= a[i] ^ b[i];
  return d == 0;
}

// Small payloads (msg / mode): whole envelope in `in`, plaintext to `out`
// (must not overlap `in`; at most len - 32 bytes). False = not a valid,
// authentic envelope for this topic.
static bool decryptEnvelope(const String& topic, const uint8_t* in, int len,
                            uint8_t* out, int* outLen) {
  if (len < DHE_OVERHEAD || memcmp(in, DHE_MAGIC, 4) != 0) return false;
  int n = len - DHE_OVERHEAD;
  mbedtls_gcm_context c;
  mbedtls_gcm_init(&c);
  int rc = mbedtls_gcm_setkey(&c, MBEDTLS_CIPHER_ID_AES, pairKey, 256);
  if (rc == 0)
    rc = mbedtls_gcm_auth_decrypt(&c, n, in + 4, 12,
                                  (const uint8_t*)topic.c_str(), topic.length(),
                                  in + len - 16, 16, in + 16, out);   // verifies the tag in constant time
  mbedtls_gcm_free(&c);
  if (rc != 0) return false;
  *outLen = n;
  return true;
}

// Streaming GCM decryptor for the (large, fragmented) GIF.
//
// mbedtls_gcm_update() wants a multiple of 16 bytes on every call but the
// last, and the final 16 bytes of the message are the tag, not ciphertext.
// So input accumulates in `stage`, and after each append everything except
// the trailing 16..31 bytes (whole 16-byte blocks only) is decrypted and
// handed to the sink. At end of message `stage` holds r (0..15) bytes of
// final partial block followed by the 16-byte tag. Fragment boundaries are
// invisible to this logic (mirrored in Python by tests/test_dhe1.py).
// Plaintext handed to the sink is NOT authenticated until finish() is true.
typedef bool (*GcmSink)(const uint8_t* p, size_t n);

struct GcmStream {
  static constexpr size_t STAGE = 528;   // multiple of 16, > 31
  mbedtls_gcm_context ctx;
  bool    open = false;
  uint8_t stage[STAGE];
  uint8_t out[STAGE];
  size_t  fill = 0;

  bool begin(const uint8_t* nonce, const String& aad) {
    mbedtls_gcm_init(&ctx);
    open = true;
    fill = 0;
    if (mbedtls_gcm_setkey(&ctx, MBEDTLS_CIPHER_ID_AES, pairKey, 256) != 0 ||
        mbedtls_gcm_starts(&ctx, MBEDTLS_GCM_DECRYPT, nonce, 12,
                           (const uint8_t*)aad.c_str(), aad.length()) != 0) {
      release();
      return false;
    }
    return true;
  }

  void release() {
    if (open) mbedtls_gcm_free(&ctx);
    open = false;
    fill = 0;
  }

  bool feed(const uint8_t* d, size_t n, GcmSink sink) {
    while (n > 0) {
      size_t take = n < STAGE - fill ? n : STAGE - fill;
      memcpy(stage + fill, d, take);
      fill += take; d += take; n -= take;
      if (fill > 16) {
        size_t nb = (fill - 16) & ~(size_t)15;
        if (nb > 0) {
          if (mbedtls_gcm_update(&ctx, nb, stage, out) != 0) return false;
          if (!sink(out, nb)) return false;
          memmove(stage, stage + nb, fill - nb);
          fill -= nb;
        }
      }
    }
    return true;
  }

  // End of message: flush the partial block and compare tags. Does not
  // release(): the caller does, on every path.
  bool finish(GcmSink sink) {
    if (!open || fill < 16) return false;
    size_t r = fill - 16;
    if (r > 0) {
      if (mbedtls_gcm_update(&ctx, r, stage, out) != 0) return false;
      if (!sink(out, r)) return false;
    }
    uint8_t calc[16];
    if (mbedtls_gcm_finish(&ctx, calc, 16) != 0) return false;
    return ctEqual(calc, stage + r, 16);
  }
};
static GcmStream gs;

// DHG1 header collected from the first ciphertext bytes (see gifRxBegin).
static uint8_t hdrBuf[512];
static size_t  hdrFill = 0;
static bool hdrSink(const uint8_t* b, size_t n) {
  if (hdrFill + n > sizeof(hdrBuf)) return false;
  memcpy(hdrBuf + hdrFill, b, n);
  hdrFill += n;
  return true;
}

// In-flight remote GIF. `active` = /clip.tmp is open and being written.
// `skipping` = discard the rest of this message's fragments.
struct GifRx {
  bool     active   = false;
  bool     skipping = false;
  bool     enc      = false;   // DHE1 envelope: bytes go through `gs`
  File     file;
  size_t   blobLen  = 0;
  size_t   written  = 0;
  size_t   total    = 0;       // whole MQTT message length
  size_t   seen     = 0;       // message bytes received so far
  uint64_t ts       = 0;
  uint16_t fps      = 20;
};
GifRx gifRx;

// gifRxBegin() has deleted /clip.bin; if the transfer then fails, no clip of
// any kind is left. Forget the remote GIF entirely (flag AND ts, so the
// retained message is accepted again on the next reconnect rather than being
// treated as "already have it") and persist that.
static void gifRxFileLost() {
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
    remoteGifTs = 0;
    xSemaphoreGive(stateMutex);
  }
  prefs.putULong64(NVS_KEY_GIFTS, 0);
  publishStatus();
}

void gifRxAbort(const char* why) {
  Serial.printf("Remote GIF: dropped (%s)\n", why);
  gs.release();
  if (gifRx.active) {
    gifRx.file.close();
    LittleFS.remove(CLIP_TMP);
    gifRxFileLost();
    finishClipSwap();
  }
  gifRx.active   = false;
  gifRx.skipping = true;
}

// Called only once the whole blob is on flash (and, for DHE1, authenticated).
void gifRxFinish() {
  gifRx.file.close();
  gifRx.active = false;
  bool ok = LittleFS.rename(CLIP_TMP, CLIP_PATH);
  if (ok) {
    if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
      remoteGifTs = gifRx.ts;
      xSemaphoreGive(stateMutex);
    }
    clipFps         = gifRx.fps;
    clipFrameCount  = 0;   // openCachedClip() refills it from the new file
    prefs.putULong64(NVS_KEY_GIFTS, gifRx.ts);
    prefs.putUShort(NVS_KEY_RGFPS, gifRx.fps);
    Serial.printf("Remote GIF: stored %u bytes\n", (unsigned)gifRx.written);
  } else {
    LittleFS.remove(CLIP_TMP);
    Serial.println("Remote GIF: rename failed");
    gifRxFileLost();
  }
  finishClipSwap();

  if (ok) {
    applyRemoteMode(MODE_GIF, gifRx.ts);
    publishStatus();
  }
}

void gifRxWrite(const uint8_t* d, int len) {
  if (!gifRx.active || len <= 0) return;
  if (gifRx.written + len > gifRx.blobLen) { gifRxAbort("longer than announced"); return; }
  if (gifRx.file.write(d, len) != (size_t)len) { gifRxAbort("write failed"); return; }
  gifRx.written += len;
}

static bool gifFileSink(const uint8_t* p, size_t n) {
  gifRxWrite(p, (int)n);
  return gifRx.active;
}

// Every byte of the message has arrived: verify (DHE1) and commit.
static void gifRxComplete() {
  if (gifRx.enc) {
    bool ok = gs.finish(gifFileSink);
    gs.release();
    if (!gifRx.active) return;   // the sink already aborted
    if (!ok) { gifRxAbort("authentication failed"); return; }
  }
  if (gifRx.written != gifRx.blobLen) { gifRxAbort("shorter than announced"); return; }
  gifRxFinish();
}

// A later fragment of the GIF message (also the tail of the first one).
static void gifRxData(const uint8_t* d, int len) {
  if (gifRx.enc) {
    if (!gs.feed(d, len, gifFileSink)) {
      if (gifRx.active) gifRxAbort("decrypt failed");
      return;
    }
  } else {
    gifRxWrite(d, len);
  }
  if (!gifRx.active) return;
  gifRx.seen += len;
  if (gifRx.seen > gifRx.total) { gifRxAbort("longer than announced"); return; }
  if (gifRx.seen == gifRx.total) gifRxComplete();
}

// First fragment: validate the header, then take over /clip.bin. Everything
// is checked before the old clip is deleted, so a bad or repeated message
// never costs the clip currently on screen. With DHE1 the DHG1 header is
// inside the ciphertext, so up to 512 ciphertext bytes are decrypted into
// hdrBuf first and the checks run on that; nothing touches flash until
// they pass, and nothing is renamed onto /clip.bin until the tag verifies.
void gifRxBegin(const uint8_t* d, int len, int total) {
  gifRx = GifRx();
  gifRx.skipping = true;   // until proven good
  gs.release();

  const uint8_t* p       = d;       // start of the (decrypted) DHG1 blob
  int            plen    = len;     // how much of it is available now
  int            ptotal  = total;   // DHG1 bytes in the whole message
  const uint8_t* ctRestP = nullptr; // ciphertext of this fragment not yet fed
  int            ctRest  = 0;
  bool           enc     = haveKey;

  if (enc) {
    if (len < 16 || memcmp(d, DHE_MAGIC, 4) != 0) {
      Serial.println("Remote GIF: unencrypted payload rejected (pairing key set)");
      return;
    }
    if (total < DHE_OVERHEAD + REMOTE_GIF_FIXED_HDR) {
      Serial.println("Remote GIF: bad clip header");
      return;
    }
    if (!gs.begin(d + 4, topicGif)) { Serial.println("Remote GIF: gcm init failed"); return; }
    int pre = min(len - 16, (int)sizeof(hdrBuf));
    hdrFill = 0;
    if (!gs.feed(d + 16, pre, hdrSink)) {
      gs.release();
      Serial.println("Remote GIF: decrypt failed");
      return;
    }
    p       = hdrBuf;
    plen    = (int)hdrFill;
    ptotal  = total - DHE_OVERHEAD;
    ctRestP = d + 16 + pre;
    ctRest  = len - 16 - pre;
  }

  if (plen < REMOTE_GIF_FIXED_HDR || memcmp(p, REMOTE_GIF_MAGIC, 4) != 0) {
    Serial.println("Remote GIF: bad magic");
    gs.release();
    return;
  }
  uint64_t ts = 0;
  for (int i = 0; i < 8; i++) ts |= (uint64_t)p[4 + i] << (8 * i);
  uint16_t fps     = (uint16_t)(p[12] | (p[13] << 8));
  uint8_t  fromLen = p[14];   // sender name: skipped, never shown
  int      hdrLen  = REMOTE_GIF_FIXED_HDR + fromLen;

  if (plen < hdrLen + (int)ClipDecoder::HEADER_SIZE || memcmp(p + hdrLen, "RLEX", 4) != 0) {
    Serial.println("Remote GIF: bad clip header");
    gs.release();
    return;
  }
  if (ts <= remoteGifTs) { gs.release(); return; }   // replay of the GIF we already have
  if (!remoteTsPlausible(ts, "GIF")) { gs.release(); return; }
  if ((unsigned long)total > REMOTE_GIF_MAX_BYTES) {
    Serial.printf("Remote GIF: too big (%d bytes)\n", total);
    gs.release();
    return;
  }

  requestClipRelease();
  if (LittleFS.exists(CLIP_TMP))  LittleFS.remove(CLIP_TMP);
  if (LittleFS.exists(CLIP_PATH)) LittleFS.remove(CLIP_PATH);

  size_t blobLen   = (size_t)(ptotal - hdrLen);
  size_t freeBytes = LittleFS.totalBytes() - LittleFS.usedBytes();
  if (blobLen + 8192 > freeBytes) {   // 8 KB slack for filesystem metadata
    Serial.printf("Remote GIF: won't fit — need %u, free %u\n",
                  (unsigned)blobLen, (unsigned)freeBytes);
    gs.release();
    gifRxFileLost();
    finishClipSwap();
    return;
  }
  gifRx.file = LittleFS.open(CLIP_TMP, "w");
  if (!gifRx.file) {
    Serial.println("Remote GIF: open tmp failed");
    gs.release();
    gifRxFileLost();
    finishClipSwap();
    return;
  }

  gifRx.active   = true;
  gifRx.skipping = false;
  gifRx.enc      = enc;
  gifRx.blobLen  = blobLen;
  gifRx.total    = total;
  gifRx.ts       = ts;
  gifRx.fps      = constrain(fps, (uint16_t)1, (uint16_t)50);

  // Plaintext already decrypted past the header goes to flash now; the rest
  // of this fragment's ciphertext follows through the normal path.
  gifRxWrite(p + hdrLen, plen - hdrLen);
  if (!gifRx.active) return;
  gifRx.seen = len - ctRest;
  if (ctRest > 0)                      gifRxData(ctRestP, ctRest);
  else if (gifRx.seen == gifRx.total)  gifRxComplete();
}

enum RemoteTopic : uint8_t { RT_NONE, RT_GIF, RT_MSG, RT_MODE, RT_OTA };
RemoteTopic rxTopic = RT_NONE;
char        rxSmall[1024];   // msg/mode JSON (or its envelope), reassembled across fragments
char        rxPlain[1024];   // decrypted copy
int         rxSmallFill = 0;

static bool topicIs(esp_mqtt_event_handle_t e, const String& t) {
  return e->topic_len == (int)t.length() && memcmp(e->topic, t.c_str(), e->topic_len) == 0;
}

// One MQTT_EVENT_DATA. The topic is only present on a message's first
// fragment (current_data_offset == 0); later fragments belong to whatever
// that was.
void handleMqttData(esp_mqtt_event_handle_t e) {
  if (e->current_data_offset == 0) {
    if (gifRx.active) gifRxAbort("interrupted by a new message");
    rxSmallFill = 0;
    if      (topicIs(e, topicGif))  rxTopic = RT_GIF;
    else if (topicIs(e, topicMsg))  rxTopic = RT_MSG;
    else if (topicIs(e, topicMode)) rxTopic = RT_MODE;
    else if (topicIs(e, topicOta))  rxTopic = RT_OTA;
    else                            rxTopic = RT_NONE;

    if (rxTopic == RT_GIF) {
      gifRxBegin((const uint8_t*)e->data, e->data_len, e->total_data_len);
      return;
    }
  } else if (rxTopic == RT_GIF) {
    if (!gifRx.skipping) gifRxData((const uint8_t*)e->data, e->data_len);
    return;
  }

  if (rxTopic != RT_MSG && rxTopic != RT_MODE && rxTopic != RT_OTA) return;
  // A firmware update is only ever accepted end-to-end authenticated.
  if (rxTopic == RT_OTA && !haveKey) { rxTopic = RT_NONE; return; }
  if (rxSmallFill + e->data_len >= (int)sizeof(rxSmall)) {   // oversized — drop
    rxTopic = RT_NONE;
    return;
  }
  memcpy(rxSmall + rxSmallFill, e->data, e->data_len);
  rxSmallFill += e->data_len;
  if (rxSmallFill < e->total_data_len) return;   // more fragments coming

  const char* json = rxSmall;
  int         jlen = rxSmallFill;
  if (haveKey) {
    const String& t = (rxTopic == RT_MSG) ? topicMsg : (rxTopic == RT_OTA) ? topicOta : topicMode;
    if (rxSmallFill < 4 || memcmp(rxSmall, DHE_MAGIC, 4) != 0) {
      Serial.println("Remote: unencrypted payload rejected (pairing key set)");
      rxTopic = RT_NONE;
      return;
    }
    if (!decryptEnvelope(t, (const uint8_t*)rxSmall, rxSmallFill, (uint8_t*)rxPlain, &jlen)) {
      Serial.println("Remote: payload failed authentication, dropped");
      rxTopic = RT_NONE;
      return;
    }
    json = rxPlain;
  }
  if      (rxTopic == RT_MSG) handleRemoteMessage(json, jlen);
  else if (rxTopic == RT_OTA) handleRemoteOtaCmd(json, jlen);
  else                        handleRemoteModeCmd(json, jlen);
  rxTopic = RT_NONE;
}

void mqttEventHandler(void* /*arg*/, esp_event_base_t /*base*/, int32_t eventId, void* eventData) {
  esp_mqtt_event_handle_t e = (esp_mqtt_event_handle_t)eventData;
  switch ((esp_mqtt_event_id_t)eventId) {
    case MQTT_EVENT_CONNECTED:
      Serial.println("Remote: connected to broker");
      mqttConnected = true;
      esp_mqtt_client_subscribe(mqttClient, topicGif.c_str(),  1);
      esp_mqtt_client_subscribe(mqttClient, topicMsg.c_str(),  1);
      esp_mqtt_client_subscribe(mqttClient, topicMode.c_str(), 1);
      esp_mqtt_client_subscribe(mqttClient, topicOta.c_str(),  1);
      publishStatus();   // flag only; statusPublisherTask sends it
      break;
    case MQTT_EVENT_DISCONNECTED:
      Serial.println("Remote: disconnected (auto-reconnecting)");
      mqttConnected = false;
      if (gifRx.active) gifRxAbort("disconnected mid-transfer");
      rxTopic = RT_NONE;
      break;
    case MQTT_EVENT_DATA:
      handleMqttData(e);
      break;
    default:
      break;
  }
}

// Called once from setup() after Wi-Fi is up. esp-mqtt reconnects by
// itself from then on, including across Wi-Fi drops.
void startRemoteLink() {
  if (strlen(MQTT_URI) == 0) {
    Serial.println("Remote: MQTT_URI not set in secrets.h — remote link disabled");
    return;
  }
  if (strlen(PAIR_KEY_HEX) > 0) {
    haveKey = parseKeyHex(PAIR_KEY_HEX, pairKey);
    Serial.println(haveKey ? "Remote: end-to-end encryption on (AES-256-GCM)"
                           : "Remote: PAIR_KEY_HEX invalid (need 64 hex chars) -- treating as unset");
  } else {
    Serial.println("Remote: no PAIR_KEY_HEX -- payloads are plaintext");
  }
  String base = String(MQTT_TOPIC_ROOT) + "/" + deviceId + "/";
  topicGif    = base + "gif";
  topicMsg    = base + "msg";
  topicMode   = base + "mode";
  topicStatus = base + "status";
  topicOta    = base + "ota";
  otaTs       = prefs.getULong64(NVS_KEY_OTATS, 0);
  Serial.printf("Firmware: %s\n", FW_VERSION);

  static const char LWT[] = "{\"online\":false}";
  esp_mqtt_client_config_t cfg = {};
  cfg.uri         = MQTT_URI;
  cfg.username    = strlen(MQTT_USER) ? MQTT_USER : nullptr;   // "" would still be sent
  cfg.password    = strlen(MQTT_PASS) ? MQTT_PASS : nullptr;
  cfg.client_id   = deviceId.c_str();
  // Verifies the broker, hostname included. TLS URIs only — init fails if a
  // CA is given for a plain mqtt:// URI.
  bool tls        = strncmp(MQTT_URI, "mqtts://", 8) == 0 || strncmp(MQTT_URI, "wss://", 6) == 0;
  cfg.cert_pem    = tls ? MQTT_ROOT_CA : nullptr;
  cfg.lwt_topic   = topicStatus.c_str();
  cfg.lwt_msg     = LWT;
  cfg.lwt_msg_len = sizeof(LWT) - 1;
  cfg.lwt_qos     = 1;
  cfg.lwt_retain  = 1;
  // 90 s: the MQTT task can sit in a long GIF receive (and the client lock
  // with it) without sending PINGREQ; 30 s risked the broker dropping us
  // mid-transfer on a slow link.
  // TODO(out of scope): every reconnect re-downloads the retained GIF even if
  // its ts is unchanged -- gifRxBegin() only skips it AFTER the bytes arrive.
  cfg.keepalive   = 90;
  cfg.buffer_size = 4096;              // GIFs bigger than this arrive fragmented
  cfg.task_stack  = 8192;              // JSON + LittleFS writes run on it

  mqttClient = esp_mqtt_client_init(&cfg);
  if (mqttClient == nullptr) {
    Serial.println("Remote: client init failed");
    return;
  }
  esp_mqtt_client_register_event(mqttClient, (esp_mqtt_event_id_t)ESP_EVENT_ANY_ID,
                                 mqttEventHandler, nullptr);
  esp_mqtt_client_start(mqttClient);
  xTaskCreate(statusPublisherTask, "mqttStatus", 4096, nullptr, 1, nullptr);
  Serial.printf("Remote: connecting as %s\n", deviceId.c_str());
}

// ============================================================
// 11. SCREENS — top-level draw functions called from loop()
// ============================================================

// MODE_TIME: always show date + big clock + weather. Unconditional —
// never falls through to anything else.
void drawTimeScreen(const Weather& wx) {
  display.clearDisplay();
  display.setTextColor(SH110X_WHITE);

  int jitter = burninOffset();

  struct tm timeinfo;
  bool haveTime = getLocalTime(&timeinfo, 5);

  // --- top: date "Mon Apr 30" in default 5x7, centred ---
  if (haveTime) {
    char buf[20];
    strftime(buf, sizeof(buf), "%a %b %d", &timeinfo);
    drawCenteredDefault(buf, 12, jitter);
  }

  // --- middle: clock + AM/PM as a single centred block ---
  // Measure both glyph widths, then centre the COMBINED width so the time
  // and AM/PM look balanced together rather than centring the time alone
  // with the AM/PM dangling off-centre.
  if (haveTime) {
    char buf[8];
    strftime(buf, sizeof(buf), "%I:%M", &timeinfo);
    String t = buf;
    if (t.startsWith("0")) t = t.substring(1);   // "01:14" → "1:14"

    char ap[4];
    strftime(ap, sizeof(ap), "%p", &timeinfo);

    TextBounds tb = measureBounds(t,  &FreeSansBold12pt7b, 1);
    TextBounds pb = measureBounds(ap, &FreeSansBold9pt7b,  1);

    const int gap = 3;
    int totalW    = tb.w + gap + pb.w;
    int blockX    = (SCREEN_WIDTH - totalW) / 2 + jitter;

    display.setFont(&FreeSansBold12pt7b);
    display.setCursor(blockX - tb.x, 40);
    display.print(t);

    display.setFont(&FreeSansBold9pt7b);
    display.setCursor(blockX + tb.w + gap - pb.x, 40);
    display.print(ap);
  } else {
    drawCenteredDefault("syncing time...", 30);
  }

  // --- bottom: weather "21°C Cloudy" in default 5x7, centred ---
  if (wx.valid) {
    char tmp[24];
    snprintf(tmp, sizeof(tmp), "%d%cC %s",
             (int)roundf(wx.temperature), DEGREE_CP437, weatherText(wx.code));
    drawCenteredDefault(tmp, 55, jitter);
  }

  display.display();
}

// MODE_GIF: plays the cached /clip.bin, self-paced at clipFps. Safe to call
// every loop iteration -- calls inside one frame's window are no-ops. No
// clip -> dots.
void drawGifScreen() {
  static unsigned long lastClipFrameAt = 0;

  if (!gClipReady) {
    drawDots();
    return;
  }

  unsigned long now = millis();
  uint16_t fps = clipFps > 0 ? clipFps : 20;
  unsigned long frameMs = 1000UL / fps;
  if (now - lastClipFrameAt < frameMs) return;
  lastClipFrameAt = now;

  if (!gClip.decodeNext()) {
    Serial.println("Clip: decodeNext failed; closing");
    gClip.close();
    gClipReady = false;
    return;
  }

  display.drawBitmap(0, 0, gClip.frame(),
                     SCREEN_WIDTH, SCREEN_HEIGHT, SH110X_WHITE, SH110X_BLACK);
  display.display();
}

// ============================================================
// 12. BRIGHTNESS — time-of-day contrast schedule
// ============================================================

// SH110X has a contrast register (0-255) that effectively controls OLED
// brightness. We tier it by hour to dim overnight and ramp back up by day.
// Called once a minute from loop().
void updateBrightness() {
  struct tm t;
  if (!getLocalTime(&t, 5)) { display.setContrast(255); return; }
  int h = t.tm_hour;
  if      (h >= 23 || h <  6) display.setContrast(8);     // overnight: very dim
  else if (h <  8 || h >= 21) display.setContrast(64);    // dusk/dawn
  else                        display.setContrast(255);   // daytime: full
}

// ============================================================
// SELF-RESTART POLICY
// ============================================================
// Boards were observed losing the remote link (broker) for good until they
// were power-cycled, even though esp-mqtt is supposed to reconnect by
// itself. A reboot is cheap here -- mode, message and clip all live in
// NVS/LittleFS -- so the network task restarts the board:
//   * every SCHEDULED_RESTART_MS of uptime (the blanket fix), and
//   * after LINK_LOST_RESTART_MS without Wi-Fi, or without the broker when
//     the remote link is configured (recovers within minutes, not hours).
// Neither fires in the middle of a remote GIF transfer; that gets
// RESTART_GRACE_MS to finish first.
#define SCHEDULED_RESTART_MS  (6UL * 60UL * 60UL * 1000UL)   // 6 h
#define LINK_LOST_RESTART_MS  (10UL * 60UL * 1000UL)         // 10 min
#define RESTART_GRACE_MS      (5UL * 60UL * 1000UL)          // 5 min
#define APP_CONFIRM_MS        (60UL * 1000UL)                // link up this long = new firmware is good

// The Arduino core marks a new OTA image valid as soon as it boots unless
// this returns true; we want to decide that ourselves (serviceRestartPolicy).
extern "C" bool verifyRollbackLater() { return true; }

void serviceRestartPolicy() {
  static unsigned long linkOkAt = 0;   // last moment Wi-Fi (+ broker) was up
  unsigned long now = millis();

  static unsigned long linkUpSince = 0;   // start of the current up-stretch (0 = down)
  static bool appConfirmed = false;
  bool remoteWanted = strlen(MQTT_URI) > 0 && mqttClient != nullptr;
  bool linkOk = WiFi.status() == WL_CONNECTED && (!remoteWanted || mqttConnected);
  if (linkOk || linkOkAt == 0) linkOkAt = now;
  if (!linkOk) linkUpSince = 0;
  else if (linkUpSince == 0) linkUpSince = now;

  // A freshly updated image boots "pending verify" (verifyRollbackLater()
  // below keeps the core from approving it blindly). Approve it once the
  // link has held for a minute -- proof it can still be updated again. If
  // it never gets there, the link-lost restart below reboots it unapproved
  // and the bootloader rolls back to the previous firmware.
  if (!appConfirmed && linkUpSince != 0 && now - linkUpSince >= APP_CONFIRM_MS) {
    appConfirmed = true;
    esp_ota_img_states_t st;
    if (esp_ota_get_state_partition(esp_ota_get_running_partition(), &st) == ESP_OK &&
        st == ESP_OTA_IMG_PENDING_VERIFY) {
      esp_ota_mark_app_valid_cancel_rollback();
      Serial.printf("Update: %s confirmed, rollback cancelled\n", FW_VERSION);
    }
  }

  const char* why = nullptr;
  unsigned long dueAt = 0;
  if (now >= SCHEDULED_RESTART_MS) {
    why = "scheduled restart";
    dueAt = SCHEDULED_RESTART_MS;
  } else if (now - linkOkAt >= LINK_LOST_RESTART_MS) {
    why = remoteWanted && WiFi.status() == WL_CONNECTED ? "broker unreachable for 10 min"
                                                        : "Wi-Fi down for 10 min";
    dueAt = linkOkAt + LINK_LOST_RESTART_MS;
  }
  if (why == nullptr) return;
  // Let an in-flight remote GIF finish, within reason.
  if (gifRx.active && now - dueAt < RESTART_GRACE_MS) return;

  Serial.printf("Restart: %s (uptime %lu s)\n", why, now / 1000UL);
  Serial.flush();
  delay(200);
  ESP.restart();
}

// ============================================================
// REMOTE FIRMWARE UPDATE
// ============================================================
// tools/fw-release.py builds the firmware, seals it as one DHE1 envelope
// (pairing key, AAD "displayhub-fw"), puts it on the static site and sends
// each board a retained, encrypted command on <root>/<id>/ota. The image is
// public but only readable by boards holding the key -- it contains
// secrets.h (Wi-Fi, broker, pairing key), so it must never be published in
// the clear.
//
// The download streams through the GCM decryptor into the inactive app
// partition. TLS certificate checks are skipped on purpose: the GCM tag is
// what proves the image came from the key holder, and the new partition is
// only made bootable after that tag verifies. On a bad or interrupted
// download nothing changes. ota_ts is persisted BEFORE rebooting, so if the
// new image fails and the bootloader rolls back, the old firmware does not
// fetch it again.
#define FW_AAD               "displayhub-fw"
#define OTA_MAX_TRIES        3
#define OTA_RETRY_MS         (10UL * 60UL * 1000UL)

static GcmStream otaGs;
static bool otaSink(const uint8_t* p, size_t n) {
  return Update.write(const_cast<uint8_t*>(p), n) == n;
}

static bool performRemoteOta(const OtaRequest& r) {
  Serial.printf("Update: downloading %s (%u bytes), heap %u\n", r.ver, r.size, ESP.getFreeHeap());
  WiFiClientSecure tls;
  tls.setInsecure();                 // integrity comes from the GCM tag, see above
  HTTPClient http;
  http.setTimeout(20000);
  if (!http.begin(tls, r.url)) return false;
  int code = http.GET();
  int len  = http.getSize();
  if (code != 200 || len != (int)r.size) {
    Serial.printf("Update: HTTP %d, length %d (want %u)\n", code, len, r.size);
    http.end();
    return false;
  }
  WiFiClient* s = http.getStreamPtr();
  uint8_t buf[1024];
  size_t  got = 0, want = (size_t)len;
  unsigned long lastByteAt = millis();
  bool ok = false, began = false;

  // Envelope head: "DHE1" | nonce 12.
  while (got < 16 && millis() - lastByteAt < 20000) {
    int n = s->read(buf + got, 16 - got);
    if (n > 0) { got += n; lastByteAt = millis(); } else vTaskDelay(5);
  }
  if (got < 16 || memcmp(buf, DHE_MAGIC, 4) != 0 || !otaGs.begin(buf + 4, String(FW_AAD))) {
    Serial.println("Update: not a DHE1 image");
    http.end();
    otaGs.release();
    return false;
  }
  if (!Update.begin(want - DHE_OVERHEAD, U_FLASH)) {
    Serial.printf("Update: begin failed (%s)\n", Update.errorString());
  } else {
    began = true;
    otaProgressPct = 0;
    while (got < want && millis() - lastByteAt < 20000) {
      size_t avail = s->available();
      if (avail == 0) { vTaskDelay(5); continue; }
      int n = s->read(buf, min(sizeof(buf), min(avail, want - got)));
      if (n <= 0) { vTaskDelay(5); continue; }
      lastByteAt = millis();
      got += n;
      if (!otaGs.feed(buf, n, otaSink)) { Serial.println("Update: write failed"); break; }
      otaProgressPct = (int)((got * 100ULL) / want);
    }
    if (got == want) {
      if (!otaGs.finish(otaSink))  Serial.println("Update: authentication FAILED, discarded");
      else if (!Update.end())      Serial.printf("Update: image rejected (%s)\n", Update.errorString());
      else                         ok = true;
    } else {
      Serial.printf("Update: stalled at %u/%u bytes\n", (unsigned)got, (unsigned)want);
    }
  }
  if (began && !ok) Update.abort();
  otaGs.release();
  http.end();
  otaProgressPct = -1;
  return ok;
}

// Network task, every iteration: run a queued update, with a few spaced
// retries per boot (the 6 h restart gives it fresh attempts after that).
void serviceRemoteOta() {
  static uint8_t       tries   = 0;
  static unsigned long retryAt = 0;
  static uint64_t      triesFor = 0;
  if (!otaReqPending) return;
  OtaRequest r;
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) { r = otaReq; xSemaphoreGive(stateMutex); }
  if (r.ts != triesFor) { triesFor = r.ts; tries = 0; retryAt = 0; }   // a newer command resets the count
  if (tries >= OTA_MAX_TRIES || (retryAt != 0 && (long)(millis() - retryAt) < 0)) return;
  tries++;
  if (performRemoteOta(r)) {
    if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) { otaTs = r.ts; xSemaphoreGive(stateMutex); }
    prefs.putULong64(NVS_KEY_OTATS, r.ts);
    Serial.printf("Update: %s installed, restarting\n", r.ver);
    Serial.flush();
    delay(300);
    ESP.restart();
  }
  retryAt = millis() + OTA_RETRY_MS;
  if (tries >= OTA_MAX_TRIES) Serial.println("Update: giving up until next restart");
}

// Background task for the slow network chores. Runs forever on core 0.
//
// Per iteration:
//   1. Restart policy (scheduled + link-lost reboots, new-firmware approval).
//   2. Run a queued remote firmware update.
//   3. Reconnect Wi-Fi if dropped.
//   4. If mode == TIME, poll Open-Meteo every 15 min (1 min retry).
//   5. Sleep 50ms.
//
// The remote link itself lives on esp-mqtt's own task (section 10).
void networkTask(void* /*param*/) {
  unsigned long lastWeatherPoll = 0;
  unsigned long weatherInterval = 5000UL;

  for (;;) {
    serviceRestartPolicy();
    if (WiFi.status() == WL_CONNECTED) serviceRemoteOta();

    // Wi-Fi babysitter. If we lost the connection, try to reconnect.
    if (WiFi.status() != WL_CONNECTED) {
      WiFi.reconnect();
      vTaskDelay(2000 / portTICK_PERIOD_MS);
      continue;
    }

    ScreenMode curMode = MODE_TIME;
    if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
      curMode = screenMode;
      xSemaphoreGive(stateMutex);
    }

    // ---- Weather (only if currently in TIME mode) ----
    unsigned long now = millis();
    if (curMode == MODE_TIME && now - lastWeatherPoll >= weatherInterval) {
      lastWeatherPoll = now;
      Weather w;
      if (fetchWeather(w)) {
        if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
          sharedWeather = w;
          xSemaphoreGive(stateMutex);
        }
        weatherInterval = 15UL * 60 * 1000UL;
      } else {
        weatherInterval = 60UL * 1000UL;
      }
    }

    vTaskDelay(50 / portTICK_PERIOD_MS);
  }
}

// ============================================================
// 16. SETUP / LOOP
// ============================================================

// One-time boot sequence:
//   1. Serial + I2C + display init
//   2. drawDots() splash while we get going
//   3. Load persisted mode, remote-link state and device id from NVS
//   4. Mount LittleFS and open the cached clip (if any)
//   5. WiFi connect (multi-network loop) — drawDots() during
//   6. NTP, spawn networkTask on core 0, start the remote link
void setup() {
  Serial.begin(115200);
  pinMode(BUTTON_PIN, INPUT_PULLUP);

  // Display init. The library resets the I2C clock to 400kHz inside
  // begin(), so we must bump it up afterwards if we want faster transfers.
  Wire.begin(SDA_PIN, SCL_PIN);
  display.begin(I2C_ADDRESS, true);
  display.setRotation(DISPLAY_ROTATION);   // case mounts the panel upside-down
  Wire.setClock(800000);
  display.setContrast(255);
  display.cp437(true);                     // makes 0xF8 render as ° in the default font

  // First visual: just the dots. From now on every "waiting" state is dots.
  drawDots();

  if (!prefs.begin(NVS_NS, false)) {
    Serial.println("NVS: prefs.begin failed; running with defaults");
  }
  uint8_t modeByte = prefs.getUChar(NVS_KEY_MODE, (uint8_t)MODE_TIME);
  if (modeByte != MODE_GIF && modeByte != MODE_MESSAGE) modeByte = (uint8_t)MODE_TIME;
  screenMode = (ScreenMode)modeByte;

  // Remote-link state (section 10).
  lastCmdTs          = prefs.getULong64(NVS_KEY_CMDTS, 0);
  remoteGifTs        = prefs.getULong64(NVS_KEY_GIFTS, 0);
  remoteMsgTs        = prefs.getULong64(NVS_KEY_MSGTS, 0);
  sharedMessage.text = prefs.getString(NVS_KEY_MSG, "");
  clipFps            = prefs.getUShort(NVS_KEY_RGFPS, 20);
  Serial.printf("NVS: mode=%s\n", modeToStr(screenMode));

  // Device identity: NVS-cached id if we have one, else derive one from the
  // chip's factory MAC (stable across reflashes) and persist it. Must
  // happen before connectWifi() below, since that sets the WiFi hostname
  // from deviceId.
  deviceId = prefs.getString(NVS_KEY_DEVID, "");
  if (deviceId.length() == 0) {
    uint64_t mac = ESP.getEfuseMac();
    uint8_t macBytes[6];
    for (int i = 0; i < 6; i++) {
      macBytes[i] = (uint8_t)(mac >> (8 * i));
    }
    int sum = 0;
    for (int i = 0; i < 6; i++) sum += macBytes[i];
    int nameIndex = sum % 12;
    char hex6[7];
    snprintf(hex6, sizeof(hex6), "%02x%02x%02x", macBytes[0], macBytes[1], macBytes[2]);
    deviceId = String(DEVICE_NAMES[nameIndex]) + "-" + String(hex6);
    prefs.putString(NVS_KEY_DEVID, deviceId);
  }
  Serial.printf("NVS: device_id=%s\n", deviceId.c_str());

  // LittleFS — needed before we try to open the cached clip.
  if (!mountLittleFS()) {
    Serial.println("LittleFS unusable — clip cache disabled");
  } else {
    openCachedClip();
  }

  // WiFi — dots stay on screen until we're connected.
  if (!connectWifi()) {
    Serial.println("WiFi: failed; halting");
    // No useful UI without WiFi; keep the dots bouncing and spin. The next
    // power cycle (or a network appearing) will retry.
    while (true) { drawDots(); delay(33); }
  }

  configTime(GMT_OFFSET_SEC, DAYLIGHT_OFFSET_SEC, NTP_SERVER);

  // From here on network chores run on core 0 and rendering on core 1
  // (this function returns to the Arduino loop()).
  stateMutex     = xSemaphoreCreateMutex();
  modeApplyMutex = xSemaphoreCreateMutex();
  xTaskCreatePinnedToCore(
      networkTask, "network", 16384, nullptr, 1, nullptr, 0 /* core 0 */);

  // Remote link last: its event handler uses both mutexes above.
  startRemoteLink();
}


// MODE_TIME dispatch, split out of loop()'s render switch to keep it
// readable. Repaints only when something visible changed (minute roll,
// jitter, weather update, mode switch) — same gating the v1
// idle screen had, important because clearDisplay()+display() is a 1 KB I2C
// transfer we don't want to pay every frame for an otherwise-static screen.
void renderTimeMode(const Weather& localWeather, bool modeChanged) {
  static int  lastMin     = -1;
  static int  lastJit     = -2;
  static int  lastTemp    = -1000;
  static int  lastCode    = -1;
  static bool lastWxValid = false;

  struct tm ti;
  int  curMin   = getLocalTime(&ti, 5) ? ti.tm_min : -1;
  int  curJit   = burninOffset();
  int  curTemp  = (int)roundf(localWeather.temperature);
  int  curCode  = localWeather.code;
  bool curValid = localWeather.valid;
  bool changed  = modeChanged
               || curMin   != lastMin
               || curJit   != lastJit
               || curTemp  != lastTemp
               || curCode  != lastCode
               || curValid != lastWxValid;
  if (changed) {
    drawTimeScreen(localWeather);
    lastMin     = curMin;
    lastJit     = curJit;
    lastTemp    = curTemp;
    lastCode    = curCode;
    lastWxValid = curValid;
  }
}

// MODE_MESSAGE screen: only the message text (no sender name), centred in the
// bezel-safe area -- in FreeSansBold9pt7b if the whole text
// fits (and no single word is wider than the screen), otherwise the default
// 5x7 font (pitch 8, up to 7 lines). Text that still doesn't fit is
// paginated: pages of wrapped lines cycle every MSG_PAGE_MS. Shifted with
// burninOffset() like the clock, since a message can sit for days.
static const int MSG_BEZEL_TOP = 7;     // the case crops the top ~6 rows
static const int MSG_MAX_W     = SCREEN_WIDTH - 4;
// FreeSansBold9pt7b: ascent ~13, descent ~4-5, so an 18 px pitch keeps
// descenders off the next line's caps. Three lines fit the bezel-cropped
// area (57 px); the small font gets 7 lines of 8 px.
static const int MSG_BIG_PITCH   = 18;
static const int MSG_BIG_ASCENT  = 13;
static const int MSG_SMALL_PITCH = 8;
static const int MSG_SMALL_MAXLN = 7;
static const int MSG_MAX_LINES   = 24;  // 200 chars wraps to < 24 small lines
static const unsigned long MSG_PAGE_MS = 4000;

struct MsgLayout {
  String text;             // what this layout was computed for
  bool   big      = false;
  int    top      = 0;     // y where the body area starts
  int    avail    = 0;
  int    perPage  = 1;     // lines per page
  int    n        = 0;     // total wrapped lines
  int    pages    = 1;
  String lines[MSG_MAX_LINES];
};

// True when every space-separated word fits `maxW` in `font` on its own.
static bool wordsFit(const String& text, int maxW, const GFXfont* font) {
  int start = 0, n = text.length();
  while (start < n) {
    int sp = text.indexOf(' ', start);
    if (sp < 0) sp = n;
    if (sp > start && measureWidth(text.substring(start, sp), font, 1) > maxW) return false;
    start = sp + 1;
  }
  return true;
}

static void layoutMessage(const MessageState& m, MsgLayout& L) {
  L.text = m.text;
  L.top  = MSG_BEZEL_TOP;
  display.setFont();
  display.setTextSize(1);
  L.avail = SCREEN_HEIGHT - L.top;

  int bigLines = L.avail / MSG_BIG_PITCH;
  L.big = bigLines > 0 && wordsFit(m.text, MSG_MAX_W, &FreeSansBold9pt7b)
       && wrapText(m.text, MSG_MAX_W, bigLines, L.lines, &L.n, &FreeSansBold9pt7b);
  if (L.big) {
    L.perPage = bigLines;
    L.pages   = 1;
    return;
  }
  L.perPage = min(L.avail / MSG_SMALL_PITCH, MSG_SMALL_MAXLN);
  wrapText(m.text, MSG_MAX_W, MSG_MAX_LINES, L.lines, &L.n);
  L.pages = max(1, (L.n + L.perPage - 1) / L.perPage);
}

static void drawMessageScreen(const MsgLayout& L, int page) {
  int jx = burninOffset();
  display.clearDisplay();
  display.setTextColor(SH110X_WHITE);
  display.setTextSize(1);

  int first = page * L.perPage;
  int cnt   = min(L.perPage, L.n - first);
  if (cnt < 0) cnt = 0;
  const GFXfont* font = L.big ? &FreeSansBold9pt7b : nullptr;
  int pitch = L.big ? MSG_BIG_PITCH : MSG_SMALL_PITCH;
  // Centre the page's block vertically; multi-page text keeps every page at
  // the full-page origin so lines don't jump between pages.
  int blockLines = (L.pages > 1) ? L.perPage : cnt;
  int y0 = L.top + (L.avail - blockLines * pitch) / 2;
  display.setFont(font);
  for (int i = 0; i < cnt; i++) {
    const String& ln = L.lines[first + i];
    int w = measureWidth(ln, font, 1);
    int y = y0 + i * pitch + (L.big ? MSG_BIG_ASCENT : 0);
    display.setCursor((SCREEN_WIDTH - w) / 2 + jx, y);
    display.print(ln);
  }
  display.setFont();
  display.display();
}

// MODE_MESSAGE dispatch. Static between changes, so repaint only when the
// message, the page, the burn-in step or the mode changes -- same gating as
// TIME. The wrap is O(n^2) in text length, so it's cached per message.
void renderMessageMode(const MessageState& m, bool modeChanged) {
  static MsgLayout     L;
  static bool          haveLayout = false;
  static unsigned long pageStart  = 0;
  static int           lastJit = -2, lastPage = -1;

  if (m.text.length() == 0) {   // nothing left yet -> dots, the usual "nothing to show"
    drawDots();
    lastJit = -2;
    haveLayout = false;
    return;
  }
  if (!haveLayout || m.text != L.text) {
    layoutMessage(m, L);
    haveLayout = true;
    pageStart  = millis();
    lastPage   = -1;
  }
  if (modeChanged) pageStart = millis();   // start from page 1 on each entry
  int page = (L.pages > 1) ? (int)(((millis() - pageStart) / MSG_PAGE_MS) % L.pages) : 0;
  int jit  = burninOffset();
  if (modeChanged || jit != lastJit || page != lastPage) {
    drawMessageScreen(L, page);
    lastJit  = jit;
    lastPage = page;
  }
}


// Render-loop half of the clip-swap handshake (see requestClipRelease). Must
// run every loop() iteration -- including while the display is asleep, or the
// writer times out and deletes a file the decoder still has open.
//   swapPending : the writer wants the decoder closed -> close it, ack idle.
//   refreshClip : a new /clip.bin is in place -> re-open it.
static void serviceClipSwap(bool swapPending, bool refreshClip) {
  if (swapPending) {
    if (gClipReady || gClip.isOpen()) {
      gClip.close();
      gClipReady = false;
    }
    clipDecoderIdle = true;
  } else if (refreshClip) {
    Serial.println("Render: clip refreshed; reopening decoder");
    clipDecoderIdle = false;
    openCachedClip();
  }
}

// Render loop, runs forever on core 1.
//
// Per iteration:
//   1. Poll the BOOT button — toggle displayAsleep on press.
//   2. If asleep, only service the clip-swap handshake.
//   3. If a firmware update is downloading, show its progress.
//   4. Frame pace — sleep until the next 16 ms slot.
//   5. Update brightness (once a minute).
//   6. Snapshot shared state under the mutex; service the clip swap.
//   7. Dispatch on screenMode -> TIME / GIF / MESSAGE.
void loop() {
  static unsigned long lastDrawAt        = 0;
  static unsigned long lastBrightnessAt  = 0;
  static int           lastBtnState      = HIGH;

  // ---- BOOT button: toggle display sleep on press (simple debounced edge) ----
  int btnState = digitalRead(BUTTON_PIN);
  if (lastBtnState == HIGH && btnState == LOW) {
    delay(40);  // crude debounce
    if (digitalRead(BUTTON_PIN) == LOW) {
      displayAsleep = !displayAsleep;
      if (displayAsleep) {
        display.clearDisplay();
        display.display();
        display.setContrast(0);
      } else {
        updateBrightness();
      }
    }
  }
  lastBtnState = btnState;

  if (displayAsleep) {
    bool aSwap = false, aRefresh = false;
    if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
      aSwap         = clipSwapPending;
      aRefresh      = clipRefreshed;
      clipRefreshed = false;
      xSemaphoreGive(stateMutex);
    }
    serviceClipSwap(aSwap, aRefresh);
    delay(aSwap ? 10 : 80);   // answer a pending release quickly
    return;
  }

  // ---- remote firmware update in progress: show it, draw nothing else ----
  int otaPct = otaProgressPct;
  if (otaPct >= 0) {
    static int shownPct = -1;
    if (otaPct != shownPct) {
      shownPct = otaPct;
      char b[24];
      snprintf(b, sizeof(b), "Updating %d%%", otaPct);
      display.clearDisplay();
      drawCenteredDefault(b, 28);
      display.display();
    }
    delay(100);
    return;
  }

  // ---- frame pacing: sleep until next 16ms slot ----
  unsigned long now = millis();
  unsigned long elapsed = now - lastDrawAt;
  if (elapsed < FRAME_MS) {
    delay(FRAME_MS - elapsed);
    return;
  }
  lastDrawAt = millis();

  // ---- update brightness once a minute ----
  if (millis() - lastBrightnessAt > 60000UL) {
    lastBrightnessAt = millis();
    updateBrightness();
  }

  // ---- snapshot shared state and clip-refresh flag under the mutex ----
  Weather       localWeather;
  MessageState  localMessage;
  ScreenMode    localMode    = MODE_TIME;
  bool          refreshClip  = false;
  bool          swapPending  = false;
  if (xSemaphoreTake(stateMutex, portMAX_DELAY) == pdTRUE) {
    localWeather  = sharedWeather;
    localMessage  = sharedMessage;
    localMode     = screenMode;
    refreshClip   = clipRefreshed;
    clipRefreshed = false;
    swapPending   = clipSwapPending;
    xSemaphoreGive(stateMutex);
  }

  // Clip-swap handshake (see serviceClipSwap). Until the new clip is ready we
  // show the dots placeholder (gClipReady == false).
  serviceClipSwap(swapPending, refreshClip);

  // TIME and MESSAGE only repaint when something visible changed — we don't
  // want to push 1 KB over I2C at 60 FPS for a static screen. GIF mode
  // self-rate-limits inside drawGifScreen.
  static ScreenMode lastMode    = (ScreenMode)0xFF;
  bool              modeChanged = (localMode != lastMode);

  switch (localMode) {
    case MODE_GIF:     drawGifScreen();                                break;
    case MODE_TIME:    renderTimeMode(localWeather, modeChanged);      break;
    case MODE_MESSAGE: renderMessageMode(localMessage, modeChanged);   break;
  }
  lastMode = localMode;
}
