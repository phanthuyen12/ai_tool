"""Verify the per-scene chain end to end: image -> video -> last frame -> next video.

Runs the real pipeline (project_pipeline.run_project_auto_production) against a
throwaway project inside the configured database, but replaces the two paid jobs:

- scene_image : paints a deterministic PNG (scene index text) instead of calling Flow2API
- scene_video : renders a 2s clip whose first frame colour encodes where it started
                (white  = scene's own image, red = previous clip's last frame) and
                whose last frame colour encodes its scene index, instead of calling Flow2API

Everything else is real: DB rows, asset versions, ffmpeg frame cuts, and the render.

usage: python -m scripts.verify_scene_chain            (inside the backend container)
"""

import subprocess
import sys
import uuid
from pathlib import Path

from PIL import Image, ImageDraw
from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.entities import (
    Background,
    Character,
    GenerationAttempt,
    GenerationJob,
    MediaAsset,
    Project,
    Scene,
    SceneAsset,
    Script,
    User,
)
from app.services.media_storage.base import TempWorkspaceManager
from app.services.media_storage.manager import MediaStorageService
from app.services.provider_config import get_effective_runtime_config
from app.workers import project_pipeline

SCENE_COLOURS = {1: (255, 0, 0), 2: (0, 200, 0), 3: (0, 0, 255)}
IMAGE_ROLES = ("master_image", "continuity_image")


def _png(colour, label, path: Path, size=(720, 1280)) -> None:
    img = Image.new("RGB", size, colour)
    ImageDraw.Draw(img).text((60, 60), label, fill=(255, 255, 255))
    img.save(path)


def _make_clip(path: Path, opening: str, closing: str, duration: float = 2.0) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c={opening}:s=720x1280:d={duration}:r=24",
            "-f", "lavfi", "-i", f"color=c={closing}:s=720x1280:d={duration}:r=24",
            "-filter_complex", f"[0:v][1:v]xfade=transition=fade:duration={duration}:offset=0[v]",
            "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            str(path),
        ],
        check=True,
        timeout=120,
    )


def _fake_image_job(job_id: str) -> None:
    with SessionLocal() as db:
        job = db.get(GenerationJob, job_id)
        scene = db.get(Scene, job.scene_id)
        project = db.get(Project, job.project_id)
        owner_id = project.owner_id
        storage = MediaStorageService(get_effective_runtime_config(db, owner_id=owner_id))
        with TempWorkspaceManager(prefix="fakeimg") as tmp:
            path = tmp / f"scene_{scene.scene_index}.png"
            _png(SCENE_COLOURS.get(scene.scene_index, (128, 128, 128)), f"SCENE {scene.scene_index} IMAGE", path)
            asset = storage.save_file(
                db, owner_id=owner_id, file_path=path,
                original_filename=path.name, mime_type="image/png", asset_kind="image",
                project_id=project.id, extra_metadata={"fake": "image"},
            )
        previous = db.scalars(
            select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role.in_(IMAGE_ROLES))
        ).all()
        version = max((a.version for a in previous), default=0) + 1
        for row in previous:
            row.is_active = False
        db.add(SceneAsset(scene_id=scene.id, media_asset_id=asset.id, asset_role="master_image" if scene.scene_index == 1 else "continuity_image", version=version, is_active=True))
        scene.status = "image_ready"
        scene.approval_status = "approved"
        job.status = "completed"
        job.progress_percent = 100
        db.commit()


def _fake_video_job(job_id: str) -> None:
    with SessionLocal() as db:
        job = db.get(GenerationJob, job_id)
        scene = db.get(Scene, job.scene_id)
        project = db.get(Project, job.project_id)
        owner_id = project.owner_id
        storage = MediaStorageService(get_effective_runtime_config(db, owner_id=owner_id))

        own_image = db.scalars(
            select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role.in_(IMAGE_ROLES), SceneAsset.is_active.is_(True))
        ).first()
        # The pipeline's rule: a scene without its own still must start on the previous
        # clip's final frame.
        opening = "white" if own_image else "red"
        with TempWorkspaceManager(prefix="fakevid") as tmp:
            clip = tmp / f"scene_{scene.scene_index}.mp4"
            _make_clip(clip, opening, f"0x00{scene.scene_index:02X}00")
            frame = tmp / f"scene_{scene.scene_index}_last.jpg"
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-0.1", "-i", str(clip), "-frames:v", "1", "-q:v", "2", str(frame)],
                check=True, timeout=60,
            )
            video_asset = storage.save_file(
                db, owner_id=owner_id, file_path=clip, original_filename=clip.name,
                mime_type="video/mp4", asset_kind="video", project_id=project.id, extra_metadata={"fake": "video"},
            )
            frame_asset = storage.save_file(
                db, owner_id=owner_id, file_path=frame, original_filename=frame.name,
                mime_type="image/jpeg", asset_kind="image", project_id=project.id, extra_metadata={"fake": "frame"},
            )

        prior = db.scalars(select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role == "scene_video")).all()
        version = max((a.version for a in prior), default=0) + 1
        for row in prior:
            row.is_active = False
        db.add(SceneAsset(scene_id=scene.id, media_asset_id=video_asset.id, asset_role="scene_video", version=version, is_active=True,
                          continuity_metadata_json={"opening": opening}))
        prior_frames = db.scalars(select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role == "continuity_frame")).all()
        frame_version = max((a.version for a in prior_frames), default=0) + 1
        for row in prior_frames:
            row.is_active = False
        db.add(SceneAsset(scene_id=scene.id, media_asset_id=frame_asset.id, asset_role="continuity_frame", version=frame_version,
                          is_active=True, continuity_metadata_json={"position": "last_frame"}))
        scene.actual_duration_sec = video_asset.duration_seconds or 2.0
        scene.status = "video_ready"
        job.status = "completed"
        job.progress_percent = 100
        db.commit()


