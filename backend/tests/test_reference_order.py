"""Reference ordering must keep the approved SCENE image as image 1.

Passing the previous clip's last frame / character portrait ahead of the scene image made
video and enhance steps animate/re-render the wrong image (mismatched renders).
"""

import app.services.generation.continuity as continuity


class _Media:
    def __init__(self, id):
        self.id = id


class _Asset:
    def __init__(self, media_asset_id):
        self.media_asset_id = media_asset_id


class _DB:
    def __init__(self, assets, prev_frame=None):
        self.assets = assets
        self.prev_frame = prev_frame
        self.media = {mid: _Media(mid) for mid in assets.values()}
        if prev_frame:
            self.media[prev_frame] = _Media(prev_frame)

    def scalars(self, stmt):
        # get_previous_scene_last_frame_asset returns prev_frame if present.
        rows = [self.prev_frame] if self.prev_frame else []
        return _Result(rows)

    def get(self, model, key):
        if model.__name__ == "MediaAsset":
            return self.media.get(key)
        return None


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


def _scene():
    class S:
        id = "scene-2"
        scene_index = 2
        script_id = "script-1"
        is_master_scene = False
        character_id = None
        background_id = None

    return S()


def test_enhance_uses_scene_image_as_image_one(monkeypatch):
    scene = _scene()
    own = "media-own"
    prev = "media-prev"
    db = _DB({"scene-2": own}, prev_frame=prev)
    monkeypatch.setattr(continuity, "get_active_scene_image_asset", lambda db, sid: _Asset(own))
    monkeypatch.setattr(continuity, "get_previous_scene_last_frame_asset", lambda db, s: _Asset(prev))
    monkeypatch.setattr(continuity, "assemble_character_identity_media", lambda db, p, s: [])

    refs = continuity.assemble_image_enhance_references(db, project=object(), scene=scene)

    assert refs[0] == (own, "current_scene_02")
    # The previous frame must not be used as the enhance source at all.
    assert all(media_id != prev for media_id, _ in refs)


class _Proj:
    id = "proj-1"
    default_character_id = "char-1"
    default_background_id = None
    timeline_config_json = {}
    global_rules = ""


def test_video_refs_scene_first_with_master_and_character(monkeypatch):
    """omni must still receive master + character anchors for cross-scene consistency."""
    scene = _scene()
    scene.character_id = "char-1"
    own = "media-own"
    master = "media-master"
    char_img = "media-char"
    db = _DB({})
    for mid in (own, master, char_img):
        db.media[mid] = _Media(mid)

    monkeypatch.setattr(continuity, "get_master_scene", lambda db, pid, sid: type("S", (), {"id": "scene-1"})())
    monkeypatch.setattr(
        continuity,
        "get_active_scene_image_asset",
        lambda db, sid: _Asset(master) if sid == "scene-1" else None,
    )
    monkeypatch.setattr(continuity, "assemble_character_identity_media", lambda db, p, s: [(_Media(char_img), "character_primary")])

    class _Scalars:
        def first(self):
            return None

    db.scalars = lambda stmt: _Scalars()

    refs = continuity.assemble_video_continuity_references(
        db, project=_Proj(), scene=scene, current_scene_image=_Asset(own)
    )
    labels = [label for _, label in refs]
    ids = [media.id for media, _ in refs]

    # The approved scene image is image 1, master and character follow.
    assert ids[0] == own
    assert master in ids
    assert char_img in ids
    assert labels[0] == "current_scene_02"


def test_video_anchors_put_previous_frame_first_then_scene(monkeypatch):
    """Seamless chaining: image 1 must be the cut last frame of the previous clip."""
    import app.workers.tasks as tasks

    scene = _scene()
    scene.character_id = "char-1"
    own = "media-own"
    master = "media-master"
    char_img = "media-char"
    prev = "media-prev"
    db = _DB({})
    for mid in (own, master, char_img, prev):
        db.media[mid] = _Media(mid)

    monkeypatch.setattr(
        tasks,
        "assemble_video_continuity_references",
        lambda db, *, project, scene, current_scene_image: [
            (_Media(current_scene_image.media_asset_id), "current_scene_02"),
            (_Media(master), "approved_master_identity_reference"),
            (_Media(char_img), "character_primary"),
        ],
    )
    monkeypatch.setattr(
        tasks, "ensure_character_identity_reference", lambda db, *, project, scene, references: references
    )

    refs = tasks.build_video_reference_anchors(
        db,
        project=_Proj(),
        scene=scene,
        active_img=_Asset(own),
        scene_media=_Media(own),
        previous_frame_media=_Media(prev),
    )
    ids = [media.id for media, _ in refs]

    # Image 1 = previous clip's exact last frame. The scene's own still is NOT sent when a
    # previous frame exists (the opening frame IS the reference), so the clip cannot drift.
    assert ids[0] == prev
    assert own not in ids
    assert master in ids
    assert len(ids) <= 4
