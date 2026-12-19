"""Snapshot one top-level VSE audio track without retaining scene edits."""

from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
import wave

import bpy

from .audio import CLIP_ID_KEY


@dataclass(frozen=True)
class TrackAudio:
    path: Path
    start_frame: int
    duration_sec: float
    digest: str


# Only the last static mix is retained. Never keep RNA references across edits.
_last_mix = None


def clear_mix_cache():
    global _last_mix
    _last_mix = None


def _file_stamp(path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _static_mix_key(scene, channel, directory, strips):
    # Current property values cannot describe animated or processed audio.
    if scene.animation_data is not None:
        return None
    sources = []
    for strip in strips:
        sound = strip.sound
        if strip.modifiers or strip.retiming_keys or sound.packed_file:
            return None
        path = Path(bpy.path.abspath(sound.filepath, library=sound.library))
        stamp = _file_stamp(path)
        if stamp is None:
            return None
        sources.append((
            sound.session_uid, path, stamp, sound.use_mono,
            strip.frame_start, strip.frame_final_start, strip.frame_final_end,
            strip.animation_offset_start, strip.animation_offset_end,
            strip.sound_offset, strip.volume, strip.pan, getattr(strip, "pitch_correction", None),
        ))
    return (
        scene.session_uid, channel, directory, scene.render.fps, scene.render.fps_base,
        scene.use_audio, scene.audio_volume, tuple(sources),
    )


def iter_track_strips(scene, channel):
    editor = scene.sequence_editor
    if editor is None or editor.channels[channel].mute:
        return
    yield from (
        strip for strip in editor.strips
        if strip.channel == channel and strip.type == "SOUND" and strip.sound
        and not strip.mute and not strip.get(CLIP_ID_KEY)
        and strip.frame_final_end > strip.frame_final_start
    )


def track_strips(scene, channel):
    return tuple(iter_track_strips(scene, channel))


def mix_track(scene, channel, cache_directory):
    global _last_mix
    strips = track_strips(scene, channel)
    if not strips:
        raise ValueError("The selected track has no unmuted sound strips.")
    start = int(min(s.frame_final_start for s in strips))
    end = int(max(s.frame_final_end for s in strips))
    if start < 0:
        raise ValueError("Audio before frame 0 cannot be mixed. Move the track to frame 0 or later.")
    directory = Path(cache_directory) / "audio"
    key = _static_mix_key(scene, channel, directory, strips)
    if key is not None and _last_mix is not None:
        previous_key, track, stamp = _last_mix
        if key == previous_key and stamp == _file_stamp(track.path):
            return track
    clear_mix_cache()
    directory.mkdir(parents=True, exist_ok=True)
    selected = set(strips)
    others = [s for s in scene.sequence_editor.strips if s not in selected and not s.mute]
    speakers = {obj.data for obj in scene.objects if obj.type == "SPEAKER" and not obj.data.muted}
    old_start, old_end = scene.frame_start, scene.frame_end
    old_preview = scene.use_preview_range
    with TemporaryDirectory(prefix="vse-", dir=directory) as temporary:
        wav_path = Path(temporary) / "track.wav"
        try:
            scene.use_preview_range = False
            scene.frame_end = max(old_end, end - 1)
            scene.frame_start = start
            scene.frame_end = end - 1
            for strip in others:
                strip.mute = True
            for speaker in speakers:
                if speaker.is_editable:
                    speaker.muted = True
                else:
                    raise ValueError("Mute linked scene speakers before generating from a track.")
            with bpy.context.temp_override(scene=scene):
                result = bpy.ops.sound.mixdown(
                    filepath=str(wav_path), check_existing=False, container="WAV",
                    codec="PCM", channels="MONO", format="S16", mixrate=16000,
                )
            if "FINISHED" not in result:
                raise ValueError("Blender could not mix the selected audio track.")
        finally:
            for strip in others:
                strip.mute = False
            for speaker in speakers:
                if speaker.is_editable:
                    speaker.muted = False
            scene.frame_end = max(scene.frame_end, old_start, old_end)
            scene.frame_start = old_start
            scene.frame_end = old_end
            scene.use_preview_range = old_preview
        try:
            with wave.open(str(wav_path), "rb") as wav:
                duration = wav.getnframes() / wav.getframerate()
                if duration <= 0:
                    raise ValueError("The selected audio track is empty.")
            with wav_path.open("rb") as wav:
                digest = file_digest(wav, "sha256").hexdigest()
        except (OSError, EOFError, wave.Error) as exc:
            raise ValueError("Blender did not export readable track audio.") from exc
        cached_path = directory / f"vse-{digest}.wav"
        # A changed cache file is untrusted even when its name still matches.
        wav_path.replace(cached_path)
    fps = scene.render.fps / scene.render.fps_base
    track = TrackAudio(cached_path, start, min(duration, (end - start) / fps), digest)
    stamp = _file_stamp(cached_path)
    if key is not None and stamp is not None:
        _last_mix = key, track, stamp
    return track
