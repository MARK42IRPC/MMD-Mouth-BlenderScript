"""Exercise actual Blender decoders and the optional FFmpeg fallback."""

from pathlib import Path
import shutil
import struct
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import wave

import aud
import bpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import mmd_mouth  # noqa: E402
from mmd_mouth import transcoding  # noqa: E402


def main():
    mmd_mouth.register()
    scene = bpy.context.scene
    with TemporaryDirectory() as directory:
        scene.mmd_mouth.cache_directory = directory
        directory = Path(directory)
        sound = aud.Sound.sine(440, 48000).limit(0, 1)
        formats = (
            ("mp3", aud.CONTAINER_MP3, aud.CODEC_MP3),
            ("aac", aud.CONTAINER_AAC, aud.CODEC_AAC),
            ("ogg", aud.CONTAINER_OGG, aud.CODEC_VORBIS),
            ("flac", aud.CONTAINER_FLAC, aud.CODEC_FLAC),
            ("ac3", aud.CONTAINER_AC3, aud.CODEC_AC3),
            ("mka", aud.CONTAINER_MATROSKA, aud.CODEC_OPUS),
        )
        for ext, container, codec in formats:
            sound.write(str(directory / f"input.{ext}"), 48000, aud.CHANNELS_MONO,
                        aud.FORMAT_S16, container, codec, 128000, 4096)
        source = directory / "input.au"
        samples = b"\x01\x00" * 8000
        source.write_bytes(struct.pack(">6I", 0x2E736E64, 24, len(samples), 3, 8000, 1) + samples)
        with wave.open(str(directory / "input.wav"), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(samples)
        for ext in (*[fmt[0] for fmt in formats], "au", "wav"):
            source = directory / f"input.{ext}"
            clip = SimpleNamespace(audio_path=str(source), transcoded_audio_path="",
                                   audio_transcode_error="", clip_id=ext)
            output = transcoding.ensure_compatible_audio(scene, clip)
            with wave.open(str(output), "rb") as wav:
                assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
                assert wav.getnframes() > 14000, ext
            print(f"MMD_AUDIO_FORMAT_OK {ext}", flush=True)
        if shutil.which("ffmpeg"):
            with patch.object(transcoding, "_export_pcm_wav", side_effect=transcoding.AudioTranscodeError("forced fallback")):
                transcoding._decode_wav(directory / "input.au", directory / "fallback.wav")
            assert transcoding._is_pcm16_wav(directory / "fallback.wav")
            print("MMD_AUDIO_FFMPEG_FALLBACK_OK", flush=True)


main()
