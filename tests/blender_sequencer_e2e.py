"""Verify the VSE/audio workflow using the installed add-on ZIP in Blender."""

import json
import os
from pathlib import Path
import sys
import time
import wave

import bpy

ROOT = Path(__file__).resolve().parents[1]
AUDIO = ROOT / "zh_vo_MAIN_YHX_2_7.wav"
ARCHIVE = ROOT / "dist-addon" / "MMDmouth-0.6.3.zip"


def wait(runtime):
    deadline = time.monotonic() + 120
    while runtime.is_recognition_active() and time.monotonic() < deadline:
        runtime._poll_timer()
        time.sleep(0.1)
    assert not runtime.is_recognition_active(), "recognition timed out"


def main():
    if os.environ.get("MMD_MOUTH_TEST_SOURCE"):
        sys.path.insert(0, str(ROOT))
        import mmd_mouth

        mmd_mouth.register()
    else:
        assert bpy.ops.preferences.addon_install(filepath=str(ARCHIVE)) == {"FINISHED"}
        assert bpy.ops.preferences.addon_enable(module="mmd_mouth") == {"FINISHED"}
    from mmd_mouth import blender_runtime as runtime

    scene = bpy.context.scene
    scene.render.fps = 30
    scene.frame_start = 3
    scene.frame_end = 240
    scene.use_preview_range = True
    scene.frame_preview_start = 22
    scene.frame_preview_end = 77
    scene.sync_mode = "NONE"
    settings = scene.mmd_mouth
    settings.cache_directory = str(ROOT / "cache" / "sequencer-e2e")
    for model in settings.recognizer_models:
        model.model_path = str(Path(settings.cache_directory) / "models" / model.model_id)
    obj = bpy.context.active_object
    obj.shape_key_add(name="Basis")
    for name in "AEIOU":
        obj.shape_key_add(name=name).value = 0
    bpy.ops.mmd_mouth.add_model()
    bpy.ops.mmd_mouth.add_clip()
    profile = settings.model_profiles[0]
    file_clip = profile.clips[0]
    assert file_clip.attack_ms == 100 and file_clip.release_ms == 200
    assert abs(file_clip.mouth_strength - 0.8) < 1e-6

    editor = scene.sequence_editor_create()
    first = editor.strips.new_sound("First", str(AUDIO), channel=2, frame_start=35)
    first.frame_final_start = 50
    first.frame_final_end = 115
    second = editor.strips.new_sound("Second", str(AUDIO), channel=2, frame_start=180)
    second.frame_final_end = 260
    other = editor.strips.new_sound("Other", str(AUDIO), channel=3, frame_start=110)
    settings.audio_mode = "VSE"
    settings.vse_channel = 2
    track = runtime.prepare_track_audio(scene)
    assert track.start_frame == 50 and abs(track.duration_sec - 7.0) < 0.002, track
    assert (scene.frame_start, scene.frame_end, scene.use_preview_range) == (3, 240, True)
    assert not other.mute and len(editor.strips) == 3
    with wave.open(str(track.path), "rb") as wav:
        rate = wav.getframerate()
        samples = wav.readframes(wav.getnframes())
        assert wav.getnchannels() == 1 and rate == 16000
    assert any(samples[:rate * 2]), "first strip missing"
    assert not any(samples[rate * 5:rate * 7]), "audio leaked from the other track into the gap"
    assert any(samples[rate * 10:]), "second strip missing"
    assert runtime.prepare_track_audio(scene) is track, "static track was mixed twice"
    first.volume = 0.4
    changed = runtime.prepare_track_audio(scene)
    assert changed.digest != track.digest, "strip volume change reused stale audio"
    first.volume = 1.0
    restored = runtime.prepare_track_audio(scene)
    assert restored.digest == track.digest

    settings.use_reference_text = True
    settings.reference_text = "你好，这是口型匹配测试。"
    assert bpy.ops.mmd_mouth.generate() == {"FINISHED"}
    assert settings.is_busy
    wait(runtime)
    clip = next(c for c in profile.clips if c.is_vse)
    assert clip.status == "BAKED", clip.last_error
    assert clip.start_frame == 50 and clip.events and clip.assets
    assert clip.used_reference_text == settings.reference_text
    assert scene.sync_mode == "FRAME_DROP" and len(editor.strips) == 3
    assert not file_clip.events and profile.active_clip_index == 0
    payload = json.loads(Path(clip.cache_path).read_text(encoding="utf-8"))
    assert settings.worker_reference_support and payload["document"]["selected_candidate_id"]
    path = clip.cache_path
    clip.events[0].weight = 0.42
    scene.sync_mode = "NONE"
    assert bpy.ops.mmd_mouth.generate() == {"FINISHED"}
    assert not settings.is_busy and clip.cache_path == path
    assert runtime.prepare_track_audio(scene) is restored, "timeline edit invalidated static audio"
    assert abs(clip.events[0].weight - 0.42) < 1e-6
    assert scene.sync_mode == "FRAME_DROP"
    scene.render.fps = 25
    assert runtime.prepare_track_audio(scene) is not restored, "FPS change reused stale audio"
    scene.render.fps = 30

    settings.audio_mode = "FILES"
    assert bpy.ops.mmd_mouth.add_event() == {"FINISHED"}
    assert len(file_clip.events) == 1
    profile.active_clip_index = 1
    assert bpy.ops.mmd_mouth.remove_clip() == {"FINISHED"}
    assert len(profile.clips) == 1 and profile.clips[0].is_vse
    assert not bpy.ops.mmd_mouth.remove_clip.poll()
    print("MMD_SEQUENCER_E2E_OK", bpy.app.version_string, len(profile.clips[0].events), flush=True)


main()
