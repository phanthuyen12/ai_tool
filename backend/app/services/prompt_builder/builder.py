import re
from typing import Optional

from app.models.entities import Background, Character, CharacterRule, Project, Scene

PROMPT_LAYER_KEYS = [
    "global_rules",
    "character_rules",
    "background_rules",
    "scene_description",
    "continuity_instructions",
    "dialogue",
    "camera_instructions",
    "negative_constraints",
]

ASPECT_LABELS = {
    "9:16": "vertical 9:16",
    "16:9": "widescreen 16:9",
    "1:1": "square 1:1",
}

LANGUAGE_NAMES = {
    "en-US": "English",
    "en-GB": "British English",
    "vi-VN": "Vietnamese",
    "ja-JP": "Japanese",
    "ko-KR": "Korean",
    "zh-CN": "Mandarin Chinese",
}


LOCKED_CHARACTER_CLAUSE = (
    "LOCKED CHARACTER: only the single person shown in the character reference image may appear. "
    "Every frame must show exactly this same person: identical face, bone structure, eyes, skin tone, "
    "hairstyle and hair color, clothing, and age. Never swap, recast, duplicate, merge, or redesign the "
    "person - the character must never change between scenes or between the first and last frame of a clip."
)


def format_character_rules(
    character: Optional[Character],
    rule: Optional[CharacterRule],
    *,
    identity_lock: bool = False,
) -> str:
    if not character and not rule:
        return "Preserve natural presenter identity, realistic skin tone, and consistent wardrobe."
    parts: list[str] = []
    if character:
        desc = f"Subject: {character.name}"
        if character.age_appearance:
            desc += f", age appearance {character.age_appearance}"
        if character.role_title:
            desc += f", role: {character.role_title}"
        if character.description:
            desc += f" ({character.description})"
        parts.append(desc + ".")
    if rule:
        if rule.preserve_face:
            parts.append("Match the facial features and overall look shown in the character reference image.")
        if rule.preserve_hair_and_age:
            parts.append("Preserve original hairstyle and age appearance.")
        if identity_lock:
            parts.append(LOCKED_CHARACTER_CLAUSE)
        if rule.clothing_rule:
            parts.append(rule.clothing_rule.rstrip(".") + ".")
        if rule.preserve_skin_and_identity:
            parts.append("Maintain natural skin tone and identifying traits.")
        if rule.natural_movement_only:
            parts.append("Only subtle, natural human movement.")
        if rule.hand_gesture_level:
            parts.append(f"Hand gesture intensity: {rule.hand_gesture_level}.")
        if rule.custom_directives:
            parts.append(rule.custom_directives.strip())
    return " ".join(parts)


def format_background_rules(background: Optional[Background]) -> str:
    if not background:
        return "Maintain a clean, consistent studio environment and lighting."
    parts = [f"Environment: {background.name} ({background.style})."]
    if background.description:
        parts.append(background.description.strip())
    rules = background.preservation_rules_json or {}
    checks = [
        ("keep_desk_position", "Preserve exact desk and furniture placement"),
        ("keep_camera_angle", "Keep matching camera angle and framing"),
        ("keep_monitors", "Keep existing screens and background props intact"),
        ("keep_lighting", "Maintain identical ambient and key lighting"),
        ("keep_room_layout", "Do not alter room architecture or layout"),
        ("seat_character_properly", "Place the character naturally seated/positioned at the workstation"),
    ]
    enabled = [text for key, text in checks if rules.get(key)]
    if enabled:
        parts.append(". ".join(enabled) + ".")
    if rules.get("custom_rules"):
        parts.append(str(rules["custom_rules"]).strip())
    return " ".join(parts)


def compile_layers(layers: dict[str, str]) -> str:
    """Assemble non-empty layers in canonical order into a clean Flow2API prompt."""
    ordered = [layers.get(key, "").strip() for key in PROMPT_LAYER_KEYS]
    non_empty = [chunk for chunk in ordered if chunk]
    return "\n\n".join(non_empty)


def merge_locked_layers(
    generated: dict[str, str],
    existing_layers: Optional[dict[str, str]],
    locked_layers: Optional[list[str]],
) -> dict[str, str]:
    """Preserve user-locked layers verbatim when regenerating/recompiling prompts."""
    if not existing_layers or not locked_layers:
        return generated
    merged = dict(generated)
    for key in locked_layers:
        if key in PROMPT_LAYER_KEYS and key in existing_layers:
            merged[key] = existing_layers[key]
    return merged


