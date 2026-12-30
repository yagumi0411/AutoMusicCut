"""波形测试仅使用临时生成的 PCM 样本，不依赖模型。"""
import tempfile
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

import app
from amc import detect, waveform


class WaveformTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.video = self.root / "sample.mp4"
        self.video.write_bytes(b"video")
        self.samples = np.full(4 * waveform.STEPS[-1] + 13, 12, dtype="<i2")
        self.samples[17] = -32000
        self.samples[80] = 21000
        self.samples[-1] = -64
        mock = patch.object(detect, "ffmpeg_extract_audio", side_effect=self.extract)
        self.extract_mock = mock.start()
        self.addCleanup(mock.stop)

    def extract(self, video, path, **kwargs):
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(self.samples.tobytes())

    def prepare(self, **kwargs):
        return waveform.prepare(self.root, self.video, lambda msg: None, **kwargs)

    def test_all_levels_and_tail(self):
        data = self.prepare()
        self.assertEqual(data["frames"], self.samples.size)
        folder = self.root / "waveform" / data["source"]
        for i, step in enumerate(waveform.STEPS):
            pairs = np.fromfile(folder / f"peaks_{i}.bin", "<i2").reshape(-1, 2)
            chunks = np.array_split(self.samples, np.arange(step, self.samples.size, step))
            np.testing.assert_array_equal(pairs, [(s.min(), s.max()) for s in chunks])
        result = waveform.read_range(self.root, self.video, 0, 30, 10)
        self.assertLessEqual(len(result["peaks"]), 20)
        self.assertEqual(min(result["peaks"]), -32000)
        self.assertEqual(max(result["peaks"]), 21000)
        self.assertEqual(waveform.read_range(self.root, self.video, .005, .01, 100)["peaks"], [12, 21000])

    def test_reuse_and_repair(self):
        data = self.prepare()
        folder = self.root / "waveform" / data["source"]
        peak = folder / "peaks_0.bin"
        original = peak.read_bytes()
        self.assertEqual(self.prepare(), data)
        peak.write_bytes(bytes(len(original)))
        self.prepare()
        self.assertEqual(peak.read_bytes(), original)
        (folder / "metadata.json").write_text("{")
        self.assertEqual(self.prepare(), data)
        self.assertEqual(self.extract_mock.call_count, 1)

    def test_audio_concurrency_and_corrupt_wav(self):
        with ThreadPoolExecutor(4) as pool:
            paths = list(pool.map(lambda _: detect.prepare_audio(self.root, self.video), range(4)))
        self.assertEqual(len(set(paths)), 1)
        self.assertEqual(self.extract_mock.call_count, 1)
        paths[0].write_bytes(b"broken")
        detect.prepare_audio(self.root, self.video)
        self.assertEqual(self.extract_mock.call_count, 2)
        self.video.write_bytes(b"new source")
        self.assertNotEqual(paths[0], detect.prepare_audio(self.root, self.video))

    def test_cancel_does_not_publish(self):
        with self.assertRaises(InterruptedError):
            self.prepare(wanted=lambda: False)
        self.assertIsNone(waveform.metadata(self.root, self.video))

    def test_task_reuse_and_view_api(self):
        tasks = []
        with patch.object(app, "ROOT", self.root), patch.object(app, "TASKS", {}), \
                patch.object(app, "_WAVE_JOBS", {}), patch.object(app, "_run_task", side_effect=lambda _, fn: tasks.append(fn)):
            client = TestClient(app.app)
            data = {"video": str(self.video), "client": "tab"}
            first = client.post("/api/waveform/prepare", json=data)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(client.post("/api/waveform/prepare", json=data).json(), first.json())
            self.assertEqual(len(tasks), 1)
            tasks[0]()
            params = dict(video=str(self.video), start=0, end=1, width=300)
            self.assertEqual(client.get("/api/waveform", params=params).status_code, 200)
            for bad in (dict(width=8193), dict(start=-1), dict(end=0), dict(end="inf")):
                self.assertEqual(client.get("/api/waveform", params={**params, **bad}).status_code, 400)
