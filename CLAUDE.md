# Little Screens — CLAUDE.md

ESP32-driven 1.3" OLED clocks with three exclusive screen modes (TIME / GIF / MESSAGE), driven entirely over an encrypted MQTT "remote link" from the static web page in `web/`. Mode is sticky across reboots via NVS; the GIF lives in LittleFS. Built with PlatformIO + Arduino framework.

This repo used to be two (a private firmware repo with a LAN controller server, Spotify and Claude Code modes, and a public site repo). Those features were removed; NVS keys and enum values they used are left reserved, not reused.

---

## Commands

```bash
pio run                                   # build
pio run -t upload                         # USB upload (first flash, or recovery)
pio device monitor -b 115200              # serial monitor
python tools/fw-release.py                # update every clock OVER THE INTERNET — see Remote Firmware Update
python tools/fw-release.py --list         # each clock's online state + firmware version
pytest tests                              # needs pytest cryptography pillow numpy paho-mqtt + node
python tests/e2e_remote.py                # end-to-end against a real broker (not collected by pytest)
```

There is no LAN OTA any more: first flash is USB, every later one is `fw-release.py`.

---

## Hardware

- **Board:** ESP32 DevKit v1 (CP2102 USB-serial)
- **Display:** 1.3" SH1106 I2C OLED, 128x64 mono, **mounted upside-down in the case** — `display.setRotation(2)` at boot
- **Wiring:** VCC→VIN, GND→GND, **SCL→GPIO18**, **SDA→GPIO19**
- **User input:** BOOT button (GPIO0) — short press toggles display sleep

The case bezel **crops the top ~6 pixels** of the panel. All Y coordinates are tuned to clear this.

---

## Project Structure

```
src/main.cpp              entire firmware
src/rle_decoder.h         ClipDecoder — port of tools/rle_codec.py
src/mqtt_ca.h             default broker root CA (ISRG Root X1)
src/secrets.h             gitignored — real wifi/broker/key/location
src/secrets.example.h     committed template
web/                      sender page (index.html, app.js, crypto.js, oled.js, vendor/), deployed to Pages
web/fw/                   sealed (encrypted) firmware images, written by fw-release.py
tools/fw-release.py       build + seal + publish + send firmware update
tools/fw_version.py       pre-build script: FW_VERSION = git describe
tools/rle_codec.py        XOR-delta + PackBits codec (canonical spec)
tools/dhe1.py             DHE1 envelope (AES-256-GCM) — Python twin of firmware + web/crypto.js
tools/gif_to_oled.py      reference GIF -> 1-bit converter; web/oled.js is tested against it
tools/remote-sim.py       virtual clock on the broker, for testing the page
tests/                    pytest; tests/js/*_cli.js drive the web code under Node
docs/remote-link-design.md
.github/workflows/pages.yml   deploys web/ on push to main
```

---

## Architecture

| Task | Core | Touches |
|---|---|---|
| `networkTask` | 0 | Wi-Fi reconnect, Open-Meteo (TIME mode only, 15 min), remote firmware download, restart policy |
| esp-mqtt task | any | all remote-link receive handling, GIF write to LittleFS, NVS for remote state |
| `statusPublisherTask` | any | the only caller of `esp_mqtt_client_publish` (see below) |
| `loop()` (render) | 1 | display buffer, mutex-snapshotted state, `ClipDecoder` (LittleFS read) |

Shared state is behind `stateMutex`; `applyMode()` is serialised by `modeApplyMutex`. The `ClipDecoder` is render-loop-only — the MQTT task asks it to release `/clip.bin` (`requestClipRelease` / `clipSwapPending` / `clipDecoderIdle`), writes `/clip.tmp`, renames, then sets `clipRefreshed`. `serviceClipSwap` runs in `loop()` even while the display is asleep.

---

## Screen Modes

| Mode | Numeric (NVS) | Behaviour |
|---|---|---|
| `MODE_GIF`     | 0 | Cached `/clip.bin` at `clipFps`; three dots if none. |
| `MODE_TIME`    | 1 | Date + big clock + weather. **Default.** |
| —              | 2, 3 | Reserved (were SPOTIFY, CLAUDE). Boots into TIME if found in NVS. |
| `MODE_MESSAGE` | 4 | Latest message: text only, centred. Big font if it all fits and no word is wider than the screen; else 5x7 (pitch 8, <= 7 lines), paginated every 4 s. Three dots when empty. |

**Do not renumber the enum** — the values are on-flash.

---

## Remote Link (MQTT over TLS)

Enabled by `MQTT_URI` in `secrets.h`. The board holds an outbound TLS connection to a cloud broker and subscribes to retained topics under `<MQTT_TOPIC_ROOT>/<deviceId>/`: `gif` (binary, `DHG1` header + RLEX blob, streamed fragment-by-fragment to `/clip.tmp`), `msg`, `mode` and `ota` (JSON), and publishes a retained `status` (`online`, `mode`, `gif_ts`, `msg_ts`, `cmd_ts`, `fw`, `ota_ts`). Full design: `docs/remote-link-design.md`.