def _extract_dialogue_speakers(dialogue: str) -> list[str]:
    lines = [
        line.strip()
        for line in (dialogue or "").splitlines()
        if re.match(r"^[\wÀ-ỹ][\wÀ-ỹ .'-]{0,40}\s*[:：]\s*.+$", line.strip())
    ]
    return list(dict.fromkeys(
        re.split(r"\s*[:：]\s*", line, maxsplit=1)[0].strip()
        for line in lines
    ))


def _format_name_list(names: list[str]) -> str:
    if len(names) <= 1:
        return names[0] if names else ""
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return ", ".join(names[:-1]) + f", and {names[-1]}"


_EMPTY_OPENING_ACTION = re.compile(
    r"\b(enter|enters|entering|walk\s+in|walks\s+in|walking\s+in|step\s+into|steps\s+into|"
    r"re-?enter|re-?enters|re-?entering|back\s+into\s+(the\s+)?(frame|shot|scene)|"
    r"return|returns|returning|come\s+back|comes\s+back|re-?appear|re-?appears)\b",
    re.IGNORECASE,
)


def is_empty_opening(character_action: Optional[str]) -> bool:
    """True when the scene's action implies the character is NOT in the opening frame.

    A clip whose opening frame is the previous clip's last frame can start with nobody in
    shot (character already left). If the action then brings the character in, image 1
    cannot anchor their identity, so the prompt must explicitly cast them from the
    character reference image instead of letting the model invent anyone.
    """
    return bool(_EMPTY_OPENING_ACTION.search(character_action or ""))


def _resolve_conversation_participants(project: Project, dialogue_speakers: list[str]) -> list[str]:
    """Return 2-3 participant names when in multi-character conversation mode or multi-speaker dialogue."""
    cfg = project.timeline_config_json or {}
    cfg_names = [str(n).strip() for n in (cfg.get("conversation_character_names") or []) if str(n).strip()]
    if 2 <= len(cfg_names) <= 3:
        return cfg_names
    if 2 <= len(dialogue_speakers) <= 3:
        return dialogue_speakers
    if "[MULTI_CHAR_DIALOGUE]" in (project.global_rules or "") or cfg.get("conversation_mode"):
        return cfg_names[:3] if len(cfg_names) >= 2 else ["Speaker 1", "Speaker 2"]
    return []


def camera_style_direction(project: Project) -> str:
    style = (project.timeline_config_json or {}).get("camera_style")
    if style == "handheld_selfie":
        return (
            "Front-facing handheld selfie POV at arm's length, looking into the lens. The recording phone is off-screen. "
            "One hand supports the camera; demonstrate products with the free hand. Allow only subtle, smooth hand sway "
            "during motion; keep the face and product sharp and comfortably in frame. No tripod lock, strong shake, "
            "snap reframing, zoom, or third-person view."
        )
    if style == "front_fixed":
        return (
            "Front-facing fixed camera on a table stand or tripod, eye-level medium-wide. Frame the face, both hands "
            "and the work surface with room for the scripted action. Match the approved master lens, height and framing. "
            "The camera does not follow the subject. No pans, zooms, or angle changes."
        )
    return ""


def _studio_camera(project: Project, participants: list[str]) -> str:
    rules = project.global_rules or ""
    explicit = camera_style_direction(project)
    if not explicit and not participants and not any(tag in rules for tag in ("[KOC_REVIEW]", "[CEO_EXPLAINER]", "[DEEP_WORK_MODE]")):
        return ""
    seating = f"Keep left-to-right seating in this order: {', '.join(participants)}. " if participants else ""
    return (explicit or (
        "Fixed eye-level medium-wide tripod shot. Keep all subjects and relevant props in frame with safe margins. "
        "Match the approved master camera axis, lens, camera height and subject scale. "
        "No cuts, pans, zoom, reframing or angle changes."
    )) + (f" {seating.strip()}" if seating else "")


