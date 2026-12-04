#!/usr/bin/env python3
"""gif_to_oled.py — colour GIF -> 128x64 1-bit clip for the Little Screens OLED.

Reference implementation: web/oled.js is a port of this file and must match
it bit-for-bit where it can, so every constant is spelled out below.
Only numpy + Pillow are used; every step is a plain loop / elementwise op that
maps onto canvas ImageData + typed arrays.

Why not "resize then threshold"?  A cartoon outline is 3-4 source pixels wide.
At the ~0.24x scale needed to fit 480x270 into 128x64 it becomes ~1 pixel and
a point-sampled threshold shatters it; the flat background has about the same
luminance as the body, so a global threshold also can't separate them.  The
pipeline below (a) separates subject from background by COLOUR, (b) measures
ink at full resolution and averages it by AREA so thin strokes still register,
and (c) uses a fixed ordered-dither matrix so nothing shimmers between frames.

Output format (identical to what web/oled.js produces):
  1024 bytes per frame, row-major, 16 bytes per row, MSB first, bit set =
  lit pixel.  Frames are then packed with tools/rle_codec.encode_clip.

Algorithm
=========
0. Decode.  Pillow's GIF plugin applies disposal methods and partial-frame
   rectangles internally, so ImageSequence frames converted to RGBA are
   already full-canvas composites (tests/test_gif_to_oled.py verifies this
   with disposal 1/2 and partial frames).  Per-frame delay is info["duration"]
   in ms; a delay < 20 ms is treated as 100 ms (what browsers do).
   [JS: gifuct-js patches must be composited onto a running canvas honouring
   disposalType; same result.]

1. Background (once per clip, so it cannot flicker).  Collect the outer
   1-pixel ring of every frame, keeping only pixels with alpha >= 128.
   bg = per-channel median of those samples.  The background is "flat" if
   >= 85 % of the samples lie within colour distance BG_TOL = 40 of bg, where
   distance is Euclidean in RGB and compared squared (d2 <= 1600).  If more
   than half the ring is transparent the background is "alpha" (no colour
   test).  Otherwise there is no background to remove.

2. Subject mask (per frame, full resolution).  subj = alpha >= 128 and, for a
   flat background, d2(pixel, bg) > BG_TOL^2.  With no flat background subj
   is just alpha >= 128.  (GIF dithering makes the background noisy by +-5
   per channel; BG_TOL = 40 swallows that but keeps the pale-grey shadow.)

3. Luma  L = 0.299 R + 0.587 G + 0.114 B  (0..255, float).

4. Fit.  s = min(128 / w, 64 / h); tw = max(1, round(w s)); th likewise.
   The tw x th image is centred in the 128x64 frame at x0 = (128 - tw) // 2,
   y0 = (64 - th) // 2; everything outside is black (letterbox).
   Downscaling is an exact AREA average: output pixel i of an axis covers the
   source interval [i * n_in / n_out, (i + 1) * n_in / n_out) and each source
   pixel is weighted by its overlap with that interval (fractional at the
   edges).  Rows are reduced first, then columns.

5. Presets.  All three use the same fit() from step 4.

   lineart (default)  — "sticker with ink cut-outs":
     dark   = subj and L < STROKE_L                (STROKE_L = 120)
     cov    = fit(subj)                       (fraction of the cell that is subject)
     stroke = fit(dark) / max(cov, 0.001) >= STROKE_MIN        (STROKE_MIN = 0.2)
     lit    = cov >= FILL_MIN (0.5) and not stroke
     then isolated-pixel removal on the 1-bit result: a lit pixel with fewer
     than ISOLATED_MIN = 2 lit pixels among its 8 neighbours (outside the
     frame counts as unlit) is cleared.
     So the subject silhouette is lit and every dark stroke (outline between
     body parts, eye, mouth, tail swirl, leg gaps) is cut out as black.  The
     0.2 threshold means a stroke covering a fifth of a cell survives, so a
     1-2 source-pixel line stays continuous after the ~0.24x downscale;
     paler detail (the pink blush, grey shadow) is deliberately dropped
     instead of stippled, because a stipple reads as dirt at this size.
     The outer outline merges into the black OLED background, so the
     silhouette itself is the outline.  Tried and rejected: keeping the
     dark outline as a 1-px inner rim (dotted, noisy) and a Bayer stipple
     for faint ink.

   photo  — ordered dither of luminance:
     tone = fit(L * subj) / 255
     B    = (BAYER8[y % 8][x % 8] + 0.5) / 64
     lit  = tone > B
     (a flat background is still removed, so it goes black rather than
     becoming a dither field.)

   threshold  — plain luminance cut, no background
     removal:  lit = fit(L) >= THRESHOLD (default 164).

6. --invert flips every bit of the whole 128x64 frame (letterbox included).

7. Timing.  durations d[i] (step 0).  Total D = sum d.  fps = the user's
   value, else clamp(round(1000 / mean(d)), 1, AUTO_FPS_MAX = 20).  Output
   frame count n = max(1, round(D * fps / 1000)); output frame k shows the
   source frame that is on screen at t = k * 1000 / fps ms (cumulative
   durations, start inclusive).  Slow GIFs therefore get duplicated frames,
   fast ones get dropped frames, and loop length is preserved.

8. Pack: byte index = y * 16 + x // 8, bit = 0x80 >> (x % 8).

Bayer matrices (value = matrix entry, threshold uses +0.5 as above):
  BAYER4 = [[0, 8, 2,10],[12, 4,14, 6],[ 3,11, 1, 9],[15, 7,13, 5]]
  BAYER8[y][x] = 4 * BAYER4[y % 4][x % 4] + [[0,2],[3,1]][(y // 4) % 2][(x // 4) % 2]
  (the standard recursive construction; BAYER8 is generated in code below.)
"""

