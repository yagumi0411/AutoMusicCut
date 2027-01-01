"""便携版 FFmpeg 来源选择。临时目录内只使用小型模拟文件，不联网。"""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile


@unittest.skipUnless(os.name == "nt", "Windows 便携启动器")
class LauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cwd = Path.cwd()
        try:
            # 先加载 portable，避免启动器临时设置的环境变量影响其他用例。
            from amc import portable
            with patch.dict(os.environ), patch.object(sys, "path", sys.path.copy()):
                from scripts import launcher
                cls.launcher = launcher
                cls.portable = portable
        finally:
            os.chdir(cwd)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.packages = root / "packages"
        self.packages.mkdir()
        (root / "runtime").mkdir()
        overrides = patch.multiple(self.launcher, ROOT=root, STATE=root, PACKAGES=self.packages,
                                   system_ffmpeg=lambda: None, seven_tool=lambda: Path("tar.exe"))
        overrides.start()
        self.addCleanup(overrides.stop)
        download = patch.object(self.portable, "download", side_effect=AssertionError("联网"))
        self.download = download.start()
        self.addCleanup(download.stop)
        self.files = {"bin/ffmpeg.exe": b"encoder", "bin/ffprobe.exe": b"probe", "LICENSE": b"license"}
        self.archive = self.packages / "test.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            for name, data in self.files.items():
                z.writestr("test/" + name, data)
        self.meta = {
            "ffmpeg": self.spec(self.archive),
            "ffmpeg_7z": {"name": "test.7z", "size": 1, "sha256": "0" * 64, "url": ""},
            "ffmpeg_files": {name: hashlib.sha256(data).hexdigest() for name, data in self.files.items()},
        }

    def spec(self, path):
        return dict(name=path.name, size=path.stat().st_size, url="", sha256=self.launcher.portable.sha256(path))

    def test_offline_zip_reuse_and_repair(self):
        folder = self.launcher.prepare_ffmpeg(self.meta, False)
        with patch.object(self.launcher, "system_ffmpeg", side_effect=AssertionError("重复探测")):
            self.assertEqual(self.launcher.prepare_ffmpeg(self.meta, False), folder)
            exe = folder / "ffmpeg.exe"
            exe.write_bytes(b"damaged")
            self.launcher.prepare_ffmpeg(self.meta, True)
            self.assertEqual(exe.read_bytes(), b"encoder")

    def test_local_pair_before_archives(self):
        with patch.object(self.launcher, "system_ffmpeg", return_value=Path("local")):
            self.assertEqual(self.launcher.prepare_ffmpeg(self.meta, False), Path("local"))

    def test_download_zip_without_extractor(self):
        source = self.archive.rename(self.archive.with_suffix(".source"))
        self.download.side_effect = lambda path, *args, **kwargs: path.write_bytes(source.read_bytes())
        with patch.object(self.launcher, "seven_tool", return_value=None):
            folder = self.launcher.prepare_ffmpeg(self.meta, False)
        self.download.assert_called_once()
        self.assertEqual(self.download.call_args.args[0], self.archive)
        self.assertEqual((folder / "ffmpeg.exe").read_bytes(), b"encoder")

    def test_failed_extractor_falls_back_to_zip(self):
        compact = self.packages / "test.7z"
        compact.write_bytes(b"7z")
        self.meta["ffmpeg_7z"] = self.spec(compact)
        with patch.object(self.launcher, "extract_seven", side_effect=subprocess.CalledProcessError(1, "tar")) as extract:
            folder = self.launcher.prepare_ffmpeg(self.meta, False)
            extract.assert_called_once()
            self.assertEqual((folder / "ffprobe.exe").read_bytes(), b"probe")

    def test_reject_corrupt_archive_without_extractor(self):
        self.archive.write_bytes(b"broken")
        with patch.object(self.launcher, "seven_tool", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "校验失败"):
                self.launcher.prepare_ffmpeg(self.meta, False)
        self.assertFalse(list((self.packages.parent / "runtime").glob("*/.ready")))