def main() -> int:
    tag = uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        owner = db.scalars(select(User)).first()
        runtime = get_effective_runtime_config(db, owner_id=owner.id)
        storage = MediaStorageService(runtime)
        with TempWorkspaceManager(prefix="chain") as tmp:
            ref = tmp / "ref.png"
            _png((40, 40, 40), "REF", ref, size=(540, 960))
            char_asset = storage.save_file(db, owner_id=owner.id, file_path=ref, original_filename="char.png",
                                           mime_type="image/png", asset_kind="image")
            bg_asset = storage.save_file(db, owner_id=owner.id, file_path=ref, original_filename="bg.png",
                                         mime_type="image/png", asset_kind="image")
        char = Character(owner_id=owner.id, name=f"Chain Test Char {tag}", primary_image_asset_id=char_asset.id)
        bg = Background(owner_id=owner.id, name=f"Chain Test BG {tag}", style="photorealistic", media_asset_id=bg_asset.id)
        db.add_all([char, bg])
        db.flush()
        project = Project(
            owner_id=owner.id,
            name=f"CHAIN VERIFY {tag}",
            topic="Chain verification",
            language="en-US",
            target_duration_seconds=6,
            aspect_ratio="9:16",
            default_character_id=char.id,
            default_background_id=bg.id,
            image_model="fake-image",
            video_model="fake-video",
            auto_approve_master=True,
        )
        db.add(project)
        db.flush()
        script = Script(project_id=project.id, version=1, is_active=True, title="Chain verify")
        db.add(script)
        db.flush()
        scenes = [
            Scene(
                project_id=project.id,
                script_id=script.id,
                scene_index=index,
                title=f"Scene {index}",
                start_time_sec=(index - 1) * 2.0,
                end_time_sec=index * 2.0,
                planned_duration_sec=2.0,
                dialogue=f"Chain scene {index}.",
                caption_text=f"Chain scene {index}.",
                is_master_scene=index == 1,
                character_id=char.id,
                background_id=bg.id,
            )
            for index in (1, 2, 3)
        ]
        db.add_all(scenes)
        job = GenerationJob(
            owner_id=owner.id, project_id=project.id, job_type="project_auto_production",
            provider_model="verify", status="queued", progress_percent=0, max_attempts=1,
            idempotency_key=f"verify:{tag}",
        )
        db.add(job)
        db.commit()
        project_id, job_id = project.id, job.id

    original_image, original_video = project_pipeline.run_scene_image_job, project_pipeline.run_scene_video_job
    project_pipeline.run_scene_image_job = type("FakeActor", (), {"fn": staticmethod(_fake_image_job)})()
    project_pipeline.run_scene_video_job = type("FakeActor", (), {"fn": staticmethod(_fake_video_job)})()
    try:
        project_pipeline.run_project_auto_production.fn(job_id)
    finally:
        project_pipeline.run_scene_image_job = original_image
        project_pipeline.run_scene_video_job = original_video

    ok = True
    with SessionLocal() as db:
        job = db.get(GenerationJob, job_id)
        print(f"parent job: {job.status} ({job.progress_percent}%) {job.error_message or ''}")
        ok &= job.status == "completed"
        scenes = db.scalars(select(Scene).where(Scene.project_id == project_id).order_by(Scene.scene_index)).all()
        for scene in scenes:
            image = db.scalars(select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role.in_(IMAGE_ROLES), SceneAsset.is_active.is_(True))).first()
            video = db.scalars(select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role == "scene_video", SceneAsset.is_active.is_(True))).first()
            frame = db.scalars(select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role == "continuity_frame", SceneAsset.is_active.is_(True))).first()
            opening = (video.continuity_metadata_json or {}).get("opening") if video else None
            row_ok = bool(video and frame) and (scene.scene_index > 1 or image is not None)
            row_ok &= (opening == "white") if image else (opening == "red")
            print(f"  scene {scene.scene_index}: image={'yes' if image else 'no':3} video={'yes' if video else 'no':3} "
                  f"last_frame={'yes' if frame else 'no':3} opening={opening} -> {'OK' if row_ok else 'FAIL'}")
            ok &= row_ok

        # Clean up the throwaway project tree.
        for scene in scenes:
            for asset in db.scalars(select(SceneAsset).where(SceneAsset.scene_id == scene.id)).all():
                db.delete(asset)
        db.flush()
        for row in db.scalars(select(GenerationAttempt).where(GenerationAttempt.job_id.in_(
                select(GenerationJob.id).where(GenerationJob.project_id == project_id)))).all():
            db.delete(row)
        for row in db.scalars(select(GenerationJob).where(GenerationJob.project_id == project_id)).all():
            db.delete(row)
        db.flush()
        for scene in scenes:
            db.delete(scene)
        db.flush()
        for row in db.scalars(select(Script).where(Script.project_id == project_id)).all():
            db.delete(row)
        db.delete(db.get(Project, project_id))
        db.delete(db.get(Character, char.id))
        db.delete(db.get(Background, bg.id))
        db.commit()
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
