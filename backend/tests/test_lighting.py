"""Lighting-anchor correction: verify it fixes brightness/tint drift against the Master,
leaves already-correct frames untouched, and respects confidence/tolerance bounds."""

from pathlib import Path

from PIL import Image, ImageDraw

from app.services.generation.lighting import (
    compute_correction,
    match_still_to_master,
    measure_clip_lighting,
    measure_lighting,
)


def _scene_image(path: Path, wall_gray: int, monitor_color=(40, 90, 160), shirt_gray: int = 30):
    """Synthetic 'desk scene': upper band = wall (anchor), bottom = desk/shirt/monitor."""
    w, h = 1280, 720
    img = Image.new("RGB", (w, h), (wall_gray, wall_gray, wall_gray))
    d = ImageDraw.Draw(img)
    # Textured wall (vertical gradient + coarse noise) so the anchor has spread like a
    # photographed room while staying a single stable background tone.
    rng = 9
    band = int(h * 0.42)
    for y in range(0, band):
        v = max(0, min(255, wall_gray - 10 + (y * 20) // max(1, band) + ((y % rng) - rng // 2)))
        d.line([(0, y), (w, y)], fill=(v, v, v))
    # Monitor sits LOW (below the background anchor band) and varies between scenes.
    d.rectangle([420, 520, 860, 660], fill=monitor_color)
    # Foreground shirt / desk (bottom).
    d.rectangle([0, 660, w, h], fill=(shirt_gray, shirt_gray, shirt_gray))
    img.save(path)


def test_master_and_matching_frame_are_within_tolerance(tmp_path):
    master = tmp_path / "master.png"
    _scene_image(master, wall_gray=140)
    mstats = measure_lighting(master)
    assert mstats is not None and mstats.trusted

    same = tmp_path / "same.png"
    _scene_image(same, wall_gray=145)  # tiny difference
    corr = match_still_to_master(same, master, tmp_path / "out.png")
    assert not corr.applied  # left exactly as-is


def test_over_bright_frame_is_pulled_back_toward_master(tmp_path):
    master = tmp_path / "master.png"
    _scene_image(master, wall_gray=100)
    bright = tmp_path / "bright.png"
    _scene_image(bright, wall_gray=235)

    out = tmp_path / "corrected.png"
    corr = match_still_to_master(bright, master, out)
    assert corr.applied
    assert corr.gain < 1.0
    before = measure_lighting(bright).luma
    after = measure_lighting(out).luma
    master_luma = measure_lighting(master).luma
    # Moves meaningfully toward the master and never past it into the floor.
    assert after < before
    assert abs(after - master_luma) < abs(before - master_luma)


def test_black_frame_is_not_trusted(tmp_path):
    master = tmp_path / "master.png"
    _scene_image(master, wall_gray=120)
    black = tmp_path / "black.png"
    Image.new("RGB", (320, 180), (0, 0, 0)).save(black)
    stats = measure_lighting(black)
    assert stats is not None
    assert not stats.trusted
    corr = match_still_to_master(black, master, tmp_path / "out.png")
    assert not corr.applied


def test_monitor_content_change_does_not_fool_anchor(tmp_path):
    master = tmp_path / "master.png"
    _scene_image(master, wall_gray=120, monitor_color=(40, 90, 160))
    moved = tmp_path / "moved.png"
    # Same lighting, different monitor content (bright chart) and darker shirt.
    _scene_image(moved, wall_gray=122, monitor_color=(250, 250, 250), shirt_gray=10)
    corr = match_still_to_master(moved, master, tmp_path / "out.png")
    assert not corr.applied, corr.reason


def test_clip_drifting_dark_gets_a_rising_gain(tmp_path):
    master = tmp_path / "master.png"
    _scene_image(master, wall_gray=140)
    master_luma = measure_lighting(master).luma

    frames = []
    for i, wall in enumerate([140, 135, 125, 110, 95, 80]):
        p = tmp_path / f"f{i}.png"
        _scene_image(p, wall_gray=wall)
        frames.append(p)
    drift = measure_clip_lighting(frames, master_luma)
    assert drift.trusted and drift.drifting
    # Early frames stay near their own level; later frames get brightened.
    assert drift.gains[0] < drift.gains[-1]
    assert drift.gains[-1] > 1.0


def test_steady_clip_is_not_touched(tmp_path):
    master = tmp_path / "master.png"
    _scene_image(master, wall_gray=140)
    master_luma = measure_lighting(master).luma
    frames = []
    for i in range(5):
        p = tmp_path / f"f{i}.png"
        _scene_image(p, wall_gray=140)
        frames.append(p)
    drift = measure_clip_lighting(frames, master_luma)
    assert drift.trusted and not drift.drifting


def test_steady_but_dark_clip_is_corrected_from_start(tmp_path):
    master = tmp_path / "master.png"
    dark = tmp_path / "dark.png"
    _scene_image(master, wall_gray=140)
    _scene_image(dark, wall_gray=104)
    result = measure_clip_lighting([dark] * 5, measure_lighting(master).luma)
    assert result.trusted and result.drifting
    assert all(gain > 1.0 for gain in result.gains)


def test_seeded_source_that_already_matches_master_is_left_alone(tmp_path):
    """A frame that already matches the Master (e.g. the previous clip's real last
    frame) must be skipped, not brightened - this is what keeps the cut seamless."""
    master = tmp_path / "master.png"
    _scene_image(master, wall_gray=128)
    seed = tmp_path / "seed.png"
    _scene_image(seed, wall_gray=132)
    corr = match_still_to_master(seed, master, tmp_path / "out.png")
    assert not corr.applied


def test_correction_is_bounded_and_does_not_invert(tmp_path):
    master = tmp_path / "master.png"
    _scene_image(master, wall_gray=90)
    dark = tmp_path / "dark.png"
    _scene_image(dark, wall_gray=40)
    correction = compute_correction(measure_lighting(dark), measure_lighting(master))
    assert correction.applied
    assert 1.0 <= correction.gain <= 2.0  # bounded, and brightening (not darkening)
