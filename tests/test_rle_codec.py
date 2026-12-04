"""test_rle_codec.py — Round-trip coverage for tools/rle_codec.py.

Verifies the encoder/decoder pair (PackBits + XOR-delta), the random-access
single-frame decoder, and the wire format. The C firmware decoder is a port
of this Python reference — keep them in lockstep.
"""

from __future__ import annotations

import os
import random
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "tools"))

from rle_codec import (  # noqa: E402
    FRAME_BYTES,
    KEYFRAME_INTERVAL,
    MAGIC,
    decode_clip,
    decode_frame,
    encode_clip,
    packbits_decode,
    packbits_encode,
)


# ── PackBits direct coverage ────────────────────────────────────────────────

def test_packbits_roundtrip_zeros():
    data = bytes(1024)                     # all zeros — heavily repeatable
    packed = packbits_encode(data)
    assert packbits_decode(packed) == data
    # 1024 zeros encodes as 8 repeat runs of 128 each → 8 * 2 = 16 bytes.
    assert len(packed) == 16


def test_packbits_roundtrip_ones():
    data = b"\xff" * 1024
    packed = packbits_encode(data)
    assert packbits_decode(packed) == data
    assert len(packed) == 16


def test_packbits_roundtrip_alternating():
    # Pathological: no runs ≥ 3, all bytes encode as literal.
    data = bytes((i & 0xFF) for i in range(256)) * 4
    assert len(data) == 1024
    packed = packbits_encode(data)
    assert packbits_decode(packed) == data
    # Worst case: 1024 / 128 = 8 literal-runs of 128 each → 8 * (1 + 128) = 1032.
    assert len(packed) <= 1040


def test_packbits_random_bytes():
    rng = random.Random(42)
    data = bytes(rng.randrange(256) for _ in range(1024))
    assert packbits_decode(packbits_encode(data)) == data


def test_packbits_mixed_runs():
    data = b"\x00" * 50 + b"\xff" * 80 + bytes(range(100)) + b"\xaa" * 200
    assert packbits_decode(packbits_encode(data)) == data


def test_packbits_empty():
    assert packbits_encode(b"") == b""
    assert packbits_decode(b"") == b""


# ── Clip encoder/decoder round-trip ─────────────────────────────────────────

def _solid_frame(byte: int) -> bytes:
    return bytes([byte] * FRAME_BYTES)


def test_encode_decode_single_frame():
    frames = [_solid_frame(0xAA)]
    blob = encode_clip(frames)
    assert blob[0:4] == MAGIC
    assert decode_clip(blob) == frames


def test_encode_decode_all_zeros_long_clip():
    frames = [bytes(FRAME_BYTES)] * 100
    blob = encode_clip(frames)
    out = decode_clip(blob)
    assert len(out) == 100
    assert all(f == bytes(FRAME_BYTES) for f in out)
    # All-zero clip should compress dramatically. Floor is dominated by
    # the 4-byte index entry per frame (4*100 = 400 B) + ~19 B per frame
    # payload (1 type + 2 len + 16 PackBits-of-zeros) → ~2.3 KB total.
    assert len(blob) < 3000, f"all-zero clip blew up to {len(blob)} bytes"


def test_encode_decode_xor_delta_path():
    """Tiny pixel-change between frames exercises the XOR-delta branch."""
    rng = random.Random(123)
    base = bytearray(rng.randrange(256) for _ in range(FRAME_BYTES))
    frames = []
    for i in range(50):
        f = bytearray(base)
        # Toggle one byte per frame so successive frames differ minimally.
        f[i] ^= 0xFF
        frames.append(bytes(f))
        base = f
    blob = encode_clip(frames)
    assert decode_clip(blob) == frames


def test_encode_decode_random_frames():
    rng = random.Random(7)
    frames = [bytes(rng.randrange(256) for _ in range(FRAME_BYTES)) for _ in range(30)]
    blob = encode_clip(frames)
    assert decode_clip(blob) == frames


def test_keyframe_interval_default_is_20():
    # Confirm the constant we ship is what we tell the firmware to expect.
    assert KEYFRAME_INTERVAL == 20


def test_encode_decode_with_custom_keyframe_interval():
    rng = random.Random(11)
    frames = [bytes(rng.randrange(256) for _ in range(FRAME_BYTES)) for _ in range(25)]
    blob = encode_clip(frames, keyframe_interval=5)
    assert blob[5] == 5
    assert decode_clip(blob) == frames


# ── Random-access decode_frame ──────────────────────────────────────────────

def test_decode_frame_matches_decode_clip():
    rng = random.Random(99)
    frames = [bytes(rng.randrange(256) for _ in range(FRAME_BYTES)) for _ in range(45)]
    blob = encode_clip(frames)
    full  = decode_clip(blob)
    # Spot-check at every position to exercise both keyframes and deltas.
    for i in (0, 1, 19, 20, 21, 39, 40, 44):
        assert decode_frame(blob, i) == full[i], f"frame {i} mismatch"


def test_decode_frame_out_of_range():
    blob = encode_clip([_solid_frame(0)])
    with pytest.raises(IndexError):
        decode_frame(blob, 5)


# ── Input validation ────────────────────────────────────────────────────────

def test_encode_rejects_empty():
    with pytest.raises(ValueError):
        encode_clip([])


def test_encode_rejects_wrong_frame_size():
    with pytest.raises(ValueError):
        encode_clip([b"\x00" * 512])


def test_decode_rejects_bad_magic():
    with pytest.raises(ValueError):
        decode_clip(b"WRONG" + bytes(100))


# ── Compression realism (smoke test, not a hard contract) ───────────────────

def test_realistic_animation_compresses_well():
    """A moving-rectangle pattern (similar to the synthetic test GIF) should
    compress to a small fraction of its raw size via the XOR-delta path."""
    frames = []
    for i in range(60):                    # 3 seconds at 20 fps
        f = bytearray(FRAME_BYTES)
        # Draw a 30x30 white rect that slides 1 px per frame on a black bg.
        x0 = (i * 1) % 96
        for y in range(15, 45):
            for x in range(x0, x0 + 30):
                f[(y * 128 + x) // 8] |= 1 << (7 - x % 8)
        frames.append(bytes(f))
    blob = encode_clip(frames)
    raw_size = 60 * FRAME_BYTES
    ratio = len(blob) / raw_size
    # Expect at least 3x compression on this trivial animation.
    assert ratio < 0.34, f"compression ratio {ratio:.2%} worse than expected"
    assert decode_clip(blob) == frames
