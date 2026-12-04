#!/usr/bin/env python3
"""remote-sim.py — a virtual Little Screens display for the remote link.

Behaves like firmware section "10b. REMOTE LINK" in src/main.cpp:

  topics   <root>/<device-id>/{gif,msg,mode}  subscribed (QoS 1)
           <root>/<device-id>/status          retained, LWT {"online":false}
  rules    GIF / message stored only if ts is newer than the stored one;
           screen mode switched only if ts is newer than the last applied
           command (cmd_ts). Retained replays on reconnect are no-ops.
  status   {"online":true,"mode":"TIME","gif_ts":N,"msg_ts":N,"cmd_ts":N}

State is persisted in a JSON file (the stand-in for NVS) so restarting the
sim behaves like rebooting the board. Received GIFs are decoded with
tools/rle_codec.py and written as a PNG contact sheet.

Examples:
  python tools/remote-sim.py --host broker.hivemq.cloud --tls --ws \
      --user me --pass secret --root displayhub --device-id Sim-000001
  python tools/remote-sim.py --host test.mosquitto.org --root test123

With --key-hex every payload on gif/msg/mode/status is a DHE1 envelope
("DHE1" | nonce 12 | AES-256-GCM | tag 16, AAD = topic; see tools/dhe1.py) and
unencrypted payloads are rejected; the LWT stays plaintext.

Python 3.9+, needs paho-mqtt (1.x or 2.x), Pillow.
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rle_codec  # noqa: E402

import paho.mqtt.client as mqtt  # noqa: E402

GIF_MAGIC = b"DHG1"
GIF_FIXED_HDR = 15
GIF_MAX_BYTES = 900 * 1024
MSG_MAX_CHARS = 200
FROM_MAX_CHARS = 24
MODES = ("GIF", "TIME", "MESSAGE")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def sanitize_text(s: str) -> str:
    """Mirror of sanitizeText() in main.cpp, on already-decoded code points."""
    out = []
    for ch in s:
        cp = ord(ch)
        if cp < 0x80:
            out.append(ch)
        elif cp == 0xA0:
            out.append(" ")
        elif cp < 0x100:
            out.append(ch)
        elif cp in (0x2018, 0x2019):
            out.append("'")
        elif cp in (0x201C, 0x201D):
            out.append('"')
        elif cp in (0x2013, 0x2014):
            out.append("-")
        elif cp == 0x2026:
            out.append("...")
        else:
            out.append("?")
    return "".join(out)


def clean_remote_text(s, max_chars: int) -> str:
    out = sanitize_text(s if isinstance(s, str) else "")
    out = out.replace("\n", " ").replace("\r", " ").strip()
    return out[:max_chars]


class Sim:
    def __init__(self, args):
        self.args = args
        self.out_dir = Path(args.out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = Path(args.state) if args.state else self.out_dir / "state.json"
        self.base = "%s/%s/" % (args.root, args.device_id)
        self.t_gif, self.t_msg = self.base + "gif", self.base + "msg"
        self.t_mode, self.t_status = self.base + "mode", self.base + "status"
        self.lock = threading.RLock()
        self.state = {"mode": "TIME", "cmd_ts": 0, "gif_ts": 0, "msg_ts": 0,
                      "msg": {"from": "", "text": ""}, "gif": None}
        self._load()
        self.client = None
        self.connected = threading.Event()
        self.key = None
        if args.key_hex:
            import dhe1
            self.key = dhe1.parse_key(args.key_hex)

    # persistence (stand-in for NVS)
    def _load(self):
        try:
            self.state.update(json.loads(self.state_path.read_text()))
            log("state loaded from", self.state_path)
        except (OSError, ValueError):
            pass

    def _save(self):
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        os.replace(str(tmp), str(self.state_path))

    # status
    def publish_status(self):
        if self.client is None or not self.connected.is_set():
            return
        with self.lock:
            s = self.state
            payload = json.dumps({"online": True, "mode": s["mode"],
                                  "gif_ts": s["gif_ts"], "msg_ts": s["msg_ts"],
                                  "cmd_ts": s["cmd_ts"]},
                                 separators=(",", ":"))
        data = payload.encode()
        if self.key:
            import dhe1
            data = dhe1.seal(self.key, self.t_status, data)
        self.client.publish(self.t_status, data, qos=1, retain=True)

    # state transitions (mirror applyMode / applyRemoteMode)
    def apply_mode(self, mode):
        changed = self.state["mode"] != mode
        self.state["mode"] = mode
        if not changed:
            return
        self._save()
        log("MODE ->", mode)
        self.publish_status()

    def apply_remote_mode(self, mode, ts):
        if ts <= self.state["cmd_ts"]:
            return False
        self.state["cmd_ts"] = ts
        self.apply_mode(mode)
        self._save()
        self.publish_status()   # even if the mode didn't change: cmd_ts is the ack
        return True

    # handlers
    def handle_msg(self, payload: bytes):
        try:
            doc = json.loads(payload.decode("utf-8"))
            ts = int(doc.get("ts") or 0)
        except (ValueError, UnicodeDecodeError, AttributeError, TypeError):
            log("MSG dropped (malformed)")
            return
        with self.lock:
            if ts == 0 or ts <= self.state["msg_ts"]:
                log("MSG ignored (ts %s not newer than %s)" % (ts, self.state["msg_ts"]))
                return
            text = clean_remote_text(doc.get("text", ""), MSG_MAX_CHARS)
            frm = clean_remote_text(doc.get("from", ""), FROM_MAX_CHARS)
            self.state["msg_ts"] = ts
            self.state["msg"] = {"from": frm, "text": text}
            self._save()
            log("MSG stored ts=%d from=%r text=%r" % (ts, frm, text))
            with open(str(self.out_dir / "messages.log"), "a", encoding="utf-8") as f:
                f.write("%d\t%s\t%s\n" % (ts, frm, text))
            self.apply_remote_mode("MESSAGE", ts)
            self.publish_status()

    def handle_mode(self, payload: bytes):
        try:
            doc = json.loads(payload.decode("utf-8"))
            ts = int(doc.get("ts") or 0)
            mode = doc.get("mode")
        except (ValueError, UnicodeDecodeError, AttributeError, TypeError):
            log("MODE dropped (malformed)")
            return
        if ts == 0 or mode not in MODES:
            log("MODE dropped (bad ts/mode)")
            return
        with self.lock:
            if self.apply_remote_mode(mode, ts):
                log("MODE command applied ts=%d mode=%s" % (ts, mode))
            else:
                log("MODE ignored (ts %d not newer than %d)" % (ts, self.state["cmd_ts"]))

    def handle_gif(self, payload: bytes):
        if len(payload) < GIF_FIXED_HDR or payload[:4] != GIF_MAGIC:
            log("GIF dropped (bad magic)")
            return
        ts = int.from_bytes(payload[4:12], "little")
        fps = int.from_bytes(payload[12:14], "little")
        from_len = payload[14]
        hdr = GIF_FIXED_HDR + from_len
        if len(payload) < hdr + rle_codec.HEADER_SIZE or payload[hdr:hdr + 4] != b"RLEX":
            log("GIF dropped (bad clip header)")
            return
        with self.lock:
            if ts <= self.state["gif_ts"]:
                log("GIF ignored (ts %d not newer than %d)" % (ts, self.state["gif_ts"]))
                return
            if len(payload) > GIF_MAX_BYTES:
                log("GIF dropped (too big: %d bytes)" % len(payload))
                return
            blob = payload[hdr:]
            try:
                frames = rle_codec.decode_clip(blob)
            except ValueError as e:
                log("GIF dropped (decode failed: %s)" % e)
                return
            fps = max(1, min(50, fps))
            frm = clean_remote_text(payload[GIF_FIXED_HDR:hdr].decode("utf-8", "replace"),
                                    FROM_MAX_CHARS)
            (self.out_dir / "clip.rlex").write_bytes(blob)
            png = self.out_dir / "gif.png"
            self._contact_sheet(frames, png)
            self.state["gif_ts"] = ts
            self.state["gif"] = {"fps": fps, "from": frm, "frames": len(frames),
                                 "bytes": len(blob)}
            self._save()
            log("GIF stored ts=%d from=%r frames=%d fps=%d blob=%dB preview=%s"
                % (ts, frm, len(frames), fps, len(blob), png))
            self.apply_remote_mode("GIF", ts)
            self.publish_status()

    @staticmethod
    def _contact_sheet(frames, path, max_frames=48, cols=6, scale=2):
        from PIL import Image
        n = len(frames)
        idx = sorted(set(int(i * n / min(n, max_frames)) for i in range(min(n, max_frames))))
        w, h, pad = 128 * scale, 64 * scale, 4
        rows = (len(idx) + cols - 1) // cols
        sheet = Image.new("L", (cols * (w + pad) + pad, rows * (h + pad) + pad), 60)
        for k, i in enumerate(idx):
            im = Image.frombytes("1", (128, 64), frames[i]).convert("L")
            im = im.resize((w, h), Image.NEAREST)
            sheet.paste(im, (pad + (k % cols) * (w + pad), pad + (k // cols) * (h + pad)))
        sheet.save(str(path))

    # mqtt
    def _on_connect(self, client, userdata, flags, rc, *rest):
        if getattr(rc, "is_failure", False) or (isinstance(rc, int) and rc != 0):
            log("connect failed:", rc)
            return
        log("connected to broker as", self.args.device_id)
        self.connected.set()
        for t in (self.t_gif, self.t_msg, self.t_mode):
            client.subscribe(t, qos=1)
        self.publish_status()

    def _on_disconnect(self, client, userdata, *a):
        self.connected.clear()
        log("disconnected (auto-reconnecting)")

    def _on_message(self, client, userdata, m):
        if not m.payload:        # retained-clear
            return
        payload = m.payload
        if self.key:
            import dhe1
            if not dhe1.is_envelope(payload):
                log("%s dropped (unencrypted payload rejected, key set)" % m.topic.rsplit("/", 1)[-1])
                return
            try:
                payload = dhe1.open_(self.key, m.topic, payload)
            except dhe1.AuthError as e:
                log("%s dropped (%s)" % (m.topic.rsplit("/", 1)[-1], e))
                return
        try:
            if m.topic == self.t_gif:
                self.handle_gif(payload)
            elif m.topic == self.t_msg:
                self.handle_msg(payload)
            elif m.topic == self.t_mode:
                self.handle_mode(payload)
        except Exception as e:   # never kill the network thread
            log("handler error:", repr(e))

    def run(self):
        a = self.args
        kw = {"client_id": a.device_id, "transport": "websockets" if a.ws else "tcp"}
        if hasattr(mqtt, "CallbackAPIVersion"):
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, **kw)
        else:
            self.client = mqtt.Client(**kw)
        c = self.client
        if a.ws:
            c.ws_set_options(path="/mqtt")
        if a.tls:
            c.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        if a.user:
            c.username_pw_set(a.user, a.password)
        c.will_set(self.t_status, '{"online":false}', qos=1, retain=True)
        c.on_connect, c.on_disconnect, c.on_message = (
            self._on_connect, self._on_disconnect, self._on_message)
        c.reconnect_delay_set(1, 30)
        c.connect(a.host, a.port, keepalive=30)
        try:
            c.loop_forever()
        except KeyboardInterrupt:
            pass
        finally:
            # a clean shutdown: tell the sender we're gone (a real board's LWT does this)
            try:
                c.publish(self.t_status, '{"online":false}', qos=1, retain=True).wait_for_publish(3)
            except Exception:
                pass
            c.disconnect()


def main(argv=None):
    p = argparse.ArgumentParser(description="Virtual Little Screens display for the remote link.")
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=None,
                   help="default: 1883 plain, 8883 --tls, 8884 --tls --ws")
    p.add_argument("--tls", action="store_true", help="use TLS")
    p.add_argument("--ws", action="store_true", help="use WebSockets transport (path /mqtt)")
    p.add_argument("--user", default=None)
    p.add_argument("--pass", dest="password", default=None)
    p.add_argument("--key-hex", default=None,
                   help="64 hex chars: AES-256-GCM pairing key (DHE1 envelope on every "
                        "payload; plaintext is then rejected). Default: plaintext.")
    p.add_argument("--root", default="displayhub")
    p.add_argument("--device-id", default="Sim-000001")
    p.add_argument("--out-dir", default="remote-sim-out")
    p.add_argument("--state", default=None, help="state JSON path (default <out-dir>/state.json)")
    a = p.parse_args(argv)
    if a.port is None:
        a.port = (8884 if a.ws else 8883) if a.tls else (8080 if a.ws else 1883)
    Sim(a).run()


if __name__ == "__main__":
    main()
