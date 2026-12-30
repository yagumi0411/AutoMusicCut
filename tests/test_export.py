"""导出配置、任务快照和本机 FFmpeg 集成测试。"""
import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
from amc import cut
from amc.export import command, profile


class ExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.video = self.root / "录播 test.mp4"
        self.video.write_bytes(b"test")
        self.songs = self.root / "songs.txt"
        self.songs.write_text("歌曲 A\n00:00.3\n00:01.8\n\n歌曲 A\n00:02.3\n00:03.8\n", encoding="utf-8")

    def test_custom_allowlist(self):
        valid = profile(dict(mode="custom", params="-c:v libx264 -crf 19 -preset fast -c:a aac -b:a 192k"))
        self.assertIn("19", valid.args)
        self.assertTrue(profile(dict(mode="custom", params="-c copy")).copy)
        for text in ["-i other", "-to 10", "-y", "-c copy -crf 18", "-vn -an", "-vn -c:v libx264",
                     "-crf 52", "-preset x;calc", "-c:v h264_nvenc", "-map 0", "-f mp4", "-b:a 0",
                     "-c:a copy -ar 44100", "-crf 18 -crf 20", "-crf 20 -b:v 3M", "-an extra.mp4",
                     "-c:v copy -preset fast", "-movflags +unsafe", "-filter_script abc", "-c:a mp3"]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                profile(dict(mode="custom", params=text))
        for config in [[], {"mode": "h264", "container": "mp3"}, {"mode":"custom", "container":"mp3", "params":"-vn -c:a aac"}]:
            with self.assertRaises(ValueError):
                profile(config)

    def test_subset_names_and_arguments(self):
        songs = cut.parse_songlist(self.songs)
        row, = cut.export_plan(self.video, songs, self.root, 5, profile({"mode":"m4a"}), selected_indices=[1])
        self.assertEqual(row["out"].name, "歌曲_A2.m4a")
        cmd = command(self.video, row["out"], *row["cut"], profile({"mode":"h264"}))
        self.assertEqual(cmd[cmd.index("-ss")+1], "2.300")
        self.assertEqual(cmd[cmd.index("-t")+1], "1.500")
        for selection in [[], [1, 1], [True], [-1], [2], "0"]:
            with self.assertRaises(ValueError):
                cut.export_plan(self.video, songs, self.root, 5, profile(), selected_indices=selection)

    def test_failed_overwrite_keeps_old_file(self):
        dest = self.root / "result.mp4"
        dest.write_bytes(b"old")
        with patch.object(cut, "_encode", side_effect=RuntimeError("failure")), self.assertRaises(RuntimeError):
            cut.cut_segment(self.video, dest, 0, 1, 0, 5, overwrite=True)
        self.assertEqual(dest.read_bytes(), b"old")
        with self.assertRaises(ValueError):
            cut.export_plan(self.root/"a.mp4", [("a", 0, 1)], self.root, 5, profile())

    def test_preview_and_frozen_selection(self):
        tasks = []
        with patch.object(app, "ROOT", self.root), patch.object(app, "TASKS", {}), \
                patch.object(app, "video_duration", return_value=5), \
                patch.object(app, "_run_task", side_effect=lambda _, fn: tasks.append(fn)):
            target = app._session_paths(self.video)["songs"]
            target.write_bytes(self.songs.read_bytes())
            client = TestClient(app.app)
            data = {"video": str(self.video), "selected_indices": [1], "export": {"mode": "h264"}}
            preview = client.post("/api/cut/preview", json=data)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertIn("libx264", preview.json()["items"][0]["command"])
            self.assertEqual(client.post("/api/cut", json={**data, "selected_indices":[]}).status_code, 400)
            self.assertEqual(client.post("/api/cut", json={**data, "export":{"mode":"custom","params":"-i a"}}).status_code, 400)
            self.assertFalse(tasks)
            self.assertEqual(client.post("/api/cut", json=data).status_code, 200)
            self.assertEqual(target.read_bytes(), self.songs.read_bytes())
            target.write_text("", encoding="utf-8")
            with patch.object(app, "do_cut", return_value=[]) as run:
                tasks.pop()()
                self.assertEqual(run.call_args.kwargs["snapshot"][1][1:], (2.3, 3.8))
                self.assertEqual(run.call_args.kwargs["selected_indices"], [1])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg")
    def test_real_encoders_and_marked_frames(self):
        # 10 fps，第 n 帧的灰阶亮度为 32+4n。无损源便于检查重编码首尾帧。
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "nullsrc=s=160x96:r=10:d=5,geq=lum='32+4*N':cb=128:cr=128",
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=5",
                        "-c:v", "libx264", "-crf", "0", "-g", "20", "-c:a", "aac", str(self.video)], check=True)
        for mode, codecs in [("copy", ["h264","aac"]), ("h264", ["h264","aac"]), ("h265", ["hevc","aac"]),
                             ("mp3", ["mp3"]), ("m4a", ["aac"])]:
            with self.subTest(mode=mode), contextlib.redirect_stdout(io.StringIO()):
                row, = cut.cut(self.video, self.songs, self.root / mode, export={"mode":mode}, selected_indices=[1])
                self.assertNotIn("error", row)
                dest = str(row["out"])
                streams = json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",dest]))["streams"]
                self.assertCountEqual([s["codec_name"] for s in streams], codecs)
                if mode == "copy":
                    continue
                self.assertLess(abs(row["actual"] - 1.5), .08)
                audio = next(s for s in streams if s["codec_type"] == "audio")
                self.assertLess(abs(float(audio["start_time"])), .04)
                if mode in ("h264","h265"):
                    frames = subprocess.check_output(["ffmpeg","-loglevel","error","-i",dest,"-vf","extractplanes=y",
                                                      "-f","rawvideo","-pix_fmt","gray","-"])
                    self.assertEqual(len(frames), 15*160*96)
                    self.assertAlmostEqual(frames[0], 32+4*23, delta=3)
                    self.assertAlmostEqual(frames[-1], 32+4*37, delta=3)
