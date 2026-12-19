"""Blender operators for the first usable MMD Mouth workflow."""

from uuid import uuid4

import bpy
from bpy.props import StringProperty
from bpy.types import Operator

from .animation import (
    AnimationError,
    bake_profile_keyframes,
    best_mouth_mesh,
    generate_clip,
    is_mouth_mesh,
    missing_mouth_channels,
    mouth_key_names,
    mouth_meshes,
    remove_generated_assets,
    remove_profile_keyframe_bake,
    scan_mmd_bindings,
    set_mouth_bindings,
)
from .audio import remove_clip_audio
from .blender_runtime import (
    cancel_active,
    check_worker,
    is_recognition_active,
    prepare_track_audio,
    reconcile_runtime_state,
    reference_text,
    start_recognition,
)
from .constants import DEFAULT_LANGUAGE_CODE
from .core.timeline import VOWEL_CHANNELS
from .properties import batch_event_updates, sort_clip_events
from .recognition.runtime import WorkerRuntimeError
from .transcoding import AudioTranscodeError, transcode_clip_audio


def _active_profile(settings):
    if not settings.model_profiles:
        return None
    index = min(
        max(0, settings.active_model_index),
        len(settings.model_profiles) - 1,
    )
    return settings.model_profiles[index]


def _active_clip(profile, settings=None):
    if profile is None:
        return None
    if settings is not None and settings.audio_mode == "VSE":
        return next((clip for clip in profile.clips if clip.is_vse), None)
    if 0 <= profile.active_clip_index < len(profile.clips):
        clip = profile.clips[profile.active_clip_index]
        if not clip.is_vse:
            return clip
    return next((clip for clip in profile.clips if not clip.is_vse), None)


def _context_clip(context):
    settings = context.scene.mmd_mouth
    return _active_clip(_active_profile(settings), settings)


def _can_use_file_audio(context):
    settings = context.scene.mmd_mouth
    if is_recognition_active() or settings.audio_mode != "FILES":
        return False
    clip = _context_clip(context)
    return clip is not None and bool(clip.audio_path.strip())


def _initialize_clip(scene, clip):
    settings = scene.mmd_mouth
    clip.clip_id = uuid4().hex
    clip.language_code = settings.default_language_code or DEFAULT_LANGUAGE_CODE
    clip.generation_mode = settings.default_generation_mode
    clip.attack_ms = settings.default_attack_ms
    clip.release_ms = settings.default_release_ms
    clip.hold_ratio = settings.default_hold_ratio
    clip.start_frame = scene.frame_start
    clip.render_fps = scene.render.fps
    clip.render_fps_base = scene.render.fps_base
    clip.recognition_dirty = False


def _suggest_model_root(context):
    active = context.active_object
    if active is None:
        return None
    lineage = []
    current = active
    while current is not None:
        lineage.append(current)
        current = current.parent
    return next(
        (obj for obj in lineage if getattr(obj, "mmd_type", "") == "ROOT"),
        active if active.type == "MESH" else lineage[-1],
    )


def _report_missing(operator, profile):
    missing = missing_mouth_channels(profile)
    if missing:
        message = bpy.app.translations.pgettext_iface("Unmapped vowels: {}")
        operator.report({"WARNING"}, message.format(" / ".join(missing)))


def _scan_bindings(operator, profile):
    count = scan_mmd_bindings(profile)
    _report_missing(operator, profile)
    return count


class MMDMOUTH_OT_add_model(Operator):
    bl_idname = "mmd_mouth.add_model"
    bl_label = "Add Model"
    bl_description = "Add an MMD model profile"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        settings = context.scene.mmd_mouth
        profile = settings.model_profiles.add()
        profile.profile_id = uuid4().hex
        root = _suggest_model_root(context)
        profile.display_name = root.name if root is not None else (
            f"Model {len(settings.model_profiles)}"
        )
        profile.root_object = root
        profile.auto_discovered = False
        settings.active_model_index = len(settings.model_profiles) - 1
        return {"FINISHED"}


