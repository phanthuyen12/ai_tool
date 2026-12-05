import contextlib
import logging
import socket
import time
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

import dramatiq
import redis
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.events import publish_job_event
from app.models.entities import (
    Background,
    Batch,
    BatchItem,
    Character,
    CharacterRule,
    GenerationAttempt,
    GenerationJob,
    MediaAsset,
    Project,
    Render,
    Scene,
    SceneAsset,
    ScenePrompt,
)
from app.services.flow2api.client import Flow2APIClient
from app.services.flow2api.model_fallback import plan_model_candidates
from app.services.flow2api.parser import Flow2APIUpstreamError, classify_flow2api_error
from app.services.generation.continuity import (
    ContinuityGateError,
    assemble_video_continuity_references,
    activate_scene_asset_version,
    assemble_continuity_references,
    assemble_image_enhance_references,
    ensure_character_identity_reference,
    evaluate_image_continuity,
    get_active_scene_image_asset,
    get_active_scene_video_asset,
    get_master_scene,
    get_previous_scene_last_frame,
)
from app.services.generation.lighting import (
    apply_lighting_correction,
    compute_correction,
    match_still_to_master,
    measure_clip_lighting,
    measure_lighting,
)
from app.services.media_storage.base import TempWorkspaceManager, cleanup_stale_temp_dirs, get_disk_status
from app.services.media_storage.manager import MediaStorageService
from app.services.prompt_builder.builder import (
    VIDEO_PROP_CONTINUITY,
    adjust_video_prompt_for_audio_filter_retry,
    build_image_prompt_layers,
    build_video_prompt_layers,
    camera_style_direction,
    is_empty_opening,
)
from app.services.provider_config import get_effective_runtime_config
from app.services.video_editor.composer import (
    COLOR_EXTRA_GAIN,
    COLOR_STRENGTH,
    TimelineClipInput,
    aspect_ratio_matches,
    compose_timeline_video,
)
from app.workers.broker import redis_broker  # noqa: F401  Ensure broker configured

logger = logging.getLogger(__name__)
WORKER_NODE_ID = f"{socket.gethostname()}"


def _master_reference_path(
    db: Session, storage: MediaStorageService, project: Project, scene: Scene, tmp_dir: Path
) -> Optional[Path]:
    """Local copy of the approved Scene 1 Master image (lighting anchor for all scenes)."""
    master_scene = get_master_scene(db, project.id, scene.script_id)
    if not master_scene:
        return None
    master_asset_rel = get_active_scene_image_asset(db, master_scene.id)
    if not master_asset_rel:
        return None
    media = db.get(MediaAsset, master_asset_rel.media_asset_id)
    if not media:
        return None
    try:
        return storage.copy_asset_to_path(media, tmp_dir / "master_lighting_ref.img")
    except Exception as exc:  # pragma: no cover - optional anchor
        logger.warning("Could not load Master lighting reference %s: %s", media.id, exc)
        return None


def claim_job_atomically(db: Session, job_id: str, worker_id: str = WORKER_NODE_ID) -> Optional[GenerationJob]:
    """
    Spec XI & XVII #15: Atomically claim a queued job (or stale interrupted job after restart).
    Already completed/cancelled jobs are NEVER re-executed.
    """
    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(minutes=20)
    stmt = (
        update(GenerationJob)
        .where(
            GenerationJob.id == job_id,
            (GenerationJob.status == "queued")
            | ((GenerationJob.status == "running") & (GenerationJob.heartbeat_at < stale_cutoff)),
        )
        .values(
            status="running",
            worker_id=worker_id,
            started_at=now,
            heartbeat_at=now,
            progress_percent=5,
            status_message="Worker claimed job",
        )
        .returning(GenerationJob.id)
    )
    claimed_id = db.execute(stmt).scalar_one_or_none()
    db.commit()
    if not claimed_id:
        return None
    return db.get(GenerationJob, claimed_id)


@contextlib.contextmanager
def distributed_concurrency_slot(
    kind: str, max_slots: int, delay_seconds: int
) -> Iterator[None]:
    """Redis slot limiter preventing concurrent overload against upstream Flow2API."""
    settings = get_settings()
    r = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    acquired_key: Optional[str] = None
    ttl = 1000 if kind == "video" else 240
    deadline = time.time() + 1800
    try:
        while time.time() < deadline:
            for slot in range(max(1, max_slots)):
                candidate = f"flow_slot:{kind}:{slot}"
                if r.set(candidate, WORKER_NODE_ID, nx=True, ex=ttl):
                    acquired_key = candidate
                    break
            if acquired_key:
                break
            time.sleep(1.5)
        yield
        if delay_seconds > 0:
            time.sleep(delay_seconds)
    finally:
        if acquired_key:
            try:
                r.delete(acquired_key)
            except Exception:
                pass
        r.close()


def _recalculate_script_timings(db: Session, script_id: str) -> None:
    scenes = db.scalars(
        select(Scene).where(Scene.script_id == script_id).order_by(Scene.scene_index.asc())
    ).all()
    cursor = 0.0
    for sc in scenes:
        dur = sc.actual_duration_sec or sc.planned_duration_sec
        if sc.trim_end_sec and sc.trim_end_sec > sc.trim_start_sec:
            dur = min(dur, sc.trim_end_sec - sc.trim_start_sec)
        sc.start_time_sec = round(cursor, 2)
        sc.end_time_sec = round(cursor + dur, 2)
        cursor += dur


def _resolve_scene_prompt_text(
    db: Session, project: Project, scene: Scene, prompt_type: str
) -> str:
    active = db.scalars(
        select(ScenePrompt).where(
            ScenePrompt.scene_id == scene.id,
            ScenePrompt.prompt_type == prompt_type,
            ScenePrompt.is_active.is_(True),
        )
    ).first()
    if active and active.compiled_prompt.strip():
        prompt = active.compiled_prompt
        if prompt_type == "video" and "veo" in (project.video_model or "").lower() and "r2v" in (project.video_model or "").lower() and "Veo R2V reference hierarchy" not in prompt:
            prompt += (
                "\n\nVeo R2V reference hierarchy: image 1 is this scene's exact opening composition. "
                "Use the remaining images only to preserve the same presenter's face, age, clothing, and the same set. "
                "Do not merge, collage, or switch between reference scenes; keep one continuous shot and the same camera side. "
                "Speak only this scene's quoted dialogue exactly once. Do not replay, repeat, recap, or add any previous-scene dialogue."
            )
        return prompt

    char = db.get(Character, scene.character_id or project.default_character_id) if (
        scene.character_id or project.default_character_id
    ) else None
    rule = (
        db.scalars(select(CharacterRule).where(CharacterRule.character_id == char.id)).first()
        if char
        else None
    )
    bg = db.get(Background, scene.background_id or project.default_background_id) if (
        scene.background_id or project.default_background_id
    ) else None

    if prompt_type == "image":
        layers, compiled = build_image_prompt_layers(
            scene=scene,
            project=project,
            character=char,
            char_rule=rule,
            background=bg,
            is_master_scene=scene.is_master_scene or scene.scene_index == 1,
        )
    else:
        layers, compiled = build_video_prompt_layers(
            scene=scene,
            project=project,
            character=char,
            char_rule=rule,
            background=bg,
        )

    prompt_row = ScenePrompt(
        scene_id=scene.id,
        prompt_type=prompt_type,
        version=1,
        is_active=True,
        layers_json=layers,
        locked_layers_json=[],
        compiled_prompt=compiled,
    )
    db.add(prompt_row)
    db.flush()
    return compiled


def _fail_job(
    db: Session,
    job: GenerationJob,
    scene: Optional[Scene],
    error_code: str,
    message: str,
    scene_fail_status: str = "failed",
) -> None:
    now = datetime.now(timezone.utc)
    job.status = "failed"
    job.error_code = error_code
    job.error_message = message
    job.status_message = message[:480]
    job.completed_at = now
    if scene:
        scene.status = scene_fail_status
    db.commit()
    publish_job_event(
        job.id,
        "failed",
        {
            "status": "failed",
            "progress_percent": job.progress_percent,
            "error_code": error_code,
            "error_message": message,
            "status_message": job.status_message,
        },
    )


def _sync_batch_progress(db: Session, batch_item_id: Optional[str], ok: bool, error_msg: Optional[str] = None) -> None:
    if not batch_item_id:
        return
    item = db.get(BatchItem, batch_item_id)
    if not item:
        return
    batch = db.get(Batch, item.batch_id)
    if not batch:
        return
    if ok:
        item.status = "completed"
        item.error_message = None
    else:
        item.status = "failed"
        item.error_message = error_msg
    items = db.scalars(select(BatchItem).where(BatchItem.batch_id == batch.id)).all()
    batch.completed_videos = sum(1 for x in items if x.status == "completed")
    batch.failed_videos = sum(1 for x in items if x.status == "failed")
    if batch.completed_videos + batch.failed_videos >= batch.total_videos:
        batch.status = "completed" if batch.failed_videos == 0 else (
            "partially_failed" if batch.completed_videos > 0 else "failed"
        )
    db.flush()


