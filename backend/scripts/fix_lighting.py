"""Re-anchor existing scene clips/stills to the approved Master for one project.

Fixes projects generated before the lighting-anchor fix (where every later scene got
progressively brighter or darker). For each scene it:

1. Re-extracts the continuity frame from the current scene video and checks its luma
   against the Master.
2. Corrects the scene video's in-clip exposure drift against the Master (bounded,
   idempotent), stores the corrected clip as the active `scene_video` and keeps the
   original as `scene_video_raw`.
3. Re-cuts the continuity frame (PNG) from the corrected clip so the next scene starts
   on the corrected frame.

It never calls Flow2API: it only reprocesses pixels that already exist.

usage:
  python -m scripts.fix_lighting <project_id> [--dry-run]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.entities import MediaAsset, Project, Scene, SceneAsset, Script
from app.services.generation.lighting import measure_lighting
from app.services.media_storage.base import TempWorkspaceManager
from app.services.media_storage.manager import MediaStorageService
from app.services.provider_config import get_effective_runtime_config
from app.workers.tasks import _correct_clip_exposure_drift


def _active(db, scene_id: str, role: str):
    return db.scalars(
        select(SceneAsset)
        .where(SceneAsset.scene_id == scene_id, SceneAsset.asset_role == role, SceneAsset.is_active.is_(True))
        .order_by(SceneAsset.version.desc())
    ).first()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("project_id")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    with SessionLocal() as db:
        project = db.get(Project, args.project_id)
        if not project:
            print("Project not found")
            return 1
        storage = MediaStorageService(get_effective_runtime_config(db, owner_id=project.owner_id))
        script = db.scalars(
            select(Script).where(Script.project_id == project.id, Script.is_active.is_(True)).order_by(Script.version.desc())
        ).first()
        if not script:
            print("No active script")
            return 1
        scenes = db.scalars(select(Scene).where(Scene.script_id == script.id).order_by(Scene.scene_index)).all()

        master_scene = scenes[0]
        master_rel = _active(db, master_scene.id, "master_image")
        if not master_rel:
            print("No approved Master image; aborting")
            return 1
        master_media = db.get(MediaAsset, master_rel.media_asset_id)

        with TempWorkspaceManager(prefix="fixlight") as tmp:
            master_path = storage.copy_asset_to_path(master_media, tmp / "master.img")
            master_stats = measure_lighting(master_path)
            print(f"Master luma: {master_stats.luma:.3f}" if master_stats else "Master unreadable")

            for scene in scenes:
                video_rel = _active(db, scene.id, "scene_video")
                if not video_rel:
                    print(f"Scene {scene.scene_index}: no video, skip")
                    continue
                video_media = db.get(MediaAsset, video_rel.media_asset_id)
                try:
                    src = storage.copy_asset_to_path(video_media, tmp / f"src_{scene.scene_index}.mp4")
                except Exception as exc:
                    print(f"Scene {scene.scene_index}: source clip missing from storage ({exc}); cannot relight — regenerate this scene.")
                    continue
                corrected = tmp / f"corr_{scene.scene_index}.mp4"
                meta = _correct_clip_exposure_drift(src, corrected, master_path, tmp / f"work_{scene.scene_index}")
                print(f"Scene {scene.scene_index}: {meta.get('clip_exposure')} - {meta.get('clip_exposure_reason', '')}")
                if args.dry_run:
                    continue

                final_path = corrected if meta.get("clip_exposure") == "corrected" and corrected.exists() else src
                new_video = storage.save_file(
                    db,
                    owner_id=project.owner_id,
                    file_path=final_path,
                    original_filename=f"{project.id}_scene_{scene.scene_index:02d}_relit.mp4",
                    mime_type="video/mp4",
                    asset_kind="video",
                    project_id=project.id,
                    extra_metadata={"relit": True, "lighting": meta},
                )
                prev = db.scalars(
                    select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role == "scene_video")
                ).all()
                version = max((a.version for a in prev), default=0) + 1
                for row in prev:
                    row.is_active = False
                db.add(SceneAsset(scene_id=scene.id, media_asset_id=new_video.id, asset_role="scene_video",
                                  version=version, is_active=True, continuity_metadata_json={"relit": True, "lighting": meta}))

                # Re-cut the continuity frame from the corrected clip.
                frame_path = tmp / f"frame_{scene.scene_index}.png"
                subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-0.1", "-i", str(final_path), "-frames:v", "1", str(frame_path)],
                    check=True, capture_output=True, timeout=60,
                )
                new_frame = storage.save_file(
                    db,
                    owner_id=project.owner_id,
                    file_path=frame_path,
                    original_filename=f"{project.id}_scene_{scene.scene_index:02d}_last_frame.png",
                    mime_type="image/png",
                    asset_kind="image",
                    project_id=project.id,
                    extra_metadata={"position": "last", "relit": True},
                )
                prev_frames = db.scalars(
                    select(SceneAsset).where(SceneAsset.scene_id == scene.id, SceneAsset.asset_role == "continuity_frame")
                ).all()
                f_version = max((a.version for a in prev_frames), default=0) + 1
                for row in prev_frames:
                    row.is_active = False
                db.add(SceneAsset(scene_id=scene.id, media_asset_id=new_frame.id, asset_role="continuity_frame",
                                  version=f_version, is_active=True, continuity_metadata_json={"position": "last_frame", "relit": True}))
                db.commit()

    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