class MMDMOUTH_OT_remove_model(Operator):
    bl_idname = "mmd_mouth.remove_model"
    bl_label = "Remove Model"
    bl_description = "Remove the selected MMD model profile"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return bool(context.scene.mmd_mouth.model_profiles)

    def execute(self, context):
        settings = context.scene.mmd_mouth
        if is_recognition_active():
            self.report({"ERROR"}, "Cannot remove a model while recognition is running")
            return {"CANCELLED"}
        reconcile_runtime_state(context.scene)
        index = min(
            max(0, settings.active_model_index),
            len(settings.model_profiles) - 1,
        )
        profile = settings.model_profiles[index]
        remove_profile_keyframe_bake(profile)
        for clip in list(profile.clips):
            remove_generated_assets(clip)
            remove_clip_audio(context.scene, clip)
        settings.model_profiles.remove(index)
        settings.active_model_index = min(
            index,
            max(0, len(settings.model_profiles) - 1),
        )
        return {"FINISHED"}


class MMDMOUTH_OT_add_clip(Operator):
    bl_idname = "mmd_mouth.add_clip"
    bl_label = "Add Clip"
    bl_description = "Add a speech clip to the selected model"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        settings = context.scene.mmd_mouth
        return settings.audio_mode == "FILES" and _active_profile(settings) is not None

    def execute(self, context):
        settings = context.scene.mmd_mouth
        profile = _active_profile(settings)
        clip = profile.clips.add()
        clip.display_name = f"Clip {sum(not item.is_vse for item in profile.clips)}"
        _initialize_clip(context.scene, clip)
        profile.active_clip_index = len(profile.clips) - 1
        return {"FINISHED"}


class MMDMOUTH_OT_remove_clip(Operator):
    bl_idname = "mmd_mouth.remove_clip"
    bl_label = "Delete Clip"
    bl_description = "Delete the selected clip and all output owned by it"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        settings = context.scene.mmd_mouth
        return (
            not is_recognition_active()
            and settings.audio_mode == "FILES"
            and _context_clip(context) is not None
        )

    def execute(self, context):
        settings = context.scene.mmd_mouth
        profile = _active_profile(settings)
        if is_recognition_active():
            self.report({"ERROR"}, "Cannot remove a clip while recognition is running")
            return {"CANCELLED"}
        reconcile_runtime_state(context.scene)
        clip = _active_clip(profile, settings)
        index = next(i for i, item in enumerate(profile.clips) if item == clip)
        if remove_profile_keyframe_bake(profile):
            for other_clip in profile.clips:
                if other_clip.as_pointer() == clip.as_pointer():
                    continue
                other_clip.status = "RECOGNIZED" if other_clip.events else "DRAFT"
                other_clip.last_error = ""
        remove_generated_assets(clip)
        remove_clip_audio(context.scene, clip)
        profile.clips.remove(index)
        profile.active_clip_index = min(index, max(0, len(profile.clips) - 1))
        return {"FINISHED"}


class MMDMOUTH_OT_transcode_audio(Operator):
    bl_idname = "mmd_mouth.transcode_audio"
    bl_label = "Convert Audio"
    bl_description = "Convert the selected audio to a 16-bit PCM WAV cache"

    @classmethod
    def poll(cls, context):
        return _can_use_file_audio(context)

    def execute(self, context):
        clip = _context_clip(context)
        try:
            output_path = transcode_clip_audio(context.scene, clip)
        except AudioTranscodeError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        try:
            from .audio import AudioPreviewError, sync_clip_audio

            sync_clip_audio(context.scene, clip)
        except AudioPreviewError as exc:
            self.report({"WARNING"}, f"Audio converted, preview unavailable: {exc}")
        else:
            self.report({"INFO"}, f"Audio converted: {output_path.name}")
        return {"FINISHED"}