from __future__ import annotations

import argparse
import io
import math
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple, Union

import numpy as np
from PIL import Image, ImageSequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rle_codec import encode_clip  # noqa: E402

W, H = 128, 64
FRAME_BYTES = W * H // 8

PRESETS = ("lineart", "photo", "threshold")

BG_TOL         = 40       # RGB distance below which a pixel is "background"
BG_FLAT_FRAC   = 0.85     # border share that must match bg to call it flat
ALPHA_MIN      = 128      # alpha at or above this counts as opaque
STROKE_L       = 120.0    # luma below which a subject pixel is a dark stroke
STROKE_MIN     = 0.2      # stroke share of a cell that cuts it dark
ISOLATED_MIN   = 2        # lit neighbours (of 8) needed to keep a lit pixel
FILL_MIN       = 0.5      # subject coverage needed for a cell to be lit
DEFAULT_THRESHOLD = 164   # default luminance cut
MIN_DELAY_MS   = 20       # shorter GIF delays are treated as 100 ms
AUTO_FPS_MAX   = 20       # auto fps cap; the I2C OLED can't show much more
FPS_MIN, FPS_MAX = 1, 30

BAYER4 = np.array([[0, 8, 2, 10],
                   [12, 4, 14, 6],
                   [3, 11, 1, 9],
                   [15, 7, 13, 5]], dtype=np.float64)
_Q = np.array([[0, 2], [3, 1]], dtype=np.float64)
BAYER8 = 4.0 * np.tile(BAYER4, (2, 2)) + np.kron(_Q, np.ones((4, 4)))

Source = Union[str, Path, bytes]


# ── decode ──────────────────────────────────────────────────────────────────

def _open(source: Source) -> Image.Image:
    if isinstance(source, (bytes, bytearray)):
        return Image.open(io.BytesIO(bytes(source)))
    return Image.open(source)


def _iter_rgba(im: Image.Image):
    """Yield (rgba uint8 HxWx4, duration_ms). Pillow already composites
    disposal/partial frames onto the full canvas, so no running canvas here;
    stacking our own on top would double-apply disposal."""
    for fr in ImageSequence.Iterator(im):
        d = int(fr.info.get("duration", 0) or 0)
        if d < MIN_DELAY_MS:
            d = 100
        yield np.asarray(fr.convert("RGBA"), dtype=np.uint8), d


def _border(rgba: np.ndarray) -> np.ndarray:
    ring = np.concatenate([rgba[0], rgba[-1], rgba[1:-1, 0], rgba[1:-1, -1]])
    return ring[ring[:, 3] >= ALPHA_MIN][:, :3]


def detect_background(rings: Sequence[np.ndarray], opaque_frac: float
                      ) -> Optional[np.ndarray]:
    """Return the flat background colour (float RGB) or None."""
    if opaque_frac < 0.5:
        return None                      # transparent background; alpha handles it
    samples = np.concatenate(rings).astype(np.float64)
    if len(samples) == 0:
        return None
    bg = np.median(samples, axis=0)
    d2 = ((samples - bg) ** 2).sum(axis=1)
    if (d2 <= BG_TOL ** 2).mean() < BG_FLAT_FRAC:
        return None
    return bg


