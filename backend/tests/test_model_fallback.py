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
    # A family-mate (same reference handling) outranks a cross-family fallback, so a
    # provider hiccup never silently recasts the character by switching to Veo.
    assert candidates[0] == "omni-1.2-flash-15s-portrait"
    assert "veo-3.1-fast-r2v-8s-portrait" in candidates
    assert candidates.index("omni-1.2-flash-15s-portrait") < candidates.index(
        "veo-3.1-fast-r2v-8s-portrait"
    )
    assert "omni-1.2-flash-8s-portrait" not in candidates


def test_same_family_fallback_is_preferred_over_cross_family():
    # Regression: an Omni 500 forced a fallback to veo-3.1-lite, whose weaker
    # reference handling replaced the character and set in the continuity clip.
    live = [
        {"id": "omni-1.2-flash-6s-landscape", "type": "video"},
        {"id": "veo-3.1-lite-4s-landscape", "type": "video"},
    ]
    candidates = plan_model_candidates(
        kind="video",
        primary_model="omni-1.2-flash-8s-landscape",
        aspect_ratio="16:9",
        live_models=live,
    )
    assert candidates[0] == "omni-1.2-flash-6s-landscape"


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


def test_configured_fallback_of_wrong_kind_or_aspect_is_ignored():
    # A stale/global video fallback must never leak into an image job, and a
    # landscape entry must never replace a portrait project's selected model.
    image_candidates = plan_model_candidates(
        kind="image",
        primary_model="gemini-3.1-flash-image-portrait-2k",
        aspect_ratio="9:16",
        configured_fallbacks=["omni-1.2-flash-8s-portrait", "gemini-3.1-flash-lite-image-portrait-2k"],
    )
    assert "omni-1.2-flash-8s-portrait" not in image_candidates
    assert "gemini-3.1-flash-lite-image-portrait-2k" in image_candidates

    video_candidates = plan_model_candidates(
        kind="video",
        primary_model="omni-1.2-flash-8s-portrait",
        aspect_ratio="9:16",
        configured_fallbacks=["omni-1.2-flash-10s-landscape"],
    )
    assert "omni-1.2-flash-10s-landscape" not in video_candidates


def test_generic_video_aliases_are_excluded_from_fallbacks():
    # "omni-1.2-flash" / "veo-3.1-lite" carry neither duration nor aspect and
    # would let the provider pick an arbitrary canvas.
    live = [
        {"id": "omni-1.2-flash", "type": "video"},
        {"id": "veo-3.1-lite", "type": "video"},
        {"id": "omni-1.2-flash-6s-portrait", "type": "video"},
    ]
    candidates = plan_model_candidates(
        kind="video",
        primary_model="veo-3.1-lite-8s-portrait",
        aspect_ratio="9:16",
        configured_fallbacks=["omni-1.2-flash", "veo-3.1-lite"],
        live_models=live,
    )
    assert "omni-1.2-flash" not in candidates
    assert "veo-3.1-lite" not in candidates
    assert candidates[0] == "omni-1.2-flash-6s-portrait"
    assert all("portrait" in m for m in candidates)


def test_live_video_models_without_canvas_token_are_skipped():
    live = [
        {"id": "omni-1.2-flash", "type": "video"},
        {"id": "veo-3.1-lite-8s-landscape", "type": "video"},
        {"id": "veo-3.1-lite-8s-portrait", "type": "video"},
    ]
    candidates = plan_model_candidates(
        kind="video",
        primary_model="omni-1.2-flash-8s-portrait",
        aspect_ratio="9:16",
        live_models=live,
    )
    assert "omni-1.2-flash" not in candidates
    assert all("portrait" in m for m in candidates)
