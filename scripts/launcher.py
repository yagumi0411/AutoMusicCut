"""Windows 便携版入口。放在 runtime/ 下，与可替换的 app/ 分开。"""
import contextlib
import json
import msvcrt
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
STATE = ROOT / ".amc-runtime"
PACKAGES = ROOT / "packages"
REPO = "yagumi0411/AutoMusicCut"
API = f"https://api.github.com/repos/{REPO}/releases"
LAUNCHER_VERSION = 2
COMPONENT_FILES = {
    "deps": ("torch/lib/torch_cpu.dll", "fastapi/__init__.py", "uvicorn/__init__.py"),
    "soundfile": ("soundfile.py", "_soundfile.py", "_soundfile_data/libsndfile_x64.dll"),
    "ffmpeg": ("bin/ffmpeg.exe", "bin/ffprobe.exe"),
}
os.environ["AMC_PORTABLE_ROOT"] = str(ROOT)
os.environ["PYTHONUTF8"] = "1"
os.chdir(ROOT)
sys.path.insert(0, str(APP))
from amc import portable


@contextlib.contextmanager
def lock(name, optional=False):
    with (STATE / name).open("a+b") as file:
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            if optional:
                yield False
                return
            raise RuntimeError("请先停止服务，或等待当前部署结束后重试。") from None
        yield True


