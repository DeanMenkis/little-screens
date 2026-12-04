"""DHE1 end-to-end envelope: vectors, the sim's decrypt path, and the
streaming-decrypt chunking logic that the firmware (GcmStream) mirrors.

Regenerate the vector file (only if the format changes!):
    python tests/test_dhe1.py --regen
"""
import argparse
import importlib.util
import json
import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
pytest.importorskip("cryptography")
import dhe1  # noqa: E402
import rle_codec  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

VECTORS = ROOT / "tests" / "fixtures" / "dhe1_vectors.json"
KEY_HEX = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
DEVICE_ROOT = "displayhub/Mabel-a1b2c3/"
TS = 1762300000000


def _gif_plaintext() -> bytes:
    """A valid DHG1 message carrying ~10 KB of RLEX (noisy frames)."""
    rng = random.Random(1234)
    frames = [bytes(rng.getrandbits(8) for _ in range(1024)) for _ in range(10)]
    blob = rle_codec.encode_clip(frames)
    frm = b"Dean"
    return b"DHG1" + TS.to_bytes(8, "little") + (12).to_bytes(2, "little") + bytes([len(frm)]) + frm + blob


def build_vectors() -> dict:
    items = []
    spec = [
        ("msg", json.dumps({"ts": TS, "from": "Dean", "text": "Hello, café ❤"},
                           separators=(",", ":"), ensure_ascii=False).encode(), bytes(range(12))),
        ("mode", json.dumps({"ts": TS + 1, "mode": "TIME"}, separators=(",", ":")).encode(),
         bytes(range(100, 112))),
        ("status", json.dumps({"online": True, "mode": "TIME", "gif_ts": TS, "msg_ts": TS,
                               "cmd_ts": TS + 1}, separators=(",", ":")).encode(),
         bytes(range(200, 212))),
        ("gif", _gif_plaintext(), bytes(range(50, 62))),
    ]
    for kind, pt, nonce in spec:
        topic = DEVICE_ROOT + kind
        env = dhe1.seal(bytes.fromhex(KEY_HEX), topic, pt, nonce)
        items.append({"kind": kind, "topic": topic, "nonce_hex": nonce.hex(),
                      "plaintext_hex": pt.hex(), "envelope_hex": env.hex()})
    return {
        "format": "DHE1 = 'DHE1' | nonce 12 | AES-256-GCM ciphertext | tag 16; AAD = topic (UTF-8)",
        "key_hex": KEY_HEX,
        "vectors": items,
    }


def load() -> dict:
    return json.loads(VECTORS.read_text())


def test_vector_file_is_current_and_decrypts():
    v = load()
    assert v == build_vectors()
    key = bytes.fromhex(v["key_hex"])
    for it in v["vectors"]:
        env = bytes.fromhex(it["envelope_hex"])
        assert env[:4] == b"DHE1" and env[4:16].hex() == it["nonce_hex"]
        # independent implementation: straight AESGCM
        assert AESGCM(key).decrypt(env[4:16], env[16:], it["topic"].encode()).hex() == it["plaintext_hex"]
        assert dhe1.open_(key, it["topic"], env).hex() == it["plaintext_hex"]
    assert 9000 < len(bytes.fromhex([i for i in v["vectors"] if i["kind"] == "gif"][0]["plaintext_hex"])) < 12000


def test_wrong_topic_and_tamper_rejected():
    v = load()
    key = bytes.fromhex(v["key_hex"])
    msg = next(i for i in v["vectors"] if i["kind"] == "msg")
    env = bytes.fromhex(msg["envelope_hex"])
    with pytest.raises(dhe1.AuthError):
        dhe1.open_(key, DEVICE_ROOT + "mode", env)          # replay onto another topic
    with pytest.raises(dhe1.AuthError):
        dhe1.open_(key, "displayhub/Other-000000/msg", env)  # onto another device
    for pos in (4, 16, len(env) - 1):                        # nonce, ciphertext, tag
        bad = bytearray(env)
        bad[pos] ^= 1
        with pytest.raises(dhe1.AuthError):
            dhe1.open_(key, msg["topic"], bytes(bad))
    with pytest.raises(dhe1.AuthError):
        dhe1.open_(key, msg["topic"], b"{}")


def _stream(key, topic, env, cuts):
    s = dhe1.StreamDecryptor(key, env[4:16], topic.encode())
    body = env[16:]
    pt = b""
    prev = 0
    for c in list(cuts) + [len(body)]:
        pt += s.feed(body[prev:c])
        prev = c
    return pt + s.finish(), s


def test_stream_every_split_point():
    """Two fragments, split at EVERY offset, for each vector (incl. 10 KB gif)."""
    v = load()
    key = bytes.fromhex(v["key_hex"])
    for it in v["vectors"]:
        env = bytes.fromhex(it["envelope_hex"])
        want = bytes.fromhex(it["plaintext_hex"])
        step = 1 if len(env) < 600 else 7   # every offset for small; dense for gif
        for cut in range(0, len(env) - 16 + 1, step):
            got, s = _stream(key, it["topic"], env, [cut])
            assert got == want, (it["kind"], cut)
            # every update() but the last is a multiple of 16 (mbedtls requirement)
            assert all(n % 16 == 0 for n in s.updates[:-1])
        # and every offset for the gif too, but only around the staging edges
        if it["kind"] == "gif":
            for cut in list(range(0, 80)) + list(range(500, 560)) + list(range(len(env) - 16 - 80, len(env) - 16 + 1)):
                got, _ = _stream(key, it["topic"], env, [cut])
                assert got == want, cut


