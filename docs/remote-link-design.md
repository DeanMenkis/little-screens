# Remote link: messages, GIFs and time across Wi-Fi networks

2026-11-04. Written when the remote link was added to the original
LAN-controlled clock; the LAN server, Spotify and Claude modes have since
been removed, and the remote link is now the only way in.

## Goal

Two displays on different Wi-Fi networks can
leave each other **messages** and **GIFs**, or just **show the time** —
controlled from a phone or laptop with **nothing to install** (open a URL).

## Architecture

```
 phone / laptop browser                         ESP32 display (any Wi-Fi)
 web/index.html  ──wss:8884──►  HiveMQ Cloud  ◄──mqtts:8883──  esp-mqtt task
 (MQTT.js, converter,           free tier,                     subscribes to
  RLEX encoder)                 retained msgs                  its own topics
```

- Broker: HiveMQ Cloud Serverless (free: 100 connections, 10 GB/month,
  5 MB max message, TLS only, WebSockets on 8884 path `/mqtt`).
- Both sides connect **outbound**, so no port forwarding, works on any Wi-Fi.
- Credentials: the device has its own (in `secrets.h`); the web app asks for
  one on first run and keeps it in `localStorage`. No secrets in the repo or
  in the hosted page.

## Wire protocol (implemented in firmware — commit 1ca17d7)

Topics under `<root>/<deviceId>/`, `root` default `displayhub`, deviceId like
`Mabel-a1b2c3`:

| Topic | Dir | Retained | Payload |
|---|---|---|---|
| `gif` | → device | yes | binary: `"DHG1"` · ts u64 LE · fps u16 LE · from_len u8 · from (UTF-8) · RLEX blob |
| `msg` | → device | yes | JSON `{"ts":<ms>,"from":"Dean","text":"..."}` (text ≤ 200 chars; empty text = clear) |
| `mode` | → device | yes | JSON `{"ts":<ms>,"mode":"TIME"\|"GIF"\|"MESSAGE"}` |
| `status` | device → | yes | JSON `{"online":true,"mode":"TIME","gif_ts":<ms>,"msg_ts":<ms>,"cmd_ts":<ms>}` (`cmd_ts` = ts of the newest applied remote command); LWT `{"online":false}` |

- `ts` = sender's `Date.now()`. Device stores content only if `ts` is newer
  than what it holds, and switches screen only if `ts` is newer than the last
  applied command — so retained replays on every reconnect are no-ops, and
  replays arriving in any order converge on the newest intent.
- Receiving a GIF switches to GIF mode; receiving a message switches to
  MESSAGE mode; `mode` switches explicitly.
- "Delivered" = the device's `status.gif_ts` / `msg_ts` equals what was sent;
  for a mode command, `status.cmd_ts >= ` the sent ts (falls back to comparing
  `status.mode` when `cmd_ts` is absent, i.e. older firmware). The status is
  republished on every applied command, even when the mode did not change.
- Sender clock skew: the web sender uses `ts = max(Date.now(), highest ts seen
  in that display's status (gif_ts/msg_ts/cmd_ts) + 1)` so a phone clock that
  runs behind cannot be silently ignored by the ts gating.
- RLEX = `tools/rle_codec.py` (128×64 1bpp, row-major, MSB-first, bit set =
  lit pixel). Max remote GIF 900 KB (LittleFS partition); aim for < 300 KB.
- Text is rendered with ASCII-only fonts: the sender should strip/replace
  emoji and non-Latin-1 characters (device turns them into `?`).

## Workstreams

### A. GIF → 1-bit converter (Python reference) — `tools/gif_to_oled.py`

Colour GIFs must become **readable, high-quality** 128×64 monochrome that
keeps outlines and key details. Test input: `tests/fixtures/bunny.gif`
(480×270, 81 frames @ 170 ms, cartoon bunny with dark outlines on flat
green background).

Requirements:
- Composite GIF frames correctly (disposal methods, partial frames).
- Fit 128×64 preserving aspect (letterbox; 480×270 → ~114×64 centred).
- Background detection/removal (flat backgrounds go black on the OLED).
- Line-art aware: dark outlines must survive the downscale as continuous
  lit strokes (naïve resize+threshold breaks thin lines). Suggested: extract
  outlines/edges at full resolution, downscale by coverage (max-pool-ish) so
  a stroke never vanishes, then combine with a subject fill/shading
  (e.g. ordered or Atkinson dither of interior tone, or hollow) chosen for
  legibility. Interior details (eyes, blush, tail swirl) should read.
- Temporal stability: no shimmering between frames (dither noise flicker
  looks awful on OLED) — e.g. ordered/Bayer dither or stable thresholds.
- Presets: `lineart` (default for cartoons), `photo` (dithered), `threshold`
  (plain cut); invert option.
- Timing: honour per-frame delays by resampling to one fixed fps (1–30)
  with duplicated frames (duplicates cost ~nothing in XOR-delta).
