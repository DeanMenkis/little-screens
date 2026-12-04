"""Tests for web/crypto.js (DHE1 envelope + pairing code), run under Node and
cross-checked against Python's `cryptography` AESGCM."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")
aead = pytest.importorskip("cryptography.hazmat.primitives.ciphers.aead")
HELPER = ROOT / "tests" / "js" / "crypto_cli.js"
VECTORS = ROOT / "tests" / "fixtures" / "dhe1_vectors.json"

KEY = bytes(range(32))
TOPIC = "displayhub/clock-a/msg"


def js(**req):
    p = subprocess.run([NODE, str(HELPER)], input=json.dumps(req), capture_output=True,
                       text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def enc(key, topic, pt):
    return bytes.fromhex(js(cmd="encrypt", key=key.hex(), topic=topic, plaintext=pt.hex())["envelope"])


def dec(key, topic, env):
    return js(cmd="decrypt", key=key.hex(), topic=topic, envelope=env.hex())


def py_encrypt(key, topic, pt, nonce):
    return b"DHE1" + nonce + aead.AESGCM(key).encrypt(nonce, pt, topic.encode())


def test_roundtrip_and_layout():
    for pt in (b"", b'{"ts":1,"mode":"TIME"}', os.urandom(5000)):
        env = enc(KEY, TOPIC, pt)
        assert env[:4] == b"DHE1" and len(env) == 4 + 12 + len(pt) + 16
        r = dec(KEY, TOPIC, env)
        assert r["ok"] and bytes.fromhex(r["plaintext"]) == pt


def test_nonce_is_random():
    assert enc(KEY, TOPIC, b"x")[4:16] != enc(KEY, TOPIC, b"x")[4:16]


def test_js_encrypt_python_decrypt():
    pt = "hej, café ❤".encode()
    env = enc(KEY, TOPIC, pt)
    assert aead.AESGCM(KEY).decrypt(env[4:16], env[16:], TOPIC.encode()) == pt


def test_python_encrypt_js_decrypt():
    pt = os.urandom(777)
    env = py_encrypt(KEY, TOPIC, pt, os.urandom(12))
    r = dec(KEY, TOPIC, env)
    assert r["ok"] and bytes.fromhex(r["plaintext"]) == pt


def test_deterministic_with_fixed_nonce_matches_python():
    nonce = bytes(range(12))
    pt = b"hello"
    got = bytes.fromhex(js(cmd="encrypt", key=KEY.hex(), topic=TOPIC, plaintext=pt.hex(), nonce=nonce.hex())["envelope"])
    assert got == py_encrypt(KEY, TOPIC, pt, nonce)


@pytest.mark.parametrize("pos", [0, 5, 14, 20, -1, -16])
def test_tamper_fails(pos):
    env = bytearray(enc(KEY, TOPIC, b"secret message here"))
    env[pos] ^= 1
    assert not dec(KEY, TOPIC, bytes(env))["ok"]


def test_wrong_topic_or_key_or_truncated_fails():
    env = enc(KEY, TOPIC, b"abc")
    assert not dec(KEY, "displayhub/clock-b/msg", env)["ok"]
    assert not dec(bytes(32), TOPIC, env)["ok"]
    assert not dec(KEY, TOPIC, env[:20])["ok"]
    assert not dec(KEY, TOPIC, b'{"online":true}')["ok"]


def test_offline_lwt_exact_match_only():
    r = js(cmd="lwt", payloads=['{"online":false}', '{"online":false} ', '{"online": false}', '{"online":true}', '', 'DHE1'])
    assert r["out"] == [True, False, False, False, False, False]


def test_pairing_code_format_and_roundtrip():
    key = os.urandom(32)
    code = js(cmd="pair_encode", host="abc.s1.eu.hivemq.cloud", user="u", **{"pass": "p/w+?é"},
              root="displayhub", key=key.hex(), devices=["A-1", "B-2"])["code"]
    assert code.startswith("DH1:") and re.fullmatch(r"DH1:[A-Za-z0-9_-]+", code)
    raw = code[4:]
    o = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    assert o == {"v": 1, "host": "abc.s1.eu.hivemq.cloud", "user": "u", "pass": "p/w+?é",
                 "root": "displayhub", "wsport": 8084, "wspath": "/mqtt",
                 "key": base64.b64encode(key).decode(), "devices": ["A-1", "B-2"]}
    r = js(cmd="pair_decode", code=code)
    assert r["ok"] and r["key"] == key.hex() and r["devices"] == ["A-1", "B-2"] and r["pass"] == "p/w+?é"
    assert r["wsport"] == 8084 and r["wspath"] == "/mqtt"
    # whitespace/newlines from copy-paste are tolerated
    assert js(cmd="pair_decode", code=" " + code[:30] + "\n" + code[30:] + " ")["ok"]


def _code(obj):
    return "DH1:" + base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def test_pairing_code_rejects_bad_input():
    good = {"v": 1, "host": "h", "user": "u", "pass": "p", "root": "r",
            "key": base64.b64encode(bytes(32)).decode(), "devices": ["a", "b"]}
    r = js(cmd="pair_decode", code=_code(good))   # no wsport/wspath -> defaults
    assert r["ok"] and r["wsport"] == 8084 and r["wspath"] == "/mqtt"
    r = js(cmd="pair_decode", code=_code(dict(good, wsport=443, wspath="/ws")))
    assert r["ok"] and r["wsport"] == 443 and r["wspath"] == "/ws"
    for bad in (dict(good, v=2), dict(good, key=base64.b64encode(bytes(16)).decode()),
                dict(good, devices=["a", "a"]), dict(good, devices=["a"]), dict(good, devices=["a", "b/c"]),
                dict(good, root="x/+"), dict(good, host=""), dict(good, wsport=0), dict(good, wsport="x"),
                dict(good, wspath="mqtt")):
        assert not js(cmd="pair_decode", code=_code(bad))["ok"], bad
    assert not js(cmd="pair_decode", code="hello")["ok"]
    assert not js(cmd="pair_decode", code="DH1:!!!")["ok"]


def test_generated_key_is_32_random_bytes():
    a, b = js(cmd="genkey")["key"], js(cmd="genkey")["key"]
    assert len(a) == 64 and a != b


@pytest.mark.skipif(not VECTORS.exists(), reason="dhe1_vectors.json not present")
def test_shared_vectors():
    data = json.loads(VECTORS.read_text())
    key = bytes.fromhex(data["key_hex"])
    assert data["vectors"]
    for v in data["vectors"]:
        env = bytes.fromhex(v["envelope_hex"])
        r = dec(key, v["topic"], env)
        assert r["ok"] and r["plaintext"] == v["plaintext_hex"], v["kind"]
        got = js(cmd="encrypt", key=key.hex(), topic=v["topic"], plaintext=v["plaintext_hex"], nonce=v["nonce_hex"])["envelope"]
        assert got == v["envelope_hex"], v["kind"]
