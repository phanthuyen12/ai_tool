from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.entities import (
    Background,
    Character,
    CharacterReference,
    MediaAsset,
    Project,
    Scene,
    SceneAsset,
)
from app.services.media_storage.manager import MediaStorageService

EXPECTED_RATIOS = {
    "9:16": 9.0 / 16.0,
    "16:9": 16.0 / 9.0,
    "1:1": 1.0,
}


class ContinuityGateError(Exception):
    """Raised when Scene N tries to generate before Master Image is ready/approved."""


def get_active_scene_image_asset(db: Session, scene_id: str) -> Optional[SceneAsset]:
    return db.scalars(
        select(SceneAsset)
        .where(
            SceneAsset.scene_id == scene_id,
            SceneAsset.asset_role.in_(["master_image", "continuity_image"]),
            SceneAsset.is_active.is_(True),
        )
        .order_by(SceneAsset.version.desc())
    ).first()


def get_active_scene_video_asset(db: Session, scene_id: str) -> Optional[SceneAsset]:
    return db.scalars(
        select(SceneAsset)
        .where(
            SceneAsset.scene_id == scene_id,
            SceneAsset.asset_role == "scene_video",
            SceneAsset.is_active.is_(True),
        )
        .order_by(SceneAsset.version.desc())
    ).first()


def get_previous_scene_last_frame(
    db: Session, scene: Scene, project: Optional[Project] = None, storage: Optional[MediaStorageService] = None
) -> tuple[Optional[SceneAsset], Optional[str]]:
    """Ending frame of the previous scene: the next clip's opening image.

    Returns (asset, url). Without a storage service the asset is still returned so
    callers that only need the media id can use it directly.
    """
    previous_scene = db.scalars(
        select(Scene)
        .where(
            Scene.script_id == scene.script_id,
            Scene.scene_index < scene.scene_index,
        )
        .order_by(Scene.scene_index.desc())
    ).first()
    if not previous_scene:
        return None, None
    frame = db.scalars(
        select(SceneAsset)
        .where(
            SceneAsset.scene_id == previous_scene.id,
            SceneAsset.asset_role == "continuity_frame",
            SceneAsset.is_active.is_(True),
        )
        .order_by(SceneAsset.version.desc())
    ).first()
    if not frame:
        return None, None
    url = None
    if storage is not None:
        media = db.get(MediaAsset, frame.media_asset_id)
        if media:
            url = storage.resolve_access_url(media)
    return frame, url


def assemble_character_identity_media(db: Session, project: Project, scene: Scene) -> list[tuple[MediaAsset, str]]:
    """Character portrait(s) selected for this scene/project, best identity anchor first.

    Returns the scene's character primary image (and a secondary angle for the master
    scene), or the conversation participants' portraits in multi-character mode.
    """
    refs: list[tuple[MediaAsset, str]] = []
    conv_char_ids = [
        str(cid).strip()
        for cid in ((project.timeline_config_json or {}).get("conversation_character_ids") or [])
        if str(cid).strip()
    ][:3]
    char_id = scene.character_id or project.default_character_id

    if len(conv_char_ids) >= 2:
        for idx, cid in enumerate(conv_char_ids, start=1):
            character = db.get(Character, cid)
            if character and character.primary_image_asset_id:
                media = db.get(MediaAsset, character.primary_image_asset_id)
                if media:
                    refs.append((media, f"conversation_char_{idx}"))
        return refs

    if not char_id:
        return refs
    character = db.get(Character, char_id)
    if not character:
        return refs
    if character.primary_image_asset_id:
        media = db.get(MediaAsset, character.primary_image_asset_id)
        if media:
            refs.append((media, "character_primary"))
    if scene.is_master_scene or scene.scene_index == 1:
        extra_ref = db.scalars(
            select(CharacterReference)
            .where(
                CharacterReference.character_id == char_id,
                CharacterReference.is_primary.is_(False),
            )
            .order_by(CharacterReference.sort_order.asc())
        ).first()
        if extra_ref:
            media = db.get(MediaAsset, extra_ref.media_asset_id)
            if media:
                refs.append((media, f"character_{extra_ref.angle_label}"))
    return refs