def test_stream_many_fragmentations():
    v = load()
    key = bytes.fromhex(v["key_hex"])
    gif = next(i for i in v["vectors"] if i["kind"] == "gif")
    env = bytes.fromhex(gif["envelope_hex"])
    want = bytes.fromhex(gif["plaintext_hex"])
    n = len(env) - 16
    rng = random.Random(7)
    for size in (1, 15, 16, 17, 31, 32, 33, 527, 528, 529, 1000, 4096):  # fixed fragment sizes (4096 = MQTT buffer)
        cuts = list(range(size, n, size))
        got, s = _stream(key, gif["topic"], env, cuts)
        assert got == want, size
        assert all(u % 16 == 0 for u in s.updates[:-1])
    for _ in range(200):                                               # random fragmentations
        cuts = sorted(rng.sample(range(1, n), rng.randint(1, 40)))
        got, _ = _stream(key, gif["topic"], env, cuts)
        assert got == want


def test_stream_detects_tamper_and_truncation():
    v = load()
    key = bytes.fromhex(v["key_hex"])
    gif = next(i for i in v["vectors"] if i["kind"] == "gif")
    env = bytes.fromhex(gif["envelope_hex"])
    for pos in (16, 600, len(env) - 17, len(env) - 1):
        bad = bytearray(env)
        bad[pos] ^= 0x80
        with pytest.raises(dhe1.AuthError):
            _stream(key, gif["topic"], bytes(bad), [1000])
    with pytest.raises(dhe1.AuthError):
        _stream(key, gif["topic"], env[:-1], [1000])
    with pytest.raises(dhe1.AuthError):
        _stream(key, DEVICE_ROOT + "msg", env, [1000])   # wrong AAD


# ---- the sim ---------------------------------------------------------------

def _load_sim():
    spec = importlib.util.spec_from_file_location("remote_sim", ROOT / "tools" / "remote-sim.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Msg:
    def __init__(self, topic, payload):
        self.topic, self.payload = topic, payload


def _sim(tmp_path, key_hex, device="Mabel-a1b2c3"):
    mod = _load_sim()
    args = argparse.Namespace(device_id=device, root="displayhub", out_dir=str(tmp_path),
                              state=None, key_hex=key_hex)
    return mod.Sim(args)


def test_sim_decrypts_python_encrypted_payloads(tmp_path):
    sim = _sim(tmp_path, KEY_HEX)
    key = bytes.fromhex(KEY_HEX)
    t = DEVICE_ROOT
    pt = json.dumps({"ts": 5000, "from": "Dean", "text": "hi there"}).encode()
    ct = AESGCM(key).encrypt(b"\x01" * 12, pt, (t + "msg").encode())   # independent of dhe1.seal
    sim._on_message(None, None, _Msg(t + "msg", b"DHE1" + b"\x01" * 12 + ct))
    assert sim.state["msg"]["text"] == "hi there" and sim.state["mode"] == "MESSAGE"

    sim._on_message(None, None, _Msg(t + "mode", dhe1.seal(key, t + "mode", b'{"ts":6000,"mode":"TIME"}')))
    assert sim.state["mode"] == "TIME" and sim.state["cmd_ts"] == 6000

    gif_pt = _gif_plaintext()
    sim._on_message(None, None, _Msg(t + "gif", dhe1.seal(key, t + "gif", gif_pt)))
    assert sim.state["gif_ts"] == TS and sim.state["mode"] == "GIF"


def test_sim_rejects_plaintext_wrong_topic_and_tamper(tmp_path):
    sim = _sim(tmp_path, KEY_HEX)
    key = bytes.fromhex(KEY_HEX)
    t = DEVICE_ROOT
    sim._on_message(None, None, _Msg(t + "msg", b'{"ts":5000,"text":"plain"}'))
    assert sim.state["msg_ts"] == 0                                    # plaintext refused
    env = dhe1.seal(key, t + "mode", b'{"ts":6000,"mode":"GIF"}')
    sim._on_message(None, None, _Msg(t + "msg", env))                  # replayed onto msg topic
    assert sim.state["cmd_ts"] == 0 and sim.state["msg_ts"] == 0
    bad = bytearray(dhe1.seal(key, t + "msg", b'{"ts":7000,"text":"x"}'))
    bad[-1] ^= 1
    sim._on_message(None, None, _Msg(t + "msg", bytes(bad)))
    assert sim.state["msg_ts"] == 0


def test_sim_without_key_still_plaintext(tmp_path):
    sim = _sim(tmp_path, None)
    sim._on_message(None, None, _Msg(DEVICE_ROOT + "msg", b'{"ts":5000,"text":"plain"}'))
    assert sim.state["msg"]["text"] == "plain"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--regen", action="store_true")
    if ap.parse_args().regen:
        VECTORS.write_text(json.dumps(build_vectors(), indent=1) + "\n")
        print("wrote", VECTORS)