- Outputs: RLEX blob, fps, and a PNG preview (contact sheet at 4× scale,
  pixel-faithful) for human review.
- Pure Pillow + numpy. Tests in `tests/test_gif_to_oled.py`.

### B. Web sender — `web/`

Single static site, no build step, no install, works from a phone:
- `web/index.html` (+ `web/oled.js` classic script exporting the converter
  port, RLEX encoder and DHG1 packer, also `require`-able from Node for
  tests). CDN deps pinned to exact versions from cdn.jsdelivr.net / unpkg
  (MQTT.js, gifuct-js).
- First run: broker host, username, password, "your name". Stored locally.
- Lists displays from retained `+/status` (online dot, current mode, local
  nicknames). Pick a target.
- Three actions: **Message** (textarea, ≤ 200 chars, live 128×64 preview),
  **GIF** (pick file → converter with preset/threshold/invert controls →
  animated pixel-exact preview at 3–4× → send), **Time** (one tap).
- Shows sending progress and "Delivered ✓" from status.
- Mobile-first, works at 360 px wide, add-to-home-screen friendly.
- Converter is a bit-exact port of `tools/gif_to_oled.py` (presets `lineart`
  (default), `photo`, `threshold`; same fps/resampling rule, auto fps capped
  at 20); `tests/test_web_oled.py` asserts identical frames on bunny.gif.

### C. Test harness

- `tools/remote-sim.py`: a virtual display — subscribes like the firmware
  (same topic layout), applies the same ts rules, decodes RLEX, writes PNG
  previews, publishes status/LWT. Lets the whole flow be tested without
  hardware. paho-mqtt.
- Node tests for `web/oled.js`: RLEX output decodes with
  `tools/rle_codec.py`; DHG1 header layout; converter parity with Python.
- An end-to-end smoke test against the public `test.mosquitto.org` broker
  (non-sensitive test data only, random topic root).

### D. Review

Every workstream gets an independent review pass (correctness, protocol
conformance with this doc, firmware concurrency), then a revision pass,
looping until clean.

## v2 (2026-11-04, after first hardware test) — supersedes parts above

User feedback: only two people use this, each owns one display; privacy
matters; prefers a small installed app over a hosted web page.

### Product changes
- **No sender name on the display.** Message screen shows only the text;
  no "GIF from X" toast. (`from` stays in the payloads, ignored by firmware,
  so older senders still work.)
- **Two-display model.** The app knows exactly two displays: **Mine** and
  **Theirs**. Theirs: send message / GIF / show time. Mine: shows what my
  display is currently showing, and **Dismiss → Clock** / **Dismiss → Last
  GIF** (plain `mode` commands; the last GIF stays cached on the device).
- **Web app (decided: stays a web app, no desktop app).** `web/` remains
  the app, but with all JS dependencies **vendored** into `web/vendor/`
  (pinned, checksummed) so the page makes no request except to the broker —
  no CDN. Pairing data lives in the browser's `localStorage` on each person's
  own device. Hosted as a static site (GitHub Pages) — the page contains no
  secrets.
- **Pairing code.** One string pasted into each app on first run:
  `DH1:` + base64url(JSON `{"v":1,"host":..,"user":..,"pass":..,"root":..,
  "key":<base64 32 bytes>,"devices":[idA,idB]}`); each app then picks which
  of the two devices is "Mine". The same key goes into both displays'
  `secrets.h` as `PAIR_KEY_HEX`.

### End-to-end encryption (broker can't read anything)
- Every payload on `gif`, `msg`, `mode`, `status` is wrapped:
  `"DHE1"` · nonce (12 random bytes) · AES-256-GCM ciphertext · tag (16).
  AAD = the full topic string (binds a payload to its device + kind, so it
  can't be replayed onto another topic). Plaintext = the v1 payload unchanged
  (JSON for msg/mode/status, the `DHG1` blob for gif).
- Firmware with `PAIR_KEY_HEX` set **rejects** unencrypted payloads; without
  it, accepts plaintext (dev/test mode, as today).
- GIF decrypt is streamed fragment-by-fragment (mbedtls GCM update in
  16-byte-multiple chunks) into `/clip.tmp`; the tag is checked at the end
  and only a verified file is renamed onto `/clip.bin` — nothing unverified
  is ever played. Header fields (ts, fps) are inside the ciphertext, so the
  ts gate runs on the first decrypted block.
- LWT stays plaintext `{"online":false}` (it's fixed at connect time); the
  app treats exactly that plaintext as "offline" and requires encryption for
  everything else. Online/offline is the only thing the broker learns.
- Replay of old ciphertext is harmless: ts gating rejects it.

## Not now

- 2.8" SPI TFT (colour) — protocol leaves room: a future `DHG2` header can
  carry width/height/format.
- Wi-Fi provisioning (captive portal) — for now every network a clock will
  live on is added to `WIFI_NETWORKS` before flashing.
- Physical controls on the device.
