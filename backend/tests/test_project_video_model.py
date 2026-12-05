import pytest
from fastapi import HTTPException

from app.api.v1.projects import _model_for_aspect, _validate_video_model


def test_matching_video_model_is_accepted():
    _validate_video_model("omni-1.2-flash-8s-portrait", "9:16")
    _validate_video_model("omni-1.2-flash-8s-landscape", "16:9")
    _validate_video_model("veo-3.1-lite-r2v-8s-portrait", "9:16")


def test_generic_alias_is_allowed():
    # No canvas token: the provider decides, so we cannot prove it is wrong.
    _validate_video_model("omni-1.2-flash", "9:16")
    _validate_video_model("veo-3.1-lite", "16:9")


def test_wrong_canvas_model_is_rejected():
    with pytest.raises(HTTPException) as exc:
        _validate_video_model("omni-1.2-flash-8s-landscape", "9:16")
    assert exc.value.status_code == 422

    with pytest.raises(HTTPException):
        _validate_video_model("veo-3.1-lite-8s-portrait", "16:9")


def test_switching_aspect_repairs_stale_model():
    # The form used to keep a portrait default when the user picked 16:9.
    fixed = _model_for_aspect("omni-1.2-flash-8s-portrait", "16:9")
    assert fixed == "omni-1.2-flash-8s-landscape"
    _validate_video_model(fixed, "16:9")
