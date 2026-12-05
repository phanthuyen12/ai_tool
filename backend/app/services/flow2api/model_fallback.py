"""Model fallback planning for Flow2API image/video generation.

When the primary model keeps failing (after the normal in-model retries), the worker
walks an ordered list of alternative models that produce the same aspect ratio, so a
single broken/unavailable model does not fail the whole scene or automatic production.

Candidate order:
1. The configured fallback list for that media kind (Settings -> Flow2API).
2. Live/cached models discovered from Flow2API that match the project aspect ratio.
3. The built-in catalog defaults for that aspect ratio.

The primary model and any explicit overrides already tried are always skipped.

A candidate is only useful if it produces the exact same kind and canvas as the
primary: a "video" fallback that is really an image id, or a no-duration model
without portrait/landscape/quality in its id, would silently render the wrong
asset or aspect ratio. Those are filtered out here.
"""

import re
from typing import Iterable, Optional

from app.services.flow2api.parser import DEFAULT_FLOW2API_CATALOG

_KIND_WORDS = {"video": "video", "image": "image"}
_ASPECT_WORDS = ("portrait", "landscape", "square")
#: Models whose id has no aspect/duration token (e.g. "omni-1.2-flash") are
#: generic aliases and are excluded from automatic fallbacks.
_VIDEO_DURATION_PATTERN = re.compile(r"-\d+s-")


def aspect_direction(aspect_ratio: str) -> str:
    """Map a project aspect ratio to the Flow2API model naming direction."""
    if aspect_ratio == "16:9":
        return "landscape"
    if aspect_ratio == "1:1":
        return "square"
    return "portrait"