@dramatiq.actor(max_retries=0, time_limit=300_000)
def run_scene_image_job(job_id: str) -> None:
    """Execute Flow2API image generation with Continuity Engine and persistent storage download."""
    cleanup_stale_temp_dirs()
    db = SessionLocal()
    try:
        job = claim_job_atomically(db, job_id)
        if not job:
            return
        scene = db.get(Scene, job.scene_id) if job.scene_id else None
        project = db.get(Project, job.project_id)
        if not scene or not project:
            _fail_job(db, job, scene, "NOT_FOUND", "Project or Scene no longer exists")
            return

        scene.status = "image_generating"
        project.status = "image_generating"
        db.commit()

        runtime = get_effective_runtime_config(db, owner_id=project.owner_id)
        storage = MediaStorageService(runtime)

        try:
            references, ref_summary = assemble_continuity_references(
                db, project=project, scene=scene, storage=storage
            )
        except ContinuityGateError as exc:
            _fail_job(db, job, scene, "CONTINUITY_GATE", str(exc), scene_fail_status="draft")
            return

        prompt_text = _resolve_scene_prompt_text(db, project, scene, "image")
        if any(label.startswith("current_scene_") for label in ref_summary):
            # Regenerating an existing scene image: image 1 IS this scene's current approved
            # image. Lock its composition so the model refines the same shot instead of
            # re-staging from the master/previous frame (source of mismatched renders).
            prompt_text = (
                f"{prompt_text.rstrip()}\n\n"
                "SCENE IMAGE LOCK: image 1 is this scene's current image and defines the composition. "
                "Keep the same framing, camera angle, room, furniture and object positions, and lighting as image 1, "
                "and keep the same person and clothing. Apply the scene description above (subject, pose, expression, "
                "action) and any requested fixes - the scene description wins over image 1 for the pose and action, "
                "so do not freeze image 1's pose if the scene asks for a different one. The other reference images "
                "(background, master, character portrait) are identity / environment / color anchors only - take the "
                "room from the background/master reference and the person from the character reference, but do NOT "
                "copy any reference's layout or pose, do NOT merge or overlay images, and do NOT place the scene "
                "inside the reference portrait."
            )
        model = job.provider_model or project.image_model
        client = Flow2APIClient(
            base_url=runtime.flow2api_base_url,
            api_key=runtime.flow2api_api_key,
            image_timeout=runtime.flow2api_image_timeout,
            video_timeout=runtime.flow2api_video_timeout,
        )

        publish_job_event(
            job.id,
            "running",
            {"status": "running", "progress_percent": 15, "status_message": f"Calling {model}..."},
        )

        last_err: Optional[Flow2APIUpstreamError] = None
        result_url: Optional[str] = None
        raw_content = ""

        # Ordered models: primary first, then fallbacks for the same aspect ratio.
        primary_model = model
        model_candidates = plan_model_candidates(
            kind="image",
            primary_model=model,
            aspect_ratio=project.aspect_ratio,
            configured_fallbacks=runtime.flow2api_image_fallback_models,
            live_models=runtime.flow2api_cached_models,
        )
        model_queue = [model, *model_candidates]

        with distributed_concurrency_slot(
            "image", runtime.worker_image_concurrency, runtime.worker_request_delay_seconds
        ):
            max_loops = max(1, job.max_attempts)
            for model_index, active_model in enumerate(model_queue):
                if model_index > 0:
                    model = active_model
                    last_err = None
                    job.provider_model = model
                    job.status_message = f"Switching to fallback image model ({model})"
                    db.commit()
                    publish_job_event(
                        job.id,
                        "retrying",
                        {
                            "status": "running",
                            "progress_percent": 16,
                            "status_message": f"Retrying with fallback image model ({model})...",
                        },
                    )

                for attempt in range(1, max_loops + 1):
                    # Refresh cancellation check
                    db.refresh(job)
                    if job.status == "cancelled":
                        return
                    job.attempt_count = attempt
                    job.heartbeat_at = datetime.now(timezone.utc)
                    db.commit()

                    started_ms = int(time.monotonic() * 1000)
                    try:
                        def _on_prog(msg: str, pct: int) -> None:
                            publish_job_event(
                                job.id,
                                "progress",
                                {"status": "running", "progress_percent": pct, "status_message": msg},
                            )

                        res = client.generate_image(
                            model=model,
                            prompt=prompt_text,
                            references=references,
                            stream=True,
                            on_progress=_on_prog,
                        )
                        result_url = res["url"]
                        raw_content = res.get("raw_content", "")
                        duration_ms = int(time.monotonic() * 1000) - started_ms
                        db.add(
                            GenerationAttempt(
                                job_id=job.id,
                                attempt_number=attempt,
                                model_used=model,
                                prompt_sent=prompt_text,
                                reference_summary_json=ref_summary,
                                http_status=200,
                                response_excerpt=raw_content[:500],
                                duration_ms=duration_ms,
                                status="succeeded",
                            )
                        )
                        db.commit()
                        break
                    except Flow2APIUpstreamError as exc:
                        last_err = exc
                        duration_ms = int(time.monotonic() * 1000) - started_ms
                        decision = classify_flow2api_error(
                            status_code=exc.status_code, message=str(exc)
                        )
                        can_retry = decision.retryable and attempt <= decision.max_retries and attempt < max_loops
                        db.add(
                            GenerationAttempt(
                                job_id=job.id,
                                attempt_number=attempt,
                                model_used=model,
                                prompt_sent=prompt_text,
                                reference_summary_json=ref_summary,
                                http_status=exc.status_code,
                                upstream_error_code=decision.error_code,
                                error_message=decision.user_message,
                                response_excerpt=exc.response_excerpt[:500],
                                duration_ms=duration_ms,
                                status="retried" if can_retry else "failed",
                            )
                        )
                        db.commit()
                        if not can_retry:
                            break
                        wait_sec = decision.backoff_seconds * attempt
                        job.status_message = f"Retrying after {wait_sec}s ({decision.error_code})"
                        db.commit()
                        publish_job_event(
                            job.id,
                            "retrying",
                            {"status": "running", "progress_percent": 20, "status_message": job.status_message},
                        )
                        time.sleep(wait_sec)

                if result_url:
                    break

        if not result_url:
            msg = str(last_err) if last_err else "Image generation produced no URL"
            _fail_job(db, job, scene, "NO_OUTPUT", msg)
            return

        if model != primary_model:
            # Keep the model that actually worked for the next images/scenes.
            project.image_model = model
            db.commit()
        image_fallback_model_used = model if model != primary_model else None

        # Immediately download from temporary Flow2API /tmp URL into persistent storage
        publish_job_event(
            job.id,
            "progress",
            {"status": "running", "progress_percent": 92, "status_message": "Saving generated image to persistent storage"},
        )
        with TempWorkspaceManager(prefix="img") as tmp_dir:
            ext = "jpg" if ".jpg" in result_url.lower() or ".jpeg" in result_url.lower() else "png"
            tmp_file = tmp_dir / f"scene_{scene.scene_index:02d}.{ext}"
            client.download_temporary_asset(result_url, tmp_file, timeout=120.0)
            mime = "image/jpeg" if ext == "jpg" else "image/png"
            media_asset = storage.save_file(
                db,
                owner_id=project.owner_id,
                file_path=tmp_file,
                original_filename=f"{project.id}_scene_{scene.scene_index:02d}.{ext}",
                mime_type=mime,
                asset_kind="image",
                project_id=project.id,
                extra_metadata={"flow2api_source_url": result_url, "references": ref_summary},
            )

        role = "master_image" if (scene.is_master_scene or scene.scene_index == 1) else "continuity_image"
        prev_versions = db.scalars(
            select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role == role)
        ).all()
        next_ver = max((v.version for v in prev_versions), default=0) + 1
        for prev in prev_versions:
            prev.is_active = False

        scene_asset = SceneAsset(
            scene_id=scene.id,
            media_asset_id=media_asset.id,
            asset_role=role,
            version=next_ver,
            is_active=True,
            generation_job_id=job.id,
            continuity_metadata_json={"references_used": ref_summary},
        )
        db.add(scene_asset)
        db.flush()

        c_status, c_notes = evaluate_image_continuity(media_asset, project)
        scene.continuity_status = c_status
        scene.continuity_notes = c_notes
        if project.auto_approve_master or not (scene.is_master_scene or scene.scene_index == 1):
            scene.approval_status = "approved" if project.auto_approve_master else "awaiting_approval"
        else:
            scene.approval_status = "awaiting_approval"
        scene.status = "approved" if scene.approval_status == "approved" else "image_ready"

        job.status = "completed"
        job.progress_percent = 100
        job.status_message = "Image generated and stored"
        job.completed_at = datetime.now(timezone.utc)
        job.result_json = {
            "media_asset_id": media_asset.id,
            "scene_asset_id": scene_asset.id,
            "asset_url": storage.resolve_access_url(media_asset),
            "width": media_asset.width,
            "height": media_asset.height,
            **({"fallback_model_used": image_fallback_model_used} if image_fallback_model_used else {}),
        }
        db.commit()
        publish_job_event(
            job.id,
            "completed",
            {
                "status": "completed",
                "progress_percent": 100,
                "status_message": job.status_message,
                "result": job.result_json,
            },
        )
    except Exception as exc:
        logger.exception("Unhandled error in run_scene_image_job %s", job_id)
        try:
            job = db.get(GenerationJob, job_id)
            scene = db.get(Scene, job.scene_id) if job and job.scene_id else None
            if job:
                _fail_job(db, job, scene, "WORKER_EXCEPTION", str(exc))
        except Exception:
            pass
    finally:
        db.close()


