"""Optional Vosk backend.

This module does not import Vosk at module import time. It is intended to run
in an external worker environment where the ``vosk`` package is installed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from contextlib import contextmanager
import os
from pathlib import Path
import json
import math
import struct
from threading import RLock
from typing import Any, Callable, Dict, Iterator, Optional
import wave

from ..core.schema import RecognitionCandidate, WordSegment
from .model_assets import ModelAssetError, ensure_vosk_model_directory


class VoskBackendError(RuntimeError):
    """Raised when a Vosk job cannot be started or completed."""


_VOSK_CWD_LOCK = RLock()
_RECOGNITION_CHUNK_SECONDS = 30
_CHUNK_CONTEXT_SECONDS = 1
ChunkProgress = Callable[[int, float], None]


@contextmanager
def _open_wav_region(audio_path: str, start_sec: float, end_sec: Optional[float]):
    if not math.isfinite(start_sec) or start_sec < 0.0:
        raise ValueError("start_sec must be finite and non-negative")
    if end_sec is not None and not math.isfinite(end_sec):
        raise ValueError("end_sec must be finite")
    audio_file = Path(audio_path).expanduser()
    if not audio_file.is_file():
        raise VoskBackendError(f"audio file does not exist: {audio_file}")
    try:
        with wave.open(str(audio_file), "rb") as wav_file:
            if wav_file.getcomptype() != "NONE":
                raise VoskBackendError("audio must be an uncompressed PCM WAV")
            if wav_file.getsampwidth() != 2:
                raise VoskBackendError(
                    "audio must use 16-bit PCM samples for the first worker"
                )
            sample_rate = wav_file.getframerate()
            if wav_file.getnchannels() < 1 or sample_rate <= 0:
                raise VoskBackendError("audio has invalid channel or rate data")
            total_frames = wav_file.getnframes()
            start_frame = round(min(start_sec, total_frames / sample_rate) * sample_rate)
            end_frame = total_frames
            if end_sec is not None:
                end_frame = round(
                    min(max(start_sec, end_sec), total_frames / sample_rate) * sample_rate
                )
            if end_frame <= start_frame:
                raise VoskBackendError("audio segment is empty")
            yield wav_file, start_frame, end_frame
    except (wave.Error, EOFError, OSError) as exc:
        raise VoskBackendError(f"cannot read WAV file: {audio_file}") from exc


def _chunk_starts(wav_file, start_frame: int, end_frame: int) -> range:
    return range(start_frame, end_frame, _RECOGNITION_CHUNK_SECONDS * wav_file.getframerate())


def count_wav_chunks(audio_path: str, start_sec: float, end_sec: Optional[float]) -> int:
    """Count recognition chunks over the selected, frame-aligned region."""
    with _open_wav_region(audio_path, start_sec, end_sec) as region:
        return len(_chunk_starts(*region))


@contextmanager
def _vosk_model_argument(model_path: Path) -> Iterator[str]:
    """Yield a model argument that the Windows native layer can open.

    Vosk 0.3.45 passes the UTF-8 path bytes directly to its Windows native
    loader.  A non-ASCII absolute path can therefore fail even though Python
    itself can read the directory.  Loading ``.`` while the process is
    temporarily inside the model directory keeps the argument ASCII and lets
    the Windows filesystem resolve the Unicode working directory correctly.
    """

    resolved = model_path.resolve()
    if os.name != "nt" or str(resolved).isascii():
        yield str(resolved)
        return

    with _VOSK_CWD_LOCK:
        previous = Path.cwd()
        try:
            os.chdir(str(resolved))
            yield "."
        except OSError as exc:
            raise VoskBackendError(
                f"cannot enter Vosk model directory: {resolved}"
            ) from exc
        finally:
            os.chdir(str(previous))


@dataclass(frozen=True)
class VoskModelSpec:
    model_id: str
    language_code: str
    model_path: str
    archive_path: str = ""
    archive_sha256: str = ""
    calibration_bias: float = 0.0
    calibration_temperature: float = 1.0
    enabled: bool = True
    priority: int = 0

    @classmethod
    def from_dict(cls, value: Dict[str, Any]) -> "VoskModelSpec":
        required = ("model_id", "language_code", "model_path")
        missing = [key for key in required if not value.get(key)]
        if missing:
            raise ValueError(f"missing model fields: {', '.join(missing)}")
        return cls(
            model_id=str(value["model_id"]),
            language_code=str(value["language_code"]),
            model_path=str(value["model_path"]),
            archive_path=str(value.get("archive_path", "")),
            archive_sha256=str(value.get("archive_sha256", "")),
            calibration_bias=float(value.get("calibration_bias", 0.0)),
            calibration_temperature=float(
                value.get("calibration_temperature", 1.0)
            ),
            enabled=bool(value.get("enabled", True)),
            priority=int(value.get("priority", 0)),
        )

    def validate(self) -> None:
        if not self.model_id:
            raise ValueError("model_id is required")
        if not self.language_code:
            raise ValueError("language_code is required")
        if not self.model_path:
            raise ValueError("model_path is required")
        if self.calibration_temperature <= 0.0:
            raise ValueError("calibration_temperature must be positive")

    def to_dict(self) -> Dict[str, Any]:
        self.validate()
        return asdict(self)


def _clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    return max(minimum, min(maximum, value))


def _downmix_s16(raw: bytes, channels: int) -> bytes:
    if channels <= 1:
        return raw
    sample_count = len(raw) // 2
    if sample_count == 0:
        return b""
    samples = struct.unpack(f"<{sample_count}h", raw)
    mono = []
    for index in range(0, sample_count, channels):
        frame = samples[index : index + channels]
        mono.append(int(sum(frame) / len(frame)))
    return struct.pack(f"<{len(mono)}h", *mono)


def _read_vosk_result(
    payload: str,
    *,
    base_start_sec: float,
    language_code: str,
    model_id: str,
) -> list[WordSegment]:
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise VoskBackendError("Vosk returned invalid JSON") from exc

    words = []
    for item in data.get("result", []):
        text = str(item.get("word", "")).strip()
        if not text:
            continue
        start_sec = float(item.get("start", 0.0)) + base_start_sec
        end_sec = float(item.get("end", start_sec - base_start_sec))
        end_sec += base_start_sec
        raw_confidence = _clamp(float(item.get("conf", 0.0)))
        words.append(
            WordSegment(
                text=text,
                start_sec=max(0.0, start_sec),
                end_sec=max(start_sec, end_sec),
                confidence=raw_confidence,
                raw_confidence=raw_confidence,
                language_code=language_code,
                model_id=model_id,
            )
        )
    return words


class VoskRecognizer:
    """Loads Vosk models lazily and returns normalized word candidates."""

    def __init__(self, chunk_frames: int = 4000):
        self.chunk_frames = max(256, int(chunk_frames))
        self._vosk = None
        self._models: Dict[str, Any] = {}

    def _load_vosk(self):
        if self._vosk is not None:
            return self._vosk
        try:
            import vosk
        except ImportError as exc:
            raise VoskBackendError(
                "Vosk is not installed in the worker Python environment"
            ) from exc
        self._vosk = vosk
        return vosk

    def _load_model(self, spec: VoskModelSpec):
        spec.validate()
        model_path = Path(spec.model_path).expanduser()
        if not model_path.is_dir():
            if spec.archive_path:
                try:
                    model_path = ensure_vosk_model_directory(
                        model_path,
                        spec.archive_path,
                        archive_sha256=spec.archive_sha256,
                    )
                except ModelAssetError as exc:
                    raise VoskBackendError(str(exc)) from exc
            else:
                raise VoskBackendError(
                    f"Vosk model directory does not exist: {model_path}"
                )
        cache_key = str(model_path.resolve())
        if cache_key not in self._models:
            vosk = self._load_vosk()
            try:
                with _vosk_model_argument(model_path) as model_argument:
                    self._models[cache_key] = vosk.Model(model_argument)
            except Exception as exc:  # Vosk exposes backend-specific errors.
                raise VoskBackendError(
                    f"failed to load Vosk model: {model_path}"
                ) from exc
        return self._models[cache_key]

    def recognize_wav(
        self,
        audio_path: str,
        spec: VoskModelSpec,
        *,
        segment_id: str = "segment-0001",
        start_sec: float = 0.0,
        end_sec: Optional[float] = None,
        on_chunk_progress: ChunkProgress | None = None,
    ) -> RecognitionCandidate:
        """Decode 16-bit PCM in independent windows and return one region candidate."""
        words = []
        with _open_wav_region(audio_path, start_sec, end_sec) as region:
            wav_file, start_frame, end_frame = region
            model = self._load_model(spec)
            vosk = self._load_vosk()
            sample_rate = wav_file.getframerate()
            context_frames = _CHUNK_CONTEXT_SECONDS * sample_rate
            starts = _chunk_starts(*region)
            for index, chunk_start in enumerate(starts):
                chunk_end = min(chunk_start + starts.step, end_frame)
                decode_start = max(start_frame, chunk_start - context_frames)
                decode_end = min(end_frame, chunk_end + context_frames)
                wav_file.setpos(decode_start)
                try:
                    chunk_words = self._decode_chunk(
                        wav_file, vosk, model, spec, decode_start, decode_end - decode_start,
                        index, on_chunk_progress,
                    )
                except (VoskBackendError, OSError, EOFError, wave.Error):
                    raise
                except Exception as exc:  # Vosk raises plain Exception on native failures.
                    raise VoskBackendError(f"Vosk chunk {index + 1} failed: {exc}") from exc

                # Decode overlap for context; only the core owning a word's midpoint emits it.
                for word in chunk_words:
                    midpoint = (word.start_sec + word.end_sec) / 2.0
                    if (chunk_start == start_frame or midpoint >= chunk_start / sample_rate) and (
                        chunk_end == end_frame or midpoint < chunk_end / sample_rate
                    ):
                        words.append(word)
                if on_chunk_progress is not None:
                    on_chunk_progress(index + 1, 0.0)

        return RecognitionCandidate(
            candidate_id=f"{segment_id}:{spec.model_id}",
            segment_id=segment_id,
            language_code=spec.language_code,
            model_id=spec.model_id,
            start_sec=start_frame / sample_rate,
            end_sec=end_frame / sample_rate,
            words=words,
        )

    def _decode_chunk(
        self, wav_file, vosk, model, spec, decode_start, frame_count,
        index, on_chunk_progress,
    ) -> list[WordSegment]:
        sample_rate = wav_file.getframerate()
        words = []
        channels = wav_file.getnchannels()
        recognizer = vosk.KaldiRecognizer(model, sample_rate)
        if hasattr(recognizer, "SetWords"):
            recognizer.SetWords(True)

        def append_words(payload):
            words.extend(
                _read_vosk_result(
                    payload,
                    base_start_sec=decode_start / sample_rate,
                    language_code=spec.language_code,
                    model_id=spec.model_id,
                )
            )

        remaining = frame_count
        while remaining > 0:
            read_frames = min(self.chunk_frames, remaining)
            raw = wav_file.readframes(read_frames)
            if len(raw) != read_frames * channels * 2:
                raise VoskBackendError("WAV audio ended before the selected region")
            if channels > 1:
                raw = _downmix_s16(raw, channels)
            if recognizer.AcceptWaveform(raw):
                append_words(recognizer.Result())
            remaining -= read_frames
            if remaining and on_chunk_progress is not None:
                on_chunk_progress(index, (frame_count - remaining) / frame_count)
        append_words(recognizer.FinalResult())
        return words
