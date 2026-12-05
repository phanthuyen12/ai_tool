"""Automatic production must auto-approve an existing reference image instead of
failing the scene video with SCENE_NOT_APPROVED."""

import app.workers.project_pipeline as pipeline


class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


def test_pipeline_approves_existing_unapproved_image_before_video(monkeypatch):
    approved = {"scene-1": False}
    calls = []

    class _DB:
        def __init__(self):
            self.project = _Obj(
                id="proj-1",
                owner_id="owner-1",
                timeline_config_json={},
                aspect_ratio="9:16",
                image_model="img-model",
                video_model="vid-model",
                image_enhance_enabled=False,
            )
            self.script = _Obj(id="script-1", project_id="proj-1")

        def get(self, model, key):
            if key == "parent-1":
                return _Obj(id="parent-1", status="running", project_id="proj-1")
            if key == "proj-1":
                return self.project
            if key == "script-1":
                return self.script
            if key == "scene-1":
                return _Obj(
                    id="scene-1",
                    project_id="proj-1",
                    scene_index=1,
                    approval_status="approved" if approved["scene-1"] else "awaiting_approval",
                )
            return _Obj(id=key, status="completed", width=1080, height=1920, media_asset_id="media-1")

        def scalars(self, stmt):
            entity = stmt.column_descriptions[0]["entity"]
            if entity.__name__ == "Script":
                return _Scalars([self.script])
            return _Scalars([_Obj(id="scene-1")])

        def scalar(self, stmt):
            return 0

        def add(self, row):
            pass

        def commit(self):
            pass

        def refresh(self, row):
            row.id = getattr(row, "id", None) or "render-1"

    class _Session:
        def __enter__(self):
            return _DB()

        def __exit__(self, *exc):
            return False

    # The scene already has an approved-ratio image, so no image job should run.
    monkeypatch.setattr(pipeline, "SessionLocal", _Session)
    monkeypatch.setattr(pipeline, "_set_parent_progress", lambda *a, **k: True)
    monkeypatch.setattr(
        pipeline,
        "get_effective_runtime_config",
        lambda db, owner_id=None: _Obj(
            flow2api_image_fallback_models=[], flow2api_cached_models=[]
        ),
    )
    monkeypatch.setattr(
        pipeline, "get_active_scene_image_asset", lambda db, sid: _Obj(media_asset_id="media-1")
    )
    monkeypatch.setattr(
        pipeline,
        "get_active_scene_video_asset",
        lambda db, sid: _Obj(media_asset_id="vid-1", continuity_metadata_json={"references_used": ["scene_image:media-1"]}),
    )
    monkeypatch.setattr(pipeline, "aspect_ratio_matches", lambda w, h, ratio: True)

    def _approve(db, scene):
        approved["scene-1"] = True
        return []

    monkeypatch.setattr(pipeline, "approve_scene_image", _approve)
    monkeypatch.setattr(
        pipeline,
        "_new_child_job",
        lambda project, scene, job_type, model, render=None: f"job-{job_type}",
    )

    def _run_child(job_id, actor, parent_job_id=None):
        calls.append(job_id)

    monkeypatch.setattr(pipeline, "_run_child", _run_child)

    pipeline.run_project_auto_production.fn("parent-1")

    assert approved["scene-1"] is True
    assert "job-scene_image" not in calls
    assert "job-project_render" in calls
