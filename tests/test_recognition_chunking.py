import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import wave

from mmd_mouth.recognition import worker
from mmd_mouth.recognition.pipeline import VoskPipelineError, run_vosk_pipeline
from mmd_mouth.recognition.vosk_backend import VoskModelSpec


class RecognitionChunkingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.audio = self.root / "sample.wav"
        with wave.open(str(self.audio), "wb") as wav_file:
            wav_file.setparams((1, 2, 1000, 0, "NONE", "not compressed"))
            wav_file.writeframes(b"".join(bytes((second, 0)) * 1000 for second in range(80)))
        phonemizer = patch("mmd_mouth.recognition.pipeline.phonemize_words", return_value=[])
        phonemizer.start()
        self.addCleanup(phonemizer.stop)

    def spec(self, name, *, enabled=True):
        path = self.root / name
        path.mkdir(exist_ok=True)
        return VoskModelSpec(name, "en-US", str(path), enabled=enabled)

    def fake_vosk(self, transcripts):
        models = []
        decoders = []

        def load_model(path):
            name = Path(path).resolve().name
            models.append(name)
            return name

        class Decoder:
            def __init__(self, model, rate):
                self.model = model
                self.rate = rate
                self.start = None
                self.end = None
                self.frames = 0
                self.index = sum(decoder.model == model for decoder in decoders)
                decoders.append(self)

            def AcceptWaveform(self, data):
                if self.start is None:
                    self.start = data[0]
                self.end = data[-2]
                self.frames += len(data) // 2
                return False

            def FinalResult(self):
                result = transcripts(self.model, self.index)
                return json.dumps({"result": [dict(word=w, start=s, end=e, conf=c) for w, s, e, c in result]})

        vosk = types.SimpleNamespace(Model=load_model, KaldiRecognizer=Decoder)
        return patch.dict(sys.modules, {"vosk": vosk}), models, decoders

    def test_cli_aggregates_reference_and_keeps_absolute_overlap_timings(self):
        def transcripts(model, index):
            if model == "confidence":
                return [("other", 0.25, 0.5, 0.99)]
            if index == 0:
                return [("hello", 0.25, 0.5, 0.3), ("split", 29.75, 30.25, 0.3)]
            return [("split", 0.75, 1.25, 0.3), ("world", 4.0, 4.5, 0.3)]

        job_path = self.root / "job.json"
        output = self.root / "output.json"
        progress = self.root / "progress.json"
        specs = [self.spec(name) for name in ("confidence", "reference")]
        job_path.write_text(json.dumps({
            "audio_path": str(self.audio), "start_sec": 5, "end_sec": 40,
            "models": [spec.to_dict() for spec in specs],
            "reference_text": "hello split world", "progress_path": str(progress),
        }), encoding="utf-8")
        updates = []
        write_json_atomic = worker._write_json_atomic

        def record_update(path, value):
            write_json_atomic(path, value)
            if path == progress:
                updates.append(json.loads(path.read_text(encoding="utf-8")))

        fake, models, decoders = self.fake_vosk(transcripts)
        with fake, patch.object(worker, "_write_json_atomic", side_effect=record_update):
            self.assertEqual(worker.main(["--job", str(job_path), "--output", str(output)]), 0)

        result = json.loads(output.read_text(encoding="utf-8"))
        self.assertTrue(result["ok"])
        document = result["document"]
        self.assertEqual(document["model_id"], "reference")
        self.assertEqual(document["selected_candidate_id"], "segment-0001:reference")
        self.assertEqual(document["audio_duration_sec"], 35.0)
        self.assertEqual(len(document["candidates"]), 2)
        for candidate in document["candidates"]:
            self.assertEqual((candidate["start_sec"], candidate["end_sec"]), (5, 40))
        self.assertEqual(
            [(word["text"], word["start_sec"], word["end_sec"]) for word in document["words"]],
            [("hello", 5.25, 5.5), ("split", 34.75, 35.25), ("world", 38.0, 38.5)],
        )
        self.assertEqual(models, ["confidence", "reference"])
        self.assertEqual(
            [(decoder.start, decoder.end, decoder.frames) for decoder in decoders],
            [(5, 35, 31000), (34, 39, 6000)] * 2,
        )
        boundaries = list(dict.fromkeys((u["stage"], u["completed"]) for u in updates))
        self.assertEqual(boundaries, [("RECOGNIZING", i) for i in range(5)] + [("FINALIZING", 4)])
        self.assertEqual(updates[-1], {"fraction": 1.0, "completed": 4, "total": 4, "stage": "FINALIZING"})
        self.assertEqual([u["fraction"] for u in updates], sorted(u["fraction"] for u in updates))
        self.assertEqual(list(self.root.glob(".progress.json.*.tmp")), [])

    def test_partial_failure_disqualifies_model_and_accounts_for_skipped_chunks(self):
        def transcripts(model, index):
            if model == "fails" and index == 1:
                raise Exception("decoder stopped")
            return [(model, 1.5, 2.0, 0.7)]

        specs = [self.spec("fails"), self.spec("disabled", enabled=False), self.spec("good")]
        fake, models, decoders = self.fake_vosk(transcripts)
        updates = []
        with fake:
            result = run_vosk_pipeline(
                str(self.audio), specs, on_progress=lambda *update: updates.append(update),
            )
            with self.assertRaisesRegex(VoskPipelineError, "Vosk chunk 2 failed"):
                # Reset mock decoder indices to repeat the same failure with no fallback model.
                decoders.clear()
                run_vosk_pipeline(str(self.audio), specs[:1])

        self.assertEqual(models, ["fails", "good", "fails"])
        self.assertEqual([candidate.model_id for candidate in result.document.candidates], ["good"])
        self.assertEqual([word.text for word in result.document.words], ["good"] * 3)
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0]["model_id"], "fails")
        self.assertIn("Vosk chunk 2 failed", result.errors[0]["error"])
        self.assertIn((0.5, 3, 6, "RECOGNIZING"), updates)
        self.assertEqual(updates[-1], (1.0, 6, 6, "FINALIZING"))

    def test_short_selected_region_stays_single_decode_when_sidecar_unwritable(self):
        fake, _, decoders = self.fake_vosk(lambda *_: [("word", 0.25, 0.5, 0.7)])
        blocked_directory = self.root / "blocked"
        blocked_directory.touch()
        with fake:
            result = worker.run_job({
                "audio_path": str(self.audio), "start_sec": 50, "end_sec": 120,
                "models": [self.spec("model").to_dict()],
                "progress_path": str(blocked_directory / "progress.json"),
            })

        self.assertTrue(result["ok"])
        self.assertEqual(len(decoders), 1)
        self.assertEqual((decoders[0].start, decoders[0].end, decoders[0].frames), (50, 79, 30000))
        self.assertEqual(result["document"]["words"][0]["start_sec"], 50.25)

    def test_progress_writer_throttles_only_intra_chunk_updates(self):
        path = self.root / "progress.json"
        write = worker._progress_writer(path)
        times = [0.0, 0.1, 0.3, 0.35, 0.36, 0.4]
        with patch.object(worker, "monotonic", side_effect=times), patch.object(worker, "_write_json_atomic") as writer:
            for fraction, completed, stage in [
                (0.0, 0, "RECOGNIZING"), (0.1, 0, "RECOGNIZING"),
                (0.2, 0, "RECOGNIZING"), (0.3, 0, "RECOGNIZING"),
                (0.5, 1, "RECOGNIZING"), (1.0, 2, "FINALIZING"),
            ]:
                write(fraction, completed, 2, stage)

        self.assertEqual([call.args[1]["fraction"] for call in writer.call_args_list], [0.0, 0.2, 0.5, 1.0])


if __name__ == "__main__":
    unittest.main()
