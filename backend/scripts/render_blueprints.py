"""Create the 2 blueprint (sample) projects and render them end to end.

Two blueprints, both built from existing reference characters + backgrounds and
the sample-script (literal) style used by the studio's working projects:

  1. SILENT ACTION  - literal sample script, silent voice, 16:9,
     omni-1.2-flash-10s. Scene 1 gets the Master Image, then every next clip
     starts from the real last frame of the previous clip (continuity chain).

  2. VI PRESENTER   - ai_presenter + Vietnamese TTS dialogue (the script LLM
     writes the lines), 16:9, omni-1.2-flash-10s, same continuity chain.

Each project is created as a row in the database and driven by the same
Dramatiq job types the web UI uses. The worker container drains those jobs, so
this script only creates + enqueues; it never calls Flow2API mid-request.

usage (inside the backend container):
    python -m scripts.render_blueprints --only both
    python -m scripts.render_blueprints --only silent
    python -m scripts.render_blueprints --only presenter

Reruns are safe: a project whose name already exists is reused, and already
finished scenes/clips/renders are skipped or reused.
"""

import argparse
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.entities import (
    Background,
    Character,
    GenerationJob,
    Project,
    Render,
    Scene,
    SceneAsset,
    Script,
    User,
)
from app.services.generation.continuity import (
    approve_scene_image,
    get_active_scene_image_asset,
    get_active_scene_video_asset,
)
from app.workers.tasks import run_project_render_job, run_scene_image_job, run_scene_video_job

GLOBAL_RULES_BASE = (
    "Maintain a consistent character appearance, clothing, lighting, and photorealistic camera "
    "continuity across all scenes. Static camera on narration. No background music unless requested."
)
DEEP_WORK_SUFFIX = (
    " [DEEP_WORK_MODE] Silent focused-work performance: no narration, dialogue, captions, or music; "
    "the character quietly works using only items already visible in the references."
)

BLUEPRINTS = {
    "silent": {
        "name": "Blueprint 01 - Sophia Deep Work (silent)",
        "label": "SILENT ACTION",
        "character": "Sophia",
        "background": "Bối cảnh 1",
        "language": "en-US",
        "voice_mode": "silent",
        "script_mode": "literal",
        "topic": (
            "Realistic continuous 30-second video, one locked shot, from the provided character and desk "
            "references. Keep Sophia's exact face, freckles, messy brown hair bun with clip, gray BOSTON "
            "NEW YORK sweatshirt, jeans, and the exact bright bedroom desk with laptop, keyboard, monitor, "
            "mug and window light. 0-10 giây: she rests both hands on the keyboard and types steadily while "
            "reading the laptop screen. 10-20 giây: she leans back, lifts the mug with both hands, takes a "
            "small sip and sets it down. 20-30 giây: she leans toward the screen again, types a few last "
            "words, rests her chin on one hand with a soft smile. She never speaks, never mouths words, "
            "never looks at the camera. Subtle natural movement only, single take, no cuts, no zoom, quiet "
            "room ambience. 16:9 photorealistic, 30 seconds."
        ),
        "scene_count_hint": 3,
    },
    "presenter": {
        "name": "Blueprint 02 - Khang XAUUSD Presenter (vi)",
        "label": "VI PRESENTER",
        "character": "Khang",
        "background": "boicanh1",
        "language": "vi-VN",
        "voice_mode": "ai_generated",
        "script_mode": "ai_presenter",
        "topic": (
            "XAUUSD hôm nay: vàng đang tiến sát vùng kháng cự. Giải thích ngắn gọn cách quan sát cấu trúc "
            "giá, vùng thanh khoản và cách chờ một tín hiệu xác nhận trước khi vào lệnh, kèm lưu ý quản lý "
            "rủi ro."
        ),
        "goal_description": (
            "Một video giáo dục ngắn bằng tiếng Việt kể về XAUUSD hôm nay: vàng đang tiến sát vùng kháng cự. "
            "Giải thích ngắn gọn cách quan sát cấu trúc giá, vùng thanh khoản và cách chờ một tín hiệu xác nhận "
            "trước khi vào lệnh, kèm lưu ý quản lý rủi ro."
        ),
        "scene_count_hint": 3,
    },
}


def _new_id() -> str:
    return str(uuid.uuid4())


def _job_idempotency(prefix: str, key: str) -> str:
    return f"{prefix}:{key}:{uuid.uuid4().hex[:8]}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _log(label: str, message: str) -> None:
    print(f"[{label}] {message}", flush=True)


