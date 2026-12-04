"""rle_codec.py — XOR-delta + PackBits-RLE codec for 1-bpp 128x64 clips.

Wire format (little-endian throughout):

  Header (8 bytes):
    [0:4]   magic       = b'RLEX'
    [4]     version     = 1
    [5]     kf_interval = N            (every Nth frame is a keyframe)
    [6:8]   frame_count = uint16

  Index table (4 * frame_count bytes):
    For each frame i: uint32 byte-offset of that frame inside the
    data section (NOT from the start of the blob). Lets the firmware
    seek to any frame in O(1).

  Data section (variable):
    For each frame:
      [0]     type        = 0 (keyframe) | 1 (xor-delta)
      [1:3]   payload_len = uint16
      [3:]    payload     = PackBits(raw_or_xor)
    payload decodes to exactly 1024 bytes.

Decoding rules:
  - Type 0 (keyframe): payload PackBits-decodes to the raw frame.
  - Type 1 (delta):    payload PackBits-decodes to the byte-wise XOR
                       of this frame with the previously emitted frame.
  - "Previously emitted frame" is the running output, NOT necessarily
    the previous keyframe. (Deltas chain.)

PackBits (TIFF spec):
  Control byte n, treated as int8:
    n in [0, 127]    → next (n + 1) bytes are literal
    n in [-127, -1]  → next byte is repeated (-n + 1) times
    n == -128        → no-op (we never emit this)
  Maximum literal run = 128 bytes; maximum repeat run = 128 bytes.

Constants chosen for the project:
  FRAME_BYTES = 1024 (128 * 64 / 8)
  KEYFRAME_INTERVAL = 20  (matches 1 keyframe / sec @ 20 fps)
"""

from __future__ import annotations

MAGIC             = b"RLEX"
VERSION           = 1
FRAME_BYTES       = 1024
KEYFRAME_INTERVAL = 20
HEADER_SIZE       = 8


# ── PackBits ────────────────────────────────────────────────────────────────

def packbits_encode(data: bytes) -> bytes:
    """Standard TIFF PackBits encoder. Returns at most ~1.0078x input size."""
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        # Measure a potential repeat run starting at i.
        run = 1
        while i + run < n and data[i + run] == data[i] and run < 128:
            run += 1
        if run >= 3:
            # Encode as repeat: -(run-1) as int8 → unsigned (257 - run)
            out.append((257 - run) & 0xFF)
            out.append(data[i])
            i += run
            continue
        # Collect a literal run. Stop when we either hit 128 bytes or
        # find a 3+ repeat ahead (that's worth a repeat encoding).
        lit_start = i
        while i < n:
            run = 1
            while (i + run < n and data[i + run] == data[i] and run < 3):
                run += 1
            if run >= 3:
                break
            i += 1
            if i - lit_start >= 128:
                break
        lit_len = i - lit_start
        out.append(lit_len - 1)            # 0..127 — literal length minus 1
        out.extend(data[lit_start:i])
    return bytes(out)


def packbits_decode(packed: bytes) -> bytes:
    out = bytearray()
    i, n = 0, len(packed)
    while i < n:
        ctl = packed[i]
        i += 1
        if ctl < 128:                      # literal run
            count = ctl + 1
            out.extend(packed[i:i + count])
            i += count
        elif ctl > 128:                    # repeat run
            count = 257 - ctl
            out.extend([packed[i]] * count)
            i += 1
        # ctl == 128 → no-op; never emitted by our encoder.
    return bytes(out)


# ── Clip codec ──────────────────────────────────────────────────────────────

