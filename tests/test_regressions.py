"""运行: .venv/Scripts/python.exe -m unittest discover -s tests -v"""

import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

import app as web
import cut as cli
import amc.cut as cutter
from amc.detect import review_candidates, window_candidates
from amc.timefmt import format_time, parse_time


class WebRegressionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="amc_test_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a, self.b = self.root / "a.mp4", self.root / "b.mp4"
        self.a.write_bytes(b"fixture")
        self.b.write_bytes(b"fixture")
        self.queued = []
        for replacement in (
            patch.object(web, "ROOT", self.root),
            patch.object(web, "CURRENT_VIDEO_REQ", None),
            patch.object(web, "TASKS", {}),
            patch.object(web, "video_duration", return_value=30.0),
            patch.object(web, "_run_task", side_effect=lambda tid, fn: self.queued.append(fn)),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.client = TestClient(web.app, raise_server_exceptions=False)
        self.row = {"name": "Song A", "start_str": "00:00:01", "end_str": "00:00:05"}

    def save(self, video, songs):
        return self.client.post("/api/songs", json={"video": str(video), "songs": songs})

    def test_browse_file_and_recover_missing_video(self):
        for path in (self.a, self.root / "missing.mp4"):
            response = self.client.get("/api/browse", params={"path": f'"{path}"'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(Path(response.json()["path"]), self.root.resolve())
            self.assertIn("b.mp4", [item["name"] for item in response.json()["entries"]])

    def test_local_import_never_overwrites_or_traverses(self):
        def send(name, headers=None):
            return self.client.post("/api/import-video", params={"name": name},
                                    content=b"media", headers=headers or {})
        headers = {"x-amc-import": "local"}
        self.assertEqual(send("a.mp4").status_code, 403)
        for name in ("../a.mp4", "bad:stream.mp4", "file.txt"):
            self.assertEqual(send(name, headers).status_code, 400)
        paths = [Path(send("a.mp4", headers).json()["path"]) for _ in range(2)]
        self.assertNotEqual(*paths)
        self.assertEqual(paths[0].read_bytes(), b"media")
        self.assertEqual(self.a.read_bytes(), b"fixture")
        data = {"name":"a.mp4", "hint_dir":str(self.root), "size":999}
        self.assertEqual(self.client.post("/api/locate-video", json=data).status_code, 404)

    def test_review_candidates_are_separate_and_partial_results_survive_failure(self):
        video = str(self.a)
        old = web._current_candidates_path(video)
        old.write_text("1 | 00:00:01 | 00:00:05 | 00:04 | high | 0.90\n")
        self.assertFalse(web.api_candidates(video, True)["reviewed"])
        reviewed = web._current_candidates_path(video, True, writing=True)
        reviewed.write_text("1 | 00:00:01 | 00:00:05 | 00:04 | 高 | 0.90 | 短片段 | \n"
                            "2 | 00:00:06 | 00:00:10 | 00:04 | 高 | 0.90 |  | 拆分建议\n"
                            "3 | 00:00:11 | 00:00:15 | 00:04 | 高 | 0.90 |  | 拆分建议\n", encoding="utf8")
        self.assertEqual(len(web.api_candidates(video)["candidates"]), 1)
        rows = web.api_candidates(video, True)["candidates"]
        self.assertEqual(rows[0]["review"], "短片段")
        self.assertTrue(rows[1]["split"])
        payload = dict(video=video, review=True, indices=[2,3], use_netease=True)
        tid = self.client.post("/api/recognize-all", json=payload).json()["task_id"]
        def recognize(video, start, end, **kwargs):
            self.assertIs(kwargs["use_netease"], True)
            if start == 6:
                raise RuntimeError("offline")
            self.assertEqual(web.get_task(tid)["partial"][0]["error"], "offline")
            return {"candidates":[{"title":"sample"}]}
        with patch.object(web, "recognize_segment", side_effect=recognize):
            results = self.queued.pop()()["results"]
        self.assertEqual([r["index"] for r in results], [2,3])
        self.assertEqual(results[1]["candidates"][0]["title"], "sample")

    def test_full_transcript_is_explicit_single_and_releases_after_failure(self):
        url = "/api/transcript"
        data = {"video": str(self.a)}
        self.assertIsNone(self.client.get(url, params=data).json()["task_id"])
        self.assertEqual(self.client.post(url, json=dict(data, lang="bad")).status_code, 400)
        self.assertFalse(self.queued)
        first = self.client.post(url, json=data).json()["task_id"]
        self.assertEqual(self.client.post(url, json=data).json()["task_id"], first)
        self.assertEqual(self.client.get(url, params=data).json()["task_id"], first)
        self.assertEqual(self.client.post(url, json={"video": str(self.b)}).status_code, 409)
        self.assertEqual(len(self.queued), 1)
        with patch.object(web.Transcript, "run", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                self.queued.pop()()
        self.assertIsNone(self.client.get(url, params=data).json()["task_id"])

    def test_reanalysis_keeps_working_list_and_backup_even_on_failure(self):
        self.assertEqual(self.save(self.a, [self.row]).status_code, 200)
        paths = web._session_paths(self.a)
        original = paths["songs"].read_bytes()
        response = self.client.post("/api/analyze", json={"video": str(self.a)})
        self.assertEqual(response.status_code, 200)
        with patch.object(web, "detect", side_effect=RuntimeError("model unavailable")):
            with self.assertRaises(RuntimeError):
                self.queued[0]()
        self.assertEqual(paths["songs"].read_bytes(), original)
        self.assertEqual((paths["result"] / "songs.txt").read_bytes(), original)

    def test_empty_list_reads_as_empty_and_cannot_start_cut(self):
        self.assertEqual(self.save(self.a, []).status_code, 200)
        response = self.client.get("/api/songs", params={"video": str(self.a)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"songs": []})
        self.assertEqual(self.client.post("/api/cut", json={"video": str(self.a)}).status_code, 400)
        self.assertFalse(self.queued)
        with self.assertRaises(ValueError):
            cutter.parse_songlist(web._session_paths(self.a)["songs"])

    def test_nonfinite_json_parameters_are_rejected(self):
        self.save(self.a, [self.row])
        for endpoint, params in (
            ("/api/analyze", {"win_thresh": float("nan")}),
            ("/api/analyze", {"merge_gap": float("inf")}),
            ("/api/cut", {"pad": float("inf")}),
            ("/api/recognize", {"start": 1, "end": float("inf")}),
        ):
            with self.subTest(endpoint=endpoint):
                response = self.client.post(endpoint,
                    content=json.dumps({"video": str(self.a), **params}),
                    headers={"Content-Type": "application/json"})
                self.assertEqual(response.status_code, 400, response.text)
        self.assertFalse(self.queued)

    def test_songs_are_bound_to_requested_video(self):
        self.client.post("/api/select-video", json={"video": str(self.b)})
        self.assertEqual(self.save(self.a, [self.row]).status_code, 200)
        self.assertFalse(web._session_paths(self.b)["songs"].exists())
        self.assertEqual(self.client.get("/api/songs", params={"video": str(self.b)}).json()["songs"], [])
        self.assertEqual(self.client.get("/api/songs", params={"video": str(self.a)}).json()["songs"][0]["name"], "Song A")
        response = self.client.post("/api/candidates/add", json={
            "video": str(self.a), "candidates": [{"start_str": "00:00:06", "end_str": "00:00:10"}],
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(web._load_songs(str(self.a))), 2)
        self.assertFalse(web._session_paths(self.b)["songs"].exists())

    def test_missing_video_never_falls_back_to_global_session(self):
        self.client.post("/api/select-video", json={"video": str(self.a)})
        for endpoint in ("/api/songs", "/api/candidates"):
            self.assertEqual(self.client.get(endpoint).status_code, 422)
        self.assertEqual(self.client.post("/api/songs", json={"songs": [self.row]}).status_code, 400)
        self.assertFalse(web._session_paths(self.a)["songs"].exists())

    def test_invalid_song_data_does_not_overwrite_saved_list(self):
        self.save(self.a, [self.row])
        original = web._session_paths(self.a)["songs"].read_bytes()
        invalid = [
            [{**self.row, "start_str": "bad"}],
            [{**self.row, "start_str": "-1:00:00"}],
            [{**self.row, "end_str": "00:00:01"}],
            [{**self.row, "start_str": "00:00:30", "end_str": "00:00:31"}],
            [{**self.row, "end_str": "00:00:31"}],
            [{**self.row, "name": "#comment"}],
            [{**self.row, "name": "first\nsecond"}],
            [{**self.row, "name": 123}],
            [None], None, {},
        ]
        for songs in invalid:
            with self.subTest(songs=songs):
                response = self.save(self.a, songs)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIsInstance(response.json()["detail"], str)
                self.assertEqual(web._session_paths(self.a)["songs"].read_bytes(), original)

    def test_invalid_parameters_rejected_before_background_task(self):
        self.save(self.a, [self.row])
        for endpoint, params in (
            ("/api/analyze", {"win_sec": 0}),
            ("/api/analyze", {"win_thresh": 1.1}),
            ("/api/analyze", {"min_duration": -1}),
            ("/api/analyze", {"merge_gap": None}),
            ("/api/analyze", {"device": "unknown"}),
            ("/api/cut", {"pad": -1}),
            ("/api/cut", {"min_duration": True}),
            ("/api/cut", {"overwrite": "false"}),
            ("/api/cut", {"out_dir": []}),
            ("/api/recognize", {"start": 2, "end": 1}),
            ("/api/transcribe", {"start": 1, "end": 31}),
            ("/api/recognize", {"start": 1, "end": "inf"}),
            ("/api/transcribe", {"start": "nan", "end": 3}),
        ):
            with self.subTest(endpoint=endpoint, params=params):
                response = self.client.post(endpoint, json={"video": str(self.a), **params})
                self.assertEqual(response.status_code, 400, response.text)
        self.assertFalse(self.queued)

    def test_rounded_video_tail_is_accepted(self):
        with patch.object(web, "video_duration", return_value=29.8):
            self.assertEqual(self.save(self.a, [{**self.row, "end_str": "00:00:30"}]).status_code, 200)

    def test_fractional_tail_and_legacy_round_trip(self):
        for duration, end, status in [(29.8, "29.9", 400), (29.84, "29.9", 200),
                                      (29.8, "30.0", 200), (29.84, "30.1", 400)]:
            with self.subTest(duration=duration, end=end), patch.object(web, "video_duration", return_value=duration):
                self.assertEqual(self.save(self.a, [{**self.row, "end_str": "00:" + end}]).status_code, status)

    def test_mixed_candidates_and_song_round_trip(self):
        path = self.root / "candidates.txt"
        path.write_text("1 | 00:00:01 | 00:00:05 | 00:04 | 高 | 0.9\n"
                        "2 | 00:00:10.1 | 00:00:10.2 | 00:00.1 | 高 | 0.8\n", encoding="utf-8")
        rows = web._parse_candidates_file(path)
        self.assertEqual([r["duration"] for r in rows], [4, 0.1])
        result = self.client.post("/api/candidates/add", json={"video": str(self.a), "candidates": rows})
        self.assertEqual(result.status_code, 200, result.text)
        paths = web._session_paths(self.a)
        original = paths["songs"].read_bytes()
        for _ in range(3):
            songs = self.client.get("/api/songs", params={"video": str(self.a)}).json()["songs"]
            self.assertEqual(songs[1]["end_str"], "00:00:10.2")
            self.assertEqual(songs[1]["duration"], 0.1)
            self.assertEqual(self.save(self.a, songs).status_code, 200)
        self.assertEqual(self.save(self.a, [{**self.row, "end_str": "00:05.12"}]).status_code, 400)
        self.assertEqual(paths["songs"].read_bytes(), original)
        self.assertEqual((paths["result"] / "songs.txt").read_bytes(), original)

    def test_web_cut_pad_and_fractional_recognition(self):
        self.save(self.a, [self.row])
        for options, expected in [({}, 0), ({"pad": 1.5}, 1.5)]:
            result = self.client.post("/api/cut", json={"video": str(self.a), **options})
            self.assertEqual(result.status_code, 200)
            with patch.object(web, "do_cut", return_value=[]) as cut:
                self.queued.pop()()
                self.assertEqual(cut.call_args.kwargs["pad"], expected)
        for endpoint in ("recognize", "transcribe"):
            data = {"video": str(self.a), "start": 1.3, "end": 5.7}
            self.assertEqual(self.client.post("/api/" + endpoint, json=data).status_code, 200)
            with patch.object(web, endpoint + "_segment", return_value=[]) as run:
                self.queued.pop()()
                self.assertEqual(run.call_args.args[1:3], (1.3, 5.7))


class CoreRegressionTests(unittest.TestCase):
    def test_review_restores_weak_singing_only_with_mix_evidence(self):
        frames = np.zeros((90000, 3))
        candidates = []
        for start in (0, 300, 600):
            frames[start*100:(start+200)*100] = [0., .8, .98]
            candidates.append(dict(start=start, end=start+150, score=.8))
        single = review_candidates(candidates[:1], frames)
        self.assertTrue(single[0]["review"])
        self.assertEqual(single[0]["end"], 150)
        restored = review_candidates(candidates, frames)
        self.assertEqual([r["end"] for r in restored], [200, 500, 800])
        self.assertFalse(any(r["review"] for r in restored))
        self.assertEqual(candidates[-1]["end"], 750)

    def test_relative_level_review_preserves_quiet_candidates(self):
        frames = np.tile([0., .95, .6], (100000, 1))
        candidates = [dict(start=a, end=a+150, score=.9) for a in range(0, 1000, 200)]
        levels = np.full(10000, 55.)
        levels[2000:3500] = 41
        with patch("amc.detect._audio_levels", return_value=levels):
            reviewed = review_candidates(candidates, frames, wav="test")
        self.assertEqual(len(reviewed), 5)
        self.assertIn("相对音量低", reviewed[1]["review"])
        self.assertEqual(sum(bool(r["review"]) for r in reviewed), 1)

    def test_review_only_splits_long_silence_and_keeps_weak_candidates(self):
        frames = np.tile([0., .95, .6], (40000, 1))
        original = [dict(start=0, end=400, score=.9)]
        self.assertEqual(len(review_candidates(original, frames)), 1)
        frames[19000:21000] = [1., 0., 0.]
        split = review_candidates(original, frames)
        self.assertEqual(len(split), 2)
        self.assertEqual(split[0]["end"], split[1]["start"])
        self.assertEqual(split[1]["end"], 400)
        self.assertEqual(len(review_candidates(original, frames, 220)), 1)
        frames[:] = [0., .7, .97]
        self.assertIn("背景音乐", review_candidates(original, frames)[0]["review"])
        self.assertNotIn("review", original[0])

    def test_cli_default_and_explicit_pad(self):
        for args, pad in [([], 0), (["--pad", "1.5"], 1.5)]:
            with patch("sys.argv", ["cut.py", "input.mp4", "songs.txt", *args]), patch.object(cli, "cut") as cut:
                cli.main()
                self.assertEqual(cut.call_args.kwargs["pad"], pad)

    def test_tenths_and_carry(self):
        for value in ("005841.3", "58:41.3", "00:58:41.3"):
            self.assertEqual(parse_time(value), 3521.3)
        for seconds, expected in [(0.05, "00:00:00.1"), (59.95, "00:01:00.0"),
                                  (3599.95, "01:00:00.0"), (14400.1, "04:00:00.1")]:
            self.assertEqual(format_time(seconds), expected)
        self.assertEqual(format_time(3601.3, short=True), "01:00:01.3")
        for value in ("00:00:01.", "00:01.12", "00:60.0", "00:00.1.2", "NaN", "Infinity"):
            with self.assertRaises(ValueError):
                parse_time(value)

    def test_ffmpeg_boundaries_and_duration_filter(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cutter, "ensure_ffmpeg"), \
                patch.object(cutter, "video_duration", return_value=300), \
                patch.object(cutter, "_run_cmd") as run, contextlib.redirect_stdout(io.StringIO()):
            path = Path(tmp) / "songs.txt"
            path.write_text("A\n000110.3\n04:30.8\n\nB\n00:10.1\n00:10.2\n", encoding="utf-8")
            run.side_effect = lambda cmd: Path(cmd[-1]).write_bytes(b"test output")
            report = cutter.cut("input.mp4", path, tmp, min_duration=0.1)
            self.assertEqual(len(report), 2)
            self.assertEqual(run.call_args_list[0].args[0][2:6], ["-ss", "70.300", "-to", "270.800"])
            self.assertEqual(report[0]["cut"], (70.3, 270.8))
            self.assertEqual(cutter.cut_segment("in", Path(tmp)/"out1", 0.3, 299.9, 1.5, 300)[:2], (0, 300))
            self.assertEqual(cutter.cut_segment("in", Path(tmp)/"out2", 70.3, 270.8, 1.5, 300)[:2], (68.8, 272.3))

    def test_supported_times_and_negative_hours(self):
        for text, seconds in (("005841", 3521), ("01:09:26", 4166), ("58:41", 3521)):
            self.assertEqual(parse_time(text), seconds)
        for text in ("-1:00:00", "+1:00:00", "00:60:00", "bad", None):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_time(text)

    def test_short_input_uses_actual_duration(self):
        candidates = window_candidates(np.ones(1800), min_duration=15)
        self.assertEqual([(c["start"], c["end"]) for c in candidates], [(0, 18)])
        self.assertEqual(window_candidates(np.ones(1400), min_duration=15), [])
        self.assertEqual(window_candidates(np.array([])), [])

    def test_tail_is_included_without_duplicating_aligned_windows(self):
        for frames in (2000, 2500, 3000, 4001):
            with self.subTest(frames=frames):
                candidates = window_candidates(np.ones(frames))
                self.assertEqual(len(candidates), 1)
                self.assertAlmostEqual(candidates[0]["end"], frames * 0.01)
        self.assertEqual(window_candidates(np.zeros(2500)), [])

    def test_tail_still_respects_singing_dominance(self):
        self.assertEqual(window_candidates(np.full(2500, 0.6),
                         speech_p=np.zeros(2500), music_p=np.full(2500, 0.9)), [])

    def test_invalid_detection_and_cut_parameters(self):
        for kwargs in ({"win_sec": 0}, {"hop_sec": -1}, {"thresh": float("nan")},
                       {"merge_gap": float("inf")}, {"win_frac_min": 2}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                window_candidates(np.ones(2500), **kwargs)
        for pad in (-1, float("nan"), float("inf")):
            with self.subTest(pad=pad), self.assertRaises(ValueError):
                cutter.cut("missing.mp4", "missing.txt", pad=pad)

    def test_filename_collisions_are_unique_and_stable(self):
        songs = [("Song", 1, 3), ("Song", 4, 6), ("Song2", 7, 9),
                 ("SONG", 10, 12), ("a/b", 13, 15), ("a:b", 16, 18)]
        with tempfile.TemporaryDirectory(prefix="amc_cut_test_") as tmp:
            def fake_cut(video, path, start, end, pad, duration, **options):
                path.write_text(str(start), encoding="utf-8")
                return start, end, end - start

            with patch.object(cutter, "ensure_ffmpeg"), \
                 patch.object(cutter, "parse_songlist", return_value=songs), \
                 patch.object(cutter, "video_duration", return_value=30), \
                 patch.object(cutter, "cut_segment", side_effect=fake_cut), \
                 contextlib.redirect_stdout(io.StringIO()):
                first = cutter.cut("fixture.mp4", "unused.txt", tmp)
                second = cutter.cut("fixture.mp4", "unused.txt", tmp)
                overwritten = cutter.cut("fixture.mp4", "unused.txt", tmp, overwrite=True)
            names = [r["out"].name.casefold() for r in first]
            self.assertEqual(len(set(names)), len(songs))
            self.assertEqual(first[2]["out"].name, "Song2.mp4")
            self.assertTrue(all(not r["skipped"] for r in first + overwritten))
            self.assertTrue(all(r["skipped"] for r in second))
            self.assertEqual(names, [r["out"].name.casefold() for r in second])
            for result, (_, start, _) in zip(overwritten, songs):
                self.assertEqual(result["out"].read_text(encoding="utf-8"), str(start))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg/ffprobe")
    def test_real_ffmpeg_cuts_all_colliding_titles(self):
        with tempfile.TemporaryDirectory(prefix="amc_ffmpeg_test_") as tmp:
            root = Path(tmp)
            video, songlist = root / "source.mp4", root / "songs.txt"
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=10:d=8",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=8",
                "-c:v", "libx264", "-g", "10", "-c:a", "aac", "-shortest", str(video),
            ], check=True, capture_output=True)
            songlist.write_text("Song\n00:00:01\n00:00:02\n\n"
                                "Song\n00:00:03\n00:00:04\n\n"
                                "Song2\n00:00:05\n00:00:06\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                report = cutter.cut(video, songlist, root / "output", pad=0)
            self.assertEqual(len(report), 3)
            self.assertEqual(len({r["out"].name for r in report}), 3)
            self.assertTrue(all(not r["skipped"] and r["actual"] > 0 for r in report))


if __name__ == "__main__":
    unittest.main()
