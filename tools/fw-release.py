#!/usr/bin/env python3
"""fw-release.py -- update every clock's firmware over the internet.

    python tools/fw-release.py                          # build, publish, send
    python tools/fw-release.py --devices Mabel-a1b2c3
    python tools/fw-release.py --list                   # who's out there, on what

Steps:
  1. Build with PlatformIO (skip with --no-build). FW_VERSION is `git describe`,
     so commit first: a "-dirty" version is refused unless --allow-dirty.
  2. Seal .pio/build/<env>/firmware.bin as ONE DHE1 envelope with the pairing
     key (AAD "displayhub-fw"). The binary contains secrets.h, so only the
     encrypted copy ever leaves this machine.
  3. Put it in web/fw/<version>.dhe (older .dhe files removed), commit and
     push it (the Pages workflow deploys web/ on every push to main), and
     wait until GitHub Pages serves it. Run it from main.
  4. Publish a retained, encrypted command on <root>/<id>/ota to each clock:
     {"ts","url","ver","size"}. A clock that is offline picks it up when it
     reconnects -- the broker is the mailbox.
  5. Watch the clocks' status topics until each reports the new "fw".

The firmware side is "REMOTE FIRMWARE UPDATE" in src/main.cpp: it checks the
GCM tag before the new image can boot, and rolls back by itself if the new
image can't hold the broker link for a minute.

Broker, credentials, topic root and key come from src/secrets.h.
Needs: paho-mqtt (1.x or 2.x), cryptography.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import dhe1  # noqa: E402

FW_AAD = "displayhub-fw"
PIO_ENV = "esp32doit-devkit-v1"


def die(msg: str) -> None:
    print("error: " + msg, file=sys.stderr)
    sys.exit(1)


def run(cmd, cwd=None, capture=False) -> str:
    r = subprocess.run(cmd, cwd=cwd, text=True,
                       stdout=subprocess.PIPE if capture else None)
    if r.returncode != 0:
        die("command failed: " + " ".join(map(str, cmd)))
    return (r.stdout or "").strip()


# ---------------------------------------------------------------- secrets ---
def read_secrets() -> dict:
    text = (ROOT / "src" / "secrets.h").read_text()
    out = {}
    for m in re.finditer(r'^\s*#define\s+(\w+)\s+"([^"]*)"', text, re.M):
        out[m.group(1)] = m.group(2)
    for k in ("MQTT_URI", "PAIR_KEY_HEX"):
        if not out.get(k):
            die(k + " is not set in src/secrets.h")
    out.setdefault("MQTT_TOPIC_ROOT", "displayhub")
    out.setdefault("MQTT_USER", "")
    out.setdefault("MQTT_PASS", "")
    return out


# ------------------------------------------------------------------- mqtt ---
def mqtt_connect(sec: dict):
    import paho.mqtt.client as mqtt
    u = urlparse(sec["MQTT_URI"])
    ws = u.scheme in ("ws", "wss")
    tls = u.scheme in ("mqtts", "wss", "ssl")
    port = u.port or {"mqtt": 1883, "mqtts": 8883, "ws": 80, "wss": 443}.get(u.scheme, 8883)
    kw = {"client_id": "fw-release-%d" % int(time.time()),
          "transport": "websockets" if ws else "tcp"}
    try:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, **kw)
    except AttributeError:          # paho 1.x
        c = mqtt.Client(**kw)
    if ws:
        c.ws_set_options(path=u.path or "/mqtt")
    if tls:
        c.tls_set(cert_reqs=ssl.CERT_REQUIRED)
    if sec["MQTT_USER"]:
        c.username_pw_set(sec["MQTT_USER"], sec["MQTT_PASS"])
    connected = threading.Event()
    c.on_connect = lambda *a: connected.set()
    c.connect(u.hostname, port, keepalive=60)
    c.loop_start()
    if not connected.wait(15):
        die("could not connect to the broker")
    return c


def read_statuses(c, sec: dict, key: bytes, seconds: float, on_update=None) -> dict:
    """Subscribe to <root>/+/status; return {device_id: status dict}."""
    root = sec["MQTT_TOPIC_ROOT"].strip("/")
    seen = {}
    lock = threading.Lock()

    def on_message(_c, _u, msg):
        parts = msg.topic.split("/")
        if len(parts) < 3 or parts[-1] != "status":
            return
        dev = parts[-2]
        payload = msg.payload
        try:
            if dhe1.is_envelope(payload):
                payload = dhe1.open_(key, msg.topic, payload)
            st = json.loads(payload)
        except Exception:
            return
        with lock:
            seen[dev] = st
        if on_update:
            on_update(dev, st)

    c.on_message = on_message
    c.subscribe(root + "/+/status", qos=1)
    time.sleep(seconds)
    with lock:
        return dict(seen)


# ---------------------------------------------------------------- release ---
def find_pio(arg: str | None) -> str:
    cands = [arg, shutil.which("pio"), shutil.which("platformio"),
             str(Path.home() / ".platformio/penv/bin/pio")]
    for c in cands:
        if c and Path(c).exists():
            return c
    die("PlatformIO not found; pass --pio /path/to/pio (or --no-build)")


def pages_base(repo: Path) -> str:
    url = run(["git", "remote", "get-url", "origin"], cwd=repo, capture=True)
    m = re.search(r"github\.com[:/]([^/]+)/([^/.]+)", url)
    if not m:
        die("can't work out the GitHub Pages URL from %s; pass --url-base" % url)
    return "https://%s.github.io/%s" % (m.group(1).lower(), m.group(2))


def wait_served(url: str, size: int, timeout: float = 600) -> None:
    print("Waiting for GitHub Pages to serve %s ..." % url)
    end = time.time() + timeout
    while time.time() < end:
        try:
            req = urllib.request.Request(url + "?t=%d" % time.time(), method="HEAD")
            with urllib.request.urlopen(req, timeout=10) as r:
                if r.status == 200 and int(r.headers.get("Content-Length", -1)) == size:
                    print("  served.")
                    return
        except Exception:
            pass
        time.sleep(10)
    die("Pages still isn't serving the file after %d s" % timeout)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--url-base", help="public URL of web/ (default: from the git remote)")
    p.add_argument("--devices", nargs="*", help="device ids (default: every clock that has a status)")
    p.add_argument("--list", action="store_true", help="show each clock's firmware and exit")
    p.add_argument("--no-build", action="store_true", help="use the existing firmware.bin")
    p.add_argument("--allow-dirty", action="store_true", help="release uncommitted code")
    p.add_argument("--pio", help="path to the pio executable")
    p.add_argument("--wait", type=int, default=15, help="minutes to watch for the clocks to update")
    a = p.parse_args()

    sec = read_secrets()
    key = dhe1.parse_key(sec["PAIR_KEY_HEX"])

    if a.list:
        c = mqtt_connect(sec)
        st = read_statuses(c, sec, key, 4)
        for dev, s in sorted(st.items()):
            print("%-24s %-8s fw %s" % (dev, "online" if s.get("online") else "offline",
                                        s.get("fw", "(no remote-update support)")))
        c.disconnect()
        return

    ver = run(["git", "describe", "--always", "--dirty"], cwd=ROOT, capture=True)
    if ver.endswith("-dirty") and not a.allow_dirty:
        die("uncommitted changes (%s); commit first or pass --allow-dirty" % ver)

    if not a.no_build:
        run([find_pio(a.pio), "run"], cwd=ROOT)
    fw = ROOT / ".pio" / "build" / PIO_ENV / "firmware.bin"
    blob = fw.read_bytes()
    if not blob or blob[0] != 0xE9:
        die("%s doesn't look like an ESP32 app image" % fw)
    if ver.encode() not in blob:
        die("firmware.bin wasn't built from %s; rebuild (drop --no-build)" % ver)

    sealed = dhe1.seal(key, FW_AAD, blob)
    assert dhe1.open_(key, FW_AAD, sealed) == blob
    name = "%s.dhe" % ver
    fwdir = ROOT / "web" / "fw"
    fwdir.mkdir(exist_ok=True)
    for old in fwdir.glob("*.dhe"):
        if old.name != name:
            old.unlink()
    (fwdir / name).write_bytes(sealed)
    print("Sealed %s: %d bytes -> web/fw/%s" % (ver, len(sealed), name))

    run(["git", "add", "-A", "web/fw"], cwd=ROOT)
    if run(["git", "status", "--porcelain", "web/fw"], cwd=ROOT, capture=True):
        run(["git", "commit", "-m", "fw: %s (encrypted firmware for remote update)" % ver,
             "--", "web/fw"], cwd=ROOT)
        run(["git", "push"], cwd=ROOT)
    url = "%s/fw/%s" % ((a.url_base or pages_base(ROOT)).rstrip("/"), name)
    wait_served(url, len(sealed))

    c = mqtt_connect(sec)
    statuses = read_statuses(c, sec, key, 4)
    devices = a.devices or sorted(statuses)
    if not devices:
        die("no clocks found; pass --devices")
    root = sec["MQTT_TOPIC_ROOT"].strip("/")
    ts = int(time.time() * 1000)
    cmd = json.dumps({"ts": ts, "url": url, "ver": ver, "size": len(sealed)},
                     separators=(",", ":")).encode()
    for dev in devices:
        topic = "%s/%s/ota" % (root, dev)
        info = c.publish(topic, dhe1.seal(key, topic, cmd), qos=1, retain=True)
        info.wait_for_publish(15)
        print("Sent update %s -> %s" % (ver, dev))

    # Watch for each clock to come back on the new version.
    done = {}
    def on_update(dev, s):
        if dev in devices and s.get("fw") == ver and dev not in done:
            done[dev] = True
            print("  %s is now on %s" % (dev, ver))
    print("Watching for up to %d min (offline clocks update when they reconnect) ..." % a.wait)
    end = time.time() + a.wait * 60
    read_statuses(c, sec, key, 0, on_update)
    while time.time() < end and len(done) < len(devices):
        time.sleep(2)
    c.disconnect()
    pending = [d for d in devices if d not in done]
    if pending:
        print("Not confirmed yet: %s. They will update when online; check with --list."
              % ", ".join(pending))
    else:
        print("All clocks updated.")


if __name__ == "__main__":
    main()