# ── geometry ────────────────────────────────────────────────────────────────

def _fit_size(w: int, h: int) -> Tuple[int, int]:
    s = min(W / w, H / h)
    return min(W, max(1, round(w * s))), min(H, max(1, round(h * s)))


def _area_axis0(a: np.ndarray, n_out: int) -> np.ndarray:
    """Exact area average along axis 0 (fractional edge weights)."""
    n_in = a.shape[0]
    ratio = n_in / n_out
    out = np.empty((n_out,) + a.shape[1:], dtype=np.float64)
    for i in range(n_out):
        lo, hi = i * ratio, (i + 1) * ratio
        j0, j1 = int(math.floor(lo)), min(n_in, int(math.ceil(hi)))
        wts = np.array([max(0.0, min(hi, j + 1) - max(lo, j)) for j in range(j0, j1)])
        out[i] = np.tensordot(wts, a[j0:j1], axes=(0, 0)) / ratio
    return out


def fit(plane: np.ndarray) -> np.ndarray:
    """Area-downscale an HxW plane to fit 128x64, centred on black."""
    h, w = plane.shape
    tw, th = _fit_size(w, h)
    a = _area_axis0(plane.astype(np.float64), th)
    a = _area_axis0(a.T, tw).T
    out = np.zeros((H, W), dtype=np.float64)
    x0, y0 = (W - tw) // 2, (H - th) // 2
    out[y0:y0 + th, x0:x0 + tw] = a
    return out


# ── presets ─────────────────────────────────────────────────────────────────

def _luma(rgb: np.ndarray) -> np.ndarray:
    return rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114


def _subject(rgba: np.ndarray, bg: Optional[np.ndarray]) -> np.ndarray:
    subj = rgba[..., 3] >= ALPHA_MIN
    if bg is not None:
        d2 = ((rgba[..., :3].astype(np.float64) - bg) ** 2).sum(axis=-1)
        subj &= d2 > BG_TOL ** 2
    return subj


def _bayer_grid(m: np.ndarray) -> np.ndarray:
    n = m.shape[0]
    yy, xx = np.mgrid[0:H, 0:W]
    return (m[yy % n, xx % n] + 0.5) / (n * n)


def _drop_isolated(bits: np.ndarray) -> np.ndarray:
    """Clear lit pixels with < ISOLATED_MIN lit 8-neighbours (stray specks)."""
    p = np.pad(bits.astype(np.int32), 1)
    n = sum(p[1 + dy:1 + dy + H, 1 + dx:1 + dx + W]
            for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx)
    return bits & (n >= ISOLATED_MIN)


def render_frame(rgba: np.ndarray, preset: str = "lineart",
                 bg: Optional[np.ndarray] = None,
                 threshold: int = DEFAULT_THRESHOLD) -> np.ndarray:
    """RGBA uint8 -> 64x128 bool (True = lit)."""
    luma = _luma(rgba[..., :3].astype(np.float64))
    if preset == "threshold":
        return fit(luma) >= threshold
    subj = _subject(rgba, bg)
    sf = subj.astype(np.float64)
    if preset == "photo":
        tone = fit(luma * sf) / 255.0
        return tone > _bayer_grid(BAYER8)
    if preset == "lineart":
        dark = (subj & (luma < STROKE_L)).astype(np.float64)
        cov = fit(sf)
        stroke = fit(dark) / np.maximum(cov, 0.001) >= STROKE_MIN
        return _drop_isolated((cov >= FILL_MIN) & ~stroke)
    raise ValueError(f"unknown preset {preset!r} (expected one of {PRESETS})")


def pack_frame(bits: np.ndarray) -> bytes:
    return np.packbits(bits.astype(np.uint8), axis=1).tobytes()


def unpack_frame(data: bytes) -> np.ndarray:
    return np.unpackbits(np.frombuffer(data, dtype=np.uint8)).reshape(H, W).astype(bool)


# ── timing ──────────────────────────────────────────────────────────────────

def auto_fps(durations: Sequence[int]) -> int:
    mean = sum(durations) / len(durations)
    return max(FPS_MIN, min(AUTO_FPS_MAX, round(1000.0 / mean)))


def resample_indices(durations: Sequence[int], fps: int) -> List[int]:
    """Source-frame index for each output frame at a fixed fps."""
    total = sum(durations)
    n = max(1, round(total * fps / 1000.0))
    ends, acc = [], 0
    for d in durations:
        acc += d
        ends.append(acc)
    out, i = [], 0
    for k in range(n):
        t = k * 1000.0 / fps
        while i < len(ends) - 1 and t >= ends[i]:
            i += 1
        out.append(i)
    return out


