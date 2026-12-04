import uuid

from app.core.database import SessionLocal
from app.models.entities import Character, MediaAsset, Project, Scene, Script, User
from app.services.generation.continuity import ensure_character_identity_reference


def _media(db, owner_id, project_id, tag, name):
    asset = MediaAsset(
        owner_id=owner_id,
        project_id=project_id,
        storage_backend="local",
        storage_key=f"image/test_{tag}_{name}.png",
        original_filename=f"{name}.png",
        mime_type="image/png",
        asset_kind="image",
    )
    db.add(asset)
    db.flush()
    return asset


def test_character_reference_is_sent_after_previous_frame_when_character_walks_out():
    """Opening frame cropped while the character leaves must still carry the character portrait."""
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    user = User(email=f"test_{tag}@local.test", full_name="Test Runner", password_hash="scrypt$test$test")
    db.add(user)
    db.flush()
    try:
        project = Project(owner_id=user.id, name=f"Proj {tag}", topic="XAUUSD")
        db.add(project)
        db.flush()

        prev_frame = _media(db, user.id, project.id, tag, "prev_last_frame")
        char_img = _media(db, user.id, project.id, tag, "character")
        char = Character(owner_id=user.id, name="Presenter", primary_image_asset_id=char_img.id)
        db.add(char)
        db.flush()
        project.default_character_id = char.id
        script = Script(project_id=project.id, version=1, is_active=True, title=f"Script {tag}")
        db.add(script)
        db.flush()

        scene = Scene(
            project_id=project.id,
            script_id=script.id,
            scene_index=4,
            title="Walks back in",
            character_id=char.id,
        )
        db.add(scene)
        db.flush()

        refs = ensure_character_identity_reference(
            db,
            project=project,
            scene=scene,
            references=[(prev_frame, "previous_scene_last_frame")],
        )

        assert [label for _, label in refs] == ["previous_scene_last_frame", "character_primary"]
        assert refs[0][0].id == prev_frame.id
        assert refs[1][0].id == char_img.id

        # Already present -> no duplicate is added.
        again = ensure_character_identity_reference(db, project=project, scene=scene, references=refs)
        assert [media.id for media, _ in again] == [prev_frame.id, char_img.id]

        # When the approved scene image is image 1, it must stay image 1; the character
        # anchor is inserted right after it and the previous frame stays behind.
        scene_img = _media(db, user.id, project.id, tag, "scene_image")
        refs2 = ensure_character_identity_reference(
            db,
            project=project,
            scene=scene,
            references=[
                (scene_img, "scene_image"),
                (prev_frame, "previous_scene_last_frame"),
            ],
        )
        assert [label for _, label in refs2] == [
            "scene_image",
            "character_primary",
            "previous_scene_last_frame",
        ]
    finally:
        db.delete(user)
        db.commit()
        db.close()
