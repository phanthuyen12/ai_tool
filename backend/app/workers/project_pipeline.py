import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

import dramatiq
from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.events import publish_job_event
from app.models.entities import GenerationJob, MediaAsset, Project, Render, Scene, Script
from app.services.flow2api.model_fallback import plan_model_candidates
from app.services.generation.continuity import approve_scene_image, get_active_scene_image_asset, get_active_scene_video_asset
from app.services.provider_config import get_effective_runtime_config
from app.services.video_editor.composer import aspect_ratio_matches
from app.workers.tasks import (
    run_project_render_job,
    run_scene_image_enhance_job,
    run_scene_image_job,
    run_scene_video_job,
)

logger = logging.getLogger(__name__)

_CANCELLED = "Cancelled by user"


def _set_parent_progress(job_id: str, progress: int, message: str) -> bool:
    with SessionLocal() as db:
        job = db.get(GenerationJob, job_id)
        if not job or job.status == "cancelled":
            return False
        job.status = "running"
        job.progress_percent = progress
        job.status_message = message
        job.heartbeat_at = datetime.now(timezone.utc)
        db.commit()
        publish_job_event(job_id, "progress", {"status": "running", "progress_percent": progress, "status_message": message})
        return True


def _new_child_job(project: Project, scene: Scene | None, job_type: str, model: str, render: Render | None = None) -> str:
    with SessionLocal() as db:
        row = GenerationJob(
            owner_id=project.owner_id,
            project_id=project.id,
            scene_id=scene.id if scene else None,
            render_id=render.id if render else None,
            job_type=job_type,
            provider_model=model,
            status="queued",
            progress_percent=0,
            status_message=f"Automatic production: {job_type}",
            max_attempts=3 if job_type != "project_render" else 1,
            idempotency_key=f"auto:{project.id}:{scene.id if scene else render.id}:{uuid.uuid4().hex[:10]}",
        )
        db.add(row)
        db.commit()
        return row.id


def _parent_cancelled(parent_job_id: str | None) -> bool:
    if not parent_job_id:
        return False
    with SessionLocal() as db:
        parent = db.get(GenerationJob, parent_job_id)
        return bool(parent and parent.status == "cancelled")


def _run_child(job_id: str, actor, parent_job_id: str | None = None) -> None:
    def _abort_if_parent_cancelled() -> bool:
        # The pipeline uses the parent job as its cancellation flag while the child only
        # reacts to its own status: without this, a cancelled pipeline keeps producing.
        if not _parent_cancelled(parent_job_id):
            return False
        with SessionLocal() as db:
            child = db.get(GenerationJob, job_id)
            if child and child.status not in ("completed", "cancelled"):
                child.status = "cancelled"
                child.error_code = "PARENT_CANCELLED"
                child.error_message = "Cancelled with automatic production"
                child.status_message = "Cancelled with parent job"
                child.completed_at = datetime.now(timezone.utc)
                db.commit()
                publish_job_event(job_id, "cancelled", {"status": "cancelled", "status_message": child.status_message})
        return True

    if _abort_if_parent_cancelled():
        raise RuntimeError(_CANCELLED)
    actor.fn(job_id)
    if _abort_if_parent_cancelled():
        raise RuntimeError(_CANCELLED)
    with SessionLocal() as db:
        child = db.get(GenerationJob, job_id)
        if not child or child.status != "completed":
            state = child.status if child else "missing"
            error = child.error_message if child else "Job record disappeared"
            raise RuntimeError(f"{child.job_type if child else 'Generation'} {state}: {error or child.status_message if child else error}")