# ── public API ──────────────────────────────────────────────────────────────

def convert_gif(source: Source, preset: str = "lineart",
                fps: Optional[int] = None, invert: bool = False,
                threshold: int = DEFAULT_THRESHOLD
                ) -> Tuple[List[bytes], int]:
    """GIF (path or bytes) -> (frames: list of 1024-byte bitmaps, fps)."""
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset!r} (expected one of {PRESETS})")
    if fps is not None and not (FPS_MIN <= fps <= FPS_MAX):
        raise ValueError(f"fps must be {FPS_MIN}..{FPS_MAX}, got {fps}")

    # Pass 1: delays + border samples (cheap; avoids holding every frame).
    durations, rings, opaque, ring_px = [], [], 0, 0
    with _open(source) as im:
        for rgba, d in _iter_rgba(im):
            durations.append(d)
            ring = _border(rgba)
            rings.append(ring)
            opaque += len(ring)
            ring_px += 2 * (rgba.shape[0] + rgba.shape[1]) - 4
    if not durations:
        raise ValueError("GIF contains no frames")
    bg = None
    if preset != "threshold":
        bg = detect_background(rings, opaque / max(1, ring_px))

    use_fps = fps if fps is not None else auto_fps(durations)
    order = resample_indices(durations, use_fps)
    needed = set(order)

    # Pass 2: render only the source frames that survive resampling.
    cache = {}
    with _open(source) as im:
        for idx, (rgba, _d) in enumerate(_iter_rgba(im)):
            if idx in needed:
                bits = render_frame(rgba, preset, bg, threshold)
                if invert:
                    bits = ~bits
                cache[idx] = pack_frame(bits)
    return [cache[i] for i in order], use_fps


# ── preview ─────────────────────────────────────────────────────────────────

def _bitmap_image(frame: bytes, scale: int) -> Image.Image:
    img = Image.fromarray(unpack_frame(frame).astype(np.uint8) * 255)
    return img.resize((W * scale, H * scale), Image.NEAREST)


def contact_sheet(frames: Sequence[bytes], scale: int = 4, cols: int = 4,
                  max_frames: int = 16) -> Image.Image:
    """Evenly spaced frames, white-on-black, nearest-neighbour scaled."""
    n = min(len(frames), max_frames)
    picks = [frames[round(i * (len(frames) - 1) / max(1, n - 1))] for i in range(n)]
    cols = min(cols, n)
    rows = (n + cols - 1) // cols
    gap = 6
    sheet = Image.new("L", (cols * (W * scale + gap) + gap,
                            rows * (H * scale + gap) + gap), 70)
    for i, f in enumerate(picks):
        sheet.paste(_bitmap_image(f, scale),
                    (gap + (i % cols) * (W * scale + gap),
                     gap + (i // cols) * (H * scale + gap)))
    return sheet


def save_preview_gif(frames: Sequence[bytes], fps: int, path: str, scale: int = 4) -> None:
    imgs = [_bitmap_image(f, scale) for f in frames]
    imgs[0].save(path, save_all=True, append_images=imgs[1:], loop=0,
                 duration=max(20, round(1000 / fps)), disposal=1)


# ── CLI ─────────────────────────────────────────────────────────────────────

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Convert a colour GIF to a 128x64 1-bit RLEX clip.")
    ap.add_argument("input")
    ap.add_argument("-o", "--output", help="RLEX output path")
    ap.add_argument("--preview", help="contact-sheet PNG (4x, white on black)")
    ap.add_argument("--preview-gif", help="animated GIF preview (4x)")
    ap.add_argument("--preset", choices=PRESETS, default="lineart")
    ap.add_argument("--fps", type=int, help=f"{FPS_MIN}-{FPS_MAX}; default from the GIF, max {AUTO_FPS_MAX}")
    ap.add_argument("--invert", action="store_true")
    ap.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD,
                    help="threshold preset only (0-255)")
    a = ap.parse_args(argv)

    frames, fps = convert_gif(a.input, a.preset, a.fps, a.invert, a.threshold)
    blob = encode_clip(frames)
    if a.output:
        Path(a.output).write_bytes(blob)
    if a.preview:
        contact_sheet(frames).save(a.preview)
    if a.preview_gif:
        save_preview_gif(frames, fps, a.preview_gif)
    print(f"frames={len(frames)} fps={fps} bytes={len(blob)} preset={a.preset}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
