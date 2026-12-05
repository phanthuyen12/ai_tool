"""Master-anchored lighting / white-balance correction for continuity stills.

The per-scene video chain opens each clip on the previous clip's final frame. Two
independent problems make the video get progressively darker/brighter towards later
scenes:

1. The image "enhance/restore" pass re-renders the opening frame through an image
   model whose prompt asks for "balanced exposure / no muddy shadows", which visibly
   brightens it (measured ~2x on real projects) so it no longer matches the Master.
2. The video model itself drifts in exposure inside a clip.

This module fixes problem (1): it measures a lighting anchor on a stable background
region and corrects the still so it matches the approved Master image, BEFORE the
still is sent to the video model. It only ever applies a bounded multiplicative gain
and a gentle white-balance shift on the existing pixels - it never re-generates the
character and it never stacks a second correction on already-corrected output.

Implemented with Pillow only (no NumPy dependency). All tolerances / limits live
here so they are easy to tune.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PIL import Image, ImageStat

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tuning (single source of truth)
# ---------------------------------------------------------------------------
#: Fraction of the frame (x0, y0, x1, y1) used as the lighting anchor. The pipeline
#: is mostly a fixed camera on a seated character at a desk, so the upper-center band
#: is background (wall / window) that stays put across scenes while the monitor,
#: shirt and hands move. Kept away from the very edges (lens falloff) and the bottom
#: (desk + hands).
ANCHOR_CROP = (0.20, 0.08, 0.80, 0.42)
#: Ignore the darkest 15% and brightest 15% of anchor pixels (a monitor glow or a
#: window highlight could otherwise drag the mean).
ANCHOR_TRIM = 0.08
#: Analysis size for the anchor (keeps the scan fast and stable).
ANCHOR_SCALE = 64
#: Relative luminance difference (0..1 of full scale) below which a still is left
#: untouched. Avoids chasing encoder noise / tiny scene differences.
LUMA_TOLERANCE = 0.04
#: Max multiplicative exposure gain applied in one pass. A real model "enhance" can
#: almost double brightness, so this must be large enough to undo that; it is still a
#: hard clamp so a corrupt measurement can never blow out the frame.
MAX_EXPOSURE_GAIN = 2.0
MIN_EXPOSURE_GAIN = 1 / MAX_EXPOSURE_GAIN
#: Per-channel white-balance gain clamp (keeps a gentle correction only).
MAX_WB_GAIN = 1.12
MIN_WB_GAIN = 1 / MAX_WB_GAIN
#: Smooth blending so the correction is gradual rather than a hard snap.
EXPOSURE_SOFTNESS = 0.9
#: Minimum confidence required before applying a correction. Low confidence (anchor
#: occluded, black frame, corrupt) means "skip this time and log why".
MIN_CONFIDENCE = 0.35
#: A frame whose anchor is this dark is almost certainly black / fade-out; the
#: measurement is not trusted.
MIN_ANCHOR_LUMA = 0.04
#: Anchor must have at least this much spread to be a reliable reference; a flat
#: wall of pure noise is not. (Real room backgrounds measure ~0.07-0.11 after trimming.)
MIN_ANCHOR_STD = 0.01

_LUMA_WEIGHTS = (0.2126, 0.7152, 0.0722)


@dataclass
class LightingStats:
    """Trimmed mean luminance (0..1) and channel means of the anchor region."""

    luma: float
    r: float
    g: float
    b: float
    std: float
    confidence: float

    @property
    def trusted(self) -> bool:
        return (
            self.confidence >= MIN_CONFIDENCE
            and self.luma >= MIN_ANCHOR_LUMA
            and self.std >= MIN_ANCHOR_STD
        )


@dataclass
class LightingCorrection:
    applied: bool
    reason: str
    gain: float = 1.0
    wb: tuple[float, float, float] = (1.0, 1.0, 1.0)
    reference_luma: Optional[float] = None
    source_luma: Optional[float] = None


def _anchor_pixels(img: Image.Image) -> Optional[list[tuple[float, float, float]]]:
    rgb = img.convert("RGB")
    w, h = rgb.size
    x0, y0, x1, y1 = ANCHOR_CROP
    box = (int(w * x0), int(h * y0), int(w * x1), int(h * y1))
    if box[2] - box[0] < 8 or box[3] - box[1] < 8:
        return None
    crop = rgb.crop(box).resize((ANCHOR_SCALE, ANCHOR_SCALE), Image.Resampling.BILINEAR)
    raw = crop.tobytes()  # RGB8 flat bytes, no deprecated getdata()
    return [
        (raw[i] / 255.0, raw[i + 1] / 255.0, raw[i + 2] / 255.0)
        for i in range(0, len(raw), 3)
    ]


def measure_lighting(path: Path) -> Optional[LightingStats]:
    """Measure the trimmed, gamma-aware mean luminance/colour of the anchor region."""
    try:
        with Image.open(path) as img:
            pixels = _anchor_pixels(img)
    except Exception as exc:  # pragma: no cover - corrupt image
        logger.warning("Lighting: cannot read %s: %s", path, exc)
        return None
    if not pixels:
        return None

    lumas = [r * _LUMA_WEIGHTS[0] + g * _LUMA_WEIGHTS[1] + b * _LUMA_WEIGHTS[2] for r, g, b in pixels]
    ordered = sorted(lumas)
    lo = ordered[int(len(ordered) * ANCHOR_TRIM)]
    hi = ordered[min(len(ordered) - 1, int(len(ordered) * (1.0 - ANCHOR_TRIM)))]
    kept = [p for p, l in zip(pixels, lumas) if lo <= l <= hi] or pixels

    n = len(kept)
    r = sum(p[0] for p in kept) / n
    g = sum(p[1] for p in kept) / n
    b = sum(p[2] for p in kept) / n
    luma = r * _LUMA_WEIGHTS[0] + g * _LUMA_WEIGHTS[1] + b * _LUMA_WEIGHTS[2]
    kept_lumas = [p[0] * _LUMA_WEIGHTS[0] + p[1] * _LUMA_WEIGHTS[1] + p[2] * _LUMA_WEIGHTS[2] for p in kept]
    mean_l = sum(kept_lumas) / n
    std = (sum((l - mean_l) ** 2 for l in kept_lumas) / n) ** 0.5

    coverage = min(1.0, n / 2000.0)
    spread = min(1.0, std / 0.08)
    midtone = 1.0 - min(1.0, abs(luma - 0.45) / 0.45) * 0.5
    confidence = max(0.0, min(1.0, 0.5 * coverage + 0.3 * spread + 0.2 * midtone))
    return LightingStats(luma=luma, r=r, g=g, b=b, std=std, confidence=confidence)


def _srgb_to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(c: float) -> float:
    if c <= 0.0031308:
        return c * 12.92
    c = max(c, 0.0)
    return 1.055 * (c ** (1 / 2.4)) - 0.055


def compute_correction(source: LightingStats, reference: LightingStats) -> LightingCorrection:
    """Bounded exposure + white-balance correction to bring ``source`` to ``reference``."""
    if not reference.trusted:
        return LightingCorrection(False, "master anchor not trusted")
    if not source.trusted:
        return LightingCorrection(
            False, f"source anchor not trusted (conf={source.confidence:.2f}, luma={source.luma:.3f})"
        )

    ref_lin = _srgb_to_linear(reference.luma)
    src_lin = _srgb_to_linear(source.luma)
    if src_lin <= 1e-5:
        return LightingCorrection(False, "source anchor black")
    rel = reference.luma - source.luma
    if abs(rel) < LUMA_TOLERANCE:
        return LightingCorrection(
            False,
            f"within tolerance (delta={rel:+.3f})",
            reference_luma=reference.luma,
            source_luma=source.luma,
        )

    raw_gain = (ref_lin / src_lin) ** EXPOSURE_SOFTNESS
    gain = max(MIN_EXPOSURE_GAIN, min(MAX_EXPOSURE_GAIN, raw_gain))

    wb = []
    for s, r in ((source.r, reference.r), (source.g, reference.g), (source.b, reference.b)):
        if s <= 1e-4 or r <= 1e-4:
            wb.append(1.0)
            continue
        wb.append(max(MIN_WB_GAIN, min(MAX_WB_GAIN, r / s)))
    wb_t = (wb[0], wb[1], wb[2])

    return LightingCorrection(
        True,
        f"delta={rel:+.3f} gain={gain:.3f} wb=({wb_t[0]:.3f},{wb_t[1]:.3f},{wb_t[2]:.3f})",
        gain=gain,
        wb=wb_t,
        reference_luma=reference.luma,
        source_luma=source.luma,
    )


def _linear_lut(gain: float) -> list[int]:
    """256-entry lookup table mapping sRGB value -> corrected sRGB value (linear gain)."""
    lut = []
    for v in range(256):
        lin = _srgb_to_linear(v / 255.0) * gain
        out = _linear_to_srgb(lin)
        lut.append(max(0, min(255, int(out * 255.0 + 0.5))))
    return lut


def apply_lighting_correction(src: Path, dest: Path, correction: LightingCorrection) -> Path:
    """Write ``dest`` (PNG) with ``src`` corrected by exposure gain + per-channel WB."""
    if not correction.applied:
        raise ValueError("apply_lighting_correction called without an applied correction")
    with Image.open(src) as img:
        rgb = img.convert("RGB")
        r, g, b = rgb.split()
        r = r.point(_linear_lut(correction.gain * correction.wb[0]))
        g = g.point(_linear_lut(correction.gain * correction.wb[1]))
        b = b.point(_linear_lut(correction.gain * correction.wb[2]))
        merged = Image.merge("RGB", (r, g, b))
    dest.parent.mkdir(parents=True, exist_ok=True)
    merged.save(dest, format="PNG")
    return dest


def match_still_to_master(
    still_path: Path,
    master_path: Path,
    output_path: Path,
) -> LightingCorrection:
    """Measure ``still_path`` against ``master_path`` and, if needed, write a corrected PNG."""
    master = measure_lighting(master_path)
    if master is None:
        return LightingCorrection(False, "master unreadable")
    source = measure_lighting(still_path)
    if source is None:
        return LightingCorrection(False, "source unreadable")
    correction = compute_correction(source, master)
    if correction.applied:
        apply_lighting_correction(still_path, output_path, correction)
    return correction


# ---------------------------------------------------------------------------
# In-clip exposure drift detection (problem 2: the video model darkens a clip)
# ---------------------------------------------------------------------------
@dataclass
class ClipExposureDrift:
    """Exposure measured across a clip, relative to a Master anchor luma."""

    trusted: bool
    reason: str
    start_luma: Optional[float] = None
    end_luma: Optional[float] = None
    #: Smoothed per-sample luma (0..1). One sample per ``sample_step`` seconds.
    samples: Optional[list[float]] = None
    #: True when the drop from start to end exceeds the drift threshold.
    drifting: bool = False
    #: Per-sample multiplicative gain to restore the Master level (1.0 = untouched).
    gains: Optional[list[float]] = None


def measure_clip_lighting(
    frame_paths: list[Path],
    master_luma: float,
    *,
    step_seconds: float = 0.25,
    max_drift: float = 0.05,
    smooth_window: int = 5,
) -> ClipExposureDrift:
    """Measure exposure across the evenly-spaced frames of one clip.

    ``frame_paths`` must be ordered in time. Returns per-sample gains (in linear light)
    that pull a drifting clip back to ``master_luma`` while keeping the FIRST sample at
    its own level when it already matches the master. A consistently offset clip
    is corrected from the start; untrusted anchors are left untouched.
    """
    stats = [measure_lighting(p) for p in frame_paths]
    if not frame_paths or any(s is None for s in stats):
        return ClipExposureDrift(False, "unreadable frames")
    lums = [s.luma for s in stats if s is not None]
    if len(lums) < 3:
        return ClipExposureDrift(False, "too few frames", samples=lums)
    if not all(s.trusted for s in stats if s is not None):
        return ClipExposureDrift(
            False, "untrusted anchor in clip (occluded/black)", samples=lums,
            start_luma=lums[0], end_luma=lums[-1],
        )

    # Moving average to avoid flicker-driven warp.
    smoothed: list[float] = []
    half = max(1, smooth_window // 2)
    for i in range(len(lums)):
        lo, hi = max(0, i - half), min(len(lums), i + half + 1)
        smoothed.append(sum(lums[lo:hi]) / (hi - lo))

    drift = smoothed[0] - smoothed[-1]  # positive => getting darker
    baseline_offset = abs(smoothed[0] - master_luma) >= max_drift
    if abs(drift) < max_drift and not baseline_offset:
        return ClipExposureDrift(
            True, f"steady (start={smoothed[0]:.3f} end={smoothed[-1]:.3f})",
            start_luma=smoothed[0], end_luma=smoothed[-1], samples=smoothed, drifting=False,
        )

    # Build gains that keep sample 0 at its own level and gradually correct towards the
    # master: gain_i = (master_lin_i / luma_lin_i) eased in from 1.0 at i=0.
    gains: list[float] = []
    n = len(smoothed)
    ref = max(master_luma, 1e-4)
    for i, l in enumerate(smoothed):
        # Target luma ramps from the clip's own first frame to the master so the cut from
        # the previous clip is preserved; drift is undone over the clip length.
        target = ref if baseline_offset else smoothed[0] + (ref - smoothed[0]) * (i / (n - 1))
        tgt_lin = _srgb_to_linear(max(target, 1e-4))
        src_lin = _srgb_to_linear(max(l, 1e-4))
        g = tgt_lin / src_lin
        gains.append(max(MIN_EXPOSURE_GAIN, min(MAX_EXPOSURE_GAIN, g)))
    return ClipExposureDrift(
        True,
        f"drift={drift:+.3f} start={smoothed[0]:.3f} end={smoothed[-1]:.3f} master={ref:.3f}",
        start_luma=smoothed[0], end_luma=smoothed[-1], samples=smoothed, drifting=True, gains=gains,
    )