def _dedupe(ids: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in ids:
        model_id = str(raw or "").strip()
        if model_id and model_id not in seen:
            seen.add(model_id)
            out.append(model_id)
    return out


def _model_ids(models: Iterable[dict]) -> list[str]:
    return [str(m.get("id") or "") for m in models if isinstance(m, dict)]


def _classify_configured(model_id: str, live_models: list[dict], fallback_type: str = "video") -> Optional[str]:
    """Best-effort kind of a model id: live metadata first, then id heuristics."""
    mid = model_id.lower()
    for m in live_models:
        if str(m.get("id") or "") == model_id:
            kind = str(m.get("type") or "").lower()
            if kind in _KIND_WORDS:
                return kind
    if "image" in mid:
        return "image"
    if "omni" not in mid and "veo" not in mid:
        # Unknown/typo'd ids: assume they are the requested kind only when they
        # carry an explicit video token; otherwise never let them in.
        return fallback_type if fallback_type in mid else None
    return "video"


def model_family(model_id: str) -> str:
    """Coarse family of a model id: 'veo-3.1-lite', 'omni-1.2-flash', ...

    Used to keep a fallback inside the same generation family. Cross-family
    fallbacks (e.g. Omni -> Veo Lite) change how reference images are honoured:
    the continuity clip can lose the character/set even though the prompt is
    identical, so a family-mate is always tried first.
    """
    mid = model_id.lower().strip()
    parts = [p for p in re.split(r"[-\s]+", mid) if p]
    # Drop duration / aspect / capability tokens: "8s", "landscape", "i2v", "r2v", "extend".
    tokens = [
        p
        for p in parts
        if not re.fullmatch(r"\d+s", p)
        and p not in ("portrait", "landscape", "square", "i2v", "r2v", "extend")
    ]
    if tokens and tokens[0] in ("veo", "omni", "gemini"):
        # Keep family + generation number + tier (veo-3.1-lite / omni-1.2-flash).
        head: list[str] = []
        for tok in tokens:
            head.append(tok)
            if tok in ("lite", "fast", "quality", "flash", "pro", "standard"):
                break
        return "-".join(head)
    return "-".join(tokens[:2])


def _is_specific_variant(model_id: str, kind: str) -> bool:
    """Reject generic aliases so a fallback never swaps aspect ratio or duration."""
    mid = model_id.lower()
    if kind == "video":
        # Veo R2V/I2V tiers advertise their aspect ratio; Omni encodes duration
        # and aspect ("omni-1.2-flash-8s-portrait"). Both must be explicit.
        if "r2v" in mid or "i2v" in mid:
            return any(w in mid for w in _ASPECT_WORDS)
        return bool(_VIDEO_DURATION_PATTERN.search(mid)) and any(w in mid for w in _ASPECT_WORDS)
    return True


def plan_model_candidates(
    *,
    kind: str,
    primary_model: str,
    aspect_ratio: str,
    configured_fallbacks: Optional[list[str]] = None,
    live_models: Optional[list[dict]] = None,
    already_tried: Optional[Iterable[str]] = None,
    limit: int = 3,
) -> list[str]:
    """Return ordered alternative models (excluding the primary) to try after it fails."""
    if kind not in _KIND_WORDS:
        raise ValueError(f"Unsupported media kind: {kind}")
    direction = aspect_direction(aspect_ratio)

    configured_fallbacks = configured_fallbacks or []
    live_models = live_models or []
    tried = set(_dedupe([primary_model, *(already_tried or [])]))

    live_for_kind = [m for m in live_models if str(m.get("type") or "").lower() == kind]
    catalog_for_kind = [m for m in DEFAULT_FLOW2API_CATALOG if m.get("type") == kind]

    # Configured fallbacks are owner preferences, but only when they match the
    # requested kind *and* the project canvas (a 9:16 project must never silently
    # render a landscape clip through a stale/global fallback entry). The primary
    # canvas may be square, while some model families only ship portrait/landscape.
    allowed_directions = _ASPECT_WORDS if aspect_ratio == "1:1" else (direction,)
    configured_for_kind = [
        mid
        for mid in _dedupe(configured_fallbacks)
        if _classify_configured(mid, live_models) == kind
        and _is_specific_variant(mid, kind)
        and any(w in mid.lower() for w in allowed_directions)
    ]

    # Reference-image fidelity differs between model families: falling back from
    # Omni to Veo Lite can silently drop the character/set even with the exact same
    # prompt (the character reference is weighted differently). So candidates are
    # grouped by family and the primary's own family is tried first; other families
    # are only used once the family-mates are exhausted.
    family = model_family(primary_model)
    live_same_aspect = [
        mid for mid in _model_ids(live_for_kind) if any(w in mid.lower() for w in allowed_directions)
    ]
    catalog_same_aspect = [
        mid for mid in _model_ids(catalog_for_kind) if any(w in mid.lower() for w in allowed_directions)
    ]
    configured_same_family = [mid for mid in configured_for_kind if model_family(mid) == family]
    discovered_same_family = [
        mid
        for source in (live_same_aspect, catalog_same_aspect)
        for mid in source
        if model_family(mid) == family
    ]
    precedence = _dedupe(
        [
            # 1. Explicit fallbacks from settings that are in the primary's family
            #    (owner preference order is respected within the family).
            *configured_same_family,
            # 2. Auto-discovered / catalog family-mates: same reference-image handling
            #    as the primary, so a continuity clip keeps its character/set even
            #    when the provider swaps models. These beat a cross-family configured
            #    fallback, which can silently drop the character reference.
            *discovered_same_family,
            # 3. Explicit fallback list from settings (owner preference order).
            *configured_for_kind,
            # 4. Any discovered model that advertises the same aspect direction.
            *live_same_aspect,
            # 5. Built-in catalog default for the same aspect direction.
            *catalog_same_aspect,
            # 6. Any other discovered model of this kind as a last resort.
            *_model_ids(live_for_kind),
        ]
    )

    candidates = [
        mid
        for mid in precedence
        if mid not in tried
        and _classify_configured(mid, live_models) in (None, kind)
        and _is_specific_variant(mid, kind)
        and any(w in mid.lower() for w in allowed_directions)
    ]
    return _dedupe(candidates)[:limit]