def _resolve_reference(db, owner_id: str, *, name: str, table) -> object:
    model = Character if table == "character" else Background
    row = db.scalars(select(model).where(model.owner_id == owner_id, model.name == name)).first()
    if not row:
        raise SystemExit(f"{table.title()} '{name}' not found.")
    return row


def _get_or_create_project(db, owner, name: str, blueprint: dict) -> Project:
    project = db.scalars(select(Project).where(Project.owner_id == owner.id, Project.name == name)).first()
    if project:
        return project

    character = _resolve_reference(db, owner.id, name=blueprint["character"], table="character")
    background = _resolve_reference(db, owner.id, name=blueprint["background"], table="background")
    voice_mode = blueprint["voice_mode"]
    global_rules = GLOBAL_RULES_BASE + (DEEP_WORK_SUFFIX if voice_mode == "silent" else "")
    project = Project(
        owner_id=owner.id,
        name=name,
        topic_category="education",
        topic=blueprint["topic"],
        goal_description=blueprint.get("goal_description", blueprint["topic"]),
        language=blueprint["language"],
        target_duration_seconds=30,
        aspect_ratio="16:9",
        export_quality="high",
        visual_style="photorealistic",
        default_character_id=character.id,
        default_background_id=background.id,
        image_model="gemini-3.1-flash-image-landscape",
        video_model="omni-1.2-flash-10s-landscape",
        voice_mode=voice_mode,
        script_mode=blueprint["script_mode"],
        video_count=1,
        global_rules=global_rules,
        character_schedule_json=[],
        timeline_config_json={"voice_description": "Natural clear Vietnamese presenter voice"},
        auto_approve_master=True,
        status="draft",
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    return project


def _upsert_plan_script(db, project: Project) -> Script:
    """Idempotent scene plan for the live run (avoids double-running the DB worker for the LLM plan).

    The existing script GENERATION flow (LLM rows + 8-layer ScenePrompt rows) is triggered from the
    worker container via `python -m app.cli script generate <project>` right before this script runs;
    so here we only make sure a plan exists (3 x 10s = 30s) and report its current state.
    """
    active = db.scalars(
        select(Script).where(Script.project_id == project.id, Script.is_active.is_(True)).order_by(Script.version.desc())
    ).first()
    if active:
        return active
    script = Script(
        project_id=project.id,
        version=1,
        is_active=True,
        title=project.name,
        objective=project.goal_description,
        opening_hook="",
        narration_summary="",
        total_estimated_seconds=float(project.target_duration_seconds),
        llm_provider_used="manual-plan",
        raw_payload_json={"mode": "manual-plan"},
    )
    db.add(script)
    db.commit()
    db.refresh(script)
    return script


def _enqueue_image(db, project: Project, scene: Scene) -> str:
    job = GenerationJob(
        owner_id=project.owner_id,
        project_id=project.id,
        scene_id=scene.id,
        job_type="scene_image",
        provider_model=project.image_model,
        status="queued",
        status_message="Blueprint: scene image",
        max_attempts=3,
        idempotency_key=_job_idempotency("bp-img", scene.id),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    run_scene_image_job.send(job.id)
    return job.id


def _enqueue_video(db, project: Project, scene: Scene) -> str:
    job = GenerationJob(
        owner_id=project.owner_id,
        project_id=project.id,
        scene_id=scene.id,
        job_type="scene_video",
        provider_model=project.video_model,
        status="queued",
        status_message="Blueprint: scene video",
        max_attempts=3,
        idempotency_key=_job_idempotency("bp-vid", scene.id),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    run_scene_video_job.send(job.id)
    return job.id


def _create_render(db, project: Project) -> tuple[Render, GenerationJob]:
    script = db.scalars(
        select(Script).where(Script.project_id == project.id, Script.is_active.is_(True)).order_by(Script.version.desc())
    ).first()
    cfg = dict(project.timeline_config_json or {})
    cfg.setdefault("default_transition", "none")
    cfg.setdefault("burn_subtitles", False)
    cfg.setdefault("color_grade", True)
    if script:
        cfg["script_id"] = script.id
    prev = db.scalars(select(Render).where(Render.project_id == project.id)).all()
    version = max((r.version for r in prev), default=0) + 1
    render = Render(
        owner_id=project.owner_id,
        project_id=project.id,
        version=version,
        status="queued",
        render_config_json=cfg,
    )
    db.add(render)
    db.flush()
    job = GenerationJob(
        owner_id=project.owner_id,
        project_id=project.id,
        render_id=render.id,
        job_type="project_render",
        provider_model="ffmpeg",
        status="queued",
        status_message="Blueprint: compose MP4",
        max_attempts=1,
        idempotency_key=_job_idempotency("bp-render", render.id),
    )
    db.add(job)
    db.commit()
    db.refresh(render)
    db.refresh(job)
    run_project_render_job.send(job.id)
    return render, job


def _wait_job(db, job_id: str, timeout_sec: int, label: str) -> GenerationJob:
    deadline = time.time() + timeout_sec
    last_status = None
    while time.time() < deadline:
        db.expire_all()
        job = db.get(GenerationJob, job_id)
        if job is None:
            time.sleep(2)
            continue
        if (job.status, job.progress_percent) != last_status:
            last_status = (job.status, job.progress_percent)
            _log(label, f"{job.job_type} {job.status} {job.progress_percent}% - {job.status_message}")
        if job.status in ("completed", "failed", "cancelled"):
            return job
        time.sleep(3)
    raise SystemExit(f"[{label}] Timed out waiting for job {job_id}.")


def run_blueprint(db, owner: User, key: str) -> dict:
    blueprint = BLUEPRINTS[key]
    project = _get_or_create_project(db, owner, blueprint["name"], blueprint)
    _log(key, f"project '{project.name}' -> {project.id} ({project.status})")
    script = _upsert_plan_script(db, project)
    scenes = db.scalars(select(Scene).where(Scene.script_id == script.id).order_by(Scene.scene_index.asc())).all()
    _log(key, f"script v{script.version} via {script.llm_provider_used} has {len(scenes)} scene(s)")
    for sc in scenes:
        _log(key, f"scene {sc.scene_index} ({sc.planned_duration_sec:.0f}s): {(sc.dialogue or sc.character_action)[:110]!r}")
    if not scenes:
        raise SystemExit(f"[{key}] No scenes found. Generate the script first.")

    # Scene-by-scene continuity chain: image (scene 1) -> video -> next video starts on prev last frame.
    for idx, scene in enumerate(scenes):
        scene_id = scene.id
        db.expire_all()
        scene = db.get(Scene, scene_id)
        if idx == 0:
            if not get_active_scene_image_asset(db, scene.id):
                _log(key, f"scene {idx + 1}: generating MASTER image")
                job = _wait_job(db, _enqueue_image(db, project, scene), timeout_sec=900, label=key)
                if job.status != "completed":
                    raise SystemExit(f"[{key}] image failed: {job.error_message}")
                db.expire_all()
                scene = db.get(Scene, scene_id)
            approve_scene_image(db, scene)
            db.commit()
        if get_active_scene_video_asset(db, scene.id):
            _log(key, f"scene {idx + 1}: clip already exists, skipping video call")
        else:
            _log(key, f"scene {idx + 1}: generating clip ({project.video_model})")
            job = _wait_job(db, _enqueue_video(db, project, scene), timeout_sec=1800, label=key)
            if job.status != "completed":
                raise SystemExit(f"[{key}] video failed: {job.error_message}")

    db.expire_all()
    render, job = _create_render(db, project)
    _log(key, f"composing final v{render.version} with FFmpeg")
    job = _wait_job(db, job.id, timeout_sec=1800, label=key)
    if job.status != "completed":
        raise SystemExit(f"[{key}] render failed: {job.error_message}")
    db.expire_all()
    render = db.get(Render, render.id)
    project = db.get(Project, project.id)
    project.status = "completed"
    db.commit()
    result = {
        "key": key,
        "project": project.name,
        "project_id": project.id,
        "render_version": render.version,
        "mp4_asset_id": render.output_media_asset_id,
        "srt_asset_id": render.subtitle_media_asset_id,
        "thumb_asset_id": render.thumbnail_media_asset_id,
        "duration_seconds": render.duration_seconds,
        "resolution": render.resolution,
        "file_size_bytes": render.file_size_bytes,
    }
    _log(key, "DONE " + json.dumps(result, ensure_ascii=False))
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=["silent", "presenter", "both"], default="both")
    parser.add_argument("--wait-script", type=int, default=180, help="Seconds to wait for the plan to appear")
    args = parser.parse_args()

    keys = ["silent", "presenter"] if args.only == "both" else [args.only]
    with SessionLocal() as db:
        owner = db.scalars(select(User).order_by(User.created_at.asc())).first()
        if not owner:
            raise SystemExit("No studio owner user found.")
        for key in keys:
            result = run_blueprint(db, owner, key)
            print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
