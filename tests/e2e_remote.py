#!/usr/bin/env python3
"""End-to-end smoke test of the remote link against a public broker.

Not collected by pytest (filename doesn't match test_*.py). Run:
    python tests/e2e_remote.py [--host test.mosquitto.org] [--port 8886] [--tls|--no-tls]

Defaults to TLS on test.mosquitto.org:8886 (Let's Encrypt cert, no auth).

Starts tools/remote-sim.py with a random topic root, publishes a message, a GIF
(built by web/oled.js via node from tests/fixtures/bunny.gif) and a mode
command the way web/index.html does, and checks that the sim stores them,
publishes status, ignores retained replays after a restart (ts-gating), and
converges on the newest intent when started from scratch. Non-sensitive data
only; retained topics are cleared at the end.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import paho.mqtt.client as mqtt

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import rle_codec  # noqa: E402

DEVICE = "Sim-e2e001"


def check(cond, what):
    print(("  PASS  " if cond else "  FAIL  ") + what, flush=True)
    if not cond:
        raise SystemExit("e2e failed: " + what)


def new_client(cid, tls=False):
    if hasattr(mqtt, "CallbackAPIVersion"):
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid)
    else:
        c = mqtt.Client(client_id=cid)
    if tls:
        c.tls_set()
    return c


class SimProc:
    def __init__(self, args, root, out_dir):
        self.lines = []
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "tools" / "remote-sim.py"),
             "--host", args.host, "--port", str(args.port), "--root", root] + (["--tls"] if args.tls else []) + [
             "--device-id", DEVICE, "--out-dir", str(out_dir)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            self.lines.append(line.rstrip())
            print("    sim|", line.rstrip(), flush=True)

    def wait_for(self, text, timeout=20, start=0):
        end = time.time() + timeout
        while time.time() < end:
            if any(text in l for l in self.lines[start:]):
                return True
            time.sleep(0.1)
        return False

    def has(self, text):
        return any(text in l for l in self.lines)

    def kill(self):
        self.proc.send_signal(signal.SIGKILL)   # ungraceful -> broker publishes the LWT
        self.proc.wait()


def build_gif_packet(ts, out_path, tmp):
    from PIL import Image, ImageSequence
    im = Image.open(str(ROOT / "tests" / "fixtures" / "bunny.gif"))
    frames, delays = [], []
    for fr in ImageSequence.Iterator(im):
        frames.append(fr.convert("RGBA").tobytes())
        delays.append(fr.info.get("duration", 100))
    w, h = im.size
    raw = tmp / "frames.raw"
    raw.write_bytes(b"".join(frames))
    req = {"cmd": "convert", "raw": str(raw), "width": w, "height": h, "count": len(frames),
           "delays": delays, "options": {"preset": "lineart"},
           "ts": ts, "from": "E2E", "out": str(out_path)}
    p = subprocess.run(["node", str(ROOT / "tests" / "js" / "oled_cli.js")],
                       input=json.dumps(req), capture_output=True, text=True, check=True)
    return json.loads(p.stdout)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="test.mosquitto.org")
    ap.add_argument("--port", type=int, default=8886)
    ap.add_argument("--tls", dest="tls", action="store_true", default=True)
    ap.add_argument("--no-tls", dest="tls", action="store_false")
    args = ap.parse_args()
    if shutil.which("node") is None:
        raise SystemExit("node not found")

    root = "e2e-" + uuid.uuid4().hex[:10]
    base = "%s/%s/" % (root, DEVICE)
    tmp = Path(tempfile.mkdtemp(prefix="remote-e2e-"))
    out1, out2 = tmp / "sim1", tmp / "sim2"
    print("topic root:", root, " tmp:", tmp)

    status = []          # every status payload seen by the "web" client
    status_ev = threading.Event()
    web = new_client("web-" + root, args.tls)

    def on_msg(c, u, m):
        if m.topic == base + "status" and m.payload:
            status.append(json.loads(m.payload))
            status_ev.set()
    web.on_message = on_msg
    up = threading.Event()
    web.on_connect = lambda *a: up.set()
    web.connect(args.host, args.port, 30)
    web.loop_start()
    if not up.wait(15):
        raise SystemExit("could not connect to broker")
    web.subscribe(base + "status", qos=1)

    def wait_status(pred, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if status and pred(status[-1]):
                return True
            time.sleep(0.1)
        return False

    sim = None
    try:
        print("1. build GIF with web/oled.js")
        t0 = int(time.time() * 1000)
        ts_msg, ts_gif, ts_mode = t0, t0 + 1, t0 + 2
        pkt_path = tmp / "gif.dhg1"
        conv = build_gif_packet(ts_gif, pkt_path, tmp)
        pkt = pkt_path.read_bytes()
        check(conv["count"] > 10, "converted %d frames @ %d fps, %d KB RLEX" % (conv["count"], conv["fps"], conv["bytes"] // 1024))

        print("2. publish retained msg + gif + mode, then start the sim (mailbox semantics)")
        web.publish(base + "msg", json.dumps({"ts": ts_msg, "from": "Dean", "text": "Hello ❤ from e2e"}, ensure_ascii=False), qos=1, retain=True).wait_for_publish(10)
        web.publish(base + "gif", pkt, qos=1, retain=True).wait_for_publish(10)
        web.publish(base + "mode", json.dumps({"ts": ts_mode, "mode": "TIME"}), qos=1, retain=True).wait_for_publish(10)

        sim = SimProc(args, root, out1)
        check(sim.wait_for("connected to broker"), "sim connected")
        check(wait_status(lambda s: s.get("online") and s["gif_ts"] == ts_gif and s["msg_ts"] == ts_msg and s["mode"] == "TIME"
                             and s.get("cmd_ts") == ts_mode),
              "status reports gif_ts/msg_ts/cmd_ts and mode TIME (final status: %s)" % (status[-1] if status else None))
        check(sim.has("MSG stored") and sim.has("GIF stored"), "sim stored msg and gif")
        clip = (out1 / "clip.rlex").read_bytes()
        frames = rle_codec.decode_clip(clip)
        want = [bytes.fromhex(h) for h in conv["frames"]]
        check(frames == want, "sim decoded %d frames identical to what oled.js produced" % len(frames))
        check((out1 / "gif.png").stat().st_size > 1000, "PNG contact sheet written")
        check("Hello" in (out1 / "messages.log").read_text(encoding="utf-8"), "message logged")
        check(json.loads((out1 / "state.json").read_text())["msg"]["text"] == "Hello ? from e2e",
              "device-side sanitising turned the heart into '?' (as firmware does)")

        print("3. live commands after connect: new mode command, then a stale one")
        ts2 = int(time.time() * 1000) + 10
        web.publish(base + "mode", json.dumps({"ts": ts2, "mode": "GIF"}), qos=1, retain=True).wait_for_publish(10)
        check(wait_status(lambda s: s.get("mode") == "GIF"), "newer mode command applied (GIF)")
        n = len(sim.lines)
        web.publish(base + "mode", json.dumps({"ts": ts_mode - 5, "mode": "MESSAGE"}), qos=1, retain=False).wait_for_publish(10)
        check(sim.wait_for("MODE ignored", start=n), "stale mode command ignored")
        check(status[-1]["mode"] == "GIF", "mode stayed GIF")
        # leave the retained mode as TIME (newest) for the replay tests
        ts3 = ts2 + 10
        web.publish(base + "mode", json.dumps({"ts": ts3, "mode": "TIME"}), qos=1, retain=True).wait_for_publish(10)
        check(wait_status(lambda s: s.get("mode") == "TIME" and s.get("cmd_ts") == ts3), "mode back to TIME, cmd_ts == ts3")
        # same-mode command: mode unchanged but cmd_ts must still advance (the "Delivered" ack)
        ts4 = ts3 + 10
        web.publish(base + "mode", json.dumps({"ts": ts4, "mode": "TIME"}), qos=1, retain=True).wait_for_publish(10)
        check(wait_status(lambda s: s.get("cmd_ts") == ts4 and s.get("mode") == "TIME"), "same-mode command acked via cmd_ts")

        print("4. kill sim -> LWT, restart with same state -> replays are no-ops")
        sim.kill()
        check(wait_status(lambda s: s.get("online") is False), "LWT {online:false} delivered by broker")
        sim = SimProc(args, root, out1)
        check(sim.wait_for("connected to broker"), "sim reconnected")
        check(sim.wait_for("GIF ignored") and sim.wait_for("MSG ignored") and sim.wait_for("MODE ignored"),
              "retained gif/msg/mode all ignored (ts gating)")
        check(not sim.has("GIF stored") and not sim.has("MSG stored") and not sim.has("MODE ->"),
              "nothing re-applied after restart")
        check(wait_status(lambda s: s.get("online") and s["mode"] == "TIME" and s["gif_ts"] == ts_gif and s.get("cmd_ts") == ts4), "status republished, mode TIME persisted")
        sim.kill()

        print("5. fresh device (no state): replays converge on newest intent")
        sim = SimProc(args, root, out2)
        check(sim.wait_for("GIF stored") and sim.wait_for("MSG stored"), "fresh sim stored gif and msg from retained")
        time.sleep(2)
        check(wait_status(lambda s: s.get("online") and s["mode"] == "TIME" and s["gif_ts"] == ts_gif and s["msg_ts"] == ts_msg),
              "ended in TIME regardless of replay order")
        print("\nALL E2E CHECKS PASSED")
    finally:
        if sim is not None and sim.proc.poll() is None:
            sim.kill()
        for t in ("gif", "msg", "mode", "status"):
            web.publish(base + t, b"", qos=1, retain=True)
        time.sleep(1)
        web.loop_stop()
        web.disconnect()
        shutil.rmtree(str(tmp), ignore_errors=True)


if __name__ == "__main__":
    main()