@dramatiq.actor(max_retries=0, time_limit=7_200_000)
def run_project_auto_production(parent_job_id: str) -> None:
    """Generate missing scene images/videos in continuity order, then compose one MP4."""
    with SessionLocal() as db:
        parent = db.get(GenerationJob, parent_job_id)
        if not parent or parent.status == "cancelled":
            return
        project = db.get(Project, parent.project_id)
        if not project:
            parent.status = "failed"
            parent.error_message = "Project not found"
            db.commit()
            return
        script = db.scalars(
            select(Script).where(Script.project_id == project.id, Script.is_active.is_(True)).order_by(Script.version.desc())
        ).first()
        if not script:
            parent.status = "failed"
            parent.error_message = "Generate a script before starting automatic production."
            parent.status_message = parent.error_message
            db.commit()
            return
        scene_ids = [s.id for s in db.scalars(select(Scene).where(Scene.script_id == script.id).order_by(Scene.scene_index)).all()]

    try:
        if not scene_ids:
            raise RuntimeError("The active script has no scenes.")

        # Scene-by-scene chain: image -> video -> last-frame continuity image, then the
        # next scene. Scene N's image must NOT be generated before Scene N-1's video
        # exists, because both its opening frame and its image references come from the
        # previous clip's actual final frame. Rendering every image up front would anchor
        # scene N on a still the previous video never ends on (visible jump cut).
        total_steps = max(1, len(scene_ids))
        with SessionLocal() as db:
            runtime = get_effective_runtime_config(db, owner_id=project.owner_id)
        runtime_image_fallbacks = runtime.flow2api_image_fallback_models
        runtime_image_models = runtime.flow2api_cached_models
        for idx, scene_id in enumerate(scene_ids):
            base_progress = int(idx / total_steps * 86)

            if not _set_parent_progress(parent_job_id, 5 + base_progress, f"Scene {idx + 1}/{len(scene_ids)}: preparing reference image"):
                return
            with SessionLocal() as db:
                scene = db.get(Scene, scene_id)
                project = db.get(Project, scene.project_id)
                image_asset = get_active_scene_image_asset(db, scene.id)
                media = db.get(MediaAsset, image_asset.media_asset_id) if image_asset else None
                # Scene 1 needs its own Master Image. Every later scene starts from the
                # previous clip's final frame, so no image API call is made for it: only
                # an existing, unapproved image is refreshed (ratio fix / manual request).
                needs_image = scene.approval_status != "approved" and (
                    (scene.scene_index == 1 and image_asset is None)
                    or (
                        image_asset is not None
                        and project.aspect_ratio != "1:1"
                        and not aspect_ratio_matches(media.width if media else None, media.height if media else None, project.aspect_ratio)
                    )
                )
            if needs_image:
                image_candidates = [project.image_model, *plan_model_candidates(
                    kind="image",
                    primary_model=project.image_model,
                    aspect_ratio=project.aspect_ratio,
                    configured_fallbacks=runtime_image_fallbacks,
                    live_models=runtime_image_models,
                    limit=3,
                )]
                last_image_error: Optional[str] = None
                for image_model in image_candidates:
                    with SessionLocal() as db:
                        scene = db.get(Scene, scene_id)
                        proj = db.get(Project, scene.project_id)
                        if proj.image_model != image_model:
                            # Switch to a model that produces the correct aspect ratio.
                            proj.image_model = image_model
                            db.commit()
                    child_id = _new_child_job(project, scene, "scene_image", image_model)
                    try:
                        _run_child(child_id, run_scene_image_job, parent_job_id)
                    except RuntimeError as exc:
                        if str(exc) == _CANCELLED:
                            raise
                        last_image_error = str(exc)
                        with SessionLocal() as db:
                            scene = db.get(Scene, scene_id)
                            if scene and scene.status == "failed":
                                # The child job leaves the scene "failed"; restore a retryable
                                # state so the next model attempt (or "Sinh ảnh") can run.
                                scene.status = "draft"
                                db.commit()
                        continue
                    with SessionLocal() as db:
                        scene = db.get(Scene, scene_id)
                        project = db.get(Project, scene.project_id)
                        image_asset = get_active_scene_image_asset(db, scene.id)
                        media = db.get(MediaAsset, image_asset.media_asset_id) if image_asset else None
                        if not image_asset:
                            last_image_error = f"Scene {scene.scene_index} has no image after image generation."
                            continue
                        if project.aspect_ratio != "1:1" and not aspect_ratio_matches(
                            media.width if media else None, media.height if media else None, project.aspect_ratio
                        ):
                            last_image_error = (
                                f"Scene {scene.scene_index} image aspect does not match project ratio "
                                f"{project.aspect_ratio}; selected image model={project.image_model}."
                            )
                            continue
                        approve_scene_image(db, scene)
                        db.commit()
                    last_image_error = None
                    break
                if last_image_error:
                    raise RuntimeError(last_image_error)

            # Automatic production owns the whole chain, so an existing reference image
            # (e.g. a continuity image generated earlier, or one left awaiting manual
            # approval) must not block the video step with SCENE_NOT_APPROVED. Approve it
            # here instead of failing the pipeline.
            with SessionLocal() as db:
                scene = db.get(Scene, scene_id)
                image_asset = get_active_scene_image_asset(db, scene.id) if scene else None
                if scene and image_asset and scene.approval_status != "approved":
                    approve_scene_image(db, scene)
                    db.commit()

            with SessionLocal() as db:
                scene = db.get(Scene, scene_id)
                project = db.get(Project, scene.project_id)
                has_own_image = get_active_scene_image_asset(db, scene.id) is not None
            if not _set_parent_progress(parent_job_id, 5 + base_progress + int(0.2 * 86 / total_steps), f"Scene {idx + 1}/{len(scene_ids)}: restoring opening frame"):
                return
            if project.image_enhance_enabled and has_own_image:
                # The opening still is usually the previous clip's last frame, cropped and
                # darkened by re-encoding. Re-render it at full quality (same composition)
                # before the video model animates it. Non-fatal: keep the original on failure.
                enhance_job_id = _new_child_job(project, scene, "scene_image_enhance", project.image_model)
                try:
                    _run_child(enhance_job_id, run_scene_image_enhance_job, parent_job_id)
                except RuntimeError as exc:
                    if str(exc) == _CANCELLED:
                        raise
                    logger.warning(
                        "Image restore failed for scene %s (%s); using the original frame",
                        scene_id,
                        exc,
                    )
                    with SessionLocal() as db:
                        scene = db.get(Scene, scene_id)
                        if scene and scene.status == "failed":
                            scene.status = "draft"
                            db.commit()

            if not _set_parent_progress(parent_job_id, 5 + base_progress + int(0.5 * 86 / total_steps), f"Scene {idx + 1}/{len(scene_ids)}: generating video"):
                return
            with SessionLocal() as db:
                scene = db.get(Scene, scene_id)
                project = db.get(Project, scene.project_id)
                video_asset = get_active_scene_video_asset(db, scene.id)
                media = db.get(MediaAsset, video_asset.media_asset_id) if video_asset else None
                needs_video = video_asset is None or not aspect_ratio_matches(media.width if media else None, media.height if media else None, project.aspect_ratio)
            if needs_video:
                child_id = _new_child_job(project, scene, "scene_video", project.video_model)
                _run_child(child_id, run_scene_video_job, parent_job_id)
                with SessionLocal() as db:
                    scene = db.get(Scene, scene_id)
                    project = db.get(Project, scene.project_id)
                    video_asset = get_active_scene_video_asset(db, scene.id)
                    media = db.get(MediaAsset, video_asset.media_asset_id) if video_asset else None
                    if project.aspect_ratio != "1:1" and not aspect_ratio_matches(media.width if media else None, media.height if media else None, project.aspect_ratio):
                        raise RuntimeError(f"Scene {scene.scene_index} video aspect does not match project ratio {project.aspect_ratio}; selected video model={project.video_model}.")

        if not _set_parent_progress(parent_job_id, 88, "Composing the finished MP4 with FFmpeg"):
            return
        with SessionLocal() as db:
            project = db.get(Project, project.id)
            script = db.get(Script, script.id)
            version = (db.scalar(select(Render.version).where(Render.project_id == project.id).order_by(Render.version.desc()).limit(1)) or 0) + 1
            render = Render(
                owner_id=project.owner_id,
                project_id=project.id,
                version=version,
                status="queued",
                render_config_json={**(project.timeline_config_json or {}), "script_id": script.id},
            )
            db.add(render)
            db.commit()
            db.refresh(render)
            render_job_id = _new_child_job(project, None, "project_render", "ffmpeg", render)
        _run_child(render_job_id, run_project_render_job, parent_job_id)

        with SessionLocal() as db:
            parent = db.get(GenerationJob, parent_job_id)
            if parent and parent.status != "cancelled":
                parent.status = "completed"
                parent.progress_percent = 100
                parent.status_message = "Automatic production and FFmpeg render completed"
                parent.completed_at = datetime.now(timezone.utc)
                db.commit()
                publish_job_event(parent_job_id, "completed", {"status": "completed", "progress_percent": 100, "status_message": parent.status_message})
    except Exception as exc:
        if str(exc) == _CANCELLED:
            logger.info("Automatic production stopped for cancelled parent job %s", parent_job_id)
            return
        logger.exception("Automatic production failed for parent job %s", parent_job_id)
        with SessionLocal() as db:
            parent = db.get(GenerationJob, parent_job_id)
            if parent and parent.status != "cancelled":
                parent.status = "failed"
                parent.error_code = "AUTO_PRODUCTION_FAILED"
                parent.error_message = str(exc)
                parent.status_message = str(exc)[:480]
                parent.completed_at = datetime.now(timezone.utc)
                db.commit()
                publish_job_event(parent_job_id, "failed", {"status": "failed", "error_code": parent.error_code, "error_message": parent.error_message, "status_message": parent.status_message})
