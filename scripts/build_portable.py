"""在 Windows 仓库根目录运行。只读取锁定版本的 wheel 记录，不复制整个开发环境。"""
import argparse
import base64
import csv
import hashlib
import json
from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SITE = ROOT / ".venv/Lib/site-packages"
CACHE = ROOT / "build/portable"
DIST = ROOT / "dist"
EMBED = CACHE / "python-3.10.11-embed-amd64.zip"
TORCH = CACHE / "torch-2.11.0+cpu-cp310-cp310-win_amd64.whl"
RUNTIME = DIST / "Runtime-Python-CPU-v1.zip"
VERSION = "1.0.0-beta.3"
REPO = "https://github.com/yagumi0411/AutoMusicCut"
LOCK = SCRIPTS / "requirements-portable.txt"
EXTRA_LICENSES = {
    "antlr4_python3_runtime-4.9.3": "antlr4-python3-runtime-4.9.3.txt",
    "sentencepiece-0.2.2": "sentencepiece-0.2.2.txt",
}

# 仅发布本地推理使用的模块。FunASR 会递归导入包中所有模型与训练插件。
INFERENCE_FILES = {
    "funasr": """
        register auto/auto_model download/download_model_from_hub download/file
        download/name_maps_from_hub frontends/wav_frontend losses/label_smoothing_loss
        metrics/common metrics/compute_acc models/ctc/ctc models/paraformer/search
        models/sense_voice/model models/sense_voice/utils/ctc_alignment
        models/specaug/specaug models/specaug/mask_along_axis models/specaug/time_warp
        models/transformer/scorers/scorer_interface models/transformer/utils/nets_utils
        tokenizer/abs_tokenizer tokenizer/sentencepiece_tokenizer train_utils/device_funcs
        train_utils/load_pretrained_model train_utils/set_all_random_seed utils/amp
        utils/datadir_writer utils/export_utils utils/fbank utils/load_utils utils/misc
        utils/postprocess_hotwords utils/timestamp_tools utils/vad_utils utils/version_checker
    """,
    "demucs": """
        apply demucs hdemucs htdemucs pretrained repo spec states transformer utils wiener
    """,
    "fireredvad": """
        aed core/audio_feat core/constants core/detect_model
        core/vad_postprocessor utils/param
    """,
}


def inference_files():
    files = {"funasr/version.txt"}
    for package, modules in INFERENCE_FILES.items():
        for module in modules.split():
            path = Path(package, module + ".py")
            files.add(path.as_posix())
            for parent in path.parents:
                if parent != Path("."):
                    files.add((parent / "__init__.py").as_posix())
    return files


INFERENCE = inference_files()
PATCH_HASHES = {
    "fireredvad/__init__.py": "a03cdf0edb6179b2ae0752260b321a185e23880aa41c386913b6784e81584139",
    "fireredvad/core/audio_feat.py": "4c156976a7f3ffe26ec669022516028fd59978c685922a5a26ccf4fe72307960",
    "funasr/utils/load_utils.py": "55731d913c76de3959be6c6da523dff8ce73f8a7329dd20d97aa5aba8fd4092d",
    "funasr/frontends/wav_frontend.py": "f0ecff8313064245610d7c69a3f6d99890e3f21bf977959ff6ea37f96297aecf",
}


def inference_source(item, data):
    """只修改将写入 ZIP 的副本。上游文件变化时停止构建，避免静默漏改。"""
    if item not in PATCH_HASHES:
        return data
    if hashlib.sha256(data).hexdigest() != PATCH_HASHES[item]:
        raise ValueError(f"上游文件已变化，请重新核对便携版适配 {item}")
    source = data.decode("utf-8")
    if item == "fireredvad/__init__.py":
        source = source[:source.index("from fireredvad.stream_vad import")]
        note = "Export only FireRedAed and its configuration."
    elif item == "fireredvad/core/audio_feat.py":
        source = source.replace("import kaldiio", "from amc.portable import read_aed_stats")
        source = source.replace("kaldiio.load_mat(", "read_aed_stats(")
        note = "Use the AutoMusicCut reader for the bundled AED CMVN matrix."
    elif item == "funasr/utils/load_utils.py":
        # 项目已通过 FFmpeg 或 scipy 将转写输入统一为 16 kHz 单声道 WAV。
        source = source.replace("import kaldiio\nimport librosa\n", "")
        start = source.index("        data_mat = kaldiio.load_mat(")
        end = source.index("\n    else:", start)
        source = source[:start] + '        raise ValueError("Kaldi archives are not supported")' + source[end:]
        start = source.index("            y = librosa.resample(")
        end = source.index("\n    return data_or_path_or_list", start)
        source = source[:start] + '            raise ValueError("Expected 16 kHz audio")' + source[end:]
        note = "Local WAV inference only. Remove optional archive and resampling paths."
    else:
        source = source.replace("import funasr.frontends.eend_ola_feature as eend_ola_feature\n", "")
        source = source[:source.index('@tables.register("frontend_classes", "WavFrontendOnline")')]
        note = "Keep only the offline WavFrontend used by SenseVoiceSmall."
    source = "# Modified by AutoMusicCut: " + note + "\n" + source
    compile(source, item, "exec")
    return source.encode("utf-8")