def build_image_prompt_layers(
    *,
    scene: Scene,
    project: Project,
    character: Optional[Character],
    char_rule: Optional[CharacterRule],
    background: Optional[Background],
    is_master_scene: bool,
    has_prev_scene: bool = False,
    master_character_differs: bool = False,
    existing_layers: Optional[dict[str, str]] = None,
    locked_layers: Optional[list[str]] = None,
) -> tuple[dict[str, str], str]:
    """Build Prompt A (Image Generation) with 8 configurable layers."""
    aspect_text = ASPECT_LABELS.get(project.aspect_ratio, project.aspect_ratio)
    style_text = project.visual_style or "photorealistic"
    dialogue_speakers = _extract_dialogue_speakers(scene.dialogue or "")
    participants = _resolve_conversation_participants(project, dialogue_speakers)
    is_multi_person_dialogue = 2 <= len(participants) <= 3
    participants_text = _format_name_list(participants)

    if is_master_scene:
        continuity = (
            "Establish this frame as the Master Visual & Color Reference using the provided character and "
            "background reference images. Lock neutral-balanced studio color grading, white balance, exposure, "
            "contrast, and natural skin tones as the exact color baseline for all subsequent scenes. "
            "Blend lighting, shadows, and perspective seamlessly."
        )
    elif master_character_differs:
        continuity = (
            f"Use the approved Master Image to preserve the exact office layout, lighting, color grading, "
            f"white balance, color temperature, exposure, contrast, and camera perspective, while placing the newly "
            f"referenced character accurately for Scene {scene.scene_index:02d} with zero color shift. "
            "Do not recreate or alter the room environment."
        )
    else:
        prev_clause = (
            " Also stay visually and color-consistent with the previous approved scene frame."
            if has_prev_scene
            else ""
        )
        # The master frame is the room/color reference, but the character must stay the one
        # from the character reference. Without saying so explicitly, image models tend to
        # re-use the face of the master frame and recast the scene's character.
        continuity = (
            "Use the approved master image as the primary continuity reference for the environment and color, "
            "and use the character reference image as the only source for the person's identity. "
            "Strictly preserve the exact color grading, white balance, color temperature, exposure, contrast, "
            "saturation, and natural skin tones of the master image with zero color shift. "
            "Maintain the same character appearance, same workstation, same office layout, "
            "same lighting and matching camera angle. "
            "Never copy the face or clothing of the person in the master frame; keep the same person as the character reference. "
            f"Only modify the character's pose and action according to Scene {scene.scene_index:02d} requirements. "
            "Keep the room, furniture, props and lighting exactly as in the master/background reference - do not "
            f"redesign the set, but do follow this scene's described action within that same room.{prev_clause}"
        )

    if "[DEEP_WORK_MODE]" in (project.global_rules or ""):
        continuity += (
            " Keep the same worker, wardrobe, workstation, furniture, lighting, and camera composition. "
            "Change the worker's pose, position within the set, and the state of handled props as required by the action."
        )

    neg_parts = [
        "No extra people",
        "no style shift",
        "no color shift",
        "no white balance or exposure drift",
        "no text overlay",
        "no watermark",
        "no distorted anatomy",
        "no extra fingers or deformed hands",
        "no unnatural posture",
    ]
    if char_rule and char_rule.no_extra_characters and not is_multi_person_dialogue:
        neg_parts[0] = "Strictly single presenter only, no extra characters"
    elif is_multi_person_dialogue:
        neg_parts[0] = f"Show exactly the {len(participants)} seated conversation participants: {participants_text}"
    bg_rules = (background.preservation_rules_json if background else {}) or {}
    if bg_rules.get("no_extra_objects", True):
        neg_parts.append("no unnecessary added objects")

    generated = {
        "global_rules": (
            f"Create a {style_text} still frame using the provided character and environment references. "
            f"{project.global_rules.strip()}"
        ).strip(),
        "character_rules": format_character_rules(
            character, char_rule, identity_lock=not is_master_scene
        ),
        "background_rules": format_background_rules(background),
        "scene_description": (
            f"Scene {scene.scene_index:02d} ({scene.title}) - what this still must depict: "
            + (
                f"show {participants_text} seated comfortably together in the same frame, facing and interacting with one another naturally for a conversation. "
                if is_multi_person_dialogue
                else ""
            )
            + f"{scene.character_action or 'Presenter positioned calmly facing the camera.'} "
            "This scene description is the source of truth for the subject, pose, expression and action; "
            "the reference images must be adapted to it, never copied literally."
        ),
        "continuity_instructions": (
            f"{continuity} "
            "Reference images: image 1 is the approved master image (the room, lighting and color baseline); "
            "the following images are the character and/or background references. Each reference is a separate "
            "source - combine them into ONE new photo-realistic frame: take the room, background and lighting only "
            "from the background/master reference, and the person's face, hair, body and clothing only from the "
            "character reference. Do NOT reproduce any reference photo as-is, do NOT reuse the portrait's plain "
            "backdrop, crop or studio framing, and do NOT create a collage or split image. The output is a single "
            "image of this scene's action staged inside the chosen environment."
        ),
        "dialogue": "",  # Image prompt carries visual mood; spoken words live in Video Prompt B
        "camera_instructions": f"{_studio_camera(project, participants) or scene.camera_motion or 'Medium shot, eye-level camera'} {aspect_text}, {style_text} photography.",
        "negative_constraints": "Negative constraints: " + ", ".join(neg_parts) + ".",
    }
    final_layers = merge_locked_layers(generated, existing_layers, locked_layers)
    return final_layers, compile_layers(final_layers)


