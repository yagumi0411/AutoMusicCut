import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from amc.transcript import RATE, Transcript


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.video = self.work / "test.mp4"
        self.video.write_bytes(b"video")
        self.item = Transcript(self.work, self.video, "auto")
        with wave.open(str(self.item.audio), "wb") as out:
            out.setparams((1, 2, RATE, 0, "NONE", ""))
            out.writeframes(b"\0\0" * (RATE * 60 + 1))

    def run_asr(self, results):
        with patch("amc.transcript.recognize.transcribe", side_effect=results) as asr:
            self.item.run(lambda msg: None)
            return asr.call_count

    def test_interrupted_audio_resumes_at_exact_sample(self):
        with self.assertRaises(RuntimeError):
            self.run_asr(["一", RuntimeError("interrupted")])
        part = self.item.snapshot()
        self.assertFalse(part["complete"])
        with self.item.lines.open("ab") as f:
            f.write(b'{"bad":\xff')
        self.assertEqual(self.run_asr(["二", ""]), 2)
        final = self.item.snapshot(part["count"])
        self.assertTrue(final["complete"])
        self.assertEqual(final["processed"], 60 + 1 / RATE)
        self.assertEqual(final["segments"][0]["start"], part["processed"])
        self.assertEqual(len(final["segments"]), 1)
        self.assertEqual(self.run_asr([]), 0)

    def test_language_and_source_isolation(self):
        self.run_asr(["a", "b", "c"])
        self.assertEqual(Transcript(self.work, self.video, "zh").snapshot()["count"], 0)
        self.video.write_bytes(b"changed video")
        self.assertFalse(Transcript(self.work, self.video, "auto").snapshot()["complete"])

    def test_bad_cache_is_recoverable(self):
        self.run_asr(["a", "b", "c"])
        self.item.lines.write_text('{"start":2,"end":3,"text":"bad"}')
        self.assertEqual(self.item.snapshot()["count"], 0)
        self.item.meta.write_text("null")
        self.assertFalse(self.item.snapshot()["complete"])
        self.assertEqual(self.run_asr(["a", "b", "c"]), 3)
        self.assertEqual(len(self.item.snapshot(99)["segments"]), 3)

    def test_long_recording_incremental_read(self):
        import json
        self.item.folder.mkdir(parents=True)
        step = 30 * RATE
        self.item.meta.write_text(json.dumps(dict(self.item.identity, frames=step * 720)))
        self.item.lines.write_text("".join(
            json.dumps(dict(start=i * step, end=(i + 1) * step, text=str(i))) + "\n"
            for i in range(720)))
        result = self.item.snapshot(719)
        self.assertTrue(result["complete"])
        self.assertEqual(result["segments"], [dict(start=21570, end=21600, text="719")])