class MMDMOUTH_OT_add_event(Operator):
    bl_idname = "mmd_mouth.add_event"
    bl_label = "Add Timeline Event"
    bl_description = "Add a manually editable mouth timeline event"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return (
            not is_recognition_active()
            and _context_clip(context) is not None
        )

    def execute(self, context):
        clip = _context_clip(context)
        start_sec = float(clip.events[-1].end_sec) if clip.events else 0.0
        with batch_event_updates():
            event = clip.events.add()
            event.viseme_id = "A"
            event.start_sec = start_sec
            event.end_sec = start_sec + 0.1
            event.source = "MANUAL"
            event.source_text = "Manual"
            event.priority = 50
        clip.active_event_index = len(clip.events) - 1
        clip.event_count = len(clip.events)
        if clip.status in {"RECOGNIZED", "BAKED", "STALE"}:
            clip.status = "STALE"
        else:
            clip.status = "DRAFT"
        return {"FINISHED"}


class MMDMOUTH_OT_remove_event(Operator):
    bl_idname = "mmd_mouth.remove_event"
    bl_label = "Remove Timeline Event"
    bl_description = "Remove the selected mouth timeline event"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        clip = _context_clip(context)
        return not is_recognition_active() and clip is not None and bool(clip.events)

    def execute(self, context):
        clip = _context_clip(context)
        index = min(max(0, clip.active_event_index), len(clip.events) - 1)
        clip.events.remove(index)
        clip.active_event_index = min(index, max(0, len(clip.events) - 1))
        clip.event_count = len(clip.events)
        if clip.events and clip.status in {"RECOGNIZED", "BAKED", "STALE"}:
            clip.status = "STALE"
        elif not clip.events:
            clip.status = "DRAFT"
        return {"FINISHED"}


class MMDMOUTH_OT_sort_events(Operator):
    bl_idname = "mmd_mouth.sort_events"
    bl_label = "Sort Timeline"
    bl_description = "Sort mouth timeline events by start time"

    @classmethod
    def poll(cls, context):
        clip = _context_clip(context)
        return not is_recognition_active() and clip is not None and bool(clip.events)

    def execute(self, context):
        clip = _context_clip(context)
        sort_clip_events(clip)
        clip.event_count = len(clip.events)
        return {"FINISHED"}


class MMDMOUTH_OT_add_recognizer_model(Operator):
    bl_idname = "mmd_mouth.add_recognizer_model"
    bl_label = "Add Vosk Model"
    bl_description = "Register a local Vosk language model"

    def execute(self, context):
        settings = context.scene.mmd_mouth
        model = settings.recognizer_models.add()
        model.model_id = f"model-{len(settings.recognizer_models)}"
        model.display_name = "Vosk Model"
        model.language_code = settings.default_language_code or DEFAULT_LANGUAGE_CODE
        model.enabled = True
        return {"FINISHED"}


class MMDMOUTH_OT_remove_recognizer_model(Operator):
    bl_idname = "mmd_mouth.remove_recognizer_model"
    bl_label = "Remove Vosk Model"
    bl_description = "Remove the last registered Vosk model"

    @classmethod
    def poll(cls, context):
        return any(
            not model.is_bundled
            for model in context.scene.mmd_mouth.recognizer_models
        )

    def execute(self, context):
        settings = context.scene.mmd_mouth
        index = next(
            index
            for index in range(len(settings.recognizer_models) - 1, -1, -1)
            if not settings.recognizer_models[index].is_bundled
        )
        settings.recognizer_models.remove(index)
        return {"FINISHED"}


class MMDMOUTH_OT_check_worker(Operator):
    bl_idname = "mmd_mouth.check_worker"
    bl_label = "Check Runtime"
    bl_description = "Check the bundled speech runtime"

    def execute(self, context):
        settings = context.scene.mmd_mouth
        if check_worker(settings):
            self.report({"INFO"}, f"Worker ready: {settings.worker_display_name}")
            return {"FINISHED"}
        self.report({"ERROR"}, settings.worker_last_error or "Worker unavailable")
        return {"CANCELLED"}


