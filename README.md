# Little Screens

Two little OLED clocks, on two different Wi-Fi networks, that you can send
messages and GIFs to from a web page. Everything is end-to-end encrypted, and
the clocks update their own firmware over the internet.

- **Time** — date, clock and the local weather. The default screen.
- **GIF** — any GIF, converted in the browser to 128×64 one-bit frames.
- **Message** — a short note, laid out to fit the screen.

## How it fits together

```
 phone / laptop                                     ESP32 + 1.3" OLED (any Wi-Fi)
 web/ (static page) ──wss──►  MQTT broker  ◄──mqtts──  firmware (src/)
 converts + encrypts        (HiveMQ Cloud,             decrypts, stores,
                             retained msgs)            draws
```

- **No server of my own.** The page is static (GitHub Pages) and the clocks
  make an outbound TLS connection to a free cloud MQTT broker. Every command is
  a *retained* message, so a clock that was unplugged picks up what it missed
  when it comes back.
- **End-to-end encrypted.** Payloads are AES-256-GCM with a key that lives
  only in the pairing code, the browser and the two clocks; the topic name is
  the AAD, so a message can't be replayed onto another clock. The broker sees
  ciphertext and an online/offline flag.
- **GIFs stream straight to flash.** A clip is XOR-delta + PackBits encoded
  in the browser (`web/oled.js`), arrives in MQTT fragments, is decrypted
  block-by-block into `/clip.tmp`, and only replaces the old clip once the
  GCM tag verifies.
- **Over-the-internet updates with rollback.** `tools/fw-release.py` seals the
  firmware with the pairing key, publishes it to `web/fw/`, and tells each
  clock where it is. The clock writes it to the spare app partition, boots it
  "pending verify", and only keeps it once it has held the broker link for a
  minute — otherwise the bootloader rolls back.

## Layout

```
src/        ESP32 firmware (PlatformIO, Arduino framework)
web/        the sender page, deployed to GitHub Pages; web/fw/ holds sealed firmware
tools/      fw-release.py, the codec + crypto twins (rle_codec.py, dhe1.py),
            gif_to_oled.py (reference converter), remote-sim.py (virtual clock)
tests/      pytest suite; cross-checks the JS and Python twins against each other
docs/       design notes
```

## Building

Hardware: ESP32 DevKit v1 and a 1.3" SH1106 I2C OLED (SCL → GPIO18,
SDA → GPIO19). The panel is mounted upside down (`DISPLAY_ROTATION 2`).

```bash
cp src/secrets.example.h src/secrets.h   # then fill it in — it is gitignored
pio run -t upload                         # first flash over USB
python tools/fw-release.py                # every later update, over the internet
python tools/fw-release.py --list         # each clock's online state + firmware
```

Tests: `pip install pytest cryptography pillow numpy paho-mqtt`, Node on the
path, then `pytest tests`.

## Security notes

- `src/secrets.h` (Wi-Fi, broker login, pairing key) is never committed.
  Firmware binaries contain it, which is why `web/fw/` only ever holds
  encrypted images.
- The pairing code holds the key: share it privately.
- TLS certificate checks are skipped for the firmware download on purpose —
  integrity comes from the GCM tag, checked before the image can boot.