def _scene_background_media(
    db: Session, project: Project, scene: Scene
) -> tuple[Optional[MediaAsset], str]:
    """The background image chosen for this scene (scene override, else project default)."""
    bg_id = scene.background_id or project.default_background_id
    if not bg_id:
        return None, ""
    background = db.get(Background, bg_id)
    if not background or not background.media_asset_id:
        return None, ""
    media = db.get(MediaAsset, background.media_asset_id)
    if not media:
        return None, ""
    return media, "background_reference"


def get_previous_scene_last_frame_asset(db: Session, scene: Scene) -> Optional[SceneAsset]:
    """The previous scene's active continuity frame (same one video generation opens on)."""
    previous_scene = db.scalars(
        select(Scene)
        .where(
            Scene.script_id == scene.script_id,
            Scene.scene_index < scene.scene_index,
        )
        .order_by(Scene.scene_index.desc())
    ).first()
    if not previous_scene:
        return None
    return db.scalars(
        select(SceneAsset)
        .where(
            SceneAsset.scene_id == previous_scene.id,
            SceneAsset.asset_role == "continuity_frame",
            SceneAsset.is_active.is_(True),
        )
        .order_by(SceneAsset.version.desc())
    ).first()


def assemble_image_enhance_references(
    db: Session, *, project: Project, scene: Scene, current_scene_image: Optional[SceneAsset] = None
) -> list[tuple[str, str]]:
    """Ordered (media_id, label) refs to beautify a scene still without changing its layout.

    The scene's OWN current still must be image 1: the enhance prompt restores "image 1"
    and writes the result back as the scene image. Previously the previous clip's final
    frame was placed first, so enhancement replaced the approved scene image with a
    re-render of the previous clip's last frame (visible image mismatch / overlap).
    Secondary anchors (character identity) follow behind image 1.

    Callers that already know the exact source still (e.g. the pipeline's last frame)
    can pass it as `current_scene_image` so the re-render opens on that precise frame.
    """
    refs: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(media_id: Optional[str], label: str) -> None:
        if not media_id or media_id in seen or len(refs) >= 4:
            return
        refs.append((str(media_id), label))
        seen.add(str(media_id))

    own = current_scene_image or get_active_scene_image_asset(db, scene.id)
    if own:
        add(own.media_asset_id, f"current_scene_{scene.scene_index:02d}")
    for media, label in assemble_character_identity_media(db, project, scene):
        add(media.id, label)
    return refs


def ensure_character_identity_reference(
    db: Session,
    *,
    project: Project,
    scene: Scene,
    references: list[tuple[MediaAsset, str]],
) -> list[tuple[MediaAsset, str]]:
    """Guarantee the character portrait is sent alongside image 1.

    The character portrait is appended right after image 1 (without reordering or moving
    existing anchors) unless it is already present. Image 1 is left exactly where the
    caller put it, so the approved scene image always stays the opening frame.
    """
    existing_ids = {media.id for media, _ in references}
    missing = [
        (media, label)
        for media, label in assemble_character_identity_media(db, project, scene)
        if media.id not in existing_ids
    ]
    if not missing:
        return references
    # Insert identity anchors immediately after image 1; keep everything else in place.
    head = references[:1]
    tail = references[1:]
    return (head + missing + tail)[:4]


def assemble_video_continuity_references(
    db: Session, *, project: Project, scene: Scene, current_scene_image: SceneAsset, max_refs: int = 4
) -> list[tuple[MediaAsset, str]]:
    """Build a small, ordered visual anchor set for video models (omni and veo).

    Priority (image 1 must always be the approved scene image):
    1. The scene's own approved image (exact opening frame).
    2. The background reference (the set/room the user actually chose) - when present it
       outranks the master image, otherwise scenes drift to the master's original room.
    3. The approved Master image (environment, lighting, color, identity baseline).
    4. The character portrait(s) - the only source of the person's identity.
    5. The previous scene's approved image (spatial / color continuity).

    Sending master + character alongside the scene image is what keeps every scene
    consistent; for omni (which follows image 1 hardest) the previous clip's final frame
    is still appended by the caller as an extra spatial anchor.
    """
    refs: list[tuple[MediaAsset, str]] = []
    seen: set[str] = set()

    def add(media_id: Optional[str], label: str) -> None:
        if not media_id or media_id in seen or len(refs) >= max_refs:
            return
        media = db.get(MediaAsset, media_id)
        if media:
            refs.append((media, label))
            seen.add(media_id)

    # 1. Scene's own approved image (opening frame).
    add(current_scene_image.media_asset_id, f"current_scene_{scene.scene_index:02d}")

    # 2. The scene's chosen background reference (exact set the user picked).
    background_media, background_label = _scene_background_media(db, project, scene)
    add(background_media.id if background_media else None, background_label)

    # 3. Approved Master image (environment / color / identity baseline).
    master_scene = get_master_scene(db, project.id, scene.script_id)
    if master_scene and master_scene.id != scene.id:
        master = get_active_scene_image_asset(db, master_scene.id)
        add(master.media_asset_id if master else None, "approved_master_identity_reference")

    # 4. Character identity portrait(s) - primary source for who the person is.
    for media, label in assemble_character_identity_media(db, project, scene):
        add(media.id, label)

    # 5. Previous scene's approved image (spatial / color continuity).
    previous_scene = db.scalars(
        select(Scene)
        .where(
            Scene.script_id == scene.script_id,
            Scene.scene_index < scene.scene_index,
            Scene.approval_status == "approved",
        )
        .order_by(Scene.scene_index.desc())
    ).first()
    if previous_scene:
        previous = get_active_scene_image_asset(db, previous_scene.id)
        add(
            previous.media_asset_id if previous else None,
            f"previous_scene_{previous_scene.scene_index:02d}",
        )

    return refs