class MMDMOUTH_OT_recognize(Operator):
    bl_idname = "mmd_mouth.recognize"
    bl_label = "Recognize Audio"
    bl_description = "Recognize the selected clip without blocking Blender"

    @classmethod
    def poll(cls, context):
        return _can_use_file_audio(context)

    def execute(self, context):
        settings = context.scene.mmd_mouth
        profile = _active_profile(settings)
        clip = _active_clip(profile, settings)
        try:
            task_id = start_recognition(context.scene, profile, clip)
        except (ValueError, WorkerRuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report({"INFO"}, f"Recognition started: {task_id[:8]}")
        return {"FINISHED"}


class MMDMOUTH_OT_scan_bindings(Operator):
    bl_idname = "mmd_mouth.scan_bindings"
    bl_label = "Scan Mouth Morphs"
    bl_description = "Automatically match vowel shape keys on the selected object or hierarchy"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        settings = context.scene.mmd_mouth
        profile = _active_profile(settings)
        return (
            not is_recognition_active()
            and profile is not None
            and profile.root_object is not None
        )

    def execute(self, context):
        profile = _active_profile(context.scene.mmd_mouth)
        try:
            count = _scan_bindings(self, profile)
        except AnimationError as exc:
            self.report({"WARNING"}, bpy.app.translations.pgettext_iface(str(exc)))
            return {"FINISHED"}
        if not missing_mouth_channels(profile):
            self.report({"INFO"}, f"Found {count} mouth morph bindings")
        return {"FINISHED"}


def _mapping_meshes(context):
    profile = _active_profile(context.scene.mmd_mouth)
    return mouth_meshes(profile.root_object if profile else None)


def _search_mapping_meshes(self, context, _query):
    cache = getattr(self, "_mapping_cache", None)
    if cache is None:
        return [obj.name for obj in _mapping_meshes(context)]
    if "meshes" not in cache:
        cache["meshes"] = [obj.name for obj in _mapping_meshes(context)]
    return cache["meshes"]


def _valid_mapping_target(obj, root):
    if not is_mouth_mesh(obj):
        return False
    while obj is not None:
        if obj == root:
            return True
        obj = obj.parent
    return False


def _mapping_mesh(self, context):
    profile = _active_profile(context.scene.mmd_mouth)
    obj = bpy.data.objects.get(self.mesh)
    if profile and _valid_mapping_target(obj, profile.root_object):
        return obj
    return None


def _mapping_key_search(self, context, _query):
    target = _mapping_mesh(self, context)
    cache = getattr(self, "_mapping_cache", None)
    if target is None or cache is None:
        return mouth_key_names(target)
    if target.session_uid not in cache:
        cache[target.session_uid] = mouth_key_names(target)
    return cache[target.session_uid]


class MMDMOUTH_OT_map_vowels(Operator):
    bl_idname = "mmd_mouth.map_vowels"
    bl_label = "Map Vowels"
    bl_description = "Choose a target mesh and assign its shape keys to A, E, I, O, and U"
    bl_options = {"UNDO"}

    mesh: StringProperty(name="Target Mesh", search=_search_mapping_meshes, options={"SKIP_SAVE"})
    a: StringProperty(name="A", search=_mapping_key_search, options={"SKIP_SAVE"})
    e: StringProperty(name="E", search=_mapping_key_search, options={"SKIP_SAVE"})
    i: StringProperty(name="I", search=_mapping_key_search, options={"SKIP_SAVE"})
    o: StringProperty(name="O", search=_mapping_key_search, options={"SKIP_SAVE"})
    u: StringProperty(name="U", search=_mapping_key_search, options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return MMDMOUTH_OT_scan_bindings.poll(context)

    def invoke(self, context, _event):
        profile = _active_profile(context.scene.mmd_mouth)
        self._mapping_cache = {}
        target = next(
            (b.target_object for b in profile.bindings
             if _valid_mapping_target(b.target_object, profile.root_object)),
            None,
        )
        if target is None:
            target, matches = best_mouth_mesh(profile.root_object)
        else:
            matches = {b.viseme_id: b.target_key_name for b in profile.bindings
                       if b.enabled and b.target_object == target}
        if target is None:
            self.report({"WARNING"}, bpy.app.translations.pgettext_iface(
                "No mesh with relative shape keys was found."
            ))
            return {"CANCELLED"}
        self.mesh = target.name
        for channel in VOWEL_CHANNELS:
            setattr(self, channel.lower(), matches.get(channel, ""))
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop(self, "mesh")
        fields = layout.column(align=True)
        fields.enabled = _mapping_mesh(self, context) is not None
        for channel in sorted(VOWEL_CHANNELS):
            fields.prop(self, channel.lower())

    def execute(self, context):
        profile = _active_profile(context.scene.mmd_mouth)
        target = _mapping_mesh(self, context)
        matches = {channel: getattr(self, channel.lower()) for channel in VOWEL_CHANNELS
                   if getattr(self, channel.lower())}
        if target is None or not matches:
            message = "Choose a target mesh and at least one shape key."
            self.report({"ERROR"}, bpy.app.translations.pgettext_iface(message))
            return {"CANCELLED"}
        try:
            set_mouth_bindings(profile, target, matches)
        except AnimationError as exc:
            self.report({"ERROR"}, bpy.app.translations.pgettext_iface(str(exc)))
            return {"CANCELLED"}
        _report_missing(self, profile)
        return {"FINISHED"}


def _needs_recognition(settings, clip, track):
    if not clip.events:
        return True
    if track is None and not clip.audio_path.strip():
        return False
    return (
        clip.recognition_dirty
        or clip.used_reference_text != reference_text(settings)
        or (track is not None and clip.audio_hash != track.digest)
    )


def _execute_generate(operator, context, *, reuse_timeline=False):
    scene = context.scene
    settings = scene.mmd_mouth
    profile = _active_profile(settings)
    clip = _active_clip(profile, settings)
    if reuse_timeline and (clip is None or not clip.events):
        operator.report({"WARNING"}, "No timeline events")
        return {"CANCELLED"}
    try:
        if not profile.bindings or profile.binding_status == "UNSCANNED":
            _scan_bindings(operator, profile)
        track = None
        if not reuse_timeline and settings.audio_mode == "VSE":
            track = prepare_track_audio(scene)
        if clip is None:
            clip = profile.clips.add()
            clip.is_vse = True
            clip.display_name = "Sequencer Audio"
            _initialize_clip(scene, clip)
        if not reuse_timeline and _needs_recognition(settings, clip, track):
            task_id = start_recognition(
                scene, profile, clip, generate_after_recognition=True, track=track,
            )
            operator.report({"INFO"}, f"Mouth generation started: {task_id[:8]}")
            return {"FINISHED"}
        if track is not None:
            if clip.start_frame != track.start_frame:
                clip.start_frame = track.start_frame
            clip.duration_sec = track.duration_sec
        generated = generate_clip(scene, profile, clip)
    except (AnimationError, OSError, RuntimeError, ValueError) as exc:
        if clip is not None:
            clip.status = "ERROR"
            clip.last_error = str(exc)
        message = bpy.app.translations.pgettext_iface(str(exc))
        operator.report({"ERROR"}, message)
        return {"CANCELLED"}
    operator.report({"INFO"}, f"Generated {generated} animation owner(s)")
    return {"FINISHED"}


def _can_generate(context):
    settings = context.scene.mmd_mouth
    profile = _active_profile(settings)
    if is_recognition_active() or profile is None or profile.root_object is None:
        return False
    if settings.audio_mode == "VSE":
        return True
    clip = _active_clip(profile, settings)
    return clip is not None and bool(clip.events or clip.audio_path.strip())


class MMDMOUTH_OT_generate(Operator):
    bl_idname = "mmd_mouth.generate"
    bl_label = "Generate / Regenerate Mouth"
    bl_description = (
        "Recognize audio when needed, then generate or update mouth animation. "
        "Shift-click to use only the current timeline, skipping audio and recognition"
    )

    @classmethod
    def poll(cls, context):
        return _can_generate(context)

    def invoke(self, context, event):
        return _execute_generate(self, context, reuse_timeline=event.shift)

    def execute(self, context):
        return _execute_generate(self, context)


class MMDMOUTH_OT_regenerate(Operator):
    bl_idname = "mmd_mouth.regenerate"
    bl_label = "Regenerate Mouth"
    bl_description = (
        "Replace generated mouth animation using the selected clip timeline"
    )

    @classmethod
    def poll(cls, context):
        clip = _context_clip(context)
        return _can_generate(context) and clip is not None and bool(clip.events)

    def execute(self, context):
        return _execute_generate(self, context, reuse_timeline=True)


class MMDMOUTH_OT_bake_all_keyframes(Operator):
    bl_idname = "mmd_mouth.bake_all_keyframes"
    bl_label = "Bake All Keyframes"
    bl_description = (
        "Regenerate every mouth clip on the active model as editable shape-key keyframes"
    )
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        settings = context.scene.mmd_mouth
        profile = _active_profile(settings)
        return (
            not is_recognition_active()
            and profile is not None
            and profile.root_object is not None
            and any(clip.events for clip in profile.clips)
        )

    def execute(self, context):
        settings = context.scene.mmd_mouth
        profile = _active_profile(settings)
        try:
            if not profile.bindings or profile.binding_status == "UNSCANNED":
                _scan_bindings(self, profile)
            clip_count, action_count = bake_profile_keyframes(
                context.scene,
                profile,
            )
        except (AnimationError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report(
            {"INFO"},
            f"Baked {clip_count} clip(s) into {action_count} editable Action(s)",
        )
        return {"FINISHED"}


class MMDMOUTH_OT_clear_generated(Operator):
    bl_idname = "mmd_mouth.clear_generated"
    bl_label = "Clear Generated Animation"
    bl_description = "Remove animation assets owned by the selected clip"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        settings = context.scene.mmd_mouth
        profile = _active_profile(settings)
        clip = _active_clip(profile, settings)
        return (
            not is_recognition_active()
            and clip is not None
            and (bool(clip.assets) or bool(profile.keyframe_assets))
        )

    def execute(self, context):
        profile = _active_profile(context.scene.mmd_mouth)
        clip = _context_clip(context)
        had_profile_keyframes = bool(profile.keyframe_assets)
        remove_profile_keyframe_bake(profile)
        remove_generated_assets(clip)
        clips_to_reset = profile.clips if had_profile_keyframes else (clip,)
        for item in clips_to_reset:
            item.status = "RECOGNIZED" if item.events else "DRAFT"
            item.last_error = ""
        self.report({"INFO"}, "Generated mouth animation cleared")
        return {"FINISHED"}


class MMDMOUTH_OT_cancel(Operator):
    bl_idname = "mmd_mouth.cancel"
    bl_label = "Cancel"
    bl_description = "Cancel the running recognition task"

    @classmethod
    def poll(cls, context):
        return (
            is_recognition_active()
            or context.scene.mmd_mouth.is_busy
        )

    def execute(self, context):
        if cancel_active(context.scene):
            self.report({"INFO"}, "Recognition cancelled")
            return {"FINISHED"}
        return {"CANCELLED"}


CLASSES = (
    MMDMOUTH_OT_add_model,
    MMDMOUTH_OT_remove_model,
    MMDMOUTH_OT_add_clip,
    MMDMOUTH_OT_remove_clip,
    MMDMOUTH_OT_transcode_audio,
    MMDMOUTH_OT_add_event,
    MMDMOUTH_OT_remove_event,
    MMDMOUTH_OT_sort_events,
    MMDMOUTH_OT_add_recognizer_model,
    MMDMOUTH_OT_remove_recognizer_model,
    MMDMOUTH_OT_check_worker,
    MMDMOUTH_OT_recognize,
    MMDMOUTH_OT_scan_bindings,
    MMDMOUTH_OT_map_vowels,
    MMDMOUTH_OT_generate,
    MMDMOUTH_OT_regenerate,
    MMDMOUTH_OT_bake_all_keyframes,
    MMDMOUTH_OT_clear_generated,
    MMDMOUTH_OT_cancel,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)


__all__ = ["register", "unregister"]
