"""Duplicate a project (settings + scripts + scenes + prompts + media) under a new name.

The clone is a full copy so the user can tweak copy/story without re-generating the
expensive part: every scene keeps its active image, continuity frame, video clip and
external TTS audio, and every prompt keeps its 8-layer content. Generation jobs,
renders and batch memberships are deliberately NOT copied (they are run history).
"""

from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.entities import (
    Project,
    Scene,
    SceneAsset,
    ScenePrompt,
    Script,
)

logger = logging.getLogger(__name__)

#: Project columns copied verbatim; identity, ownership and status are handled separately.
_PROJECT_FIELDS = (
    "topic_category",
    "topic",
    "goal_description",
    "language",
    "target_duration_seconds",
    "aspect_ratio",
    "export_quality",
    "visual_style",
    "default_character_id",
    "default_background_id",
    "image_model",
    "video_model",
    "voice_mode",
    "script_mode",
    "video_count",
    "global_rules",
    "character_schedule_json",
    "timeline_config_json",
    "auto_approve_master",
    "image_enhance_enabled",
)

#: Scene columns copied verbatim (ids and foreign keys are re-mapped).
_SCENE_FIELDS = (
    "scene_index",
    "title",
    "start_time_sec",
    "end_time_sec",
    "planned_duration_sec",
    "actual_duration_sec",
    "trim_start_sec",
    "trim_end_sec",
    "character_id",
    "background_id",
    "dialogue",
    "caption_text",
    "estimated_speech_sec",
    "speech_warning",
    "character_action",
    "camera_motion",
    "transition_type",
    "is_locked",
    "is_master_scene",
    "approval_status",
    "continuity_status",
    "continuity_notes",
    "status",
)

_SCRIPT_FIELDS = (
    "version",
    "is_active",
    "title",
    "objective",
    "opening_hook",
    "narration_summary",
    "total_estimated_seconds",
    "llm_provider_used",
    "raw_payload_json",
    "status",
)

_PROMPT_FIELDS = (
    "prompt_type",
    "version",
    "is_active",
    "layers_json",
    "locked_layers_json",
    "compiled_prompt",
    "is_manual_override",
    "status",
)

_ASSET_FIELDS = (
    "asset_role",
    "version",
    "is_active",
    "flow_media_id",
    "continuity_metadata_json",
    "status",
)


def _copy_json(value):
    """JSON columns are mutable dicts/lists; deep-copy so edits don't leak between rows."""
    import copy

    if value is None:
        return None
    return copy.deepcopy(value)


def clone_project(
    db: Session,
    *,
    source: Project,
    owner_id: str,
    new_name: Optional[str] = None,
) -> Project:
    """Deep-copy ``source`` into a new project owned by ``owner_id`` and return it."""
    clone = Project(
        owner_id=owner_id,
        name=(new_name or f"{source.name} (Bản sao)").strip()[:255],
        status="draft",
    )
    for field in _PROJECT_FIELDS:
        setattr(clone, field, _copy_json(getattr(source, field)))
    db.add(clone)
    db.flush()

    # Media assets stay owned by the source project id: SceneAsset rows reference them by
    # media_asset_id and resolving a scene URL only needs the id, so the clone shares the
    # same files instead of duplicating bytes (or stealing them from the source project).

    scripts = db.scalars(
        select(Script).where(Script.project_id == source.id).order_by(Script.version.asc())
    ).all()
    for script in scripts:
        cloned_script = Script(
            project_id=clone.id,
            batch_item_id=None,
        )
        for field in _SCRIPT_FIELDS:
            setattr(cloned_script, field, _copy_json(getattr(script, field)))
        db.add(cloned_script)
        db.flush()

        scenes = db.scalars(
            select(Scene)
            .where(Scene.script_id == script.id)
            .order_by(Scene.scene_index.asc())
        ).all()
        for scene in scenes:
            cloned_scene = Scene(project_id=clone.id, script_id=cloned_script.id)
            for field in _SCENE_FIELDS:
                setattr(cloned_scene, field, _copy_json(getattr(scene, field)))
            db.add(cloned_scene)
            db.flush()

            prompts = db.scalars(select(ScenePrompt).where(ScenePrompt.scene_id == scene.id)).all()
            for prompt in prompts:
                cloned_prompt = ScenePrompt(scene_id=cloned_scene.id)
                for field in _PROMPT_FIELDS:
                    setattr(cloned_prompt, field, _copy_json(getattr(prompt, field)))
                db.add(cloned_prompt)

            assets = db.scalars(select(SceneAsset).where(SceneAsset.scene_id == scene.id)).all()
            for asset in assets:
                cloned_asset = SceneAsset(
                    scene_id=cloned_scene.id,
                    media_asset_id=asset.media_asset_id,
                    generation_job_id=None,
                )
                for field in _ASSET_FIELDS:
                    setattr(cloned_asset, field, _copy_json(getattr(asset, field)))
                db.add(cloned_asset)
            db.flush()

    db.flush()
    logger.info(
        "Cloned project %s -> %s (%d scripts)",
        source.id,
        clone.id,
        len(scripts),
    )
    return clone
