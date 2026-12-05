"""Junction lighting match: a bright cut to a dark clip should be softened at the
opening of the second clip without flattening the rest of it."""

import subprocess
import uuid
from pathlib import Path

from PIL import Image, ImageDraw

from app.services.video_editor.composer import (
    JUNCTION_MAX_GAMMA,
    _extract_edge_frame,
    _frame_luma,
    _match_junction,
)


def _still(path: Path, wall: int, h: int = 720, w: int = 1280) -> Path:
    img = Image.new("RGB", (w, h), (wall, wall, wall))
    d = ImageDraw.Draw(img)
    for y in range(0, int(h * 0.42)):
        v = max(0, min(255, wall - 10 + (y * 20) // int(h * 0.42) + ((y % 9) - 4)))
        d.line([(0, y), (w, y)], fill=(v, v, v))
    d.rectangle([420, 520, 860, 660], fill=(40, 90, 160))
    d.rectangle([0, 660, w, h], fill=(30, 30, 30))
    img.save(path)
    return path


def _clip_from_still(still: Path, dest: Path, seconds: float = 2.0) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-loop", "1", "-i", str(still),
         "-t", str(seconds), "-r", "30", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(dest)],
        check=True, timeout=120,
    )
    return dest


def test_dark_next_clip_opening_is_brightened_toward_previous(tmp_path):
    bright = _clip_from_still(_still(tmp_path / "a.png", 150), tmp_path / "a.mp4")
    dark = _clip_from_still(_still(tmp_path / "b.png", 70), tmp_path / "b.mp4")

    before_start = _frame_luma(_extract_edge_frame(dark, tmp_path / "b0.png", at_end=False))
    prev_end = _frame_luma(_extract_edge_frame(bright, tmp_path / "a1.png", at_end=True))

    out = _match_junction(bright, dark, tmp_path, 1, 1280, 720)
    assert out is not None and out.exists()

    after_start = _frame_luma(_extract_edge_frame(out, tmp_path / "o0.png", at_end=False))
    after_end = _frame_luma(_extract_edge_frame(out, tmp_path / "o1.png", at_end=True))

    # Opening moves toward the previous clip's end level...
    assert after_start > before_start
    assert abs(after_start - prev_end) < abs(before_start - prev_end)
    # ...and the clip body keeps its own (dark) level (only the opening eases).
    assert abs(after_end - before_start) < 0.05


def test_close_cut_is_left_untouched(tmp_path):
    a = _clip_from_still(_still(tmp_path / "a.png", 150), tmp_path / "a.mp4")
    b = _clip_from_still(_still(tmp_path / "b.png", 146), tmp_path / "b.mp4")
    assert _match_junction(a, b, tmp_path, 1, 1280, 720) is None
