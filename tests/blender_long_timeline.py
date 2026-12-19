"""Check main-thread work on a three-minute timeline without running Vosk."""

from pathlib import Path
import sys
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import bpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import mmd_mouth  # noqa: E402
from mmd_mouth import animation, blender_runtime, operators, properties  # noqa: E402
from mmd_mouth.constants import SCHEMA_VERSION  # noqa: E402


def main():
    mmd_mouth.register()
    scene = bpy.context.scene
    scene.render.fps = 30
    settings = scene.mmd_mouth
    face = bpy.context.active_object
    for name in ("Basis", *"AEIOU"):
        face.shape_key_add(name=name)
    ops = bpy.ops.mmd_mouth
    ops.add_model()
    ops.add_clip()
    profile = settings.model_profiles[0]
    clip = profile.clips[0]
    assert not ops.regenerate.poll() and not ops.recognize.poll()
    events = [
        dict(viseme_id="AEIOU"[i % 5], start_sec=i / 10, end_sec=i / 10 + 0.08,
             source_index=i, source_text=str(i))
        for i in range(1800)
    ]
    events[2], events[1000] = events[1000], events[2]
    document = dict(schema_version=SCHEMA_VERSION, events=events, audio_duration_sec=180)
    started = perf_counter()
    with patch.object(properties, "_event_key", wraps=properties._event_key) as key:
        blender_runtime._import_document(scene, profile, clip, {"document": document}, ROOT)
        assert key.call_count <= len(events), "import sorted partial events"
    imported = perf_counter() - started
    assert [e.source_index for e in clip.events] == list(range(len(events)))
    assert all(str(e.source_index) == e.source_text for e in clip.events)

    # On long repeating curves a balanced split must still preserve peaks.
    samples = [(i, (i % 20) / 20) for i in range(5400)]
    reduced = animation._reduce_curve_samples(samples)
    assert len(reduced) < len(samples) // 4
    assert all(abs(animation._sample_value_at(reduced, f) - v) <= 0.005 for f, v in samples)

    clip.active_event_index = 900
    with patch.object(properties, "_event_key", wraps=properties._event_key) as key:
        clip.events[900].weight = 0.42
        assert key.call_count == 0 and clip.status == "STALE"
        clip.events[900].start_sec = 190
        assert clip.active_event_index == len(events) - 1
        assert clip.events[-1].source_index == 900 and clip.events[-1].end_sec == 190
        clip.events[-1].start_sec = 0.01
        assert clip.active_event_index == 1 and clip.events[1].source_index == 900
        clip.events[0].start_sec = 1
        assert clip.active_event_index == 0 and clip.events[0].source_index == 900
        assert key.call_count < 60, "editing one row sorted the whole timeline"
    clip.events.move(10, 0)
    clip.active_event_index = 1
    assert ops.sort_events() == {"FINISHED"}
    assert clip.active_event_index == 0 and clip.events[0].source_index == 900
    assert ops.add_event() == {"FINISHED"}
    assert clip.active_event_index == len(events) and clip.events[-1].source == "MANUAL"
    assert ops.remove_event() == {"FINISHED"} and clip.event_count == len(events)

    clip.is_vse = True
    settings.audio_mode = "VSE"
    settings.use_reference_text = True
    settings.reference_text = "changed"
    clip.recognition_dirty = True
    assert not ops.remove_clip.poll() and not ops.recognize.poll()
    assert not ops.transcode_audio.poll() and ops.regenerate.poll()
    with (
        patch.object(operators, "prepare_track_audio", side_effect=AssertionError("mixed audio")),
        patch.object(operators, "start_recognition", side_effect=AssertionError("started worker")),
    ):
        started = perf_counter()
        assert ops.regenerate() == {"FINISHED"}
        generated = perf_counter() - started
        operator = SimpleNamespace(report=lambda *_: None)
        assert operators.MMDMOUTH_OT_generate.invoke(
            operator, bpy.context, SimpleNamespace(shift=True)
        ) == {"FINISHED"}
        assert clip.recognition_dirty and abs(clip.events[0].weight - 0.42) < 1e-6
        assert ops.clear_generated() == {"FINISHED"}
        started = perf_counter()
        assert ops.bake_all_keyframes() == {"FINISHED"}
        baked = perf_counter() - started
        assert ops.clear_generated() == {"FINISHED"}
    print(
        f"MMD_LONG_TIMELINE_OK events={len(events)} import={imported:.3f}s "
        f"regenerate={generated:.3f}s bake_all={baked:.3f}s", flush=True,
    )


main()