def get_master_scene(db: Session, project_id: str, script_id: str) -> Optional[Scene]:
    return db.scalars(
        select(Scene)
        .where(Scene.project_id == project_id, Scene.script_id == script_id)
        .order_by(Scene.scene_index.asc())
    ).first()


def validate_master_gate_for_scene(db: Session, project: Project, scene: Scene) -> Optional[SceneAsset]:
    """
    Spec VII.1: Scene 02+ cannot auto-generate images until Scene 01 Master Image
    exists and is approved (unless project.auto_approve_master is True).
    """
    if scene.is_master_scene or scene.scene_index == 1:
        return None
    master_scene = get_master_scene(db, project.id, scene.script_id)
    if not master_scene:
        raise ContinuityGateError("Scene 01 (Master Scene) was not found for this script.")
    master_asset = get_active_scene_image_asset(db, master_scene.id)
    if not master_asset:
        raise ContinuityGateError(
            "Scene 01 Master Image has not been generated yet. Generate Scene 01 first."
        )
    if not project.auto_approve_master and master_scene.approval_status != "approved":
        raise ContinuityGateError(
            "Scene 01 Master Image must be approved (Approve Master Image) before generating Scene 02+."
        )
    return master_asset


def assemble_continuity_references(
    db: Session,
    *,
    project: Project,
    scene: Scene,
    storage: MediaStorageService,
) -> tuple[list[str], list[str]]:
    """
    Spec VII.1-VII.3: Assemble ordered reference payloads (URL or resized base64 URI)
    and human-readable provenance summary IDs:
    - Regenerating Scene N: [its own current image, master, background, character]
    - Scene 01 (no own image): [Master gate skipped, background ref, character ref, optional secondary angle]
    - Scene N>1 (no own image): [Approved Master Image, Background ref, Character primary ref, Previous Approved Scene Image]
    """
    refs: list[str] = []
    summary: list[str] = []
    seen_media_ids: set[str] = set()

    def _append_media(media_id: Optional[str], label: str) -> None:
        if not media_id or media_id in seen_media_ids:
            return
        asset = db.get(MediaAsset, media_id)
        if not asset:
            return
        seen_media_ids.add(media_id)
        refs.append(storage.prepare_reference_for_flow2api(asset))
        summary.append(f"{label}:{asset.id}")

    char_id = scene.character_id or project.default_character_id
    conv_char_ids = [
        str(cid).strip()
        for cid in ((project.timeline_config_json or {}).get("conversation_character_ids") or [])
        if str(cid).strip()
    ][:3]

    # When the scene already has its own image, it is the exact composition the user
    # approved. Put it FIRST (image 1) so regenerating keeps that scene instead of
    # re-staging from the master / previous scene.
    own_image = get_active_scene_image_asset(db, scene.id)
    if own_image:
        _append_media(own_image.media_asset_id, f"current_scene_{scene.scene_index:02d}")

    if not scene.is_master_scene and scene.scene_index > 1:
        master_asset = validate_master_gate_for_scene(db, project, scene)
        if master_asset:
            _append_media(master_asset.media_asset_id, "master_image")

    # The chosen background reference is the exact set for this scene: always send it
    # before the portrait anchors so the model rebuilds this room instead of the
    # master's original room or the portrait's plain backdrop.
    background_media, background_label = _scene_background_media(db, project, scene)
    if background_media:
        _append_media(background_media.id, background_label)

    if len(conv_char_ids) >= 2:
        for idx, cid in enumerate(conv_char_ids, start=1):
            c = db.get(Character, cid)
            if c and c.primary_image_asset_id:
                _append_media(c.primary_image_asset_id, f"conversation_char_{idx}")
    elif char_id:
        character = db.get(Character, char_id)
        if character and character.primary_image_asset_id:
            _append_media(character.primary_image_asset_id, "character_primary")
        if scene.is_master_scene or scene.scene_index == 1:
            extra_ref = db.scalars(
                select(CharacterReference)
                .where(
                    CharacterReference.character_id == char_id,
                    CharacterReference.is_primary.is_(False),
                )
                .order_by(CharacterReference.sort_order.asc())
            ).first()
            if extra_ref:
                _append_media(extra_ref.media_asset_id, f"character_{extra_ref.angle_label}")

    if not scene.is_master_scene and scene.scene_index > 1:
        prev_scene = db.scalars(
            select(Scene)
            .where(
                Scene.script_id == scene.script_id,
                Scene.scene_index < scene.scene_index,
                Scene.approval_status == "approved",
            )
            .order_by(Scene.scene_index.desc())
        ).first()
        if prev_scene:
            prev_img = get_active_scene_image_asset(db, prev_scene.id)
            if prev_img and prev_img.media_asset_id not in seen_media_ids:
                # Cap references to 4 for Flow2API reliability
                if len(refs) < 4:
                    _append_media(prev_img.media_asset_id, f"prev_scene_{prev_scene.scene_index:02d}")

    return refs[:4], summary


