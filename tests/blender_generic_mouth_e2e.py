"""Install the dist ZIP and exercise generic mesh mouth animation in Blender."""

import os
from pathlib import Path
from types import SimpleNamespace

import bpy


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "dist-addon" / "MMDmouth-0.6.3.zip"
AUTO = dict(zip("AEIOU", ("Mouth_A", "VISeme-E", "I", "oo", "Vowel U")))
CUSTOM = dict(zip("AEIOU", ("Wide Jaw", "Side Smile", "Grin", "Round Lips", "Pucker")))


def face(name, names, x):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([(-1, 0, 0), (1, 0, 0), (0, 0, 1)], [], [(0, 1, 2)])
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    obj.location.x = x
    obj.shape_key_add(name="Basis")
    for i, key_name in enumerate(names, start=1):
        key = obj.shape_key_add(name=key_name)
        key.data[2].co.z += i * 0.2
        key.value = 0.0
    return obj


def add_profile(obj):
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    assert bpy.ops.mmd_mouth.add_model() == {"FINISHED"}
    settings = bpy.context.scene.mmd_mouth
    return settings.model_profiles[settings.active_model_index]


def binding_names(profile):
    return {b.viseme_id: b.target_key_name for b in profile.bindings}


def run():
    assert bpy.ops.preferences.addon_install(filepath=str(ARCHIVE)) == {"FINISHED"}
    assert bpy.ops.preferences.addon_enable(module="mmd_mouth") == {"FINISHED"}
    import mmd_mouth
    from mmd_mouth.operators import _mapping_key_search, _search_mapping_meshes

    installed = Path(bpy.utils.user_resource("SCRIPTS")).resolve()
    assert Path(mmd_mouth.__file__).resolve().is_relative_to(installed)
    assert bpy.ops.mmd_mouth.check_worker() == {"FINISHED"}

    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    scene = bpy.context.scene
    scene.render.fps = 30
    parent = bpy.data.objects.new("Plain Parent", None)
    bpy.context.collection.objects.link(parent)
    auto = face("Auto Face", AUTO.values(), -3)
    auto.parent = parent
    auto_profile = add_profile(auto)
    assert auto_profile.root_object == auto, "plain parent captured the selected mesh"
    assert bpy.ops.mmd_mouth.scan_bindings() == {"FINISHED"}
    assert binding_names(auto_profile) == AUTO
    assert auto_profile.binding_status == "VALID"

    partial = face("Partial Face", ("Mouth A", "Smile"), 0)
    partial_profile = add_profile(partial)
    assert bpy.ops.mmd_mouth.scan_bindings() == {"FINISHED"}
    assert partial_profile.binding_status == "WARNING"
    assert binding_names(partial_profile) == {"A": "Mouth A"}

    custom = face("Custom Face", (*CUSTOM.values(), "Blink"), 3)
    profile = add_profile(custom)
    assert bpy.ops.mmd_mouth.scan_bindings() == {"FINISHED"}
    assert profile.binding_status == "ERROR" and not profile.bindings
    assert _search_mapping_meshes(None, bpy.context, "") == [custom.name]
    assert set(_mapping_key_search(SimpleNamespace(mesh=custom.name), bpy.context, "")) == {
        *CUSTOM.values(), "Blink"
    }

    def map_keys(mapping):
        return bpy.ops.mmd_mouth.map_vowels(
            mesh=custom.name, **{channel.lower(): key for channel, key in mapping.items()}
        )

    for invalid, message in (
        ({**CUSTOM, "E": CUSTOM["A"]}, "different shape key"),
        ({**CUSTOM, "E": "Basis"}, "non-Basis shape keys"),
    ):
        try:
            map_keys(invalid)
        except RuntimeError as exc:
            assert message in str(exc), str(exc)
        else:
            raise AssertionError(f"Invalid mapping accepted: {invalid}")
        assert not profile.bindings

    assert map_keys(CUSTOM) == {"FINISHED"}
    assert binding_names(profile) == CUSTOM and profile.binding_status == "VALID"
    assert bpy.ops.mmd_mouth.scan_bindings() == {"FINISHED"}
    assert profile.binding_status == "VALID" and binding_names(profile) == CUSTOM

    assert bpy.ops.mmd_mouth.add_clip() == {"FINISHED"}
    clip = profile.clips[0]
    clip.generation_mode = "BAKE"
    clip.start_frame = 1
    clip.duration_sec = 5.0
    for index, channel in enumerate(CUSTOM):
        event = clip.events.add()
        event.viseme_id = channel
        event.start_sec = index + 0.2
        event.end_sec = index + 0.8
        event.weight = 1.0
    assert bpy.ops.mmd_mouth.generate() == {"FINISHED"}
    assert clip.status == "BAKED" and len(clip.assets) == 1
    keys = custom.data.shape_keys.key_blocks
    for index, (channel, name) in enumerate(CUSTOM.items()):
        scene.frame_set(clip.start_frame + 30 * index + 15)
        assert keys[name].value > 0.75, (channel, name, keys[name].value)
        assert all(keys[other].value < 0.05 for other in (*CUSTOM.values(), "Blink")
                   if other != name), {key.name: key.value for key in keys}

    assert map_keys({**CUSTOM, "A": "Blink"}) == {"FINISHED"}
    assert not clip.assets and len(clip.events) == 5 and clip.status == "RECOGNIZED"
    assert bpy.ops.mmd_mouth.regenerate() == {"FINISHED"}
    scene.frame_set(clip.start_frame + 15)
    assert keys["Blink"].value > 0.75 and keys[CUSTOM["A"]].value < 0.05
    assert map_keys(CUSTOM) == {"FINISHED"}
    assert bpy.ops.mmd_mouth.regenerate() == {"FINISHED"}
    scene.frame_set(clip.start_frame + 15)
    scene.frame_end = 151
    blend = ROOT / "dist" / "generic-mouth-demo.blend"
    bpy.context.preferences.filepaths.save_version = 0
    assert bpy.ops.wm.save_as_mainfile(filepath=str(blend)) == {"FINISHED"}
    assert bpy.ops.wm.open_mainfile(filepath=str(blend)) == {"FINISHED"}
    scene = bpy.context.scene
    settings = scene.mmd_mouth
    assert binding_names(settings.model_profiles[settings.active_model_index]) == CUSTOM
    scene.frame_set(136)
    assert bpy.data.objects["Custom Face"].data.shape_keys.key_blocks[CUSTOM["U"]].value > 0.75
    print(f"GENERIC_MOUTH_E2E_OK Blender={bpy.app.version_string}; archive={ARCHIVE.name}; blend={blend.name}", flush=True)

    if not bpy.app.background:
        def open_dialog():
            assert bpy.ops.mmd_mouth.map_vowels("INVOKE_DEFAULT") == {"RUNNING_MODAL"}
            bpy.app.timers.register(exit_after_draw, first_interval=1.0)
            return None

        def exit_after_draw():
            print("GENERIC_MOUTH_DIALOG_OPENED", flush=True)
            bpy.ops.wm.quit_blender()
            return None

        bpy.app.timers.register(open_dialog, first_interval=0.5)


if __name__ == "__main__":
    try:
        run()
    except Exception:
        if not bpy.app.background:
            import traceback

            traceback.print_exc()
            os._exit(1)
        raise
