"""test_gif_to_oled.py — coverage for tools/gif_to_oled.py (GIF -> 1-bit clip)."""

from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "tools"))

import gif_to_oled as g  # noqa: E402
from rle_codec import decode_clip  # noqa: E402

BUNNY = PROJECT_ROOT / "tests" / "fixtures" / "bunny.gif"
GREEN = (200, 240, 185)
CREAM = (247, 238, 198)
BROWN = (70, 40, 35)


def _gif(frames, durations, **kw) -> bytes:
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   duration=durations, loop=0, **kw)
    return buf.getvalue()


def _bits(frame: bytes) -> np.ndarray:
    return g.unpack_frame(frame)


def test_packing_matches_frame_server_layout():
    bits = np.zeros((64, 128), dtype=bool)
    bits[0, 0] = True       # byte 0, MSB
    bits[0, 9] = True       # byte 1, bit 0x40
    bits[63, 127] = True    # last byte, LSB
    data = g.pack_frame(bits)
    assert len(data) == 1024
    assert data[0] == 0x80 and data[1] == 0x40 and data[1023] == 0x01


def test_area_fit_letterboxes_and_centres():
    # 256x64 source -> 128x32 centred vertically, black bars above and below.
    out = g.fit(np.full((64, 256), 255.0))
    assert out[:16].max() == 0 and out[48:].max() == 0
    assert np.allclose(out[16:48], 255.0)


def test_partial_frames_and_disposal_composited():
    # A white square moving over colour; Pillow optimises these into partial
    # frames. With disposal 2 and 1 every output frame must hold exactly one
    # square, in the right place, with no ghost of earlier positions.
    for disposal in (1, 2):
        frames = []
        for x in (10, 60, 110):
            im = Image.new("RGB", (128, 64), (30, 30, 30))
            im.paste((255, 255, 255), (x, 20, x + 8, 28))
            frames.append(im)
        data = _gif(frames, [100] * 3, disposal=disposal)
        out, fps = g.convert_gif(data, "threshold", fps=10)
        assert len(out) == 3
        for x, f in zip((10, 60, 110), out):
            b = _bits(f)
            assert b.sum() == 64, (disposal, x)
            assert b[20:28, x:x + 8].all()


def test_background_removed_and_outline_kept():
    im = Image.new("RGB", (480, 270), GREEN)
    im.paste(CREAM, (140, 20, 340, 250))
    # 2 source-pixel dark stroke across the body.
    im.paste(BROWN, (140, 130, 340, 132))
    data = _gif([im, im], [100, 100])
    out, _ = g.convert_gif(data, "lineart", fps=10)
    b = _bits(out[0])
    assert not b[:4].any() and not b[:, :8].any()          # background is black
    assert b[20:60, 50:78].mean() > 0.6                    # body is lit
    # The stroke is a continuous dark row through the lit body: some row in
    # the middle is entirely dark across the body's width.
    xs = slice(52, 76)
    dark_rows = [y for y in range(20, 45) if not b[y, xs].any()]
    assert dark_rows, "thin outline vanished after downscale"
    # and lit pixels sit on both sides of it
    assert b[dark_rows[0] - 2, xs].all() and b[dark_rows[-1] + 2, xs].all()


def test_static_input_is_temporally_stable():
    im = Image.new("RGB", (200, 100), GREEN)
    im.paste(CREAM, (50, 20, 150, 80))
    im.paste(BROWN, (50, 50, 150, 51))
    out, _ = g.convert_gif(_gif([im] * 4, [50] * 4), "lineart", fps=20)
    assert len(set(out)) == 1


def test_presets_and_invert():
    im = Image.new("RGB", (128, 64), GREEN)
    im.paste(CREAM, (20, 10, 100, 50))
    data = _gif([im, im], [100, 100])
    lit = {}
    for p in g.PRESETS:
        out, _ = g.convert_gif(data, p, fps=10)
        lit[p] = _bits(out[0])
    # threshold has no bg removal: pale green (luma ~224) is lit; lineart is not.
    assert lit["threshold"][0, 0] and not lit["lineart"][0, 0]
    assert not lit["photo"][0, 0]
    inv, _ = g.convert_gif(data, "lineart", fps=10, invert=True)
    assert np.array_equal(_bits(inv[0]), ~lit["lineart"])


def test_fps_resampling():
    assert g.resample_indices([100, 300], 10) == [0, 1, 1, 1]
    assert g.resample_indices([100, 100], 20) == [0, 0, 1, 1]
    assert g.resample_indices([50, 50, 50, 50], 10) == [0, 2]
    assert g.auto_fps([100] * 5) == 10
    assert g.auto_fps([10] * 5) == g.AUTO_FPS_MAX
    with pytest.raises(ValueError):
        g.convert_gif(b"", "lineart", fps=99)


def test_bad_preset():
    with pytest.raises(ValueError):
        g.convert_gif(b"x", "nope")


@pytest.mark.skipif(not BUNNY.exists(), reason="bunny fixture missing")
def test_bunny_end_to_end(tmp_path):
    out = tmp_path / "bunny.rlex"
    png = tmp_path / "sheet.png"
    r = subprocess.run([sys.executable, str(PROJECT_ROOT / "tools" / "gif_to_oled.py"),
                        str(BUNNY), "-o", str(out), "--preview", str(png)],
                       capture_output=True, text=True, check=True)
    assert "frames=" in r.stdout and "fps=" in r.stdout and "bytes=" in r.stdout
    blob = out.read_bytes()
    assert len(blob) < 300_000
    frames = decode_clip(blob)
    assert all(len(f) == 1024 for f in frames)
    lit = [_bits(f).mean() for f in frames]
    assert all(0.03 < v < 0.4 for v in lit)                # subject, not blank/white
    assert not _bits(frames[0])[:, :16].any()              # background removed
    with Image.open(png) as im:
        assert im.width > 128 * 4