- **No sender name** is shown; `from` in payloads is parsed past and ignored.
- **End-to-end encryption**: `PAIR_KEY_HEX` (64 hex chars) enables it. Every payload is `"DHE1" | nonce 12 | AES-256-GCM ciphertext | tag 16`, AAD = full topic string; with a key set, plaintext payloads are rejected. The GIF is stream-decrypted (`GcmStream`: holds back the trailing 16-31 bytes, `update()` in 16-byte multiples); the DHG1 header checks run on the first decrypted bytes before `/clip.bin` is touched, and the rename happens only after the tag verifies. LWT stays plaintext `{"online":false}`. Twins + vectors: `tools/dhe1.py`, `web/crypto.js`, `tests/fixtures/dhe1_vectors.json`.
- Every command carries the sender's `ts` (ms); anything not newer than what the board has is ignored, so retained replays on reconnect are idempotent. A `ts` more than 24 h ahead of SNTP time is rejected so it can't wedge the board.
- A failed GIF transfer after the old clip was deleted clears `gif_ts`, so the retained GIF is accepted again on reconnect.
- Empty message = clear: stored, and if the board is on MESSAGE it goes to TIME.
- esp-mqtt's api lock is held during receives, so only the MQTT task touches the client directly; everything else sets `statusDirty` and `statusPublisherTask` publishes. Keepalive is 90 s for the same reason.
- **Self-restart** (`serviceRestartPolicy`): reboot every 6 h of uptime, and after 10 min without Wi-Fi or the broker. A GIF mid-transfer gets up to 5 min to finish first.

### Remote Firmware Update

`tools/fw-release.py` builds, seals `firmware.bin` as one DHE1 envelope (AAD `displayhub-fw`), commits it to `web/fw/<git-describe>.dhe` and pushes (run it from `main` — the Pages workflow deploys on push to main), waits for Pages to serve it, then publishes a retained encrypted `{"ts","url","ver","size"}` on `<root>/<id>/ota` and watches `status` for the new `fw`. It needs the real `src/secrets.h` (broker + key).

- Firmware: `handleRemoteOtaCmd` (MQTT task) queues it; `serviceRemoteOta` (network task) streams HTTPS → `GcmStream` → `Update`. TLS cert checks skipped deliberately — the GCM tag is the integrity check. 3 tries per boot, 10 min apart. Requires `PAIR_KEY_HEX`.
- **Rollback:** `verifyRollbackLater()` returns true, so a new image boots pending-verify and is confirmed only after the Wi-Fi + broker link has held 60 s. Otherwise the link-lost restart reboots it unconfirmed and the bootloader restores the previous firmware.
- The firmware URL is `https://deanmenkis.github.io/little-screens/fw/…` — **the Pages URL is part of the protocol**; clocks in the field fetch from it.

---

## Clip Format (RLEX)

`/clip.bin` holds **XOR-delta + PackBits-RLE** compressed 128×64 1-bpp frames. Canonical spec: `tools/rle_codec.py`; C++ port `src/rle_decoder.h`; JS encoder `web/oled.js`.

```
8-byte header:   b'RLEX' | version=1 | kf_interval | frame_count (uint16 LE)
Index table:     frame_count × uint32 LE — byte offset of each frame
Per frame:       type (0 key / 1 delta) | payload_len uint16 LE | PackBits payload
```

`LittleFS.rename()` won't overwrite, so the old file is removed first. The partition fits one clip (~900 KB cap).

---

## Persistence (NVS namespace `displayhub`)

| Key | Type | Purpose |
|---|---|---|
| `mode`    | `uint8`  | Persisted screen mode (default 1 = TIME) |
| `dev_id`  | `string` | Device id, auto-derived on first boot |
| `cmd_ts`  | `uint64` | ts of the newest command that changed the screen |
| `gif_ts`  | `uint64` | ts of the GIF in `/clip.bin` (0 once lost) |
| `msg_ts` / `msg_txt` | `uint64` / `string` | Stored message |
| `rg_fps`  | `uint16` | Playback rate of the GIF in `/clip.bin` |
| `ota_ts`  | `uint64` | ts of the newest `ota` command acted on (persisted before the reboot, so a rolled-back board doesn't refetch) |

Unused leftovers from older firmware: `clip_id`, `srv`, `srv_seq`, `srv_dm`, `rg_on`. Don't reuse those names.

**Device id:** first boot reads `ESP.getEfuseMac()`, picks a name from a fixed 12-entry pool (`Alfred, Mabel, Cornelius, …`) via `(sum of MAC bytes) % 12`, and appends the MAC's low 3 bytes as hex — e.g. `Mabel-a1b2c3`. Never reorder the pool. The id is the MQTT client id, topic segment and Wi-Fi hostname.

---

## Display Layout

**TIME:** date (5x7, y=12) · time + AM/PM (FreeSansBold12pt7b + 9pt, baseline y=40) · weather (5x7, y=55). Anti-burn-in jitter ±1 px per minute on a 4-step cycle. Repaints only on change.

**Dots:** three bouncing dots — boot, GIF with no clip, MESSAGE with no text.

**Brightness:** contrast 8 overnight (23–6), 64 at dusk/dawn, 255 by day.

---

## Gotchas

- **I2C clock = 800kHz**, set **after** `display.begin()` (the library resets it).
- **`display.cp437(true)`** so `0xF8` renders as `°` in the 5x7 font.
- **Text sanitizing:** `sanitizeText` (UTF-8 → Latin-1 + typographic folds) then `foldToAscii` — GFX fonts have no glyphs above 0x7E.
- **Open-Meteo:** plain HTTP + `useHTTP10(true)` + `getString()` (chunked responses broke the streaming parse).
- **Timezone:** `-7*3600 / 0` — BC permanent PDT, no DST flip.
- Don't add plaintext anything to `web/fw/` — firmware images contain `secrets.h`.
