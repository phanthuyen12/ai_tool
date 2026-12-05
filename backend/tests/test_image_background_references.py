import uuid

from app.core.database import SessionLocal
from app.models.entities import Background, Character, MediaAsset, Project, Scene, Script, User
from app.services.generation.continuity import assemble_continuity_references


class _Storage:
    """Stand-in storage: the reference payload is just the media id."""

    def prepare_reference_for_flow2api(self, asset):
        return asset.id


def _media(db, owner_id, project_id, tag, name):
    asset = MediaAsset(
        owner_id=owner_id,
        project_id=project_id,
        storage_backend="local",
        storage_key=f"image/test_bg_{tag}_{name}.png",
        original_filename=f"{name}.png",
        mime_type="image/png",
        asset_kind="image",
    )
    db.add(asset)
    db.flush()
    return asset


def test_scene_image_refs_send_chosen_background():
    """The background the user picked must be an image reference for scene images.

    Previously only the master image and the character portrait were sent, so renders
    rebuilt the master's room (or the portrait's backdrop) instead of the chosen set.
    """
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    user = User(email=f"test_bg_{tag}@local.test", full_name="Test Runner", password_hash="scrypt$test$test")
    db.add(user)
    db.flush()
    try:
        project = Project(owner_id=user.id, name=f"Proj {tag}", topic="XAUUSD")
        db.add(project)
        db.flush()

        bg_img = _media(db, user.id, project.id, tag, "background")
        background = Background(
            owner_id=user.id, name="Trading floor", style="photorealistic", media_asset_id=bg_img.id
        )
        char_img = _media(db, user.id, project.id, tag, "character")
        char = Character(owner_id=user.id, name="Presenter", primary_image_asset_id=char_img.id)
        db.add_all([background, char])
        db.flush()
        project.default_background_id = background.id
        project.default_character_id = char.id

        script = Script(project_id=project.id, version=1, is_active=True, title=f"Script {tag}")
        db.add(script)
        db.flush()
        scene = Scene(
            project_id=project.id,
            script_id=script.id,
            scene_index=1,
            title="Hook",
            is_master_scene=True,
            character_id=char.id,
            background_id=background.id,
        )
        db.add(scene)
        db.flush()
        db.refresh(scene)

        refs, summary = assemble_continuity_references(
            db, project=project, scene=scene, storage=_Storage()
        )

        assert any(item.startswith("background_reference:") for item in summary), summary
        assert bg_img.id in refs
        assert char_img.id in refs
        # Background is an environment anchor placed before the identity portrait.
        assert refs.index(bg_img.id) < refs.index(char_img.id)
        assert len(refs) <= 4
    finally:
        db.delete(user)
        db.commit()
        db.close()