VIDEO_PROP_CONTINUITY = (
    "PROP CONTINUITY: Use image 1 as the opening inventory and layout, including objects carried over from the "
    "previous clip. Keep each untouched desk item in the same spot, orientation and condition. When a hand, "
    "body or lid blocks an item, it remains physically present and is revealed in the same state once uncovered. "
    "Only change an object's position or state through the scripted action. Show the full physical path when "
    "an object is carried in, placed, opened, or taken away. Preserve its resulting state through the final "
    "frame; do not reset to the master image. Maintain one persistent instance of each object: when an existing "
    "object moves, it leaves its original location and does not leave a copy behind. If the action refers to an "
    "object already present, reuse that exact instance rather than generating a second one. No flickering, "
    "disappearing, duplication, or unmentioned props."
)


def build_video_prompt_layers(
    *,
    scene: Scene,
    project: Project,
    character: Optional[Character],
    char_rule: Optional[CharacterRule],
    background: Optional[Background],
    has_previous_clip: bool = False,
    existing_layers: Optional[dict[str, str]] = None,
    locked_layers: Optional[list[str]] = None,
) -> tuple[dict[str, str], str]:
    """Build Prompt B (Video Generation) with 8 configurable layers.

    has_previous_clip=True means image 1 is the last frame of the previous clip (the
    opening frame of this clip), which needs its own identity/clothing lock because a
    frame taken while the character leaves or is partially out of shot can otherwise
    make the model invent a different person.
    """
    lang_label = LANGUAGE_NAMES.get(project.language, project.language)
    voice_desc = (
        (project.timeline_config_json or {}).get("voice_description")
        or (character.voice_style if character else "clear natural presenter voice")
    )
    clean_dialogue = (scene.dialogue or "").strip()
    speaker_names = _extract_dialogue_speakers(clean_dialogue)
    participants = _resolve_conversation_participants(project, speaker_names)
    is_multi_person_dialogue = 2 <= len(participants) <= 3
    participants_text = _format_name_list(participants)
    deep_work_mode = "[DEEP_WORK_MODE]" in (project.global_rules or "")

    if deep_work_mode:
        dialogue_layer = (
            "Completely silent performance: no speech, narration, lip movement, captions, or music. "
            "Follow the scene's physical action description exactly and perform every described action in order; "
            "silence does not mean stillness. Show clear, natural body movement and facial reactions, and do not "
            "remain seated motionless or substitute generic typing/focused-work behavior unless the scene explicitly asks for it. "
            "Use the established props and any new prop explicitly introduced by this scene. A new prop must first "
            "appear through the stated action (for example, carried in through the door), not pop into the opening frame. "
            "Do not invent any unmentioned props or actions."
        )
    elif project.voice_mode == "ai_generated" and clean_dialogue:
        if is_multi_person_dialogue:
            voices = (project.timeline_config_json or {}).get("conversation_voice_styles") or {}
            voice_cast = "; ".join(f"{name}: {voices[name]}" for name in participants if voices.get(name))
            dialogue_layer = (
                f"Create a natural {len(participants)}-person seated conversation in {lang_label}. "
                f"The {len(participants)} visible seated speakers are {participants_text}; keep each voice distinct "
                "and assign each line only to the speaker named before its colon. Use natural turn-taking, eye contact "
                "between speakers, accurate lip sync for the current speaker, and show the other seated listener(s) "
                "reacting quietly with subtle nods or expressions. Do not invent, omit, reorder, or repeat any words. "
                "Only the active speaker moves their lips; listeners keep their mouths at rest. "
                "Preserve each assigned voice's accent, pitch, timbre and pace between clips; never swap voices. "
                "Speak the lines exactly once in this continuous shot.\n"
                + (f"Fixed voice cast: {voice_cast}.\n" if voice_cast else "")
                + f"Dialogue:\n{clean_dialogue}"
            )
        else:
            dialogue_layer = (
                f"The character speaks ONLY in {lang_label} with a {voice_desc}. "
                f"Keep every spoken word in {lang_label}; do not switch languages, translate, paraphrase, or add extra speech. "
                "Speak the quoted dialogue for this scene exactly once, as a complete, self-contained line - start and finish "
                "it naturally within this clip. Continue the topic without repeating the previous scene, but do not recap, "
                "replay, or duplicate any line, and do not add a greeting or closing unless it is in the quote. "
                "Accurate lip synchronization to the exact dialogue, natural blinking, and subtle realistic gestures.\n"
                f'Spoken dialogue:\n"{clean_dialogue}"'
            )
    elif project.voice_mode == "silent":
        dialogue_layer = (
            "No spoken dialogue anywhere in this clip, no narration, no captions, ambient room tone only. "
            "Follow exactly the physical action described in the scene description above - do not add "
            "explanatory gestures, nodding, or presenter-style delivery unless explicitly described."
        )
    else:
        dialogue_layer = (
            "Silent presenter delivery: natural subtle breathing, blinking, and gentle nod/hand gestures, "
            "no spoken dialogue, ambient room tone only."
        )

    neg_parts = [
        "no scene transitions",
        "no sudden camera cuts",
        "no extra characters",
        "no appearance drift between scenes",
        "no color shift",
        "no white balance or exposure flicker",
        "no erratic or jerky motion",
        "no distorted hands or extra fingers",
        "no morphing objects or limbs",
        "no unnatural physics",
        "no face swap, no recast or mid-clip identity change",
    ]
    if is_multi_person_dialogue:
        neg_parts = [item for item in neg_parts if item != "no extra characters"]
        neg_parts.append(f"show only the {len(participants)} named conversation speakers; no additional people")
    if (char_rule is None or char_rule.no_auto_bgm) and "no background music" not in project.global_rules.lower():
        neg_parts.append("no background music")
    if project.voice_mode == "ai_generated" and clean_dialogue:
        neg_parts.append("clear speech")

    static_cam = char_rule.static_camera_on_speech if char_rule else True
    cam_text = (
        f"{scene.camera_motion or 'Static eye-level camera'}, locked tripod stability, smooth {scene.planned_duration_sec:.0f}s continuous shot."
        if static_cam
        else f"{scene.camera_motion or 'Subtle steady framing'}, continuous {scene.planned_duration_sec:.0f}s shot."
    )
    if studio_camera := _studio_camera(project, participants):
        cam_text = f"{studio_camera} One continuous {scene.planned_duration_sec:.0f}s shot."
    color_lock_clause = (
        " Color & tone lock: strictly match the exact color grading, white balance, color temperature, exposure, "
        "contrast, saturation, and skin tones of the supplied opening frame and approved master image from first "
        "frame to last frame — no auto-exposure shifts, no warming/cooling tint drift, no saturation jumps."
    )
    continuity_text = (
        "Veo R2V reference hierarchy: image 1 is the exact opening frame for this scene; remaining images are appearance/style anchors only. "
        "Keep the same presenter face, age, hair, clothing, and the same room/set as the approved master. "
        "Do not combine or alternate reference images, add characters, redesign the background, or change camera side. "
        "Use one continuous shot with the same framing and lighting. Speak the current scene's quoted line once only; never repeat or recap prior dialogue."
        if "veo" in (project.video_model or "").lower() and "r2v" in (project.video_model or "").lower()
        else "Preserve the original character appearance, clothing, background layout, camera position, and lighting as closely as possible throughout the clip."
    ) + color_lock_clause
    if has_previous_clip and not is_multi_person_dialogue:
        continuity_text += (
            " Opening-frame identity: image 1 is only the previous clip's final frame, which may show the character "
            "partly out of frame, turned away, or in motion (even fully out of shot, or with nobody in the frame). "
            "Treat it as a spatial, lighting and framing anchor only. The character reference image is the ONLY source "
            "for the person's identity: whenever the character is visible - including walking into or re-entering the "
            "frame - use exactly that face, hair, body, and clothing from the character reference. Keep the SAME person "
            "and the same room, and reconcile them so the clip reads as one continuous take of that exact person - never "
            "replace the character with a different person just because the opening frame shows less of the face, the "
            "body, or nobody at all."
        )
        if is_empty_opening(scene.character_action):
            continuity_text += (
                " Empty-opening cast lock: image 1 contains no person, which is expected - do NOT cast anyone from the "
                "background, reflections, background subjects, or props, and do NOT invent a stranger. If the action "
                "requires the character, the ONE character from the character reference image enters the frame "
                "naturally (from a side edge, past the camera, or by stepping into view), and their face, hair, skin "
                "tone, body build, and clothing must exactly match that character reference image and the approved "
                "master image - not a new person. If the action keeps the character out of frame, keep the frame empty "
                "of people; do not substitute a stand-in character."
            )
    if is_multi_person_dialogue:
        continuity_text += (
            f" Show all {len(participants)} seated participants ({participants_text}) together in the same scene; "
            "keep their seating positions and distinct appearances fixed and do not merge, swap, or drop any character."
        )

    motion_stability_clause = (
        " Motion stability: perform only smooth, physically plausible, unhurried movements; maintain anatomically "
        "accurate hands, fingers, limbs, and natural posture; keep hands and props naturally grounded with no "
        "sudden jerks, teleporting objects, or morphing."
    )
    action_performance_clause = (
        " Action performance: the scene description is the movement script. Visibly perform its actions in the stated order "
        "with clear changes in pose, hands, gaze, and facial expression; do not hold one static seated pose or replace "
        "the described sequence with generic working/typing. Keep the camera fixed if requested, while the subject remains active."
    )
    if deep_work_mode:
        action_performance_clause += (
            " Start from the opening pose and prop state. If directed, the same person may stand, turn, "
            "walk out and back in, reach, or handle props specified in the action. Carry forward their last position "
            "and state (for example, a closed box stays closed until opened). Follow the selected camera direction "
            "as the person moves. Preserve face, hair, clothing, lighting, and all set elements not touched by the action."
        )

    generated = {
        "global_rules": (
            "Animate the supplied approved reference image. "
            f"{project.global_rules.strip()}"
        ).strip(),
        "character_rules": format_character_rules(
            character, char_rule, identity_lock=not is_multi_person_dialogue
        ),
        "background_rules": (
            "Preserve the exact background environment, workstation, lighting, color grading, white balance, "
            "exposure, contrast, and framing from the reference image without any tint or brightness drift."
        ),
        "scene_description": (
            f"Action ({scene.planned_duration_sec:.1f}s): "
            f"{scene.character_action or 'Quiet focused work at the existing workstation.'} "
             "Perform the specified action sequence with only the props it calls for; do not substitute generic activity."
            + motion_stability_clause
            + action_performance_clause
            if deep_work_mode
            else f"Action ({scene.planned_duration_sec:.1f}s): {scene.character_action or 'Natural calm studio presentation.'}"
            + motion_stability_clause
            + action_performance_clause
        ),
        "continuity_instructions": f"{continuity_text}\n{VIDEO_PROP_CONTINUITY}",
        "dialogue": dialogue_layer,
        "camera_instructions": cam_text,
        "negative_constraints": "Constraints: " + ", ".join(neg_parts) + ".",
    }
    final_layers = merge_locked_layers(generated, existing_layers, locked_layers)
    return final_layers, compile_layers(final_layers)