def build_video_reference_anchors(
    db: Session,
    *,
    project: Project,
    scene: Scene,
    active_img: Optional[SceneAsset],
    scene_media: Optional[MediaAsset],
    previous_frame_media: Optional[MediaAsset],
) -> list[tuple[MediaAsset, str]]:
    """Ordered video references; image 1 is the previous clip's last frame for a seamless cut.

    Priority: previous clip's final frame -> scene's approved image -> master -> character.
    The character portrait is never placed ahead of the opening frame (which previously made
    clips animate the portrait instead of continuing the story).

    Scenes 2+ MUST open on the previous clip's exact last frame: when it is present the
    scene's own still (including any "enhanced" continuity image) is deliberately left
    out of the reference list, so the model animates the real cut point instead of a
    re-rendered approximation of it. Master / background / character anchors are kept.
    """
    has_previous_frame = previous_frame_media is not None
    base = (
        assemble_video_continuity_references(
            db, project=project, scene=scene, current_scene_image=active_img
        )
        if active_img is not None
        else []
    )
    opening: list[tuple[MediaAsset, str]] = []
    if has_previous_frame:
        opening = [(previous_frame_media, "previous_scene_last_frame")]
    elif active_img is not None and scene_media is not None:
        opening = [(scene_media, "scene_image")]
    opening_id = opening[0][0].id if opening else None
    if has_previous_frame:
        # Drop the scene's own still but keep every other anchor (master, background, char).
        excluded = {opening_id}
        if active_img is not None:
            excluded.add(active_img.media_asset_id)
        rest = [item for item in base if item[0].id not in excluded]
    else:
        rest = [item for item in base if item[0].id != opening_id]
    # Even when the scene has no own still (common for scenes 2+), the Master must stay in
    # the reference set: it is the approved lighting / colour anchor for the whole chain.
    if active_img is None:
        present = {m.id for m, _ in opening + rest}
        master_scene = get_master_scene(db, project.id, scene.script_id)
        if master_scene and master_scene.id != scene.id:
            master_rel = get_active_scene_image_asset(db, master_scene.id)
            if master_rel and master_rel.media_asset_id not in present:
                master_media = db.get(MediaAsset, master_rel.media_asset_id)
                if master_media is not None:
                    rest = rest + [(master_media, "approved_master_identity_reference")]
    # These modes animate one already-composed set. A raw background reference is
    # a competing layout (different desk, monitor or props), not a staging input.
    fixed_set = _uses_fixed_video_set(project)
    if fixed_set and opening:
        rest = [item for item in rest if item[1] != "background_reference"]
    anchors = opening + rest
    anchors = ensure_character_identity_reference(
        db, project=project, scene=scene, references=anchors
    )
    return anchors[:4]


def _uses_fixed_video_set(project: Project) -> bool:
    style = (project.timeline_config_json or {}).get("camera_style")
    return style == "front_fixed" or (
        style != "handheld_selfie" and "[DEEP_WORK_MODE]" in (project.global_rules or "")
    )


def _sample_clip_frames(video_path: Path, out_dir: Path, count: int = 12) -> list[Path]:
    """Extract ``count`` evenly spaced frames (time-ordered) for lighting analysis."""
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nk=1:nw=1", str(video_path)],
        capture_output=True, text=True, timeout=30,
    )
    try:
        duration = float(probe.stdout.strip() or 0.0)
    except ValueError:
        duration = 0.0
    frames: list[Path] = []
    if duration <= 0:
        return frames
    for i in range(count):
        t = max(0.0, duration - 0.1) * i / max(1, count - 1)
        dest = out_dir / f"sample_{i:03d}.png"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", str(video_path), "-frames:v", "1", str(dest)],
            capture_output=True, timeout=60,
        )
        if dest.exists():
            frames.append(dest)
    return frames


def _correct_clip_exposure_drift(
    video_path: Path,
    corrected_path: Path,
    master_path: Optional[Path],
    work_dir: Path,
) -> dict:
    """Detect and undo model-induced exposure drift inside one clip.

    Fixes the *second* source of the "later scenes get darker" bug: the video model
    itself darkens/brightens across a clip. We sample the background anchor against the
    approved Master; if the clip drifts we re-encode it with a smooth, segment-wise
    exposure correction. A clip that starts off-master is corrected from the
    first segment so an inherited exposure error does not propagate. Returns a
    metadata dict for logs/storage; writes nothing if the clip matches the master.
    """
    meta: dict = {"clip_exposure_checked": True}
    if master_path is None:
        meta["clip_exposure"] = "skipped: no master reference"
        return meta
    master_stats = measure_lighting(master_path)
    if master_stats is None or not master_stats.trusted:
        meta["clip_exposure"] = "skipped: master anchor not trusted"
        return meta
    frames = _sample_clip_frames(video_path, work_dir, count=12)
    drift = measure_clip_lighting(frames, master_stats.luma)
    meta["clip_exposure_master_luma"] = round(master_stats.luma, 4)
    if drift.start_luma is not None:
        meta["clip_exposure_start_luma"] = round(drift.start_luma, 4)
    if drift.end_luma is not None:
        meta["clip_exposure_end_luma"] = round(drift.end_luma, 4)
    meta["clip_exposure_reason"] = drift.reason
    if not drift.trusted or not drift.drifting or not drift.gains:
        meta["clip_exposure"] = "steady"
        return meta

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nk=1:nw=1", str(video_path)],
        capture_output=True, text=True, timeout=30,
    )
    try:
        duration = float(probe.stdout.strip() or 0.0)
    except ValueError:
        duration = 0.0
    if duration <= 0:
        meta["clip_exposure"] = "skipped: unknown duration"
        return meta

    gains = drift.gains
    n = len(gains)
    seg_dir = work_dir / "exposure_segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    seg_paths: list[Path] = []
    seg_durs: list[float] = []
    # One contiguous segment per two gain samples (gains are already smoothed).
    seg_count = max(1, (n - 1) // 2)
    for s in range(seg_count):
        i0 = s * (n - 1) // seg_count
        i1 = (s + 1) * (n - 1) // seg_count
        seg_gain = gains[(i0 + i1) // 2]
        start = duration * i0 / (n - 1)
        end = duration if s == seg_count - 1 else duration * i1 / (n - 1)
        seg_dur = max(0.05, end - start)
        seg_path = seg_dir / f"seg_{s:02d}.mp4"
        # eq=gamma: output ~ input^(1/gamma), so gamma>1 brightens. We ease the pull
        # towards the master (0.85) so a slightly nonlinear response does not overshoot.
        gamma = max(0.3, min(3.0, 1.0 + (max(seg_gain, 1e-3) - 1.0) * 0.85))
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
                "-ss", f"{start:.3f}", "-t", f"{seg_dur:.3f}", "-i", str(video_path),
                "-vf", f"eq=gamma={gamma:.4f},format=yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
                str(seg_path),
            ],
            capture_output=True, timeout=900, check=True,
        )
        seg_paths.append(seg_path)
        seg_durs.append(seg_dur)

    concat_file = seg_dir / "concat.txt"
    concat_file.write_text("\n".join(f"file '{p.name}'" for p in seg_paths), encoding="utf-8")
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-f", "concat", "-safe", "0", "-i", concat_file.name,
            "-c:v", "copy", "-c:a", "copy", "-movflags", "+faststart",
            str(corrected_path),
        ],
        cwd=str(seg_dir), capture_output=True, timeout=900, check=True,
    )
    meta["clip_exposure"] = "corrected"
    meta["clip_exposure_first_gain"] = round(gains[0], 4)
    meta["clip_exposure_last_gain"] = round(gains[-1], 4)
    return meta