def extract(archive, folder, ffmpeg=False, repair=False):
    with zipfile.ZipFile(archive) as source:
        selected = {}
        for info in source.infolist():
            if info.is_dir():
                continue
            name = info.filename
            if ffmpeg:
                name = name.partition("/")[2]
                if name not in {"bin/ffmpeg.exe", "bin/ffprobe.exe", "LICENSE"}:
                    continue
            dest = folder / name
            if (":" in name or "\\" in name or ".." in name.split("/") or dest.is_symlink() or
                    folder not in dest.resolve().parents or dest in selected or dest.is_reserved()):
                raise ValueError(f"无效的压缩包路径 {name}")
            selected[dest] = info
        if not repair and shutil.disk_usage(folder).free < sum(i.file_size for i in selected.values()):
            raise RuntimeError("解压空间不足，请清理磁盘后重试。")
        for dest, info in selected.items():
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not repair:
                with source.open(info) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                continue
            if dest.is_file() and dest.stat().st_size == info.file_size:
                with source.open(info) as src, dest.open("rb") as existing:
                    if all(block == existing.read(len(block))
                           for block in iter(lambda: src.read(1024 * 1024), b"")):
                        continue
            with tempfile.TemporaryDirectory(dir=STATE) as tmp:
                draft = Path(tmp) / "file"
                with source.open(info) as src, draft.open("xb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                draft.replace(dest)


def activate(stage, target):
    # 保留旧目录，切换失败立即恢复；用户工作目录始终位于 app/ 外。
    old = STATE / ("backup-" + uuid.uuid4().hex)
    if target.exists():
        target.rename(old)
    try:
        stage.rename(target)
    except OSError:
        if old.exists():
            old.rename(target)
        raise
    return old


def deployment_log(message):
    # 真实终端原地刷新进度，重定向输出仍保留逐行日志。
    if sys.stdout.isatty() and "MiB/s" in message and "%" in message:
        pct, detail = message.split("%", 1)
        percent = pct.rsplit(maxsplit=1)[-1]
        print(f"\r         {percent:>3}%  {detail.strip():<38}", end="\n" if percent == "100" else "", flush=True)
    else:
        print(f"         {message}", flush=True)


def component(kind, spec, repair):
    folder = ROOT / "runtime" / (kind + "-" + spec["sha256"][:12])
    marker = folder / ".ready"
    files = COMPONENT_FILES[kind]
    if (not repair and marker.is_file() and marker.read_bytes() == spec["sha256"].encode("ascii")
            and all((folder / name).is_file() for name in files)):
        return folder
    archive = PACKAGES / spec["name"]
    if archive.exists():
        if not portable.valid(archive, spec["size"], spec["sha256"]):
            raise RuntimeError(f"{archive.name} 校验失败，请移出 packages 目录后重试。")
    else:
        portable.download(archive, spec["url"], spec["size"], spec["sha256"], log=deployment_log)
    deployment_log(f"正在解压 {archive.name}")
    if folder.is_dir() and not folder.is_symlink():
        extract(archive, folder, kind == "ffmpeg", repair=True)
        marker.write_text(spec["sha256"], "ascii")
        return folder
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        stage = Path(tmp) / "ready"
        stage.mkdir()
        extract(archive, stage, kind == "ffmpeg")
        if not all((stage / name).is_file() for name in files):
            raise RuntimeError(f"{archive.name} 缺少必要文件")
        (stage / ".ready").write_text(spec["sha256"], "ascii")
        stage.rename(folder)
    return folder


def path_tools(name):
    # 只信任 PATH 中显式配置的绝对目录，不在启动包根目录搜索可执行文件。
    for entry in dict.fromkeys(os.get_exec_path()):
        folder = Path(entry.strip('"'))
        if folder.is_absolute() and folder != ROOT and (folder / name).is_file():
            yield folder / name


def probe(tool, option):
    return subprocess.run([str(tool), "-hide_banner", option], timeout=6, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          encoding="utf-8", errors="replace").stdout


def capabilities(tool, option):
    names = set()
    for line in probe(tool, option).splitlines():
        parts = line.split()
        if len(parts) > 1:
            names.update(parts[1].split(","))
    return names


def system_ffmpeg():
    # 同目录配对，避免混用多个发行版。只接受能覆盖现有转码、音量和抽轨功能的构建。
    required = {
        "-encoders": {"libx264", "libx265", "aac", "libmp3lame", "pcm_s16le"},
        "-decoders": {"h264", "hevc", "aac", "pcm_s16le"},
        "-filters": {"volume", "asetnsamples", "aresample"},
        "-muxers": {"mp4", "ipod", "mp3", "wav"},
        "-demuxers": {"mov", "matroska", "flv", "wav"},
    }
    for exe in path_tools("ffmpeg.exe"):
        ffprobe = exe.with_name("ffprobe.exe")
        if not ffprobe.is_file():
            continue
        try:
            if not probe(ffprobe, "-version").startswith("ffprobe version "):
                continue
            if not required["-demuxers"] <= capabilities(ffprobe, "-demuxers"):
                continue
            if all(needed <= capabilities(exe, option) for option, needed in required.items()):
                return exe.parent
        except (OSError, subprocess.SubprocessError):
            continue


def seven_tool():
    tar = Path(os.environ["SystemRoot"]) / "System32/tar.exe"
    if tar.is_file():
        try:
            version = subprocess.check_output(
                [str(tar), "--version"], stderr=subprocess.DEVNULL, timeout=5)
            if b"bsdtar" in version and b"liblzma" in version:
                return tar
        except (OSError, subprocess.SubprocessError):
            pass
    installed = Path(os.environ["ProgramFiles"]) / "7-Zip/7z.exe"
    for tool in (installed, *path_tools("7z.exe"), *path_tools("7za.exe")):
        if tool.is_file():
            try:
                if b"7z" in subprocess.check_output([str(tool), "i"], stderr=subprocess.DEVNULL, timeout=5):
                    return tool
            except (OSError, subprocess.SubprocessError):
                continue


def extract_seven(tool, archive, stage, names):
    prefix = archive.stem
    members = [f"{prefix}/{name}" for name in names]
    if tool.name.lower() == "tar.exe":
        args = ["-xf", str(archive), "-C", str(stage), "--strip-components", "1", *members]
    else:
        args = ["x", str(archive), f"-o{stage}", "-y", *(str(Path(m)) for m in members)]
    subprocess.run([str(tool), *args], check=True, timeout=180, capture_output=True)
    return stage if tool.name.lower() == "tar.exe" else stage / prefix


def prepare_ffmpeg(meta, repair):
    spec = meta["ffmpeg"]
    if "ffmpeg_files" not in meta:  # 回滚到旧 app/ 时仍可使用 ZIP。
        return component("ffmpeg", spec, repair) / "bin"
    files = meta["ffmpeg_files"]
    folder = ROOT / "runtime" / ("ffmpeg-" + spec["sha256"][:12])
    marker = folder / ".ready"

    def matches(base):
        return all((base / name).is_file() and portable.sha256(base / name) == digest
                   for name, digest in files.items())

    if marker.is_file() and marker.read_bytes() == spec["sha256"].encode("ascii") and matches(folder):
        deployment_log("已校验便携版 FFmpeg 和 FFprobe")
        return folder / "bin"
    if not (repair and folder.exists()):
        local = system_ffmpeg()
        if local:
            deployment_log("本机 FFmpeg 和 FFprobe 功能检查通过，跳过下载")
            return local

    tool = seven_tool()
    compact = meta["ffmpeg_7z"]
    choices = [compact, spec] if tool else [spec]
    # 已有可用的离线包排在联网下载之前，包括旧版 packages 内的 ZIP。
    def priority(item):
        path = PACKAGES / item["name"]
        if path.is_file():
            return 0
        return 1 if path.with_name(path.name + ".part").is_file() else 2

    choices.sort(key=priority)
    if not tool and not (PACKAGES / spec["name"]).is_file():
        deployment_log("未检测到可用的 7z 解压工具，将使用 ZIP。")
    for item in choices:
        archive = PACKAGES / item["name"]
        try:
            if archive.is_file():
                if not portable.valid(archive, item["size"], item["sha256"]):
                    raise RuntimeError(f"{archive.name} 校验失败，请移出 packages 后重试。")
            else:
                portable.download(archive, item["url"], item["size"], item["sha256"], log=deployment_log)
            deployment_log(f"正在解压 {archive.name}")
            with tempfile.TemporaryDirectory(dir=STATE) as tmp:
                stage = Path(tmp) / "ready"
                stage.mkdir()
                if item is compact:
                    stage = extract_seven(tool, archive, stage, files)
                else:
                    extract(archive, stage, ffmpeg=True)
                if not matches(stage):
                    raise RuntimeError("FFmpeg 解压后的文件未通过 SHA256 校验")
                (stage / ".ready").write_text(spec["sha256"], "ascii")
                activate(stage, folder)
                return folder / "bin"
        except (OSError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
            if item is choices[-1]:
                raise
            deployment_log(f"{archive.name} 不可用，改用 {choices[-1]['name']}。{exc}")


def prepare(repair=False, quiet=False):
    meta = json.loads((APP / "version.json").read_text("utf-8"))
    if meta["launcher"] != LAUNCHER_VERSION:
        raise RuntimeError("请从 Release 下载新版便携启动包。")

    def step(text):
        if not quiet:
            print(text, flush=True)

    step("=" * 58)
    step(f"  AutoMusicCut  {meta['version']}     |     Windows x64  ·  CPU")
    step("=" * 58)
    step("  [1/4]  Python 运行环境")
    deps = component("deps", meta["deps"], repair)
    # 该 PyPI wheel 可直接解压，保留包内原始 DLL、许可与 RECORD。
    step("  [2/4]  SoundFile 音频组件")
    soundfile = component("soundfile", meta["soundfile"], repair)
    sys.path[1:1] = [str(soundfile), str(deps)]
    if quiet:
        return
    step("  [3/4]  FFmpeg 媒体工具")
    ffmpeg = prepare_ffmpeg(meta, repair)
    os.environ["PATH"] = str(ffmpeg) + os.pathsep + os.environ.get("PATH", "")
    step("  [4/4]  FireRedVAD 演唱检测模型")
    portable.ensure_model("FireRedVAD/AED")
    if repair:
        for name in ("SenseVoiceSmall", "Demucs"):
            if (ROOT / "models" / name).is_dir():
                portable.ensure_model(name)
    return ffmpeg


def verify(ffmpeg):
    for name in ("ffmpeg", "ffprobe"):
        subprocess.run([str(ffmpeg / (name + ".exe")), "-version"], check=True, stdout=subprocess.DEVNULL)
    import torch
    if torch.version.cuda is not None:
        raise RuntimeError("当前运行环境不是 CPU 版")
    import app
    import soundfile
    if "WAV" not in soundfile.available_formats():
        raise RuntimeError("SoundFile 无法读取 WAV，请运行环境修复。")
    from amc import vocals  # 同时验证 SciPy、NumPy 与分离组件的运行依赖
    from amc.detect import DEFAULT_MODEL_DIR, load_aed
    load_aed(DEFAULT_MODEL_DIR, False)
    print("已验证应用、SoundFile、FFmpeg、FFprobe、CPU PyTorch 和演唱检测模型。")


def version(tag):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?", tag)
    if match:
        major, minor, patch, beta = match.groups()
        return (int(major), int(minor), int(patch), beta is None, int(beta or 0))


def update():
    current = json.loads((APP / "version.json").read_text("utf-8"))["version"]
    with urlopen(Request(API, headers={"User-Agent": "AutoMusicCut"}), timeout=25) as response:
        releases = json.load(response)
    newer = [r for r in releases if not r["draft"] and version(r["tag_name"])
             and version(r["tag_name"]) > version(current)
             and (not r["prerelease"] or "-beta." in current)]
    if not newer:
        print(f"未发现高于 {current} 的兼容版本。")
        return
    release = max(newer, key=lambda r: version(r["tag_name"]))
    tag = release["tag_name"]
    name = "AutoMusicCut-Update.zip"
    asset = next((a for a in release["assets"] if a["name"] == name), None)
    if not asset or not re.fullmatch(r"sha256:[0-9a-f]{64}", asset.get("digest") or ""):
        raise RuntimeError("该版本没有可校验的更新包，请查看 GitHub Release。")
    if input(f"发现 {tag}，更新包 {asset['size']/2**20:.2f} MiB。更新吗？[y/N] ").lower() != "y":
        return
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        archive = Path(tmp) / name
        portable.download(archive, f"https://github.com/{REPO}/releases/download/{tag}/{name}",
                          asset["size"], asset["digest"][7:])
        stage = Path(tmp) / "app"
        stage.mkdir()
        extract(archive, stage)
        meta = json.loads((stage / "version.json").read_text("utf-8"))
        if version(meta["version"]) != version(tag) or meta["launcher"] != LAUNCHER_VERSION:
            raise RuntimeError("更新包与当前启动器不兼容，请下载完整启动包。")
        if not all((stage / n).is_file() for n in ("app.py", "static/index.html", "amc/portable.py")):
            raise RuntimeError("更新包缺少应用文件。")
        old = activate(stage, APP)
        try:
            subprocess.run([sys.executable, "-B", "-X", "utf8", __file__, "--verify"], check=True)
        except BaseException:
            activate(old, APP)
            print("更新验证失败，已恢复原版。")
            raise
    print("更新成功，请重新启动。")


def main():
    STATE.mkdir(exist_ok=True)
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "--verify":
        verify(prepare())
        return
    with contextlib.ExitStack() as running:
        with lock("setup.lock"):
            if action in ("--update", "--repair"):
                with lock("running.lock"):
                    if action == "--update":
                        update()
                    else:
                        verify(prepare(repair=True))
                return
            owner = running.enter_context(lock("running.lock", optional=True))
            if owner and action in ("--status", "--stop"):
                print("AutoMusicCut 未运行。")
                return
            if not owner and not (STATE / "server.json").exists():
                raise RuntimeError("服务正在启动或退出，请稍后重试。")
            prepare(quiet=not owner)
        runpy.run_path(str(APP / "app.py"), run_name="__main__")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("已取消。")
    except Exception as exc:
        sys.exit(f"操作失败：{exc}\n可检查网络和剩余空间，或运行“环境修复”。")