def adjust_video_prompt_for_audio_filter_retry(
    prompt: str, attempt_number: int, keep_dialogue: bool
) -> str:
    """
    Implement Spec VIII.5 retry rule for PUBLIC_ERROR_AUDIO_FILTERED:
    - When user requested AI spoken narration (keep_dialogue=True), NEVER delete the dialogue;
      soften surrounding audio framing and request neutral clean speech acoustics.
    - Only add 'no dialogue, ambient sound only' when there is no spoken dialogue or TTS mode is external.
    """
    if not keep_dialogue:
        suffix = ", no dialogue, ambient sound only, no speech"
        if suffix not in prompt:
            return f"{prompt.rstrip()}\n\n{suffix.lstrip(', ')}"
        return prompt

    adjusted = prompt
    # Soften potentially trigger-heavy descriptive words outside quoted dialogue
    softened_words = {
        r"\bscream(?:ing)?\b": "speaking calmly",
        r"\bshout(?:ing)?\b": "explaining steadily",
        r"\bexplosive\b": "significant",
        r"\bcrash(?:ing)?\b": "sharp drop",
    }
    for pattern, repl in softened_words.items():
        adjusted = re.sub(pattern, repl, adjusted, flags=re.IGNORECASE)

    if attempt_number <= 2:
        hint = "Audio direction: calm neutral educational broadcast tone, clean studio speech audio, gentle natural room acoustics."
    else:
        hint = "Audio direction: very calm steady studio monologue, minimal ambient noise, clean neutral speech delivery."
    return f"{adjusted.rstrip()}\n\n{hint}"
