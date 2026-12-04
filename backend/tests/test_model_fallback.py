from app.services.flow2api.model_fallback import (
    aspect_direction,
    plan_model_candidates,
)


def test_aspect_direction_mapping():
    assert aspect_direction("9:16") == "portrait"
    assert aspect_direction("16:9") == "landscape"
    assert aspect_direction("1:1") == "square"


def test_candidates_skip_primary_and_follow_configured_order():
    candidates = plan_model_candidates(
        kind="video",
        primary_model="omni-1.2-flash-8s-portrait",
        aspect_ratio="9:16",
        configured_fallbacks=["veo-3.1-fast-r2v-8s-portrait", "omni-1.2-flash-15s-portrait"],
    )
    assert candidates[0] == "veo-3.1-fast-r2v-8s-portrait"
    assert "omni-1.2-flash-8s-portrait" not in candidates


def test_candidates_prefer_same_aspect_ratio_from_live_models():
    live = [
        {"id": "omni-1.2-flash-8s-landscape", "type": "video"},
        {"id": "omni-1.2-flash-8s-portrait", "type": "video"},
        {"id": "veo-3.1-fast-r2v-8s-landscape", "type": "video"},
    ]
    candidates = plan_model_candidates(
        kind="video",
        primary_model="omni-1.2-flash-8s-portrait",
        aspect_ratio="9:16",
        live_models=live,
    )
    # Only same-direction models are preferred; the primary is never suggested.
    assert "omni-1.2-flash-8s-landscape" not in candidates
    assert "omni-1.2-flash-8s-portrait" not in candidates


def test_candidates_exclude_already_tried_models():
    candidates = plan_model_candidates(
        kind="video",
        primary_model="omni-1.2-flash-8s-portrait",
        aspect_ratio="9:16",
        configured_fallbacks=["veo-3.1-fast-r2v-8s-portrait", "omni-1.2-flash-15s-portrait"],
        already_tried=["veo-3.1-fast-r2v-8s-portrait"],
    )
    assert "veo-3.1-fast-r2v-8s-portrait" not in candidates
    assert candidates[0] == "omni-1.2-flash-15s-portrait"


def test_image_fallbacks_come_from_catalog_same_direction():
    candidates = plan_model_candidates(
        kind="image",
        primary_model="gemini-3.1-flash-image-portrait-2k",
        aspect_ratio="9:16",
    )
    assert "gemini-3.1-flash-lite-image-portrait-2k" in candidates
    assert all("portrait" in m for m in candidates)


def test_landscape_never_returns_portrait_fallback_when_live_has_landscape():
    live = [
        {"id": "omni-1.2-flash-8s-landscape", "type": "video"},
        {"id": "omni-1.2-flash-8s-portrait", "type": "video"},
    ]
    candidates = plan_model_candidates(
        kind="video",
        primary_model="omni-1.2-flash-8s-portrait",
        aspect_ratio="16:9",
        live_models=live,
    )
    assert "omni-1.2-flash-8s-landscape" in candidates