@dramatiq.actor(max_retries=0, time_limit=1_200_000)
def run_scene_video_job(job_id: str) -> None:
    """Execute Flow2API Omni/Veo video generation with audio-filter recovery & ffprobe duration sync."""
    cleanup_stale_temp_dirs()
    db = SessionLocal()
    try:
        job = claim_job_atomically(db, job_id)
        if not job:
            return
        scene = db.get(Scene, job.scene_id) if job.scene_id else None
        project = db.get(Project, job.project_id)
        if not scene or not project:
            _fail_job(db, job, scene, "NOT_FOUND", "Project or Scene no longer exists")
            return

        active_img = get_active_scene_image_asset(db, scene.id)
        previous_frame, _ = get_previous_scene_last_frame(db, scene)
        if not active_img and not previous_frame:
            _fail_job(
                db,
                job,
                scene,
                "MISSING_SCENE_IMAGE",
                "This scene starts from the previous scene's final frame: generate the previous video first (or give this scene its own image).",
                scene_fail_status="draft",
            )
            return
        # Scenes 2+ open on the previous clip's final frame, so they are auto-approved
        # without a manual step. Only Scene 1 (Master) requires an explicit approval.
        is_master = scene.is_master_scene or scene.scene_index == 1
        needs_master_approval = (
            is_master
            and active_img
            and scene.approval_status != "approved"
            and not project.auto_approve_master
        )
        if needs_master_approval:
            _fail_job(
                db,
                job,
                scene,
                "SCENE_NOT_APPROVED",
                "Approve the Master Image before generating the first scene's video.",
                scene_fail_status="image_ready",
            )
            return
        if not is_master:
            # The previous clip's last frame is the authoritative opening image, so any
            # still of this scene is optional; mark it approved to unblock generation.
            scene.approval_status = "approved"
        elif not active_img and scene.approval_status != "approved":
            scene.approval_status = "approved"

        scene.status = "video_generating"
        project.status = "video_generating"
        db.commit()

        runtime = get_effective_runtime_config(db, owner_id=project.owner_id)
        storage = MediaStorageService(runtime)
        img_media = db.get(MediaAsset, active_img.media_asset_id if active_img else previous_frame.media_asset_id)
        if not img_media:
            _fail_job(db, job, scene, "MISSING_MEDIA", "Scene reference media asset missing")
            return

        model = job.provider_model or project.video_model
        # Reference priority (image 1 opens the clip):
        #   1. The previous clip's ACTUAL last frame (cut from its video) - this is what makes
        #      scene N continue seamlessly from scene N-1.
        #   2. The scene's own approved image (the composition/pose for this scene).
        #   3. Master image + character portrait as identity/environment/color anchors.
        # The previous frame must be FIRST (image 1), while the character portrait must NOT
        # jump ahead of it or of the scene image (that made clips animate the portrait).
        previous_frame_media = db.get(MediaAsset, previous_frame.media_asset_id) if previous_frame else None
        continuity_refs = build_video_reference_anchors(
            db,
            project=project,
            scene=scene,
            active_img=active_img,
            scene_media=img_media,
            previous_frame_media=previous_frame_media,
        )
        ref_payload = [storage.prepare_reference_for_flow2api(media) for media, _ in continuity_refs]
        ref_summary = [f"{label}:{media.id}" for media, label in continuity_refs]
        has_character_ref = any(
            label.startswith("character_") or label.startswith("conversation_char_")
            for _, label in continuity_refs
        )
        base_prompt = _resolve_scene_prompt_text(db, project, scene, "video")
        if previous_frame_media:
            # image 1 = the previous clip's last frame (cut from its video) so this clip
            # continues seamlessly. The scene's own still is intentionally NOT sent here:
            # the opening frame IS the reference and must stay pixel-consistent with it.
            # Master + character follow as identity / environment / color anchors.
            character_ref_clause = (
                "The supplied character reference image is the ONLY source for who the character is. "
                "Whenever the character is visible - including walking into frame or reappearing after being "
                "out of shot - render exactly that person from the character reference, never the person who "
                "happens to be in image 1 and never a new invented face. "
                if has_character_ref
                else ""
            )
            scene_clause = (
                "Continue the action of this scene naturally from image 1's exact pose, position and framing. "
            )
            empty_opening_clause = (
                " EMPTY OPENING FRAME: image 1 shows no person, which is expected. Do not cast anyone from the "
                "background, reflections, background subjects, or props, and do not invent a stranger. The ONE "
                "character from the character reference image (identical face, hair, skin tone, body build, and "
                "clothing, matching the approved master) enters the frame naturally and continues the action. If "
                "the action keeps the character out of frame, keep the frame free of people - never substitute a "
                "stand-in."
                if has_character_ref and is_empty_opening(scene.character_action)
                else ""
            )
            base_prompt = (
                f"{base_prompt.rstrip()}\n\n"
                "SEAMLESS CONTINUATION LOCK: image 1 is the EXACT final frame of the previous clip and MUST be the "
                "first frame of this clip - start precisely from that composition, framing, lighting, colors, pose "
                "and object positions so the two clips join with no visible cut, jump, or shift. It is only a "
                "spatial / lighting / clothing anchor, not a portrait of a new person. "
                f"{scene_clause}"
                "The remaining images are appearance, identity and color anchors only (approved master = same "
                "room/lighting/color grading, character = same person); do NOT cut to them, blend them into the "
                "opening frame, create a collage/split screen, or restage the shot around them. Keep this clip "
                "visually identical in person, wardrobe, set, lighting and color grading to the approved master "
                "and the neighbouring scenes so the whole video is one consistent take. "
                f"{character_ref_clause}"
                "Whoever appears in this clip must be exactly the same character as the supplied identity "
                "reference (or, when no character reference is available, exactly the same person as the earlier "
                "frames of this story): identical face, bone structure, eyes, skin tone, hairstyle, hair color, "
                "age, body build, and identical clothing. If image 1 shows the character partly out of frame, "
                "turned away, or in motion - or not visible at all - keep their exact identity and clothing and "
                "simply continue their movement naturally into the scene: when they enter or re-enter the frame "
                "they must be that same person. Never invent, replace, or recast the character with a different "
                "person, and never change their face, hair, or outfit during the clip."
                f"{empty_opening_clause}"
            )
        elif active_img:
            character_ref_clause = (
                "The supplied character reference image is the ONLY source for who the character is. "
                "Whenever the character is visible - including walking into frame or reappearing after being "
                "out of shot - render exactly that person from the character reference, never a new invented face. "
                if has_character_ref
                else ""
            )
            empty_opening_clause = (
                " EMPTY OPENING FRAME: image 1 shows no person, which is expected. Do not cast anyone from the "
                "background, reflections, background subjects, or props, and do not invent a stranger. The ONE "
                "character from the character reference image (identical face, hair, skin tone, body build, and "
                "clothing, matching the approved master) enters the frame naturally and continues the action. If "
                "the action keeps the character out of frame, keep the frame free of people - never substitute a "
                "stand-in."
                if has_character_ref and is_empty_opening(scene.character_action)
                else ""
            )
            base_prompt = (
                f"{base_prompt.rstrip()}\n\n"
                "OPENING-FRAME LOCK: image 1 is the approved scene image and is the EXACT first frame of this clip - "
                "reproduce its composition, framing, subjects, pose, props, set, lighting and colors unchanged, then "
                "animate only the requested action from that exact frame. The other supplied images are appearance, "
                "identity and color anchors only (approved master = same room/lighting/color grading, character = same "
                "person); do NOT cut to them, blend them into image 1, create a collage/split screen, or restage the "
                "shot around them. Keep this clip visually identical in person, wardrobe, set, lighting and color "
                "grading to the approved master and the neighbouring scenes so the whole video is one consistent take. "
                f"{character_ref_clause}"
                "Whoever appears in this clip must be exactly the same character as the supplied identity "
                "reference (or, when no character reference is available, exactly the same person as image 1): "
                "identical face, bone structure, eyes, skin tone, hairstyle, hair color, age, body build, and "
                "identical clothing. Never invent, replace, or recast the character with a different person, and "
                "never change their face, hair, or outfit during the clip."
                f"{empty_opening_clause}"
            )
        # Saved or manually locked prompts may predate the current continuity layer.
        base_prompt = base_prompt.replace(VIDEO_PROP_CONTINUITY, "").rstrip() + (
            f"\n\n{VIDEO_PROP_CONTINUITY} "
            "This rule overrides earlier generic bans on moving or introducing scripted props. "
            "Keep the cast, wardrobe, set and lighting in one uninterrupted shot."
        )
        camera_direction = camera_style_direction(project)
        if _uses_fixed_video_set(project):
            base_prompt += (
                "\n\nFIXED SET GEOMETRY: Use image 1 as the sole source for the camera projection, layout, "
                "depth ordering and visible inventory. Keep the position, scale and silhouette of every untouched "
                "static element fixed in the frame, including foreground elements. Never recompose around the subject "
                "when they move or leave. Keep natural occlusion: a subject passing behind a foreground element stays "
                "partly or fully hidden without shifting, shrinking or removing that element. Allow only the local "
                "physical changes caused by the scripted action; preserve the rest of the set and carry the resulting "
                "state forward. Other references do not supply layout or objects."
            )
        if camera_direction:
            base_prompt += f"\n\nSELECTED CAMERA STYLE (overrides earlier conflicting camera instructions): {camera_direction}"
        else:
            base_prompt += " Preserve the camera angle."
        keep_dialogue = (
            "[DEEP_WORK_MODE]" not in (project.global_rules or "")
            and project.voice_mode == "ai_generated"
            and bool((scene.dialogue or "").strip())
        )

        client = Flow2APIClient(
            base_url=runtime.flow2api_base_url,
            api_key=runtime.flow2api_api_key,
            image_timeout=runtime.flow2api_image_timeout,
            video_timeout=runtime.flow2api_video_timeout,
        )

        publish_job_event(
            job.id,
            "running",
            {"status": "running", "progress_percent": 10, "status_message": f"Starting video generation ({model})..."},
        )

        video_url: Optional[str] = None
        flow_media_id: Optional[str] = None
        last_err: Optional[Flow2APIUpstreamError] = None
        current_prompt = base_prompt

        # Ordered models: primary first, then configured/live fallbacks for the same
        # aspect ratio. After the primary exhausts its retries, the next model is tried
        # so a single unavailable model does not fail the scene or automatic production.
        attempted_models: list[str] = [model]
        model_candidates = plan_model_candidates(
            kind="video",
            primary_model=model,
            aspect_ratio=project.aspect_ratio,
            configured_fallbacks=runtime.flow2api_video_fallback_models,
            live_models=runtime.flow2api_cached_models,
        )
        model_queue = [model, *model_candidates]

        with distributed_concurrency_slot(
            "video", runtime.worker_video_concurrency, runtime.worker_request_delay_seconds
        ):
            max_loops = max(1, job.max_attempts)
            for model_index, active_model in enumerate(model_queue):
                if model_index > 0:
                    # Move to the next fallback model for the remaining attempts.
                    model = active_model
                    attempted_models.append(model)
                    last_err = None
                    current_prompt = base_prompt
                    job.provider_model = model
                    previous_err = job.error_message
                    job.status_message = (
                        f"Switching to fallback model ({model})"
                        + (f" after {previous_err}" if previous_err else "")
                    )
                    db.commit()
                    publish_job_event(
                        job.id,
                        "retrying",
                        {
                            "status": "running",
                            "progress_percent": 12,
                            "status_message": f"Retrying with fallback model ({model})...",
                        },
                    )

                for attempt in range(1, max_loops + 1):
                    db.refresh(job)
                    if job.status == "cancelled":
                        return
                    job.attempt_count = attempt
                    job.heartbeat_at = datetime.now(timezone.utc)
                    db.commit()

                    started_ms = int(time.monotonic() * 1000)
                    try:
                        def _on_prog(msg: str, pct: int) -> None:
                            publish_job_event(
                                job.id,
                                "progress",
                                {"status": "running", "progress_percent": pct, "status_message": msg},
                            )

                        res = client.generate_video(
                            model=model,
                            prompt=current_prompt,
                            references=ref_payload,
                            stream=True,
                            on_progress=_on_prog,
                        )
                        video_url = res["url"]
                        flow_media_id = res.get("media_id")
                        duration_ms = int(time.monotonic() * 1000) - started_ms
                        db.add(
                            GenerationAttempt(
                                job_id=job.id,
                                attempt_number=attempt,
                                model_used=model,
                                prompt_sent=current_prompt,
                                reference_summary_json=ref_summary,
                                http_status=200,
                                response_excerpt=(res.get("raw_content") or "")[:500],
                                duration_ms=duration_ms,
                                status="succeeded",
                            )
                        )
                        db.commit()
                        break
                    except Flow2APIUpstreamError as exc:
                        last_err = exc
                        duration_ms = int(time.monotonic() * 1000) - started_ms
                        decision = classify_flow2api_error(
                            status_code=exc.status_code, message=str(exc)
                        )
                        can_retry = decision.retryable and attempt <= decision.max_retries and attempt < max_loops
                        db.add(
                            GenerationAttempt(
                                job_id=job.id,
                                attempt_number=attempt,
                                model_used=model,
                                prompt_sent=current_prompt,
                                reference_summary_json=ref_summary,
                                http_status=exc.status_code,
                                upstream_error_code=decision.error_code,
                                error_message=decision.user_message,
                                response_excerpt=exc.response_excerpt[:500],
                                duration_ms=duration_ms,
                                status="retried" if can_retry else "failed",
                            )
                        )
                        db.commit()
                        if not can_retry:
                            # Stop this model; the outer loop may move to a fallback.
                            break

                        if decision.adjust_audio_prompt:
                            current_prompt = adjust_video_prompt_for_audio_filter_retry(
                                base_prompt, attempt + 1, keep_dialogue=keep_dialogue
                            )

                        wait_sec = decision.backoff_seconds * attempt
                        job.status_message = f"Retrying after {wait_sec}s ({decision.error_code})"
                        db.commit()
                        publish_job_event(
                            job.id,
                            "retrying",
                            {"status": "running", "progress_percent": 18, "status_message": job.status_message},
                        )
                        time.sleep(wait_sec)

                if video_url:
                    break

        if not video_url:
            msg = str(last_err) if last_err else "Video generation produced no URL"
            _fail_job(db, job, scene, "NO_OUTPUT", msg)
            return

        fallback_model_used = model if model != attempted_models[0] else None
        if fallback_model_used:
            # A fallback model succeeded: persist it on the project so the next scenes
            # (and future runs) keep using the model that actually works.
            project.video_model = fallback_model_used
            db.commit()

        publish_job_event(
            job.id,
            "progress",
            {"status": "running", "progress_percent": 92, "status_message": "Downloading MP4 & probing duration"},
        )
        lighting_meta: dict = {}
        with TempWorkspaceManager(prefix="vid") as tmp_dir:
            tmp_file = tmp_dir / f"scene_{scene.scene_index:02d}.mp4"
            client.download_temporary_asset(video_url, tmp_file, timeout=300.0)

            # Undo in-clip exposure drift against the approved Master BEFORE extracting
            # the continuity frame, so preview, final render and the next clip's opening
            # frame all use the SAME corrected clip. The raw clip is kept for comparison.
            final_clip_path = tmp_file
            master_path = _master_reference_path(db, storage, project, scene, tmp_dir)
            if master_path is not None:
                corrected_clip = tmp_dir / f"scene_{scene.scene_index:02d}_corrected.mp4"
                try:
                    lighting_meta = _correct_clip_exposure_drift(
                        tmp_file, corrected_clip, master_path, tmp_dir
                    )
                    if lighting_meta.get("clip_exposure") == "corrected" and corrected_clip.exists():
                        final_clip_path = corrected_clip
                except Exception as exc:  # never fail a render on lighting correction
                    logger.warning("Clip exposure correction skipped for scene %s: %s", scene.scene_index, exc)
                    lighting_meta = {"clip_exposure": f"skipped: {exc}"}
            logger.info(
                "Scene %s lighting: %s", scene.scene_index, lighting_meta
            )

            # Extract the ending frame from the SAME (corrected) clip used for render/as the
            # next scene's opening frame, as a full-resolution PNG.
            last_frame_file = tmp_dir / f"scene_{scene.scene_index:02d}_last_frame.png"
            subprocess.run(
                ["ffmpeg", "-y", "-sseof", "-0.1", "-i", str(final_clip_path), "-frames:v", "1", str(last_frame_file)],
                check=True, capture_output=True, timeout=60,
            )
            # Log the actual continuity-frame lighting relative to Master for traceability.
            if master_path is not None:
                mstats = measure_lighting(master_path)
                fstats = measure_lighting(last_frame_file)
                if mstats is not None and fstats is not None:
                    lighting_meta["continuity_frame_luma"] = round(fstats.luma, 4)
                    lighting_meta["continuity_frame_vs_master"] = round(fstats.luma - mstats.luma, 4)
            media_asset = storage.save_file(
                db,
                owner_id=project.owner_id,
                file_path=final_clip_path,
                original_filename=f"{project.id}_scene_{scene.scene_index:02d}.mp4",
                mime_type="video/mp4",
                asset_kind="video",
                project_id=project.id,
                extra_metadata={
                    "flow2api_source_url": video_url,
                    "flow_media_id": flow_media_id,
                    "source_clip_kept": final_clip_path is not tmp_file,
                    "lighting": lighting_meta,
                },
            )
            # Keep the raw model clip (before exposure correction) as a separate asset so a
            # later retry always reprocesses from the true source, never stacking filters.
            if final_clip_path is not tmp_file:
                try:
                    raw_asset = storage.save_file(
                        db,
                        owner_id=project.owner_id,
                        file_path=tmp_file,
                        original_filename=f"{project.id}_scene_{scene.scene_index:02d}_raw.mp4",
                        mime_type="video/mp4",
                        asset_kind="video",
                        project_id=project.id,
                        extra_metadata={"flow2api_source_url": video_url, "raw_model_clip": True},
                    )
                    lighting_meta["raw_clip_media_id"] = raw_asset.id
                except Exception as exc:  # non-fatal: corrected clip is what matters
                    logger.warning("Could not store raw clip for scene %s: %s", scene.scene_index, exc)
            last_frame_asset = storage.save_file(
                db,
                owner_id=project.owner_id,
                file_path=last_frame_file,
                original_filename=f"{project.id}_scene_{scene.scene_index:02d}_last_frame.png",
                mime_type="image/png",
                asset_kind="image",
                project_id=project.id,
                extra_metadata={
                    "derived_from_scene_video": scene.id,
                    "frame_position": "last",
                    "source_is_corrected_clip": final_clip_path is not tmp_file,
                },
            )

        prev_videos = db.scalars(
            select(SceneAsset).where(
                SceneAsset.scene_id == scene.id, SceneAsset.asset_role == "scene_video"
            )
        ).all()
        next_ver = max((v.version for v in prev_videos), default=0) + 1
        for prev in prev_videos:
            prev.is_active = False

        scene_asset = SceneAsset(
            scene_id=scene.id,
            media_asset_id=media_asset.id,
            asset_role="scene_video",
            version=next_ver,
            is_active=True,
            flow_media_id=flow_media_id,
            generation_job_id=job.id,
            continuity_metadata_json={"references_used": ref_summary},
        )
        db.add(scene_asset)
        prior_frames = db.scalars(select(SceneAsset).where(
            SceneAsset.scene_id == scene.id, SceneAsset.asset_role == "continuity_frame"
        )).all()
        frame_version = max((frame.version for frame in prior_frames), default=0) + 1
        for frame in prior_frames:
            frame.is_active = False
        db.add(SceneAsset(
            scene_id=scene.id,
            media_asset_id=last_frame_asset.id,
            asset_role="continuity_frame",
            version=frame_version,
            is_active=True,
            generation_job_id=job.id,
            continuity_metadata_json={
                "derived_from_video": media_asset.id,
                "position": "last_frame",
                "used_for_next_scene_by": f"scene_{scene.scene_index + 1:02d}",
                "lighting": lighting_meta,
            },
        ))

        # Spec IX: Never assume clips are always exactly 8s; update actual duration from ffprobe!
        if media_asset.duration_seconds:
            scene.actual_duration_sec = media_asset.duration_seconds
            _recalculate_script_timings(db, scene.script_id)

        scene.status = "video_ready"
        job.status = "completed"
        job.progress_percent = 100
        job.status_message = "Video clip generated and stored"
        job.completed_at = datetime.now(timezone.utc)
        job.result_json = {
            "media_asset_id": media_asset.id,
            "scene_asset_id": scene_asset.id,
            "asset_url": storage.resolve_access_url(media_asset),
            "actual_duration_sec": media_asset.duration_seconds,
            "flow_media_id": flow_media_id,
            **({"fallback_model_used": fallback_model_used} if fallback_model_used else {}),
        }
        db.commit()
        publish_job_event(
            job.id,
            "completed",
            {
                "status": "completed",
                "progress_percent": 100,
                "status_message": job.status_message,
                "result": job.result_json,
            },
        )
    except Exception as exc:
        logger.exception("Unhandled error in run_scene_video_job %s", job_id)
        try:
            job = db.get(GenerationJob, job_id)
            scene = db.get(Scene, job.scene_id) if job and job.scene_id else None
            if job:
                _fail_job(db, job, scene, "WORKER_EXCEPTION", str(exc))
        except Exception:
            pass
    finally:
        db.close()


