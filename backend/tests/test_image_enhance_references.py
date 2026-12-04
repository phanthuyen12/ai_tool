import uuid

from app.core.database import SessionLocal
from app.models.entities import Character, MediaAsset, Project, Scene, SceneAsset, Script, User
from app.services.generation.continuity import assemble_image_enhance_references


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


def test_restore_references_open_on_own_still_then_identity():
    """Enhance must restore the scene's OWN still (image 1), never the previous clip's
    last frame (which previously replaced the approved scene image)."""
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    user = User(email=f"test_enh_{tag}@local.test", full_name="Test Runner", password_hash="scrypt$test$test")
    db.add(user)
    db.flush()
    try:
        project = Project(owner_id=user.id, name=f"Proj {tag}", topic="XAUUSD")
        db.add(project)
        db.flush()

        char_img = _media(db, user.id, project.id, tag, "character")
        char = Character(owner_id=user.id, name="Presenter", primary_image_asset_id=char_img.id)
        db.add(char)
        db.flush()
        project.default_character_id = char.id
        script = Script(project_id=project.id, version=1, is_active=True, title=f"Script {tag}")
        db.add(script)
        db.flush()

        previous = Scene(project_id=project.id, script_id=script.id, scene_index=1, title="First")
        scene = Scene(project_id=project.id, script_id=script.id, scene_index=2, title="Second", character_id=char.id)
        db.add_all([previous, scene])
        db.flush()

        last_frame = _media(db, user.id, project.id, tag, "last_frame")
        db.add(
            SceneAsset(
                scene_id=previous.id,
                media_asset_id=last_frame.id,
                asset_role="continuity_frame",
                version=1,
                is_active=True,
            )
        )
        db.flush()

        # Scene 2 has no still of its own yet: enhance must NOT substitute the previous
        # clip's last frame for it, so only the identity anchor remains.
        refs = assemble_image_enhance_references(db, project=project, scene=scene)
        assert [label for _, label in refs] == ["character_primary"]
        assert all(media_id != last_frame.id for media_id, _ in refs)

        own = _media(db, user.id, project.id, tag, "own")
        db.add(
            SceneAsset(
                scene_id=scene.id,
                media_asset_id=own.id,
                asset_role="continuity_image",
                version=1,
                is_active=True,
            )
        )
        db.flush()

        # The scene's own still is image 1; identity follows.
        refs = assemble_image_enhance_references(db, project=project, scene=scene)
        assert [label for _, label in refs] == ["current_scene_02", "character_primary"]
        assert refs[0][0] == own.id
        assert all(media_id != last_frame.id for media_id, _ in refs)
    finally:
        db.delete(user)
        db.commit()
        db.close()