def check_profile(archive):
    paths = set(archive.namelist())
    required = INFERENCE | {f"{spec}.dist-info/licenses/LICENSE" for spec in EXTRA_LICENSES}
    missing = required - paths
    blocked = re.compile(
        r"(?:^|/)(?:kaldiio|lameenc|sphn|soxr|_?soundfile|libsndfile)(?:[./_-]|$)", re.I)
    forbidden = {p for p in paths if blocked.search(p)}
    forbidden.update(p for p in paths if p.partition("/")[0] in INFERENCE_FILES and p not in INFERENCE)
    if missing or forbidden:
        raise ValueError(f"推理组件清单不匹配，缺失 {sorted(missing)}，禁止打包 {sorted(forbidden)}")
    for item in INFERENCE:
        if item.endswith(".py") and b"kaldiio" in archive.read(item).lower():
            raise ValueError(f"推理模块仍引用已排除的依赖 {item}")


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def check(path, expected):
    if sha(path) != expected:
        raise ValueError(f"SHA256 校验失败 {path.name}")


def write(z, name, data):
    entry = zipfile.ZipInfo(name)
    entry.compress_type = zipfile.ZIP_DEFLATED
    z.writestr(entry, data)


def include(name):
    parts = name.split("/")
    if name.startswith("/") or ".." in parts or ":" in name or "\\" in name:
        return False
    if parts[0] in INFERENCE_FILES:
        return name in INFERENCE
    # numpy.testing 由 scipy.signal 间接导入，运行时依赖这个符号。
    if name == "numpy/_core/tests/_natype.py":
        return True
    if set(parts) & {"__pycache__", "tests", "benchmarks"}:
        return False
    if name.startswith(("torch/include/", "torch/share/cmake/", "torch/bin/")):
        return False
    if name.startswith("setuptools/") and name.endswith(".exe"):
        return False
    return not name.endswith((".pyc", ".lib", ".pdb", ".pth", ".mp3", ".wav", ".flac",
                              ".mp4", ".ogg", "/REQUESTED", "/INSTALLER", "/direct_url.json"))


def runtime():
    check(TORCH, "fe708aa0c1df5cce9962df806065534ae9af5eb29ee6145a705176266427c931")
    draft = RUNTIME.with_suffix(".tmp")
    with zipfile.ZipFile(draft, "w") as out:
        for spec in LOCK.read_text().splitlines():
            name, version = spec.split("==")
            if name == "torch":
                if not TORCH.name.startswith(f"{name}-{version}-"):
                    raise ValueError(spec)
                with zipfile.ZipFile(TORCH) as wheel:
                    for item in wheel.namelist():
                        if not item.endswith("/") and include(item):
                            write(out, item, wheel.read(item))
                continue
            record = SITE / f"{name}-{version}.dist-info/RECORD"
            with record.open(encoding="utf-8", newline="") as source:
                for item, digest, size in csv.reader(source):
                    if not include(item) or item.endswith("/RECORD"):
                        continue
                    data = (SITE / item).read_bytes()
                    encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                    if digest != "sha256=" + encoded.decode().rstrip("=") or len(data) != int(size):
                        raise ValueError(f"依赖与安装记录不一致 {item}")
                    write(out, item, inference_source(item, data))
        for spec, file in EXTRA_LICENSES.items():
            if f"{spec}.dist-info/METADATA" not in out.namelist():
                raise ValueError(f"请核对补充许可与依赖版本 {spec}")
            write(out, f"{spec}.dist-info/licenses/LICENSE", (ROOT / "licenses" / file).read_bytes())
        write(out, LOCK.name, LOCK.read_bytes())
        check_profile(out)
    draft.replace(RUNTIME)
    print(RUNTIME.name, RUNTIME.stat().st_size, sha(RUNTIME))