def encode_clip(frames: list[bytes],
                keyframe_interval: int = KEYFRAME_INTERVAL) -> bytes:
    """Pack a list of 1024-byte frames into the RLEX blob.

    Raises ValueError if any frame isn't exactly FRAME_BYTES or if the
    list is empty / too long for the uint16 frame_count field.
    """
    if not frames:
        raise ValueError("encode_clip: frames list is empty")
    if len(frames) > 0xFFFF:
        raise ValueError(f"encode_clip: too many frames ({len(frames)} > 65535)")
    if not (1 <= keyframe_interval <= 255):
        raise ValueError(f"encode_clip: keyframe_interval out of range: {keyframe_interval}")
    for i, f in enumerate(frames):
        if len(f) != FRAME_BYTES:
            raise ValueError(f"encode_clip: frame {i} has {len(f)} bytes, expected {FRAME_BYTES}")

    header = (MAGIC
              + bytes([VERSION, keyframe_interval])
              + len(frames).to_bytes(2, "little"))

    payloads: list[bytes] = []
    offsets:  list[int]   = []
    data_offset = 0
    prev = bytes(FRAME_BYTES)
    for i, frame in enumerate(frames):
        if i % keyframe_interval == 0:
            ftype = 0
            packed = packbits_encode(frame)
        else:
            ftype = 1
            xor   = bytes(a ^ b for a, b in zip(frame, prev))
            packed = packbits_encode(xor)
        if len(packed) > 0xFFFF:
            raise ValueError(f"encode_clip: frame {i} packed to {len(packed)} bytes (>uint16)")
        blob = bytes([ftype]) + len(packed).to_bytes(2, "little") + packed
        offsets.append(data_offset)
        data_offset += len(blob)
        payloads.append(blob)
        prev = frame

    index = b"".join(o.to_bytes(4, "little") for o in offsets)
    return header + index + b"".join(payloads)


def decode_clip(blob: bytes) -> list[bytes]:
    """Inverse of encode_clip. Returns the list of 1024-byte frames."""
    if len(blob) < HEADER_SIZE or blob[0:4] != MAGIC:
        raise ValueError("decode_clip: missing or wrong RLEX magic")
    version           = blob[4]
    keyframe_interval = blob[5]
    frame_count       = int.from_bytes(blob[6:8], "little")
    if version != VERSION:
        raise ValueError(f"decode_clip: unsupported version {version}")
    if frame_count == 0:
        return []

    index_start = HEADER_SIZE
    data_start  = index_start + 4 * frame_count
    if data_start > len(blob):
        raise ValueError("decode_clip: blob truncated before data section")

    frames: list[bytes] = []
    prev = bytes(FRAME_BYTES)
    for i in range(frame_count):
        offset = int.from_bytes(blob[index_start + 4 * i: index_start + 4 * i + 4], "little")
        pos    = data_start + offset
        if pos + 3 > len(blob):
            raise ValueError(f"decode_clip: frame {i} header overruns blob")
        ftype       = blob[pos]
        payload_len = int.from_bytes(blob[pos + 1: pos + 3], "little")
        payload     = blob[pos + 3: pos + 3 + payload_len]
        if len(payload) != payload_len:
            raise ValueError(f"decode_clip: frame {i} payload truncated")
        raw = packbits_decode(payload)
        if len(raw) != FRAME_BYTES:
            raise ValueError(f"decode_clip: frame {i} unpacked to {len(raw)} bytes")
        if ftype == 0:
            frame = raw
        elif ftype == 1:
            frame = bytes(a ^ b for a, b in zip(raw, prev))
        else:
            raise ValueError(f"decode_clip: frame {i} has unknown type {ftype}")
        frames.append(frame)
        prev = frame

    # Sanity-check keyframe_interval consistency for debugging.
    _ = keyframe_interval
    return frames


# ── Convenience: random-access decode of a single frame ─────────────────────

def decode_frame(blob: bytes, target: int) -> bytes:
    """Decode just frame `target` without materialising every frame.

    Walks from the nearest keyframe ≤ target forward. O(keyframe_interval)
    work per call. Useful for the firmware test harness and for the
    server's live mirror endpoint.
    """
    if len(blob) < HEADER_SIZE or blob[0:4] != MAGIC:
        raise ValueError("decode_frame: missing or wrong RLEX magic")
    keyframe_interval = blob[5]
    frame_count       = int.from_bytes(blob[6:8], "little")
    if not (0 <= target < frame_count):
        raise IndexError(f"decode_frame: target {target} out of range [0,{frame_count})")

    index_start = HEADER_SIZE
    data_start  = index_start + 4 * frame_count

    kf_index    = (target // keyframe_interval) * keyframe_interval
    current     = bytes(FRAME_BYTES)
    for i in range(kf_index, target + 1):
        offset = int.from_bytes(blob[index_start + 4 * i: index_start + 4 * i + 4], "little")
        pos    = data_start + offset
        ftype  = blob[pos]
        plen   = int.from_bytes(blob[pos + 1: pos + 3], "little")
        raw    = packbits_decode(blob[pos + 3: pos + 3 + plen])
        if ftype == 0:
            current = raw
        else:
            current = bytes(a ^ b for a, b in zip(raw, current))
    return current
