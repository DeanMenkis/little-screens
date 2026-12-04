"""Tests for web/oled.js (run under Node): RLEX parity with tools/rle_codec.py,
DHG1 header layout, text sanitiser, converter basics."""
from __future__ import annotations

import json
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import rle_codec  # noqa: E402

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")
HELPER = ROOT / "tests" / "js" / "oled_cli.js"


def js(**req):
    p = subprocess.run([NODE, str(HELPER)], input=json.dumps(req), capture_output=True,
                       text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def make_frames(n, seed=1):
    rnd = random.Random(seed)
    frames = []
    cur = bytearray(1024)
    for i in range(n):
        if i % 7 == 0:                      # occasional big change / noise block
            for _ in range(200):
                cur[rnd.randrange(1024)] = rnd.randrange(256)
        elif i % 5 == 0:                    # long runs of zeros / ones
            a = rnd.randrange(900)
            cur[a:a + 100] = bytes([rnd.choice((0, 255))]) * 100
        else:
            for _ in range(5):
                cur[rnd.randrange(1024)] ^= 1 << rnd.randrange(8)
        frames.append(bytes(cur))
    return frames


def test_packbits_parity():
    rnd = random.Random(7)
    cases = [b"", b"\x00", b"\x00" * 300, bytes(range(256)) * 4, b"ab" * 200,
             b"\xff\xff\x00\xff\xff\xff\x00\x00\x00\x00\x01"]
    cases += [bytes(rnd.choice((0, 0, 0, 255, rnd.randrange(256))) for _ in range(1024))
              for _ in range(30)]
    for c in cases:
        assert bytes.fromhex(js(cmd="packbits", data=c.hex())["out"]) == rle_codec.packbits_encode(c)


@pytest.mark.parametrize("n", [1, 2, 20, 21, 45])
def test_encode_clip_matches_python_and_roundtrips(n):
    frames = make_frames(n)
    out = bytes.fromhex(js(cmd="encode", frames=[f.hex() for f in frames])["rlex"])
    assert out == rle_codec.encode_clip(frames, 20)
    assert rle_codec.decode_clip(out) == frames


def test_encode_clip_other_keyframe_interval():
    frames = make_frames(12)
    out = bytes.fromhex(js(cmd="encode", frames=[f.hex() for f in frames], kf=5)["rlex"])
    assert out == rle_codec.encode_clip(frames, 5)


def test_dhg1_header_layout():
    frames = make_frames(3)
    ts = 1762300000123  # > 2**32, exercises the high word
    req = {"cmd": "dhg1", "ts": ts, "fps": 12, "from": "Dean é", "frames": [f.hex() for f in frames]}
    pkt = bytes.fromhex(js(**req)["packet"])
    assert pkt[:4] == b"DHG1"
    assert int.from_bytes(pkt[4:12], "little") == ts
    assert int.from_bytes(pkt[12:14], "little") == 12
    flen = pkt[14]
    assert pkt[15:15 + flen].decode("utf-8") == "Dean é"
    assert flen == len("Dean é".encode("utf-8"))
    blob = pkt[15 + flen:]
    assert blob[:4] == b"RLEX"
    assert rle_codec.decode_clip(blob) == frames


def test_dhg1_from_truncated_to_24_chars():
    frames = make_frames(1)
    pkt = bytes.fromhex(js(cmd="dhg1", ts=5, fps=5, **{"from": "A" * 60}, frames=[frames[0].hex()])["packet"])
    assert pkt[14] == 24 and pkt[15:39] == b"A" * 24 and pkt[39:43] == b"RLEX"


@pytest.mark.parametrize("src,want", [
    ("hello", "hello"),
    ("‘hi’ “there”", "'hi' \"there\""),
    ("a–b—c", "a-b-c"),
    ("wait…", "wait..."),
    ("café ñ", "café ñ"),
    ("love you \U0001F496\U0001F600!", "love you !"),
    ("你好 hi", "hi"),
    ("line1\nline2\r\nline3", "line1 line2 line3"),
    ("a\n\n\nb", "a b"),
    ("nb sp", "nb sp"),
    ("tab\there", "tab here"),
    ("  padded  ", "padded"),
    ("", ""),
])
def test_sanitize_cases(src, want):
    assert js(cmd="sanitize", inputs=[src])["out"] == [want]


def test_sanitize_caps_at_200():
    out = js(cmd="sanitize", inputs=["x" * 500])["out"][0]
    assert out == "x" * 200
    # ellipsis expands to 3 chars, cap applies after mapping
    out = js(cmd="sanitize", inputs=["…" * 100])["out"][0]
    assert out == "." * 200


def test_msg_and_mode_payloads():
    m = json.loads(js(cmd="msg", ts=123, **{"from": "Dean"}, text="hi\nthere \U0001F600")["out"])
    assert m == {"ts": 123, "from": "Dean", "text": "hi there"}
    assert json.loads(js(cmd="mode", ts=9, mode="TIME")["out"]) == {"ts": 9, "mode": "TIME"}


def _solid(w, h, rgba):
    return bytes(rgba) * (w * h)


def test_convert_threshold_letterbox_and_fps(tmp_path):
    # 2 frames 256x64: left half white (lit), right half black. Then all white.
    w, h = 256, 64
    row = (b"\xff\xff\xff\xff" * (w // 2)) + (b"\x00\x00\x00\xff" * (w // 2))
    f1 = row * h
    f2 = _solid(w, h, (255, 255, 255, 255))
    raw = tmp_path / "raw.bin"
    raw.write_bytes(f1 + f2)
    r = js(cmd="convert", raw=str(raw), width=w, height=h, count=2, delays=[100, 300],
           options={"preset": "threshold", "threshold": 128, "fps": 10})
    # 400 ms at 10 fps -> 4 frames: 1 of f1 then 3 of f2
    assert r["fps"] == 10 and r["count"] == 4
    assert r["frames"][0] != r["frames"][1] and r["frames"][1] == r["frames"][2] == r["frames"][3]
    f = bytes.fromhex(r["frames"][0])
    # 256x64 fits width 128 -> 128x32 centred at y=16..47: rows 0..15 black,
    # row 16 is 64 px lit then 64 px off.
    assert all(b == 0 for b in f[:16 * 16])
    assert f[256:264] == b"\xff" * 8 and f[264:272] == b"\x00" * 8
    # invert flips the whole frame (letterbox included), like gif_to_oled --invert
    ri = js(cmd="convert", raw=str(raw), width=w, height=h, count=2, delays=[100, 300],
            options={"preset": "threshold", "threshold": 128, "fps": 10, "invert": True})
    fi = bytes.fromhex(ri["frames"][0])
    assert all(b == 0xFF for b in fi[:256]) and fi[256:264] == b"\x00" * 8 and fi[264:272] == b"\xff" * 8


@pytest.mark.parametrize("n,want", [(0.5, 0), (1.5, 2), (2.5, 2), (3.5, 4), (2.4, 2), (2.6, 3)])
def test_py_round_is_bankers(n, want):
    assert js(cmd="pyround", x=n)["out"] == want


def test_convert_otsu(tmp_path):
    w, h = 128, 64
    # grey 60 background with grey 200 square: Otsu should split them.
    px = bytearray()
    for y in range(h):
        for x in range(w):
            v = 200 if (32 <= x < 96 and 16 <= y < 48) else 60
            px += bytes((v, v, v, 255))
    raw = tmp_path / "raw.bin"
    raw.write_bytes(bytes(px))
    r = js(cmd="convert", raw=str(raw), width=w, height=h, count=1, delays=[100],
           options={"preset": "threshold", "threshold": "auto"})
    assert 60 < r["threshold"] <= 200
    f = bytes.fromhex(r["frames"][0])
    assert f[0] == 0 and f[16 * 16 + 8] == 0xFF


# ── parity with tools/gif_to_oled.py (the reference) ────────────────────────
import gif_to_oled as g  # noqa: E402

BUNNY = ROOT / "tests" / "fixtures" / "bunny.gif"


def _decode(path):
    with g._open(path) as im:
        items = list(g._iter_rgba(im))
    return [a for a, _ in items], [d for _, d in items]


def _run_web(tmp_path, rgbas, delays, options):
    h, w = rgbas[0].shape[:2]
    raw = tmp_path / "raw.bin"
    raw.write_bytes(b"".join(a.tobytes() for a in rgbas))
    return js(cmd="convert", raw=str(raw), width=w, height=h, count=len(rgbas),
              delays=delays, options=options)


def _synthetic():
    """Odd-sized, non-integer-ratio clip with a flat bg, dark strokes, grey
    shadow, a transparent corner and a fast frame (<20 ms delay)."""
    import numpy as np
    rnd = np.random.RandomState(3)
    frames = []
    for k in range(5):
        a = np.zeros((101, 173, 4), np.uint8)
        a[..., :3] = (200, 220, 240)
        a[..., 3] = 255
        a[..., :3] += rnd.randint(0, 6, (101, 173, 1)).astype(np.uint8)
        a[20:80, 30 + k * 6:120 + k * 6, :3] = (250, 250, 235)
        a[40:43, 20:150, :3] = 20
        a[50:90:7, 60:61, :3] = 30
        a[85:95, 40:90, :3] = (170, 170, 175)
        a[:5, :5, 3] = 0
        frames.append(a)
    return frames, [30, 15, 80, 50, 100]


@pytest.mark.skipif(not BUNNY.exists(), reason="bunny fixture missing")
@pytest.mark.parametrize("preset,extra", [
    ("lineart", {}), ("photo", {}), ("threshold", {"threshold": 164}),
    ("lineart", {"invert": True}), ("photo", {"fps": 7}), ("threshold", {"threshold": 100, "fps": 30}),
])
def test_parity_bunny(tmp_path, preset, extra):
    rgbas, delays = _decode(BUNNY)
    web = _run_web(tmp_path, rgbas, delays, dict(extra, preset=preset))
    want, fps = g.convert_gif(BUNNY, preset, extra.get("fps"), extra.get("invert", False),
                              extra.get("threshold", g.DEFAULT_THRESHOLD))
    assert web["fps"] == fps
    assert web["count"] == len(want)
    got = [bytes.fromhex(h) for h in web["frames"]]
    bad = [i for i, (a, b) in enumerate(zip(got, want)) if a != b]
    assert not bad, "frames differ: %s" % bad[:10]


@pytest.mark.parametrize("preset", ["lineart", "photo", "threshold"])
def test_parity_synthetic(tmp_path, preset):
    rgbas, delays = _synthetic()
    web = _run_web(tmp_path, rgbas, delays, {"preset": preset})
    # same RGBA through the Python pipeline
    bg = None
    if preset != "threshold":
        rings = [g._border(a) for a in rgbas]
        px = sum(len(r) for r in rings)
        bg = g.detect_background(rings, px / sum(2 * (a.shape[0] + a.shape[1]) - 4 for a in rgbas))
    dl = [d if d >= g.MIN_DELAY_MS else 100 for d in delays]
    fps = g.auto_fps(dl)
    order = g.resample_indices(dl, fps)
    want = [g.pack_frame(g.render_frame(rgbas[i], preset, bg)) for i in order]
    assert web["fps"] == fps and web["count"] == len(want)
    assert [bytes.fromhex(h) for h in web["frames"]] == want


def test_auto_fps_and_delay_rules_match_python(tmp_path):
    # 3 frames, delays 5 (-> 100), 20 (kept), 400: mean 173.3 -> 1000/173 = 5.77 -> 6 fps
    rgbas = [bytes([i * 80, 0, 0, 255]) * (8 * 8) for i in range(3)]
    raw = tmp_path / "r.bin"
    raw.write_bytes(b"".join(rgbas))
    r = js(cmd="convert", raw=str(raw), width=8, height=8, count=3, delays=[5, 20, 400],
           options={"preset": "threshold"})
    d = [100, 20, 400]
    assert r["fps"] == g.auto_fps(d) == 6
    assert r["count"] == len(g.resample_indices(d, 6))
    # fast GIFs cap at 20 fps (median rule would have said 30)
    r = js(cmd="convert", raw=str(raw), width=8, height=8, count=3, delays=[20, 20, 20],
           options={"preset": "threshold"})
    assert r["fps"] == 20
