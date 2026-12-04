"""Model fallback planning for Flow2API image/video generation.

When the primary model keeps failing (after the normal in-model retries), the worker
walks an ordered list of alternative models that produce the same aspect ratio, so a
single broken/unavailable model does not fail the whole scene or automatic production.

Candidate order:
1. The configured fallback list for that media kind (Settings -> Flow2API).
2. Live/cached models discovered from Flow2API that match the project aspect ratio.
3. The built-in catalog defaults for that aspect ratio.

The primary model and any explicit overrides already tried are always skipped.
"""

from typing import Iterable, Optional

from app.services.flow2api.parser import DEFAULT_FLOW2API_CATALOG

_KIND_WORDS = {"video": "video", "image": "image"}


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

    precedence = _dedupe(
        [
            # 1. Explicit fallback list from settings (respect the owner's preference order).
            *configured_fallbacks,
            # 2. Any discovered model that advertises the same aspect direction.
            *[mid for mid in _model_ids(live_for_kind) if direction in mid.lower()],
            # 3. Built-in catalog default for the same aspect direction.
            *[mid for mid in _model_ids(catalog_for_kind) if direction in mid.lower()],
            # 4. Any other discovered model of this kind as a last resort.
            *_model_ids(live_for_kind),
        ]
    )

    candidates = [mid for mid in precedence if mid not in tried]
    return candidates[:limit]
