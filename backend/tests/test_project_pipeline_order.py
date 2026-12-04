"""Automatic production must chain each scene: image -> video -> last frame -> next scene.

Rendering every scene image up front would anchor scene N on a still the previous clip
never ends on, producing a visible jump cut between clips.
"""

import app.workers.project_pipeline as pipeline


class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _ScalarsResult:
    def __init__(self, rows):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


def _install_fakes(monkeypatch, scene_indexes, calls):
    state = {
        "scene_ids": [f"scene-{i}" for i in scene_indexes],
        "scene_index": {f"scene-{i}": i for i in scene_indexes},
        "images": set(),
        "videos": set(),
        "frames": set(),
    }

    class _FakeDB:
        def __init__(self):
            self.project = _Obj(
                id="proj-1",
                owner_id="owner-1",
                timeline_config_json={},
                aspect_ratio="9:16",
                image_model="img-model",
                video_model="vid-model",
                image_enhance_enabled=True,
            )
            self.script = _Obj(id="script-1", project_id="proj-1")
            self._added = []

        def get(self, model, key):
            if key == "parent-1":
                return _Obj(id="parent-1", status="running", project_id="proj-1")
            if key == "proj-1":
                return self.project
            if key == "script-1":
                return self.script
            if key and str(key).startswith("scene-"):
                return _Obj(
                    id=key,
                    project_id="proj-1",
                    scene_index=state["scene_index"][key],
                    approval_status="pending",
                )
            return _Obj(id=key, scene_id=None, status="completed", width=1080, height=1920, media_asset_id=f"media-{key}")

        def scalars(self, stmt):
            entity = stmt.column_descriptions[0]["entity"]
            if entity.__name__ == "Script":
                return _ScalarsResult([self.script])
            return _ScalarsResult([_Obj(id=sid) for sid in state["scene_ids"]])

        def scalar(self, stmt):
            return 0

        def add(self, row):
            self._added.append(row)

        def commit(self):
            pass

        def refresh(self, row):
            row.id = getattr(row, "id", None) or "render-1"

    class _StaticSession:
        def __enter__(self):
            return _FakeDB()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(pipeline, "SessionLocal", _StaticSession)
    monkeypatch.setattr(pipeline, "_set_parent_progress", lambda *a, **k: True)
    monkeypatch.setattr(
        pipeline,
        "get_effective_runtime_config",
        lambda db, owner_id=None: _Obj(
            flow2api_image_fallback_models=[], flow2api_cached_models=[]
        ),
    )
    # Assets only exist after their generating child job has run (tracked in `state`).
    monkeypatch.setattr(
        pipeline,
        "get_active_scene_image_asset",
        lambda db, sid: _Obj(media_asset_id=f"img-{sid}") if sid in state["images"] else None,
    )
    monkeypatch.setattr(
        pipeline,
        "get_active_scene_video_asset",
        lambda db, sid: _Obj(media_asset_id=f"vid-{sid}") if sid in state["videos"] else None,
    )
    monkeypatch.setattr(pipeline, "approve_scene_image", lambda db, scene: [])
    monkeypatch.setattr(
        pipeline,
        "_new_child_job",
        lambda project, scene, job_type, model, render=None: f"job-{job_type}-{scene.id if scene else render.id}",
    )

    def _run_child(job_id, actor, parent_job_id=None):
        # Job ids look like "job-scene_image-scene-3" or "job-project_render-render-1".
        job_type = next(
            (
                kind
                for kind in ("scene_image_enhance", "scene_image", "scene_video", "project_render")
                if job_id.startswith(f"job-{kind}-")
            ),
            "unknown",
        )
        calls.append(job_type)
        if job_type == "scene_image_enhance":
            sid = job_id[len("job-scene_image_enhance-"):]
            # Restoring only re-renders the already existing opening frame.
            idx = state["scene_index"][sid]
            assert sid in state["images"] or f"scene-{idx - 1}" in state["frames"], (
                f"{sid} restored before its opening frame existed"
            )
        elif job_type == "scene_image":
            sid = job_id[len("job-scene_image-"):]
            state["images"].add(sid)
        elif job_type == "scene_video":
            sid = job_id[len("job-scene_video-"):]
            # A clip can only be made once its opening frame exists: either its own
            # image or the previous scene's last frame.
            idx = state["scene_index"][sid]
            previous = f"scene-{idx - 1}"
            assert sid in state["images"] or previous in state["frames"], (
                f"{sid} started before {previous} produced its last frame"
            )
            state["videos"].add(sid)
            state["frames"].add(sid)

    monkeypatch.setattr(pipeline, "_run_child", _run_child)
    return state


def test_pipeline_runs_image_then_video_per_scene(monkeypatch):
    calls = []
    _install_fakes(monkeypatch, [1, 2, 3], calls)

    pipeline.run_project_auto_production.fn("parent-1")

    # Scene-by-scene chain, not all images first. Enhance only runs for scenes that have
    # their OWN image (scene 1 here); scenes 2+ are seeded from the previous clip's final
    # frame, which must NOT be re-rendered as if it were a separate scene image.
    assert calls == [
        "scene_image",
        "scene_image_enhance",
        "scene_video",
        "scene_video",
        "scene_video",
        "project_render",
    ]


def test_pipeline_only_generates_scene_one_image(monkeypatch):
    calls = []
    _install_fakes(monkeypatch, [1, 2, 3], calls)

    pipeline.run_project_auto_production.fn("parent-1")

    assert calls.count("scene_image") == 1


def test_pipeline_skips_image_restore_when_disabled(monkeypatch):
    calls = []
    state = _install_fakes(monkeypatch, [1], calls)
    # Toggle the flag on the shared fake project.
    original_session = pipeline.SessionLocal

    class _NoEnhanceSession:
        def __enter__(self):
            db = original_session().__enter__()
            db.project.image_enhance_enabled = False
            return db

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(pipeline, "SessionLocal", _NoEnhanceSession)

    pipeline.run_project_auto_production.fn("parent-1")

    assert "scene_image_enhance" not in calls
    assert calls == ["scene_image", "scene_video", "project_render"]
