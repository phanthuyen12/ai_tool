"""Clone must deep-copy settings, scripts, scenes, prompts and media references while
never moving (stealing) the source project's media or copying run history."""

import copy

from app.services.project_clone import clone_project


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _Row:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _FakeDB:
    """Minimal in-memory stand-in for the parts clone_project touches."""

    def __init__(self, source, scripts, scenes_by_script, prompts_by_scene, assets_by_scene):
        self.source = source
        self.scripts = scripts
        self.scenes_by_script = scenes_by_script
        self.prompts_by_scene = prompts_by_scene
        self.assets_by_scene = assets_by_scene
        self.added = []

    def add(self, row):
        # Assign an id the way SQLAlchemy defaults would.
        if getattr(row, "id", None) is None:
            row.id = f"new-{len(self.added)}"
        self.added.append(row)

    def flush(self):
        pass

    def scalars(self, stmt):
        entity = stmt.column_descriptions[0]["entity"].__name__
        params = stmt.compile().params
        if entity == "Script":
            return _Scalars(self.scripts)
        if entity == "Scene":
            return _Scalars(self.scenes_by_script.get(params.get("script_id_1"), []))
        if entity == "ScenePrompt":
            return _Scalars(self.prompts_by_scene.get(params.get("scene_id_1"), []))
        if entity == "SceneAsset":
            return _Scalars(self.assets_by_scene.get(params.get("scene_id_1"), []))
        return _Scalars([])


def _build_db():
    source = _Row(
        id="src",
        name="Story",
        status="completed",
        topic_category="education",
        topic="Gold strategy",
        goal_description="teach",
        language="vi-VN",
        target_duration_seconds=24,
        aspect_ratio="9:16",
        export_quality="1080p",
        visual_style="photorealistic",
        default_character_id="char-1",
        default_background_id="bg-1",
        image_model="img",
        video_model="omni-1.2-flash-8s-portrait",
        voice_mode="ai_generated",
        script_mode="ai_presenter",
        video_count=1,
        global_rules="rules",
        character_schedule_json=[{"character_id": "char-1"}],
        timeline_config_json={"voice_description": "cool", "burn_subtitles": True},
        auto_approve_master=False,
        image_enhance_enabled=True,
    )
    script = _Row(
        id="script-1",
        project_id="src",
        version=1,
        is_active=True,
        title="Ep 1",
        objective="o",
        opening_hook="h",
        narration_summary="n",
        total_estimated_seconds=24.0,
        llm_provider_used="template_fallback",
        raw_payload_json={"x": 1},
        status="ready",
    )
    scene = _Row(
        id="scene-1",
        project_id="src",
        script_id="script-1",
        scene_index=1,
        title="Hook",
        start_time_sec=0.0,
        end_time_sec=8.0,
        planned_duration_sec=8.0,
        actual_duration_sec=8.0,
        trim_start_sec=0.0,
        trim_end_sec=None,
        character_id="char-1",
        background_id="bg-1",
        dialogue="hello",
        caption_text="hello",
        estimated_speech_sec=2.0,
        speech_warning=None,
        character_action="wave",
        camera_motion="Static",
        transition_type="none",
        is_locked=False,
        is_master_scene=True,
        approval_status="approved",
        continuity_status="ok",
        continuity_notes=None,
        status="video_ready",
    )
    prompt = _Row(
        id="prompt-1",
        scene_id="scene-1",
        prompt_type="image",
        version=1,
        is_active=True,
        layers_json={"scene_description": "a room"},
        locked_layers_json=["style"],
        compiled_prompt="compiled",
        is_manual_override=False,
        status="active",
    )
    asset = _Row(
        id="asset-1",
        scene_id="scene-1",
        media_asset_id="media-img-1",
        asset_role="continuity_image",
        version=1,
        is_active=True,
        flow_media_id="flow-1",
        generation_job_id="job-1",
        continuity_metadata_json={"k": "v"},
        status="ready",
    )
    return _FakeDB(
        source,
        [script],
        {"script-1": [scene]},
        {"scene-1": [prompt]},
        {"scene-1": [asset]},
    )


def test_clone_copies_project_scene_prompt_and_asset():
    db = _build_db()
    original_layers = copy.deepcopy(db.prompts_by_scene["scene-1"][0].layers_json)

    clone = clone_project(db, source=db.source, owner_id="owner-2", new_name="Copy")

    assert clone.id != "src"
    assert clone.name == "Copy"
    assert clone.status == "draft"
    assert clone.owner_id == "owner-2"
    assert clone.video_model == db.source.video_model
    assert clone.timeline_config_json == db.source.timeline_config_json

    added = {type(r).__name__: [] for r in db.added}
    for row in db.added:
        added[type(row).__name__].append(row)

    new_scripts = added["Script"]
    assert len(new_scripts) == 1 and new_scripts[0].project_id == clone.id

    new_scenes = added["Scene"]
    assert len(new_scenes) == 1
    new_scene = new_scenes[0]
    assert new_scene.project_id == clone.id
    assert new_scene.script_id == new_scripts[0].id
    assert new_scene.status == "video_ready"
    assert new_scene.approval_status == "approved"

    new_prompts = added["ScenePrompt"]
    assert len(new_prompts) == 1
    assert new_prompts[0].scene_id == new_scene.id
    assert new_prompts[0].locked_layers_json == ["style"]
    # Deep copy: mutating the clone's prompt must not touch the source.
    new_prompts[0].layers_json["scene_description"] = "changed"
    assert db.prompts_by_scene["scene-1"][0].layers_json == original_layers

    new_assets = added["SceneAsset"]
    assert len(new_assets) == 1
    assert new_assets[0].scene_id == new_scene.id
    # Media is shared by id, and the stale job link is dropped.
    assert new_assets[0].media_asset_id == "media-img-1"
    assert new_assets[0].generation_job_id is None


def test_clone_does_not_move_source_media():
    db = _build_db()
    clone_project(db, source=db.source, owner_id="owner-2")
    # SceneAsset rows keep pointing at the same media id; the source still owns it.
    assert db.assets_by_scene["scene-1"][0].media_asset_id == "media-img-1"
    assert db.source.id == "src"
