import json
import logging
import math
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageStat

from app.core.config import get_settings

logger = logging.getLogger(__name__)

ASPECT_RESOLUTIONS = {
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
    "1:1": (1080, 1080),
}


@dataclass
class MediaProbeResult:
    duration: float
    width: Optional[int]
    height: Optional[int]
    has_audio: bool
    video_codec: Optional[str]
    audio_codec: Optional[str]


@dataclass
class TimelineClipInput:
    scene_index: int
    video_path: Path
    caption_text: str
    trim_start_sec: float = 0.0
    trim_end_sec: Optional[float] = None
    external_audio_path: Optional[Path] = None
    transition_type: str = "none"


def resolve_target_resolution(aspect_ratio: str, quality: str = "1080p") -> tuple[int, int]:
    base_w, base_h = ASPECT_RESOLUTIONS.get(aspect_ratio, (1080, 1920))
    q = (quality or "1080p").strip().lower()
    if q == "720p":
        return (int(base_w * 2 / 3), int(base_h * 2 / 3))
    if q in ("2k", "1440p"):
        return (int(base_w * 4 / 3), int(base_h * 4 / 3))
    if q in ("4k", "2160p"):
        return (base_w * 2, base_h * 2)
    return (base_w, base_h)


def aspect_ratio_matches(width: Optional[int], height: Optional[int], aspect_ratio: str) -> bool:
    """Return whether stored media fits the target canvas without pillar/letterboxing."""
    if not width or not height or aspect_ratio == "1:1":
        return True
    expected = {"9:16": 9 / 16, "16:9": 16 / 9}.get(aspect_ratio)
    if not expected:
        return True
    return abs(math.log((width / height) / expected)) <= 0.16


