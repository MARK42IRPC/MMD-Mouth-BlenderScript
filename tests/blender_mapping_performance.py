"""Exercise mapping callbacks on a large hierarchy with an existing timeline."""
import sys
from pathlib import Path
from types import SimpleNamespace
from time import perf_counter
from unittest.mock import patch

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mmd_mouth  # noqa: E402
from mmd_mouth import animation, operators, properties  # noqa: E402

mmd_mouth.register()
ctx = bpy.context
face = ctx.active_object
root = bpy.data.objects.new("Model", None)
ctx.scene.collection.objects.link(root)
for i in range(2000):
    obj = bpy.data.objects.new(f"Part{i}", None)
    obj.parent = root
face.name = "ZFace"
face.parent = root
for name in ("Basis", *"AEIOU", *(f"Key{i}" for i in range(300))):
    face.shape_key_add(name=name, from_mix=False)
ops = bpy.ops.mmd_mouth
ops.add_model()
profile = ctx.scene.mmd_mouth.model_profiles[0]
profile.root_object = root
ops.add_clip()
clip = profile.clips[0]
with properties.batch_event_updates():
    for i in range(1800):
        event = clip.events.add()
        event.start_sec = i / 10
        event.end_sec = i / 10 + 0.08
        event.viseme_id = "AEIOU"[i % 5]
context = SimpleNamespace(scene=ctx.scene, window_manager=SimpleNamespace(
    invoke_props_dialog=lambda *args, **kwargs: {"RUNNING_MODAL"}))
for bound in (False, True):
    dialog = SimpleNamespace()
    start = perf_counter()
    with patch.object(animation, "_objects_below", wraps=animation._objects_below) as walk:
        assert operators.MMDMOUTH_OT_map_vowels.invoke(dialog, context, None) == {"RUNNING_MODAL"}
        assert walk.call_count == (0 if bound else 1)
    opened = perf_counter()
    assert dialog.mesh == face.name
    with patch.object(animation, "_objects_below", side_effect=AssertionError("rescanned")):
        for i in range(5):
            assert operators._mapping_mesh(dialog, context) == face
            assert "Key299" in operators._mapping_key_search(dialog, context, "")
    searched = perf_counter()
    assert ops.map_vowels(mesh=face.name, **{c.lower(): c for c in "AEIOU"}) == {"FINISHED"}
    print("bound", bound, "open", opened-start, "5 searches", searched-opened,
          "confirm", perf_counter()-searched, flush=True)
    assert len(clip.events) == 1800
    if not bound:
        assert ops.generate() == {"FINISHED"}
        action = clip.assets[0].action_name
    else:
        assert clip.assets[0].action_name == action

other = bpy.data.objects.new("Outside", face.data)
dialog.mesh = other.name
assert operators._mapping_mesh(dialog, context) is None
assert operators._search_mapping_meshes(dialog, context, "") == [face.name]
assert ops.map_vowels(mesh=face.name, a="Key299") == {"FINISHED"}
assert not clip.assets and len(clip.events) == 1800
print("MAPPING_OK", flush=True)

if not bpy.app.background:
    def open_dialog():
        assert ops.map_vowels("INVOKE_DEFAULT") == {"RUNNING_MODAL"}
        print("MAPPING_DIALOG_OPENED", flush=True)

    def quit_test():
        bpy.ops.wm.quit_blender()

    bpy.app.timers.register(open_dialog, first_interval=0.5)
    bpy.app.timers.register(quit_test, first_interval=2.0)
