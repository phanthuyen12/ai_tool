"""Scenes 2+ open on the previous clip's final frame and never need a separate
approval; Scene 1 still requires the Master Image to be approved. The opening
frame is always image 1 and the character portrait is always attached."""

from app.services.generation.continuity import ensure_character_identity_reference


class _Media:
    def __init__(self, mid):
        self.id = mid


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


def test_character_identity_is_attached_right_after_opening_frame(monkeypatch):
    opening = _Media("prev_frame")
    background = _Media("bg")
    character = _Media("char_primary")

    monkeypatch.setattr(
        "app.services.generation.continuity.assemble_character_identity_media",
        lambda db, project, scene: [(character, "character_primary")],
    )

    anchors = ensure_character_identity_reference(
        db=None,
        project=object(),
        scene=object(),
        references=[(opening, "previous_scene_last_frame"), (background, "background_reference")],
    )
    # Opening frame stays image 1; character is image 2 so identity never drifts.
    assert [m.id for m, _ in anchors] == ["prev_frame", "char_primary", "bg"]


def test_character_identity_is_not_duplicated(monkeypatch):
    opening = _Media("prev_frame")
    character = _Media("char_primary")
    monkeypatch.setattr(
        "app.services.generation.continuity.assemble_character_identity_media",
        lambda db, project, scene: [(character, "character_primary")],
    )
    anchors = ensure_character_identity_reference(
        db=None,
        project=object(),
        scene=object(),
        references=[(opening, "previous_scene_last_frame"), (character, "character_primary")],
    )
    assert [m.id for m, _ in anchors] == ["prev_frame", "char_primary"]