def release():
    check(EMBED, "608619f8619075629c9c69f361352a0da6ed7e62f83a0e19c63e0ea32eb7629d")
    with zipfile.ZipFile(RUNTIME) as deps:
        check_profile(deps)
        if (deps.read(LOCK.name).decode().splitlines() != LOCK.read_text().splitlines()
                or "numpy/_core/tests/_natype.py" not in deps.namelist()
                or "torch/lib/torch_cpu.dll" not in deps.namelist()
                or "torch/lib/torch_cuda.dll" in deps.namelist()):
            raise ValueError("依赖包与发布清单不匹配，请使用 -RebuildRuntime 重建。")
    ffmpeg = "ffmpeg-9.0.2-essentials_build.zip"
    compact = "ffmpeg-9.0.2-essentials_build.7z"
    soundfile = "soundfile-0.14.0-py2.py3-none-win_amd64.whl"
    update = DIST / "AutoMusicCut-Update.zip"
    bundle = DIST / f"AutoMusicCut-v{VERSION}-Windows-x64.zip"
    meta = {
        "version": VERSION, "launcher": 2,
        "deps": {"name": RUNTIME.name, "size": RUNTIME.stat().st_size, "sha256": sha(RUNTIME),
                 "url": f"{REPO}/releases/download/runtime-v1/{RUNTIME.name}"},
        "soundfile": {
            "name": soundfile, "size": 1021480,
            "sha256": "299491d3499460fb1b74bb4bd78b57ffc2d243a5fafa7b6ec1b264875c78453e",
            "url": "https://files.pythonhosted.org/packages/ed/97/"
                   f"b39c18ac1df45e755ca22b8b00e872929da5d107998a207a5e4ac831bfda/{soundfile}",
        },
        "ffmpeg": {"name": ffmpeg, "size": 114768076,
                   "sha256": "60f467265b1e312373dbcd92200c2618a74850f98d3d078e94296bb3fa2047ba",
                   "url": f"https://www.gyan.dev/ffmpeg/builds/packages/{ffmpeg}"},
        "ffmpeg_7z": {"name": compact, "size": 35430500,
                      "sha256": "4705843ccaaf54257c16ad90f3e952ece33c17df964ecf7bfdbb0f49c7171077",
                      "url": f"https://www.gyan.dev/ffmpeg/builds/packages/{compact}"},
        # 两种压缩包的三个文件逐字节相同，沿用已有 ZIP 的部署目录。
        "ffmpeg_files": {
            "bin/ffmpeg.exe": "3256173f3f8bffd7df12227c68adf68025edb1832273a9530688a7bb1ed8edec",
            "bin/ffprobe.exe": "f0d36ecbbdd3bcfac3efa078c96c7271c2e68b3810595552ac3b7f17e9a65c52",
            "LICENSE": "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903",
        },
    }
    modules = "__init__ batch cut detect export portable recognize runtime timefmt transcript vocals waveform"
    page = (ROOT / "static/index.html").read_text("utf-8")
    assets = sorted(set(re.findall(r"""(?:src|href)=["']/static/([^"']+)["']""", page)))
    if not assets or not all(re.fullmatch(r"[\w.-]+\.(?:css|js)", item) for item in assets):
        raise ValueError("请核对页面引用的静态资源")
    files = ["app.py", "LICENSE", "THIRD_PARTY_NOTICES.md"] + [f"amc/{m}.py" for m in modules.split()]
    files += ["static/index.html"] + [f"static/{n}" for n in assets]
    with zipfile.ZipFile(update, "w") as out:
        for item in files:
            write(out, item, (ROOT / item).read_bytes())
        write(out, "version.json", json.dumps(meta, indent=2).encode())

    with zipfile.ZipFile(bundle, "w") as out:
        def add(path, data):
            write(out, "AutoMusicCut/" + path, data)

        for path, sub in ((update, "app/"), (EMBED, "runtime/python/")):
            with zipfile.ZipFile(path) as source:
                for item in source.namelist():
                    add(sub + item, source.read(item))
        add("runtime/launcher.py", (SCRIPTS / "launcher.py").read_bytes())
        add("licenses/FireRedVAD.txt", (SITE / "fireredvad-0.0.2.dist-info/licenses/LICENSE").read_bytes())
        for name, digest in (
            ("cmvn.ark", "c87f6f13edf0f0ec7535ddfc9cc3387d9268cb234b70182d566c5e2edf3ca473"),
            ("model.pth.tar", "ad08a4e05b58ca328154e158d24cff57a2fe796ceabb63bb701544c3f7d4f7ad"),
        ):
            source = ROOT / "pretrained_models/FireRedVAD/AED" / name
            check(source, digest)
            add("models/FireRedVAD/AED/" + name, source.read_bytes())
        add("使用说明.txt", (SCRIPTS / "portable-readme.txt").read_text("utf-8").encode("utf-8-sig"))
        add("packages/", b"")
        for label, arg in [("启动歌切工具", ""), ("停止服务", "--stop"), ("查看状态", "--status"),
                           ("检查更新", "--update"), ("环境修复", "--repair")]:
            cmd = ('@echo off\r\nsetlocal\r\ncd /d "%~dp0" || exit /b 1\r\n'
                   'chcp 65001 >nul\r\ntitle AutoMusicCut - Windows x64 CPU\r\n'
                   f'"runtime\\python\\python.exe" -B -X utf8 -u "runtime\\launcher.py" {arg} %*\r\n'
                   'set "result=%errorlevel%"\r\n'
                   + ('pause\r\n' if arg else 'if not "%result%"=="0" pause\r\n')
                   + 'exit /b %result%\r\n')
            add(label + ".bat", cmd.encode("ascii"))
    manifest = DIST / "manifest.json"
    meta["update"] = {"name": update.name, "size": update.stat().st_size, "sha256": sha(update)}
    manifest.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    with (DIST / "SHA256SUMS.txt").open("w", encoding="ascii") as hashes:
        for file in (bundle, update, manifest, RUNTIME):
            print(file.name, file.stat().st_size)
            hashes.write(f"{sha(file)}  {file.name}\n")



def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", action="store_true", help="构建独立 CPU 依赖包")
    args = parser.parse_args()
    DIST.mkdir(exist_ok=True)
    if args.runtime:
        runtime()
    else:
        release()


if __name__ == "__main__":
    main()