ENHANCE_IMAGE_PROMPT = (
    "IMAGE RESTORATION ONLY. Re-render the supplied reference image (image 1) as a clean, sharp, "
    "high-quality still. Keep the exact same composition, framing, subject positions, pose, gestures, "
    "props, background, camera angle, perspective and crop: do NOT reframe, re-stage, add, remove or "
    "move anything, and do NOT invent new people or objects. CRITICAL: preserve the EXACT lighting, "
    "exposure and white balance of image 1 - do not brighten, do not raise shadows, do not lift "
    "midtones, do not change the overall brightness, and keep the same color mood and color grade. "
    "The room may be naturally dim; keep it that dim. Only improve image quality: reduce sensor "
    "noise and compression artifacts, restore fine edges and facial detail, and keep colors as close "
    "to image 1 as possible (remove only an obvious incorrect color cast, never add a warm or cool "
    "look). EVERYONE visible (including partly cropped or blurred people) must keep exactly the same "
    "identity and clothing as in image 1. For a partly cut-off person or object at the frame edge, "
    "complete only that small cut-off area in the same lighting; keep all other areas unchanged. "
    "Output a single still image at the reference's aspect ratio with matching brightness."
)


@dramatiq.actor(max_retries=0, time_limit=1_200_000)
def run_scene_image_enhance_job(job_id: str, source_media_id: Optional[str] = None) -> None:
    """Restore/beautify a scene's opening still before the video model animates it.

    Video models degrade and darken the opening frame when it comes from a cropped last frame.
    This re-renders the same composition at full quality and stores it as the scene's image
    only when it succeeds; on failure the original frame is kept so the pipeline can proceed.

    `source_media_id` is the exact still the caller wants restored (e.g. the previous clip's
    last frame that seeds this scene). When given, it is image 1, so the re-render opens on
    that precise frame instead of assuming the scene's stored image is the source.
    """
    cleanup_stale_temp_dirs()
    db = SessionLocal()
    try:
        job = claim_job_atomically(db, job_id)
        if not job:
            return
        scene = db.get(Scene, job.scene_id) if job.scene_id else None
        project = db.get(Project, job.project_id)
        if not scene or not project:
            _fail_job(db, job, scene, "NOT_FOUND", "Project or Scene no longer exists", scene_fail_status="draft")
            return

        source_media_id = source_media_id or (job.result_json or {}).get("source_media_id")
        source_asset = None
        if source_media_id and db.get(MediaAsset, source_media_id):
            source_asset = SceneAsset(media_asset_id=source_media_id)
        refs = assemble_image_enhance_references(
            db, project=project, scene=scene, current_scene_image=source_asset
        )
        if not refs:
            _fail_job(
                db, job, scene, "MISSING_SCENE_IMAGE",
                "No opening frame available to restore for this scene.", scene_fail_status="draft",
            )
            return

        runtime = get_effective_runtime_config(db, owner_id=project.owner_id)
        storage = MediaStorageService(runtime)
        ref_payload: list[str] = []
        ref_summary: list[str] = []
        for media_id, label in refs:
            media = db.get(MediaAsset, media_id)
            if not media:
                continue
            ref_payload.append(storage.prepare_reference_for_flow2api(media))
            ref_summary.append(f"{label}:{media.id}")

        model = job.provider_model or project.image_model
        client = Flow2APIClient(
            base_url=runtime.flow2api_base_url,
            api_key=runtime.flow2api_api_key,
            image_timeout=runtime.flow2api_image_timeout,
            video_timeout=runtime.flow2api_video_timeout,
        )
        publish_job_event(
            job.id,
            "running",
            {"status": "running", "progress_percent": 15, "status_message": f"Restoring image ({model})..."},
        )

        result_url: Optional[str] = None
        last_err: Optional[Flow2APIUpstreamError] = None
        with distributed_concurrency_slot(
            "image", runtime.worker_image_concurrency, runtime.worker_request_delay_seconds
        ):
            max_loops = max(1, job.max_attempts)
            for attempt in range(1, max_loops + 1):
                db.refresh(job)
                if job.status == "cancelled":
                    return
                job.attempt_count = attempt
                job.heartbeat_at = datetime.now(timezone.utc)
                db.commit()
                started_ms = int(time.monotonic() * 1000)
                try:
                    def _on_prog(msg: str, pct: int) -> None:
                        publish_job_event(
                            job.id, "progress", {"status": "running", "progress_percent": pct, "status_message": msg}
                        )

                    res = client.generate_image(
                        model=model,
                        prompt=ENHANCE_IMAGE_PROMPT,
                        references=ref_payload,
                        stream=True,
                        on_progress=_on_prog,
                    )
                    result_url = res["url"]
                    db.add(
                        GenerationAttempt(
                            job_id=job.id,
                            attempt_number=attempt,
                            model_used=model,
                            prompt_sent=ENHANCE_IMAGE_PROMPT,
                            reference_summary_json=ref_summary,
                            http_status=200,
                            response_excerpt=(res.get("raw_content") or "")[:500],
                            duration_ms=int(time.monotonic() * 1000) - started_ms,
                            status="succeeded",
                        )
                    )
                    db.commit()
                    break
                except Flow2APIUpstreamError as exc:
                    last_err = exc
                    decision = classify_flow2api_error(status_code=exc.status_code, message=str(exc))
                    can_retry = decision.retryable and attempt <= decision.max_retries and attempt < max_loops
                    db.add(
                        GenerationAttempt(
                            job_id=job.id,
                            attempt_number=attempt,
                            model_used=model,
                            prompt_sent=ENHANCE_IMAGE_PROMPT,
                            reference_summary_json=ref_summary,
                            http_status=exc.status_code,
                            upstream_error_code=decision.error_code,
                            error_message=decision.user_message,
                            response_excerpt=exc.response_excerpt[:500],
                            duration_ms=int(time.monotonic() * 1000) - started_ms,
                            status="retried" if can_retry else "failed",
                        )
                    )
                    db.commit()
                    if not can_retry:
                        _fail_job(db, job, scene, decision.error_code, decision.user_message, scene_fail_status="draft")
                        return
                    time.sleep(decision.backoff_seconds * attempt)

        if not result_url:
            msg = str(last_err) if last_err else "Image restore produced no URL"
            _fail_job(db, job, scene, "NO_OUTPUT", msg, scene_fail_status="draft")
            return

        publish_job_event(
            job.id,
            "progress",
            {"status": "running", "progress_percent": 92, "status_message": "Matching restored frame lighting to Master"},
        )
        with TempWorkspaceManager(prefix="enh") as tmp_dir:
            ext = "jpg" if ".jpg" in result_url.lower() or ".jpeg" in result_url.lower() else "png"
            tmp_file = tmp_dir / f"scene_{scene.scene_index:02d}_enhanced.{ext}"
            client.download_temporary_asset(result_url, tmp_file, timeout=120.0)

            # The enhance prompt asks the model for "balanced exposure / no muddy
            # shadows", which in practice brightens the frame ~2x. Re-anchor it to the
            # approved Master's lighting before it becomes any later clip's opening frame.
            # If the re-render is so blown out that a bounded correction cannot reach the
            # Master level, discard it and keep the source (previous clip's last frame),
            # which already matches the video chain.
            stored_file = tmp_file
            stored_ext = ext
            lighting_meta: dict = {}
            master_path = _master_reference_path(db, storage, project, scene, tmp_dir)
            if master_path is not None:
                corr = match_still_to_master(tmp_file, master_path, tmp_dir / "enhanced_matched.png")
                lighting_meta = {
                    "lighting_reference": "master",
                    "lighting_applied": corr.applied,
                    "lighting_reason": corr.reason,
                    "lighting_reference_luma": corr.reference_luma,
                    "lighting_source_luma": corr.source_luma,
                    "lighting_gain": corr.gain,
                }
                if corr.applied:
                    corrected_luma = measure_lighting(tmp_dir / "enhanced_matched.png")
                    # Clipping guard: if even after correction the anchor is far above the
                    # Master, the re-render lost highlight detail - never use it.
                    if (
                        corrected_luma is not None
                        and corr.reference_luma is not None
                        and corrected_luma.luma - corr.reference_luma > 0.12
                    ):
                        lighting_meta["lighting_discarded"] = "clipped re-render; kept source frame"
                        logger.warning(
                            "Scene %s enhance discarded: corrected luma %.3f still far from master %.3f",
                            scene.scene_index, corrected_luma.luma, corr.reference_luma,
                        )
                        # Keep the source still instead of the brightened re-render: prefer
                        # the exact frame this scene was seeded from, else its stored image.
                        fallback_media_id = source_asset.media_asset_id if source_asset is not None else None
                        if fallback_media_id is None:
                            own = get_active_scene_image_asset(db, scene.id)
                            fallback_media_id = own.media_asset_id if own is not None else None
                        if fallback_media_id is not None:
                            src_media = db.get(MediaAsset, fallback_media_id)
                            if src_media is not None:
                                stored_file = storage.copy_asset_to_path(src_media, tmp_dir / "source_frame.png")
                                stored_ext = "png"
                    else:
                        stored_file = tmp_dir / "enhanced_matched.png"
                        stored_ext = "png"
                logger.info("Scene %s enhance lighting: %s", scene.scene_index, corr.reason)

            mime = "image/png" if stored_ext == "png" else "image/jpeg"
            media_asset = storage.save_file(
                db,
                owner_id=project.owner_id,
                file_path=stored_file,
                original_filename=f"{project.id}_scene_{scene.scene_index:02d}_enhanced.{stored_ext}",
                mime_type=mime,
                asset_kind="image",
                project_id=project.id,
                extra_metadata={
                    "flow2api_source_url": result_url,
                    "references": ref_summary,
                    "image_enhancement": True,
                    "derived_from_scene": scene.id,
                    **lighting_meta,
                },
            )

        role = "master_image" if (scene.is_master_scene or scene.scene_index == 1) else "continuity_image"
        prev_versions = db.scalars(
            select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role == role)
        ).all()
        next_ver = max((v.version for v in prev_versions), default=0) + 1
        for prev in prev_versions:
            prev.is_active = False
        scene_asset = SceneAsset(
            scene_id=scene.id,
            media_asset_id=media_asset.id,
            asset_role=role,
            version=next_ver,
            is_active=True,
            generation_job_id=job.id,
            continuity_metadata_json={"references_used": ref_summary, "enhancement": True},
        )
        db.add(scene_asset)
        db.flush()

        c_status, c_notes = evaluate_image_continuity(media_asset, project)
        scene.continuity_status = c_status
        scene.continuity_notes = c_notes
        # The composition was already approved (or seeded from the previous clip); this job
        # only cleaned it up, so keep the approval so the video job can run right after it.
        if scene.approval_status != "approved":
            scene.approval_status = "approved" if project.auto_approve_master else "awaiting_approval"
        if scene.status not in ("video_ready", "video_generating", "approved"):
            scene.status = "approved" if scene.approval_status == "approved" else "image_ready"

        job.status = "completed"
        job.progress_percent = 100
        job.status_message = "Image restored and stored"
        job.completed_at = datetime.now(timezone.utc)
        job.result_json = {
            "media_asset_id": media_asset.id,
            "scene_asset_id": scene_asset.id,
            "asset_url": storage.resolve_access_url(media_asset),
            "width": media_asset.width,
            "height": media_asset.height,
        }
        db.commit()
        publish_job_event(
            job.id,
            "completed",
            {"status": "completed", "progress_percent": 100, "status_message": job.status_message, "result": job.result_json},
        )
    except Exception as exc:
        logger.exception("Unhandled error in run_scene_image_enhance_job %s", job_id)
        try:
            job = db.get(GenerationJob, job_id)
            scene = db.get(Scene, job.scene_id) if job and job.scene_id else None
            if job:
                _fail_job(db, job, scene, "WORKER_EXCEPTION", str(exc), scene_fail_status="draft")
        except Exception:
            pass
    finally:
        db.close()