def probe_media(file_path: Path) -> MediaProbeResult:
    """Inspect video/audio file metadata using ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
    parsed = json.loads(proc.stdout or "{}")
    fmt = parsed.get("format", {})
    streams = parsed.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    return MediaProbeResult(
        duration=round(duration, 3),
        width=v_stream.get("width"),
        height=v_stream.get("height"),
        has_audio=a_stream is not None,
        video_codec=v_stream.get("codec_name"),
        audio_codec=a_stream.get("codec_name") if a_stream else None,
    )


def _format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours = ms_total // 3_600_000
    minutes = (ms_total % 3_600_000) // 60_000
    secs = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def generate_srt_file(
    segments: list[tuple[float, float, str]], output_path: Path
) -> Path:
    """Write standard UTF-8 .srt subtitle file from (start_sec, end_sec, text) entries."""
    lines: list[str] = []
    idx = 1
    for start_s, end_s, text in segments:
        clean = (text or "").strip()
        if not clean or end_s <= start_s:
            continue
        lines.append(str(idx))
        lines.append(f"{_format_srt_timestamp(start_s)} --> {_format_srt_timestamp(end_s)}")
        lines.append(clean)
        lines.append("")
        idx += 1
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return output_path


def _run_ffmpeg(args: list[str], cwd: Optional[Path] = None, timeout: int = 600) -> str:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning", *args]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg failed (code {proc.returncode}): {proc.stderr[-1200:]}")
    return proc.stderr


# ---------------------------------------------------------------------------
# Color consistency
# ---------------------------------------------------------------------------
# Scene clips are generated independently; the image-to-video model inherits the
# opening frame of the previous clip, so white balance / tint drifts a little on
# every scene and the error accumulates towards the end of the video. The helpers
# below measure the actual color balance of every clip and bake one shared
# correction into each segment (never on top of the model output), so all scenes
# end up on the same neutral tone instead of a "warmer and warmer" ramp.

COLOR_TARGETS = {
    "neutral": (0.5, 0.5, 0.5),
    "cool": (0.46, 0.5, 0.57),
    "warm": (0.56, 0.5, 0.45),
}
COLOR_WORKUP_RES = (480, 270)
COLOR_FIT_DEFAULT = (1.0, 1.0, 1.0)
COLOR_BALANCE_MIN = 0.75
COLOR_BALANCE_MAX = 1.35
COLOR_STRENGTH = 0.85
COLOR_EXTRA_GAIN = 1.0
#: Soft dark blend used while analyzing: full-resolution colored highlights
#: (e.g. a green window) are kept at a low weight.
BLEND_BIAS = 0.55
#: Log-ratio distance (in stops) tolerated by the gray fit of a single frame.
COLOR_LOG_BIAS = 0.35
#: Center crop used to measure the white-balance of a frame. Scene framing is
#: locked by the pipeline, so the same region is compared across all scenes.
COLOR_FRAME_CROP = (0.30, 0.10, 0.70, 0.45)
#: Consecutive frames whose balance differs by less than this share one mixer.
COLOR_SPAN_EPS = 0.004
COLOR_MAX_SPANS = 160
#: Only brightness ramps above this relative amount are treated as drift.
COLOR_EXPOSURE_MIN = 0.03
#: Analysis/working frame rate used for the per-frame color stabilization.
FPS = 24


def _workup_box(width: int, height: int) -> str:
    """Cover-crop a frame to the standardized analysis size."""
    target_w, target_h = COLOR_WORKUP_RES
    return (
        f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase:flags=bilinear,"
        f"crop={target_w}:{target_h}"
    )


def _crop_analyze_filter(width: int, height: int) -> str:
    """Center crop used for per-frame white-balance measurement."""
    x0, y0, x1, y1 = COLOR_FRAME_CROP
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=bilinear,"
        f"crop=trunc(iw*{x1 - x0:.3f}/2)*2:trunc(ih*{y1 - y0:.3f}/2)*2:"
        f"trunc(iw*{x0:.3f}):trunc(ih*{y0:.3f})"
    )


def _clip(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def _luminance(rgb: tuple[float, float, float]) -> float:
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


def _iqr_trim(values: list[float]) -> list[float]:
    """Drop the outside 25% (Q1..Q3) to survive a flash / odd lighting frame."""
    if len(values) < 6:
        return values
    ordered = sorted(values)
    lo, hi = len(ordered) // 4, max(len(ordered) * 3 // 4, len(ordered) // 4 + 1)
    return ordered[lo:hi]


def _fit_channel_balance(
    flat: list[tuple[float, float, float]], target_ratio: tuple[float, float]
) -> tuple[float, float, float]:
    """Shared soft-blend fit of the R/G and B/G ratios; returns channel gains."""
    # Iterate the gain in log space so the estimate converges (a plain multiplicative
    # update overshoots when the soft-blend weight is small).
    if not flat:
        return COLOR_FIT_DEFAULT
    # Relative distance: a strong red cast must still dominate the weight, so the
    # distance is normalized by the pixel brightness instead of an absolute band.
    log_sum = [0.0, 0.0, 0.0]
    count = 0
    gm_sum = 0.0
    for pr, pg, pb in flat:
        pg = max(pg, 1e-4)
        log_sum[0] += math.log(max(pr, 1e-4) / pg)
        log_sum[2] += math.log(max(pb, 1e-4) / pg)
        gm_sum += math.log(pg)
        count += 1
    if not count:
        return COLOR_FIT_DEFAULT
    # Iteratively re-estimate the gray-world mean on log ratios and discard pixels
    # that sit far from it (the colored window/wall), then correct the remaining
    # cast. Working in log space makes the estimate exposure independent.
    center = (log_sum[0] / count, log_sum[2] / count)
    gain = (1.0, 1.0)
    for _ in range(4):
        gathered = [0.0, 0.0]
        weights = 0.0
        for pr, pg, pb in flat:
            pg = max(pg, 1e-4)
            lr = math.log(max(pr, 1e-4) / pg) * gain[0]
            lb = math.log(max(pb, 1e-4) / pg) * gain[1]
            distance = (abs(lr - center[0]) + abs(lb - center[1])) / 2.0
            weight = _clip(1.0 - distance / COLOR_LOG_BIAS, 0.0, 1.0) ** 2
            if weight <= 0.0:
                continue
            gathered[0] += lr * weight
            gathered[1] += lb * weight
            weights += weight
        if weights < 1.0:
            break
        center = (gathered[0] / weights, gathered[1] / weights)
    # `center` is the measured log(R/G), log(B/G) of the sampled gray. The gains undo
    # that measured cast; the final target tint is applied later by build_tone_target,
    # so this fit must correct to neutral (target = 0), not to target_ratio.
    gain_r = math.exp(_clip(-center[0], -0.6, 0.6))
    gain_b = math.exp(_clip(-center[1], -0.6, 0.6))
    # Return in (R, G, B) order: previously the blue gain was written into slot 3 and
    # silently dropped, so the blue channel was never corrected and the video drifted
    # progressively cyan/green from scene to scene.
    return (gain_r, 1.0, gain_b)


def sample_color_balance(image_path: Path, target_rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """
    Estimate the per-channel balance of a single frame (1.0 = neutral).

    Uses a soft background blend: pixels near the neutral-correction estimate get
    full weight, strongly colored pixels only a fraction, so a large colored area
    (window, wall, prop) does not drag the estimate to "everything is a cast".

    The error signal is white-balance *shape* (r/g vs b/g), not brightness, so the
    scene getting darker/lighter frame by frame does not change the measured cast.
    """
    with Image.open(image_path) as img:
        img = img.convert("RGB")
        img.thumbnail((160, 160))
        pixels = list(img.getdata())
    if not pixels:
        return COLOR_FIT_DEFAULT
    flat = [(r / 255.0, g / 255.0, b / 255.0) for r, g, b in pixels]
    target_ratio = (target_rgb[0] / max(target_rgb[1], 1e-4), target_rgb[2] / max(target_rgb[1], 1e-4))
    return _fit_channel_balance(flat, target_ratio)


def _load_frames(work_dir: Path, prefix: str) -> list[Path]:
    return sorted(work_dir.glob(f"{prefix}*.png"))


def measure_frame_balance(
    frame: Path, work_dir: Path, idx: int, target_rgb: tuple[float, float, float]
) -> tuple[float, float, float]:
    work = work_dir / f".wb_{idx:04d}.png"
    try:
        _run_ffmpeg(
            ["-i", str(frame), "-vf", _crop_analyze_filter(*COLOR_WORKUP_RES),
             "-frames:v", "1", str(work)],
            timeout=60,
        )
        return sample_color_balance(work, target_rgb)
    finally:
        work.unlink(missing_ok=True)


def _frame_exposure(image_path: Path) -> float:
    with Image.open(image_path) as img:
        small = img.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
        values = list(small.getdata())
    return (sum(values) / max(len(values), 1)) / 255.0


def measure_clip_frames(
    clip: TimelineClipInput,
    work_dir: Path,
    clip_idx: int,
    normalized_path: Path,
    fps: int,
    target_rgb: tuple[float, float, float],
) -> tuple[list[Path], list[tuple[float, float, float]], list[float]]:
    """
    Decode the normalized segment at a reduced analysis size and measure the
    white balance + exposure of every frame. Frames are kept on disk because
    they are re-assembled into the stabilized segment afterwards.
    """
    frame_dir = work_dir / f"frames_{clip_idx:03d}"
    frame_dir.mkdir(parents=True, exist_ok=True)
    for old in frame_dir.glob("*.png"):
        old.unlink()
    small_dir = work_dir / f"wb_{clip_idx:03d}"
    small_dir.mkdir(parents=True, exist_ok=True)
    for old in small_dir.glob("*.png"):
        old.unlink()
    _run_ffmpeg(
        [
            "-i", str(normalized_path), "-an",
            "-vf", f"fps={fps},scale=320:180:flags=bilinear",
            str(frame_dir / "f_%05d.png"),
        ],
        timeout=600,
    )
    frames = sorted(frame_dir.glob("f_*.png"))
    balances: list[tuple[float, float, float]] = []
    exposures: list[float] = []
    for fi, frame in enumerate(frames):
        with Image.open(frame) as img:
            grey = img.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
            exposures.append((sum(grey.getdata()) / 1024.0) / 255.0)
            img.convert("RGB").save(small_dir / f"s_{fi:05d}.png")
    for fi, small in enumerate(sorted(small_dir.glob("s_*.png"))):
        try:
            balances.append(sample_color_balance(small, target_rgb))
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Color fit failed for %s: %s", small, exc)
            balances.append(COLOR_FIT_DEFAULT)
    for old in small_dir.glob("*.png"):
        old.unlink()
    if len(balances) != len(frames):  # pragma: no cover - defensive
        return [], [], []
    return frames, balances, exposures


def _moving_average(balances: list[tuple[float, float, float]], window: int = 9) -> list[tuple[float, float, float]]:
    if len(balances) <= 2:
        return list(balances)
    half = max(1, window // 2)
    out: list[tuple[float, float, float]] = []
    for i in range(len(balances)):
        lo, hi = max(0, i - half), min(len(balances), i + half + 1)
        chunk = balances[lo:hi]
        out.append(tuple(sum(b[c] for b in chunk) / len(chunk) for c in range(3)))
    return out


def _consensus_balance(
    balances: list[tuple[float, float, float]],
) -> tuple[float, float, float]:
    """
    Fit the clip's white balance without being fooled by a changing composition.

    Aligned frames of the same scene share one composition, so on the log(R/G) /
    log(B/G) plane the per-frame fits differ mostly by a 1-D temperature line.
    The frame furthest along that line is the clip's real tone anchor (the
    extreme, rather than the middle, so the estimate is never "pulled back" toward
    the drift). A trimmed mean removes flash/cut-away outliers.
    """
    if not balances:
        return COLOR_FIT_DEFAULT
    if len(balances) < 4:
        return tuple(sum(b[c] for b in balances) / len(balances) for c in range(3))
    logs = [(math.log(max(b[0], 1e-4)), math.log(max(b[2], 1e-4))) for b in balances]
    mx = sum(p[0] for p in logs) / len(logs)
    my = sum(p[1] for p in logs) / len(logs)
    sxx = sum((p[0] - mx) ** 2 for p in logs)
    syy = sum((p[1] - my) ** 2 for p in logs)
    sxy = sum((p[0] - mx) * (p[1] - my) for p in logs)
    theta = 0.5 * math.atan2(2 * sxy, sxx - syy)
    vx, vy = math.cos(theta), math.sin(theta)
    # Depth along the temperature axis, oriented so +R goes warmer (vx > 0).
    if vx < 0:
        vx, vy = -vx, -vy
    depths = sorted(((p[0] - mx) * vx + (p[1] - my) * vy) for p in logs)
    # Anchor: the strongest (warmest) end, but ignore the very top outlier band.
    anchor = depths[max(0, int(len(depths) * 0.9) - 1)]
    return (math.exp(mx + anchor * vx), 1.0, math.exp(my + anchor * vy))


def _write_concat_list(entries: list[Path], dest: Path, duration: float) -> Path:
    """Write an ffmpeg concat list where every still frame lasts ``duration`` seconds."""
    lines: list[str] = []
    for p in entries:
        escaped = str(p).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
        lines.append(f"duration {duration:.5f}")
    # The demuxer needs the last entry repeated so the final duration is honored.
    lines.append(lines[-2])
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest


def _span_expression(
    spans: list[tuple[int, int, tuple[float, float, float]]],
    fps: int,
    strength: float,
    extra_gain: float,
) -> Optional[str]:
    """One colorchannelmixer per span, gated with ``enable=`` on the scene clock."""
    parts: list[str] = []
    for s_idx, e_idx, bal in spans:
        flt = build_color_grade_filter(bal, strength, extra_gain)
        if not flt:
            continue
        cond = f"gte(t,{s_idx / fps:.4f})*lt(t,{(e_idx + 1) / fps:.4f})"
        parts.append(flt + f":enable='{cond}'")
    return ",".join(parts) if parts else None


def stabilize_frame_colors(
    *,
    frame_paths: list[Path],
    frame_balance: list[tuple[float, float, float]],
    frame_exposure: list[float],
    fps: int,
    target_exposure: float,
    work_dir: Path,
    strength: float,
    extra_gain: float,
) -> Optional[Path]:
    """
    Remove the per-frame cast/exposure drift inside one clip.

    The frames are reencoded through a time-gated colorchannelmixer / eq chain
    (brightness drift only when it is truly gradual) and then re-assembled into a
    silent MP4 at the scene fps. Returns None when no correction is needed.
    """
    if len(frame_paths) != len(frame_balance) or len(frame_paths) != len(frame_exposure):
        return None
    smoothed = _moving_average(frame_balance)
    spans: list[tuple[int, int, tuple[float, float, float]]] = []
    for idx, bal in enumerate(smoothed):
        if spans and max(abs(bal[c] - spans[-1][2][c]) for c in range(3)) <= COLOR_SPAN_EPS:
            spans[-1] = (spans[-1][0], idx, spans[-1][2])
        else:
            spans.append((idx, idx, bal))
    if len(spans) > COLOR_MAX_SPANS:
        stride = math.ceil(len(spans) / COLOR_MAX_SPANS)
        merged: list[tuple[int, int, tuple[float, float, float]]] = []
        for i in range(0, len(spans), stride):
            grp = spans[i:i + stride]
            merged.append((grp[0][0], grp[-1][1], grp[len(grp) // 2][2]))
        spans = merged
    wb_filter = _span_expression(spans, fps, strength, extra_gain)

    # Only a slow, steady exposure ramp is treated as drift; a short lighting change
    # (screen flicker, a light turning on) shows up as residual noise against the
    # fitted line and is left untouched.
    expo_filter: Optional[str] = None
    exposures = _moving_average([(e, e, e) for e in frame_exposure], window=9)
    samples = [
        exposures[i][0] for i in range(0, len(exposures), max(1, len(exposures) // 120))
    ]
    if len(samples) >= 4 and target_exposure > 1e-4:
        n = len(samples)
        mean_x = (n - 1) / 2
        mean_y = sum(samples) / n
        slope = sum((x - mean_x) * (y - mean_y) for x, y in enumerate(samples)) / max(
            sum((x - mean_x) ** 2 for x in range(n)), 1e-9
        )
        drift = slope * (n - 1) / max(abs(mean_y), 1e-4)
        residual = max(abs(y - (mean_y + slope * (x - mean_x))) for x, y in enumerate(samples))
        steady = residual <= max(0.004, abs(samples[-1] - samples[0]) * 0.5)
        if steady and abs(drift) >= COLOR_EXPOSURE_MIN:
            start_ratio = target_exposure / max(samples[0], 1e-4)
            end_ratio = target_exposure / max(samples[-1], 1e-4)
            # FFmpeg 4.x has no time-varying gamma_expr, but eq=gamma with eval=frame
            # reevaluates the expression each frame. Ramp the gamma from the clip's own
            # start level towards the target so a model darkening is undone smoothly.
            total_t = max(0.001, (len(exposures) - 1) / fps)
            expo_filter = (
                f"eq=gamma='min(3.0,max(0.33,{start_ratio:.4f}"
                f"+({end_ratio:.4f}-{start_ratio:.4f})*t/{total_t:.4f}))':eval=frame"
            )

    if not wb_filter and not expo_filter:
        return None
    chain = [flt for flt in (wb_filter, expo_filter) if flt]
    concat_list = _write_concat_list(frame_paths, work_dir / f"frames_{fps}fps.txt", 1.0 / fps)
    stabilized = work_dir / f"stab_{fps}fps.mp4"
    settings_out = get_settings()
    _run_ffmpeg(
        [
            "-f", "concat", "-safe", "0", "-i", str(concat_list), "-an",
            "-vf", ",".join(chain) + f",fps={fps},format=yuv420p",
            "-c:v", "libx264", "-preset", settings_out.ffmpeg_preset,
            "-crf", str(settings_out.ffmpeg_master_crf),
            "-pix_fmt", "yuv420p", *_COLOR_TAG_ARGS,
            str(stabilized),
        ],
        timeout=900,
    )
    return stabilized


def build_color_grade_filter(
    balance: tuple[float, float, float], strength: float, extra_gain: float
) -> Optional[str]:
    """RGB channel multipliers applied with colorchannelmixer, normalized on luminance."""
    w = [_clip(v, COLOR_BALANCE_MIN, COLOR_BALANCE_MAX) ** max(0.0, strength) for v in balance]
    lum = _luminance((w[0], w[1], w[2]))
    if lum <= 1e-6:
        return None
    gain = max(0.1, extra_gain)
    w = [v / lum * gain for v in w]
    if max(abs(v - 1.0) for v in w) < 0.002:
        return None
    return f"colorchannelmixer=rr={w[0]:.4f}:gg={w[1]:.4f}:bb={w[2]:.4f}"


def _probe_geometry(file_path: Path) -> tuple[int, int, str]:
    """Return (width, height, sar) of the first video stream."""
    cmd = [
        "ffprobe", "-v", "quiet", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,sample_aspect_ratio",
        "-of", "json", str(file_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    try:
        stream = (json.loads(proc.stdout or "{}").get("streams") or [{}])[0]
    except json.JSONDecodeError:
        stream = {}
    sar = stream.get("sample_aspect_ratio") or "1:1"
    if sar in ("0:1", "N/A"):
        sar = "1:1"
    return int(stream.get("width") or 0), int(stream.get("height") or 0), sar


def measure_clip_color(
    clips: list[TimelineClipInput],
    work_dir: Path,
    target_rgb: tuple[float, float, float],
    samples: int = 6,
) -> list[tuple[float, float, float]]:
    """
    Measure an aligned opening-frame balance for every clip.

    Each clip is aligned on its own first frame, then several frames are sampled
    at fixed offsets. Alignment removes any composition/brightness differences
    between scenes, and the median/IQR trim removes frames with unusual lighting
    (e.g. a screen flash), so only genuine white-balance drift is left.
    """
    width, height = COLOR_WORKUP_RES
    aligned = f"{_workup_box(width, height)},tpad=stop=8:stop_mode=clone,fps=30"
    timestamps = [i * 0.5 for i in range(max(1, samples))]
    jobs: list[tuple[int, list[tuple[float, Path]]]] = []
    for idx, clip in enumerate(clips):
        probe = probe_media(clip.video_path)
        start = max(0.0, float(clip.trim_start_sec or 0.0))
        end = float(clip.trim_end_sec) if clip.trim_end_sec and clip.trim_end_sec > start else probe.duration
        dur = max(0.25, min(probe.duration - start, end - start)) if probe.duration > 0 else 4.0
        ts_list = [t for t in timestamps if t < max(0.3, dur - 0.2)] or [0.0]
        frames: list[tuple[float, Path]] = []
        is_still = clip.video_path.suffix.lower() not in (".mp4", ".mov", ".webm", ".mkv", ".m4v")
        for t in ts_list:
            dest = work_dir / f"colorprobe_{idx:03d}_{int(round(t * 1000)):05d}.jpg"
            frames.append((t, dest))
            try:
                if is_still:
                    # A still (master/background reference saved as .img) must be decoded as
                    # a single image; seeking with -ss and -t makes ffmpeg grab it as a
                    # deprecated pixel format and the swscale pass aborts (code -11).
                    _run_ffmpeg(
                        [
                            "-i", str(clip.video_path),
                            "-vf", f"{aligned},format=yuvj420p",
                            "-frames:v", "1",
                            "-q:v", "2", str(dest),
                        ],
                        timeout=60,
                    )
                else:
                    _run_ffmpeg(
                        [
                            "-ss", f"{start + t:.3f}",
                            "-t", "0.5",
                            "-i", str(clip.video_path),
                            "-an",
                            "-vf", aligned,
                            "-frames:v", "1",
                            "-q:v", "2", str(dest),
                        ],
                        timeout=60,
                    )
            except (RuntimeError, subprocess.SubprocessError) as exc:
                logger.warning("Color sampling failed for clip %s at %.2fs: %s", clip.video_path, t, exc)
        jobs.append((idx, frames))

    fits: list[tuple[float, float, float]] = []
    for _, frames in jobs:
        per_channel: list[list[float]] = [[], [], []]
        for _, frame in frames:
            if not frame.exists():
                continue
            try:
                balance = sample_color_balance(frame, target_rgb)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Color fit failed for %s: %s", frame, exc)
                continue
            for c in range(3):
                per_channel[c].append(balance[c])
        per_frame = [
            (per_channel[0][i], per_channel[1][i], per_channel[2][i])
            for i in range(len(per_channel[0]))
        ]
        fit = _consensus_balance(per_frame)
        fits.append((float(fit[0]), float(fit[1]), float(fit[2])))
    return fits


def build_tone_target(balance: tuple[float, float, float], warm: bool) -> tuple[float, float, float]:
    """Turn a white-balance fit into a gentle warm/cool target tone."""
    if warm:
        return (balance[0] * 1.01, balance[1], balance[2] * 0.985)
    return (balance[0] * 0.99, balance[1], balance[2] * 1.015)


def normalize_clip_segment(
    *,
    clip: TimelineClipInput,
    output_path: Path,
    width: int,
    height: int,
    voice_muted: bool = False,
    voice_volume: float = 1.0,
    color_filter: Optional[str] = None,
    master: bool = False,
    preserve_framing: bool = False,
) -> float:
    """Normalize a single scene clip to uniform H.264 30fps + AAC 44100Hz stereo.

    ``master=True`` writes the canonical near-lossless intermediate (CRF
    ``ffmpeg_master_crf``) that every later pass re-encodes from. When False the
    clip is a delivery encode and uses ``ffmpeg_crf`` instead.
    """
    settings = get_settings()
    probe = probe_media(clip.video_path)
    start_sec = max(0.0, float(clip.trim_start_sec or 0.0))
    raw_end = float(clip.trim_end_sec) if clip.trim_end_sec and clip.trim_end_sec > start_sec else probe.duration
    clip_dur = max(0.25, min(probe.duration - start_sec, raw_end - start_sec)) if probe.duration > 0 else 4.0

    video_override = color_filter
    if isinstance(color_filter, Path):
        # Pre-stabilized video already carries the per-frame cast/exposure fix.
        video_override = color_filter
        color_filter = None

    src_w, src_h, src_sar = _probe_geometry(clip.video_path)
    src_ar = (src_w / src_h) if (src_w and src_h) else None
    dst_ar = width / height
    # Fill the frame instead of letterboxing with black bars: when the source is
    # close to the canvas ratio (the normal case, clips are generated in-project),
    # cover-crop the tiny mismatch. When the ratios differ a lot (an imported clip
    # of another aspect), fall back to "decrease" + pad so nothing important is cut.
    near_ratio = not preserve_framing and src_ar is not None and abs(math.log(src_ar / dst_ar)) <= 0.10
    has_source = bool(src_w and src_h and src_ar)
    upscale_target = max(width / src_ar, height) if has_source else 1.0
    is_upscaled = bool(has_source and upscale_target > src_h)
    scale_flags = ":flags=lanczos" if is_upscaled else ""
    if near_ratio:
        scale = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase{scale_flags},"
            f"crop={width}:{height}"
        )
    else:
        scale = f"scale={width}:{height}:force_original_aspect_ratio=decrease{scale_flags}"
    pad_x = "(ow-iw)/2"
    pad_y = "(oh-ih)/2"
    ratio = 1.0
    if src_sar != "1:1" and ":" in src_sar:
        # Anamorphic source: scale() does not apply SAR, so the padded picture
        # would be off-center / squeezed. Apply the SAR to get square pixels first.
        num, _, den = src_sar.partition(":")
        try:
            ratio = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            ratio = 1.0
        if abs(ratio - 1.0) > 1e-6:
            if near_ratio:
                scale = f"scale=trunc(iw*{ratio:.6f}/2)*2:ih{scale_flags}," + scale
            else:
                pad_x = f"(ow-iw*{ratio:.6f})/2"
                pad_y = f"(oh-ih*{ratio:.6f})/2"
                scale = f"scale=trunc(iw*{ratio:.6f}/2)*2:ih{scale_flags}," + scale
    vf = (
        f"{scale},"
        f"pad={width}:{height}:{pad_x}:{pad_y}:black,"
        "setsar=1,fps=30,format=yuv420p"
    )
    if color_filter:
        vf = f"{color_filter},{vf}"

    if isinstance(video_override, Path):
        # Audio comes from the original clip timed against the stabilized picture.
        inputs: list[str] = [
            "-ss", "0.000", "-t", f"{clip_dur:.3f}", "-i", str(video_override),
            "-ss", f"{start_sec:.3f}", "-t", f"{clip_dur:.3f}", "-i", str(clip.video_path),
        ]
        if not probe.has_audio or voice_muted:
            # No usable audio stream in the source: generate silence instead of mapping input 1.
            inputs = ["-ss", "0.000", "-t", f"{clip_dur:.3f}", "-i", str(video_override)]
    else:
        inputs = ["-ss", f"{start_sec:.3f}", "-t", f"{clip_dur:.3f}", "-i", str(clip.video_path)]
    audio_map_args: list[str] = []

    if clip.external_audio_path and not voice_muted:
        inputs.extend(["-i", str(clip.external_audio_path)])
        audio_map_args = [
            "-map",
            "0:v:0",
            "-map",
            f"{len(inputs) // 2 - 1}:a:0",
            "-af",
            f"volume={voice_volume:.2f},aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,apad",
            "-shortest",
        ]
    elif probe.has_audio and not voice_muted:
        audio_map_args = [
            "-map",
            "0:v:0",
            "-map",
            "1:a:0" if isinstance(video_override, Path) else "0:a:0",
            "-af",
            f"volume={voice_volume:.2f},aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo",
        ]
    else:
        inputs.extend(["-f", "lavfi", "-t", f"{clip_dur:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])
        audio_map_args = ["-map", "0:v:0", "-map", "1:a:0", "-shortest"]

    args = [
        *inputs,
        "-vf",
        vf,
        *audio_map_args,
        "-c:v",
        "libx264",
        "-colorspace",
        "bt709",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-preset",
        settings.ffmpeg_preset,
        "-crf",
        str(settings.ffmpeg_master_crf if master else settings.ffmpeg_crf),
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-threads",
        str(settings.ffmpeg_threads),
        str(output_path),
    ]
    _run_ffmpeg(args)
    out_probe = probe_media(output_path)
    return out_probe.duration or clip_dur


_COLOR_TAG_ARGS = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]

#: Base filter applied uniformly across the whole stitched video once every clip
#: has already been color-matched (see measure_clip_color). It no longer carries
#: any white-balance correction of its own: a global eq/colorbalance pass on top
#: of the per-clip fix would only re-introduce a cast that then drifts with the
#: clips it is applied to.
COLOR_GRADE_FILTER = "eq=brightness=0.015:contrast=1.0:saturation=1.0"

#: Junction seam matching: relative luminance difference between the last frame of
#: clip N and the first frame of clip N+1 that is tolerated before correcting the
#: opening of clip N+1. Kept above the per-clip expressiveness so real scene changes
#: are not flattened, and the correction is capped so a model lighting jump is only
#: softened (never used to invent detail).
JUNCTION_TOLERANCE = 0.06
JUNCTION_MAX_GAMMA = 1.6
JUNCTION_SAMPLE_A = (0.30, 0.10, 0.70, 0.45)


def _frame_luma(path: Path) -> Optional[float]:
    """Mean luma (0..1) of a still, measured on the stable center region."""
    try:
        with Image.open(path) as img:
            rgb = img.convert("L")
            w, h = rgb.size
            x0, y0, x1, y1 = JUNCTION_SAMPLE_A
            box = (int(w * x0), int(h * y0), int(w * x1), int(h * y1))
            if box[2] - box[0] < 4 or box[3] - box[1] < 4:
                return None
            stat = ImageStat.Stat(rgb.crop(box))
            return stat.mean[0] / 255.0
    except Exception:
        return None


def _extract_edge_frame(video: Path, dest: Path, at_end: bool) -> Optional[Path]:
    """Write the first or last decoded frame of ``video`` to ``dest`` (PNG)."""
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    args += ["-sseof", "-0.1"] if at_end else ["-ss", "0"]
    args += ["-i", str(video), "-frames:v", "1", str(dest)]
    try:
        subprocess.run(args, capture_output=True, timeout=60)
        return dest if dest.exists() else None
    except Exception:
        return None


def _match_junction(
    prev_segment: Path,
    next_segment: Path,
    work_dir: Path,
    idx: int,
    width: int,
    height: int,
) -> Optional[Path]:
    """Soften a brightness jump at the cut between two normalized segments.

    Measures clip N's last frame vs clip N+1's first frame and, if they differ beyond
    tolerance, re-encodes clip N+1's opening with a short gamma ramp that meets the
    previous clip's level and eases back to the clip's own level (so the body of the
    clip keeps its intended look). Returns the corrected path, or None if no change.
    """
    end_frame = _extract_edge_frame(prev_segment, work_dir / f"junc_{idx:03d}_prev.png", at_end=True)
    start_frame = _extract_edge_frame(next_segment, work_dir / f"junc_{idx:03d}_next.png", at_end=False)
    if not end_frame or not start_frame:
        return None
    prev_luma = _frame_luma(end_frame)
    next_luma = _frame_luma(start_frame)
    if prev_luma is None or next_luma is None or prev_luma <= 1e-4 or next_luma <= 1e-4:
        return None
    delta = prev_luma - next_luma
    if abs(delta) <= JUNCTION_TOLERANCE:
        return None
    # gamma>1 brightens, gamma<1 darkens. Opening should match prev; then relax to 1.0.
    opening_gamma = min(JUNCTION_MAX_GAMMA, max(1 / JUNCTION_MAX_GAMMA, prev_luma / next_luma))
    if abs(opening_gamma - 1.0) < 0.02:
        return None
    ramp = 0.5  # seconds over which the opening correction eases back to neutral
    expr = (
        f"if(lt(t,{ramp:.3f}),"
        f"{opening_gamma:.4f}+(1.0-{opening_gamma:.4f})*t/{ramp:.3f},1.0)"
    )
    out = work_dir / f"seg_{idx:03d}_junc.mp4"
    settings = get_settings()
    try:
        _run_ffmpeg(
            [
                "-i", str(next_segment),
                "-vf", f"eq=gamma='{expr}':eval=frame,scale={width}:{height},format=yuv420p",
                "-c:v", "libx264", "-preset", settings.ffmpeg_preset,
                "-crf", str(settings.ffmpeg_master_crf),
                "-c:a", "copy", *_COLOR_TAG_ARGS,
                str(out),
            ],
            timeout=600,
        )
    except Exception as exc:  # pragma: no cover - never fail a render on seam matching
        logger.warning("Junction lighting match skipped between %s and %s: %s", prev_segment, next_segment, exc)
        return None
    logger.info(
        "Junction %d->%d lighting: prev=%.3f next=%.3f delta=%+.3f opening_gamma=%.3f",
        idx, idx + 1, prev_luma, next_luma, delta, opening_gamma,
    )
    return out


@dataclass
class _PreparedSegment:
    path: Path
    duration: float
    caption: str
    clip: Optional[TimelineClipInput] = None
    #: True for intro/outro: they are color-analyzed but keep their own audio flags.
    is_bumper: bool = False


def _calibrate_segments(
    segments: list[_PreparedSegment],
    ref_clip: Optional[TimelineClipInput],
    warm: bool,
) -> list[tuple[float, float, float]]:
    """
    Measure every clip's white balance and return the shared correction.

    All scene clips (plus intro/outro, which are used as extra reference frames)
    are fitted against the same reference. The target is the median of the
    measured balances, so the correction is centered on the whole video instead
    of pushing everything towards the first or last scene.
    """
    measured: list[tuple[int, TimelineClipInput]] = []
    for idx, seg in enumerate(segments):
        if seg.clip is not None:
            measured.append((idx, seg.clip))
        elif seg.path.exists():
            measured.append((idx, TimelineClipInput(scene_index=-1, video_path=seg.path, caption_text="")))
    if ref_clip is not None:
        measured.append((len(segments), ref_clip))
    if not measured:
        return [(1.0, 1.0, 1.0)] * len(segments)

    target_rgb = COLOR_TARGETS.get("warm" if warm else "neutral", COLOR_TARGETS["neutral"])
    try:
        fits = measure_clip_color([clip for _, clip in measured], segments[0].path.parent, target_rgb)
    except Exception as exc:  # pragma: no cover - never fail a render on color fitting
        logger.warning("Color calibration failed, using neutral fallback: %s", exc)
        fits = [COLOR_FIT_DEFAULT] * len(measured)

    scene_fits = [fit for (idx, _), fit in zip(measured, fits) if idx < len(segments)]
    basis = list(scene_fits)
    if ref_clip is not None and len(fits) > len(segments):
        # The reference image (master frame) is the color anchor: it defines what
        # "correct" looks like for this project, so it is weighted as 3 scenes.
        basis += [fits[-1]] * 3
    basis = [f for f in basis if f is not None] or scene_fits or fits
    target_balance = tuple(_median([f[c] for f in basis]) for c in range(3))
    tone = build_tone_target(target_balance, warm)
    logger.info(
        "Color calibration: %d clips, target=(%.3f, %.3f, %.3f), tone=(%.3f, %.3f, %.3f), fits=%s",
        len(scene_fits), *target_balance, *tone,
        [[round(v, 3) for v in f] for f in fits],
    )

    per_segment: list[tuple[float, float, float]] = [(1.0, 1.0, 1.0)] * len(segments)
    for (idx, _), fit in zip(measured, fits):
        if idx >= len(segments):
            continue
        # Per-clip gain already carries the color_strength exponent at render time.
        w = tuple(
            min(COLOR_BALANCE_MAX / COLOR_STRENGTH, max(COLOR_BALANCE_MIN / COLOR_STRENGTH,
                tone[c] / max(fit[c], 1e-4)))
            for c in range(3)
        )
        per_segment[idx] = w
    return per_segment


def compose_timeline_video(
    *,
    clips: list[TimelineClipInput],
    workspace_dir: Path,
    output_mp4_path: Path,
    output_srt_path: Path,
    output_thumb_path: Path,
    aspect_ratio: str = "9:16",
    export_quality: str = "1080p",
    preserve_framing: bool = False,
    voice_muted: bool = False,
    voice_volume: float = 1.0,
    bgm_path: Optional[Path] = None,
    bgm_muted: bool = False,
    bgm_volume: float = 0.15,
    watermark_path: Optional[Path] = None,
    burn_subtitles: bool = False,
    default_transition: str = "none",
    transition_duration_sec: float = 0.4,
    intro_path: Optional[Path] = None,
    outro_path: Optional[Path] = None,
    apply_color_grade: bool = True,
    color_match: bool = True,
    color_reference_path: Optional[Path] = None,
    color_target_tone: str = "neutral",
    color_strength: float = COLOR_STRENGTH,
    color_extra_gain: float = COLOR_EXTRA_GAIN,
) -> dict[str, Any]:
    """
    Full FFmpeg render pipeline:
    1. Optional Intro + Normalized Scene Clips + Optional Outro
    2. Concatenation (fast concat demuxer or xfade/acrossfade)
    3. Accurate SRT generation + optional BGM mix + optional watermark + optional burned subtitles
    4. H.264/AAC faststart MP4 + thumbnail extraction
    """
    if not clips:
        raise ValueError("At least 1 scene video clip is required to render")

    settings = get_settings()
    width, height = resolve_target_resolution(aspect_ratio, export_quality)
    logs: list[str] = []

    def _color_filter(balance: tuple[float, float, float]) -> Optional[str]:
        if not color_match:
            return None
        return build_color_grade_filter(balance, color_strength, color_extra_gain)

    def _stabilized_segment(seg: _PreparedSegment, idx: int, balance: tuple[float, float, float]) -> Optional[Path]:
        """Pass 1: uniform tone fix. Pass 2: remove in-scene drift. Returns the clip to normalize."""
        if not color_match or seg.clip is None:
            return None
        draft = workspace_dir / f"draft_{idx:03d}.mp4"
        try:
            normalize_clip_segment(
                clip=seg.clip, output_path=draft, width=width, height=height,
                preserve_framing=preserve_framing,
                voice_muted=False, voice_volume=1.0,
                color_filter=_color_filter(balance), master=True,
            )
            frames, balances, exposures = measure_clip_frames(
                seg.clip, workspace_dir / "colorwork", idx, draft, FPS,
                COLOR_TARGETS.get(color_target_tone if color_target_tone in COLOR_TARGETS else "neutral",
                                  COLOR_TARGETS["neutral"]),
            )
            if not frames:
                return None
            target_exposure = sum(exposures) / len(exposures)
            stabilized = stabilize_frame_colors(
                frame_paths=frames, frame_balance=balances, frame_exposure=exposures,
                fps=FPS, target_exposure=target_exposure,
                work_dir=workspace_dir / "colorwork", strength=color_strength,
                extra_gain=color_extra_gain,
            )
            if stabilized is None:
                return None
            logger.info(
                "Color drift fix scene %s: %d frames, exposure %.3f -> %.3f",
                seg.clip.scene_index, len(frames), exposures[0], exposures[-1],
            )
            return stabilized
        except Exception as exc:  # pragma: no cover - never fail a render on color fixing
            logger.warning("Intra-clip color fix skipped for segment %d: %s", idx, exc)
            return None
        finally:
            draft.unlink(missing_ok=True)

    prepared: list[_PreparedSegment] = []
    if intro_path and intro_path.exists():
        prepared.append(
            _PreparedSegment(
                path=workspace_dir / "seg_intro.mp4",
                duration=0.0,
                caption="",
                clip=TimelineClipInput(scene_index=0, video_path=intro_path, caption_text=""),
                is_bumper=True,
            )
        )
    prepared.extend(
        _PreparedSegment(
            path=workspace_dir / f"seg_{idx:03d}.mp4",
            duration=0.0,
            caption=clip.caption_text,
            clip=clip,
        )
        for idx, clip in enumerate(clips)
    )
    if outro_path and outro_path.exists():
        prepared.append(
            _PreparedSegment(
                path=workspace_dir / "seg_outro.mp4",
                duration=0.0,
                caption="",
                clip=TimelineClipInput(scene_index=999, video_path=outro_path, caption_text=""),
                is_bumper=True,
            )
        )

    # Calibrate before encoding so every segment gets its own shared-target cast fix.
    ref_clip = (
        TimelineClipInput(scene_index=-2, video_path=color_reference_path, caption_text="")
        if color_reference_path and color_reference_path.exists()
        else None
    )
    balances = (
        _calibrate_segments(prepared, ref_clip, color_target_tone == "warm")
        if color_match
        else [(1.0, 1.0, 1.0)] * len(prepared)
    )

    ordered_segments: list[tuple[Path, float, str]] = []
    for idx, (seg, balance) in enumerate(zip(prepared, balances)):
        stabilized = _stabilized_segment(seg, idx, balance)
        dur = normalize_clip_segment(
            clip=seg.clip,
            output_path=seg.path,
            width=width,
            preserve_framing=preserve_framing,
            height=height,
            voice_muted=False if seg.is_bumper else voice_muted,
            voice_volume=voice_volume,
            color_filter=stabilized if stabilized is not None else _color_filter(balance),
            # Canonical master: later passes (xfade, overlays, final encode) re-encode
            # from this file, so keep it near-lossless to avoid generational softness.
            master=True,
        )
        ordered_segments.append((seg.path, dur, seg.caption))

    # Seam lighting match: soften any brightness jump at each cut so scene N+1 does not
    # pop against the last frame of scene N (the classic "later scenes look darker" cut).
    if color_match and len(ordered_segments) > 1:
        for j in range(1, len(ordered_segments)):
            prev_path = ordered_segments[j - 1][0]
            cur_path, cur_dur, cur_cap = ordered_segments[j]
            matched = _match_junction(prev_path, cur_path, workspace_dir, j, width, height)
            if matched is not None:
                ordered_segments[j] = (matched, cur_dur, cur_cap)

    use_xfade = default_transition in ("fade", "crossfade") and len(ordered_segments) > 1
    trans_d = max(0.15, min(1.0, float(transition_duration_sec))) if use_xfade else 0.0

    # Compute SRT intervals aligned with final playback clock
    srt_entries: list[tuple[float, float, str]] = []
    cursor = 0.0
    for i, (_, seg_dur, caption) in enumerate(ordered_segments):
        eff_dur = seg_dur
        if use_xfade and i < len(ordered_segments) - 1:
            eff_dur = max(0.2, seg_dur - trans_d)
        if caption.strip():
            srt_entries.append((cursor, cursor + seg_dur - (trans_d if use_xfade and i < len(ordered_segments) - 1 else 0.0), caption))
        cursor += eff_dur
    generate_srt_file(srt_entries, output_srt_path)

    stitched_path = workspace_dir / "stitched.mp4"
    if len(ordered_segments) == 1:
        stitched_path.write_bytes(ordered_segments[0][0].read_bytes())
    elif not use_xfade:
        concat_list = workspace_dir / "concat.txt"
        concat_lines = [f"file '{seg_path.name}'" for seg_path, _, _ in ordered_segments]
        concat_list.write_text("\n".join(concat_lines), encoding="utf-8")
        logs.append(
            _run_ffmpeg(
                ["-f", "concat", "-safe", "0", "-i", concat_list.name, "-c", "copy", stitched_path.name],
                cwd=workspace_dir,
            )
        )
    else:
        # Build xfade + acrossfade chain
        inputs: list[str] = []
        for seg_path, _, _ in ordered_segments:
            inputs.extend(["-i", seg_path.name])
        filter_parts: list[str] = []
        prev_v = "[0:v]"
        prev_a = "[0:a]"
        running_offset = ordered_segments[0][1] - trans_d
        for i in range(1, len(ordered_segments)):
            out_v = f"[v{i}]"
            out_a = f"[a{i}]"
            filter_parts.append(
                f"{prev_v}[{i}:v]xfade=transition=fade:duration={trans_d:.3f}:offset={max(0.1, running_offset):.3f}{out_v}"
            )
            filter_parts.append(
                f"{prev_a}[{i}:a]acrossfade=d={trans_d:.3f}{out_a}"
            )
            prev_v = out_v
            prev_a = out_a
            if i < len(ordered_segments) - 1:
                running_offset += ordered_segments[i][1] - trans_d

        logs.append(
            _run_ffmpeg(
                [
                    *inputs,
                    "-filter_complex",
                    ";".join(filter_parts),
                    "-map",
                    prev_v,
                    "-map",
                    prev_a,
                    "-c:v",
                    "libx264",
                    "-preset",
                    settings.ffmpeg_preset,
                    "-crf",
                    str(settings.ffmpeg_master_crf),
                    "-pix_fmt",
                    "yuv420p",
                    *_COLOR_TAG_ARGS,
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-threads",
                    str(settings.ffmpeg_threads),
                    stitched_path.name,
                ],
                cwd=workspace_dir,
            )
        )

    has_subtitles = burn_subtitles and bool(srt_entries)
    has_bgm = bool(bgm_path and bgm_path.exists() and not bgm_muted)
    has_watermark = bool(watermark_path and watermark_path.exists())
    has_color_grade = bool(apply_color_grade)

    inputs = ["-i", stitched_path.name]
    v_chain = "[0:v]"
    v_map = "0:v"
    a_chain = "[0:a]"
    a_map = "0:a"
    filters: list[str] = []
    next_idx = 1

    if has_color_grade:
        filters.append(f"{v_chain}{COLOR_GRADE_FILTER}[vgrade]")
        v_chain = "[vgrade]"
        v_map = "[vgrade]"

    if has_watermark and watermark_path is not None:
        wm_idx = next_idx
        next_idx += 1
        inputs.extend(["-i", str(watermark_path)])
        filters.append(f"[{wm_idx}:v]scale=140:-1[wm]")
        filters.append(f"{v_chain}[wm]overlay=W-w-32:32[vwm]")
        v_chain = "[vwm]"
        v_map = "[vwm]"

    if has_subtitles:
        style = (
            "FontName=Arial,FontSize=20,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,BackColour=&H64000000,BorderStyle=3,Outline=1,MarginV=42"
        )
        filters.append(f"{v_chain}subtitles={output_srt_path.name}:force_style='{style}'[vsub]")
        v_chain = "[vsub]"
        v_map = "[vsub]"

    if has_bgm and bgm_path is not None:
        bgm_idx = next_idx
        next_idx += 1
        inputs.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
        filters.append(f"[{bgm_idx}:a]volume={bgm_volume:.2f},aresample=44100[bgm]")
        filters.append(f"{a_chain}[bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[amixed]")
        a_chain = "[amixed]"
        a_map = "[amixed]"

    # Copy SRT into workspace_dir if not already there so relative subtitles=filename works
    local_srt = workspace_dir / output_srt_path.name
    if local_srt.resolve() != output_srt_path.resolve():
        local_srt.write_bytes(output_srt_path.read_bytes())

    args = [
        *inputs,
        *(["-filter_complex", ";".join(filters)] if filters else []),
        "-map",
        v_map,
        "-map",
        a_map,
        "-c:v",
        "libx264",
        "-preset",
        settings.ffmpeg_preset,
        "-crf",
        str(settings.ffmpeg_crf),
        "-pix_fmt",
        "yuv420p",
        *_COLOR_TAG_ARGS,
        "-movflags",
        "+faststart",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-threads",
        str(settings.ffmpeg_threads),
        str(output_mp4_path),
    ]
    logs.append(_run_ffmpeg(args, cwd=workspace_dir))

    # Extract clean thumbnail frame
    _run_ffmpeg(
        ["-ss", "0.5", "-i", str(output_mp4_path), "-vframes", "1", "-q:v", "2", str(output_thumb_path)]
    )
    final_probe = probe_media(output_mp4_path)
    return {
        "duration_seconds": final_probe.duration,
        "width": final_probe.width,
        "height": final_probe.height,
        "resolution": f"{final_probe.width or width}x{final_probe.height or height}",
        "file_size_bytes": output_mp4_path.stat().st_size,
        "ffmpeg_log_excerpt": "\n".join(l for l in logs if l).strip()[-2000:],
    }
