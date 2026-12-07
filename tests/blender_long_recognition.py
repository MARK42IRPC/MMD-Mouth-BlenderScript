"""Verify live progress and timestamps from a real worker on long speech."""

import os
from pathlib import Path
import sys
import time
import wave

import bpy

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = Path(os.environ.get("MMD_MOUTH_TEST_PACKAGE", ROOT)).resolve()
sys.path.insert(0, str(PACKAGE_ROOT))

import mmd_mouth
from mmd_mouth import blender_runtime as runtime


def main():
    mmd_mouth.register()
    scene = bpy.context.scene
    scene.render.fps = 30
    settings = scene.mmd_mouth
    cache = ROOT / "cache" / "long-recognition"
    cache.mkdir(parents=True, exist_ok=True)
    settings.cache_directory = str(cache)
    source = ROOT / "zh_vo_MAIN_YHX_2_7.wav"
    audio = cache / "repeated-speech.wav"
    with wave.open(str(source), "rb") as sample, wave.open(str(audio), "wb") as output:
        output.setparams(sample.getparams())
        speech = sample.readframes(sample.getnframes())
        repeats = 1 + int(68 * sample.getframerate() / sample.getnframes())
        output.writeframes(speech * repeats)

    mesh = bpy.context.active_object
    mesh.shape_key_add(name="Basis")
    for vowel in "AEIOU":
        mesh.shape_key_add(name=vowel).value = 0.0
    assert bpy.ops.mmd_mouth.add_model() == {"FINISHED"}
    assert bpy.ops.mmd_mouth.add_clip() == {"FINISHED"}
    clip = settings.model_profiles[0].clips[0]
    clip.audio_path = str(audio)
    clip.audio_offset_sec = 5.0
    clip.duration_sec = 62.0
    clip.start_frame = 90
    clip.language_code = "zh-CN"
    assert bpy.ops.mmd_mouth.generate() == {"FINISHED"}
    assert settings.is_busy and clip.status == "RUNNING"
    progress = []
    deadline = time.monotonic() + 150
    while settings.is_busy and time.monotonic() < deadline:
        scene.frame_set(90 + len(progress) % 17)
        runtime._poll_timer()
        if settings.is_busy and settings.recognition_total:
            progress.append((settings.recognition_progress, settings.recognition_total))
        time.sleep(0.04)
    if settings.is_busy:
        runtime.cancel_active(scene)
        raise AssertionError("worker timed out")
    assert clip.status == "BAKED", clip.last_error
    assert any(0 < fraction < 1 and total == 3 for fraction, total in progress), progress
    assert all(a[0] <= b[0] for a, b in zip(progress, progress[1:])), progress
    end_times = [event.end_sec for event in clip.events]
    assert min(end_times) >= 5 and max(end_times) > 65, (min(end_times), max(end_times))
    assert len(clip.assets) == 1 and clip.start_frame == 90
    print(f"MMD_LONG_RECOGNITION_OK chunks=3 progress_updates={len(progress)} events={len(clip.events)}", flush=True)


main()