@dramatiq.actor(max_retries=0, time_limit=1_200_000)
def run_project_render_job(job_id: str) -> None:
    """Execute FFmpeg Video Composer render job using TempWorkspaceManager and persistent storage."""
    cleanup_stale_temp_dirs()
    db = SessionLocal()
    try:
        job = claim_job_atomically(db, job_id)
        if not job:
            return
        render = db.get(Render, job.render_id) if job.render_id else None
        project = db.get(Project, job.project_id)
        if not render or not project:
            _fail_job(db, job, None, "NOT_FOUND", "Render or Project not found")
            return

        disk = get_disk_status()
        if not disk["healthy"]:
            msg = f"Insufficient disk space ({disk['free_gb']} GB free, require >= {disk['min_required_gb']} GB)"
            render.status = "failed"
            render.error_message = msg
            _fail_job(db, job, None, "LOW_DISK_SPACE", msg)
            return

        render.status = "rendering"
        project.status = "rendering"
        db.commit()

        runtime = get_effective_runtime_config(db, owner_id=project.owner_id)
        storage = MediaStorageService(runtime)
        cfg = render.render_config_json or project.timeline_config_json or {}
        script_id = cfg.get("script_id")

        scene_stmt = select(Scene).where(Scene.project_id == project.id)
        if script_id:
            scene_stmt = scene_stmt.where(Scene.script_id == script_id)
        scenes = db.scalars(scene_stmt.order_by(Scene.scene_index.asc())).all()

        mismatched_scenes: list[str] = []
        for sc in scenes:
            rel = get_active_scene_video_asset(db, sc.id)
            media = db.get(MediaAsset, rel.media_asset_id) if rel else None
            if media and not aspect_ratio_matches(media.width, media.height, project.aspect_ratio):
                mismatched_scenes.append(f"Scene {sc.scene_index}: {media.width}x{media.height}")
        if mismatched_scenes:
            msg = (
                f"Clip aspect does not match project canvas ({project.aspect_ratio}): "
                + ", ".join(mismatched_scenes[:5])
                + ". Select matching landscape/portrait models and regenerate those clips before rendering."
            )
            render.status = "failed"
            render.error_message = msg
            db.commit()
            _fail_job(db, job, None, "ASPECT_MISMATCH", msg)
            return

        publish_job_event(
            job.id,
            "progress",
            {"status": "running", "progress_percent": 20, "status_message": "Collecting scene clips for FFmpeg"},
        )

        with TempWorkspaceManager(prefix="render") as tmp_dir:
            clip_inputs: list[TimelineClipInput] = []
            for sc in scenes:
                v_asset_rel = get_active_scene_video_asset(db, sc.id)
                if not v_asset_rel:
                    continue
                v_media = db.get(MediaAsset, v_asset_rel.media_asset_id)
                if not v_media:
                    continue
                local_clip = tmp_dir / f"src_{sc.scene_index:03d}.mp4"
                storage.copy_asset_to_path(v_media, local_clip)

                ext_audio_path: Optional[Path] = None
                tts_rel = db.scalars(
                    select(SceneAsset).where(
                        SceneAsset.scene_id == sc.id,
                        SceneAsset.asset_role == "external_tts_audio",
                        SceneAsset.is_active.is_(True),
                    )
                ).first()
                if project.voice_mode == "external_tts" and tts_rel:
                    tts_media = db.get(MediaAsset, tts_rel.media_asset_id)
                    if tts_media:
                        ext_audio_path = tmp_dir / f"tts_{sc.scene_index:03d}.audio"
                        storage.copy_asset_to_path(tts_media, ext_audio_path)

                clip_inputs.append(
                    TimelineClipInput(
                        scene_index=sc.scene_index,
                        video_path=local_clip,
                        caption_text=sc.caption_text or sc.dialogue,
                        trim_start_sec=sc.trim_start_sec,
                        trim_end_sec=sc.trim_end_sec,
                        external_audio_path=ext_audio_path,
                        transition_type=sc.transition_type,
                    )
                )

            if not clip_inputs:
                msg = "No scene video clips are ready to compose yet."
                render.status = "failed"
                render.error_message = msg
                _fail_job(db, job, None, "NO_CLIPS", msg)
                return

            def _optional_asset_file(asset_id: Optional[str], name: str) -> Optional[Path]:
                if not asset_id:
                    return None
                ma = db.get(MediaAsset, asset_id)
                if not ma:
                    return None
                dest = tmp_dir / name
                return storage.copy_asset_to_path(ma, dest)

            bgm_path = _optional_asset_file(cfg.get("bgm_asset_id"), "bgm_track.audio")
            wm_path = _optional_asset_file(cfg.get("watermark_asset_id"), "watermark.png")
            intro_path = _optional_asset_file(cfg.get("intro_asset_id"), "intro.mp4")
            outro_path = _optional_asset_file(cfg.get("outro_asset_id"), "outro.mp4")

            # Color lock reference: the project's master image (or first scene image)
            # anchors the warm/neutral target tone all clips are matched against.
            color_ref_path: Optional[Path] = None
            color_match = bool(cfg.get("color_match", True))
            if color_match:
                ref_media: Optional[MediaAsset] = None
                first_scene = scenes[0] if scenes else None
                if first_scene is not None:
                    img_rel = get_active_scene_image_asset(db, first_scene.id)
                    if img_rel:
                        ref_media = db.get(MediaAsset, img_rel.media_asset_id)
                if ref_media is None and project.default_background_id:
                    bg = db.get(Background, project.default_background_id)
                    if bg and bg.media_asset_id:
                        ref_media = db.get(MediaAsset, bg.media_asset_id)
                if ref_media is not None:
                    try:
                        color_ref_path = storage.copy_asset_to_path(ref_media, tmp_dir / "color_ref.img")
                    except Exception as exc:  # pragma: no cover - optional reference
                        logger.warning("Could not load color reference %s: %s", ref_media.id, exc)
                        color_ref_path = None

            out_mp4 = tmp_dir / f"final_render_v{render.version}.mp4"
            out_srt = tmp_dir / f"captions_v{render.version}.srt"
            out_thumb = tmp_dir / f"thumb_v{render.version}.jpg"

            publish_job_event(
                job.id,
                "progress",
                {"status": "running", "progress_percent": 50, "status_message": "Compositing clips with FFmpeg..."},
            )

            stats = compose_timeline_video(
                clips=clip_inputs,
                workspace_dir=tmp_dir,
                output_mp4_path=out_mp4,
                output_srt_path=out_srt,
                output_thumb_path=out_thumb,
                aspect_ratio=project.aspect_ratio,
                export_quality=project.export_quality,
                preserve_framing=bool(camera_style_direction(project) or (project.timeline_config_json or {}).get("conversation_mode")) or any(
                    tag in (project.global_rules or "") for tag in ("[KOC_REVIEW]", "[CEO_EXPLAINER]", "[MULTI_CHAR_DIALOGUE]", "[DEEP_WORK_MODE]")
                ),
                voice_muted=bool(cfg.get("voice_muted", False)),
                voice_volume=float(cfg.get("voice_volume", 1.0)),
                bgm_path=bgm_path,
                bgm_muted=bool(cfg.get("bgm_muted", False)),
                bgm_volume=float(cfg.get("bgm_volume", 0.15)),
                watermark_path=wm_path,
                burn_subtitles=bool(cfg.get("burn_subtitles", False)),
                default_transition=str(cfg.get("default_transition", "none")),
                transition_duration_sec=float(cfg.get("transition_duration_sec", 0.4)),
                intro_path=intro_path,
                outro_path=outro_path,
                apply_color_grade=bool(cfg.get("color_grade", True)),
                color_match=color_match,
                color_reference_path=color_ref_path,
                color_target_tone=str(cfg.get("color_target_tone", "neutral")),
                color_strength=float(cfg.get("color_strength", COLOR_STRENGTH)),
                color_extra_gain=float(cfg.get("color_extra_gain", COLOR_EXTRA_GAIN)),
            )

            publish_job_event(
                job.id,
                "progress",
                {"status": "running", "progress_percent": 88, "status_message": "Uploading rendered MP4 to storage"},
            )

            mp4_asset = storage.save_file(
                db,
                owner_id=project.owner_id,
                file_path=out_mp4,
                original_filename=f"{project.name}_v{render.version}.mp4",
                mime_type="video/mp4",
                asset_kind="video",
                project_id=project.id,
                extra_metadata={"render_id": render.id},
            )
            srt_asset = storage.save_file(
                db,
                owner_id=project.owner_id,
                file_path=out_srt,
                original_filename=f"{project.name}_v{render.version}.srt",
                mime_type="application/x-subrip",
                asset_kind="subtitle",
                project_id=project.id,
                extra_metadata={"render_id": render.id},
            )
            thumb_asset = storage.save_file(
                db,
                owner_id=project.owner_id,
                file_path=out_thumb,
                original_filename=f"{project.name}_v{render.version}_thumb.jpg",
                mime_type="image/jpeg",
                asset_kind="image",
                project_id=project.id,
                extra_metadata={"render_id": render.id},
            )

        render.status = "completed"
        render.output_media_asset_id = mp4_asset.id
        render.subtitle_media_asset_id = srt_asset.id
        render.thumbnail_media_asset_id = thumb_asset.id
        render.duration_seconds = float(stats["duration_seconds"])
        render.file_size_bytes = int(stats["file_size_bytes"])
        render.resolution = str(stats["resolution"])
        render.ffmpeg_log_excerpt = stats.get("ffmpeg_log_excerpt")

        project.status = "completed"
        _sync_batch_progress(db, render.batch_item_id, ok=True)

        job.status = "completed"
        job.progress_percent = 100
        job.status_message = "Render completed"
        job.completed_at = datetime.now(timezone.utc)
        job.result_json = {
            "render_id": render.id,
            "mp4_url": storage.resolve_access_url(mp4_asset),
            "srt_url": storage.resolve_access_url(srt_asset),
            "thumbnail_url": storage.resolve_access_url(thumb_asset),
            "duration_seconds": render.duration_seconds,
            "file_size_bytes": render.file_size_bytes,
            "resolution": render.resolution,
        }
        db.commit()
        publish_job_event(
            job.id,
            "completed",
            {
                "status": "completed",
                "progress_percent": 100,
                "status_message": "Render completed",
                "result": job.result_json,
            },
        )
    except Exception as exc:
        logger.exception("Unhandled error in run_project_render_job %s", job_id)
        try:
            job = db.get(GenerationJob, job_id)
            render = db.get(Render, job.render_id) if job and job.render_id else None
            if render:
                render.status = "failed"
                render.error_message = str(exc)
                _sync_batch_progress(db, render.batch_item_id, ok=False, error_msg=str(exc))
            if job:
                _fail_job(db, job, None, "RENDER_FAILED", str(exc))
        except Exception:
            pass
    finally:
        db.close()