def evaluate_image_continuity(
    media_asset: MediaAsset, project: Project
) -> tuple[str, str]:
    """Verify aspect ratio and resolution against project settings."""
    if not media_asset.width or not media_asset.height:
        return "warning", "Could not inspect generated image dimensions."
    expected = EXPECTED_RATIOS.get(project.aspect_ratio)
    if not expected:
        return "ok", f"Resolution {media_asset.width}x{media_asset.height} verified."
    actual = media_asset.width / float(media_asset.height)
    rel_diff = abs(actual - expected) / expected
    if rel_diff > 0.08:
        return (
            "warning",
            f"Aspect ratio mismatch: expected {project.aspect_ratio} ({expected:.2f}), "
            f"received {media_asset.width}x{media_asset.height} ({actual:.2f}).",
        )
    return "ok", f"Dimensions {media_asset.width}x{media_asset.height} match {project.aspect_ratio}."


def approve_scene_image(db: Session, scene: Scene) -> list[str]:
    """
    Approve scene image. If Master Scene (Scene 01) is approved after downstream scenes
    already exist, flag downstream scenes as 'needs_review' without force-deleting them.
    """
    scene.approval_status = "approved"
    if scene.status in ("image_ready", "draft", "failed"):
        scene.status = "approved"

    flagged_ids: list[str] = []
    if scene.is_master_scene or scene.scene_index == 1:
        downstream = db.scalars(
            select(Scene).where(
                Scene.script_id == scene.script_id,
                Scene.scene_index > scene.scene_index,
            )
        ).all()
        for ds in downstream:
            existing_img = get_active_scene_image_asset(db, ds.id)
            if existing_img:
                ds.continuity_status = "needs_review"
                ds.continuity_notes = (
                    "Master Image updated/approved; review continuity or regenerate this scene if desired."
                )
                flagged_ids.append(ds.id)
    db.flush()
    return flagged_ids


def activate_scene_asset_version(db: Session, scene_id: str, scene_asset_id: str) -> SceneAsset:
    """Rollback or switch active asset version while keeping version history intact."""
    target = db.get(SceneAsset, scene_asset_id)
    if not target or target.scene_id != scene_id:
        raise ValueError("SceneAsset not found for this scene")

    siblings = db.scalars(
        select(SceneAsset).where(
            SceneAsset.scene_id == scene_id,
            SceneAsset.asset_role == target.asset_role,
        )
    ).all()
    for sib in siblings:
        sib.is_active = sib.id == target.id
    db.flush()
    return target
