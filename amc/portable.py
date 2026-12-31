"""便携版资源管理。启动器部署依赖前也会导入本模块，仅使用标准库。"""
import hashlib
import http.client
import os
from pathlib import Path
import shutil
import threading
import time
from urllib.request import Request, urlopen

HOME = Path(os.environ["AMC_PORTABLE_ROOT"]) if os.environ.get("AMC_PORTABLE_ROOT") else None
_MODELS = {
    "SenseVoiceSmall": {
        "config.yaml": (1855, "f71e239ba36705564b5bf2d2ffd07eece07b8e3f2bbf6d2c99d8df856339ac19"),
        "configuration.json": (396, "02810a7f8e9e8aee10370a265f7e799728ce25b4c00cdbf4602b303ee395a38e"),
        "am.mvn": (11203, "29b3c740a2c0cfc6b308126d31d7f265fa2be74f3bb095cd2f143ea970896ae5"),
        "tokens.json": (352064, "a2594fc1474e78973149cba8cd1f603ebed8c39c7decb470631f66e70ce58e97"),
        "chn_jpn_yue_eng_ko_spectok.bpe.model": (377341, "aa87f86064c3730d799ddf7af3c04659151102cba548bce325cf06ba4da4e6a8"),
        "MODEL_LICENSE.md": (9525, "43e61671aac902b3b60ca4f86f66c0e2b682f1326140ff3a7a7f602b184d8f91"),
        "model.pt": (936291369, "833ca2dcfdf8ec91bd4f31cfac36d6124e0c459074d5e909aec9cabe6204a3ea"),
    },
    "Demucs": {
        "955717e8-8726e21a.th": (84141911, "8726e21a993978c7ba086d3872e7608d7d5bfca646ca4aca459ffda844faa8b4"),
    },
    "FireRedVAD/AED": {
        "cmvn.ark": (1311, "c87f6f13edf0f0ec7535ddfc9cc3387d9268cb234b70182d566c5e2edf3ca473"),
        "model.pth.tar": (2370097, "ad08a4e05b58ca328154e158d24cff57a2fe796ceabb63bb701544c3f7d4f7ad"),
    },
}
_SOURCES = {
    "SenseVoiceSmall": "https://modelscope.cn/models/iic/SenseVoiceSmall/resolve/e85fea2f6ff87aef2092e6339f33d82cfec9c646/",
    "Demucs": "https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/",
    "FireRedVAD/AED": "https://huggingface.co/FireRedTeam/FireRedVAD/resolve/main/AED/",
}
_lock = threading.Lock()
_verified = {}


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_aed_stats(path):
    """只读取随 FireRedVAD AED 提供的 2×81 双精度归一化统计矩阵。"""
    import struct
    import numpy as np

    # DM、两个带字长标记的 int32 维度、行优先的小端 float64 数据。
    header = struct.pack("<5sBiBi", b"\0BDM ", 4, 2, 4, 81)
    expected = len(header) + 2 * 81 * 8
    with Path(path).open("rb") as source:
        raw = source.read(expected + 1)
    if len(raw) != expected or not raw.startswith(header):
        raise ValueError("AED 归一化文件格式不匹配，请运行环境修复")
    stats = np.frombuffer(raw, dtype="<f8", offset=len(header)).reshape(2, 81)
    if not np.isfinite(stats).all() or stats[0, -1] < 1:
        raise ValueError("AED 归一化统计参数无效，请运行环境修复")
    return stats


def valid(path, size, digest):
    return path.is_file() and path.stat().st_size == size and sha256(path) == digest


def _transfer(url, draft, size, log):
    offset = draft.stat().st_size if draft.exists() else 0
    if offset >= size:
        offset = 0
    headers = {"User-Agent": "AutoMusicCut/1.0", "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    start = last = time.monotonic()
    with urlopen(Request(url, headers=headers), timeout=40) as response:
        if response.status == 200:
            offset = 0
        elif response.status != 206 or not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
            raise OSError("下载源返回的文件范围不匹配")
        if shutil.disk_usage(draft.parent).free < size - offset:
            raise RuntimeError("磁盘空间不足，请清理空间后重试")
        with draft.open("ab" if offset else "wb") as out:
            for block in iter(lambda: response.read(512 * 1024), b""):
                if out.tell() + len(block) > size:
                    raise OSError("文件超过预期大小")
                out.write(block)
                now = time.monotonic()
                if size >= 1024 * 1024 and (now - last >= 1 or out.tell() == size):
                    speed = (out.tell() - offset) / max(now - start, 0.001) / 2**20
                    log(f"{draft.stem}  {out.tell()/size:.0%}  {out.tell()/2**20:.1f}/{size/2**20:.1f} MiB  {speed:.1f} MiB/s")
                    last = now


def download(target, url, size, digest, log=print, offline=None):
    """固定大小与 SHA256 均匹配才替换目标。保留中断的临时文件。"""
    if valid(target, size, digest):
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    draft = target.with_name(target.name + ".part")
    if offline and offline.is_file():
        log(f"导入本地文件 {offline.name}")
        shutil.copyfile(offline, draft)
        if not valid(draft, size, digest):
            raise RuntimeError(f"离线文件校验失败，请更换 {offline.name}")
    else:
        for attempt in range(3):
            try:
                volume = f"{size/2**20:.1f} MiB" if size >= 2**20 else f"{size/1024:.1f} KiB"
                log(f"正在下载 {target.name}（{volume}）")
                _transfer(url, draft, size, log)
                if not valid(draft, size, digest):
                    raise OSError("下载不完整或 SHA256 不匹配")
                break
            except (OSError, http.client.HTTPException) as exc:
                if attempt == 2:
                    raise RuntimeError(f"{target.name} 下载失败，可重试或放入离线包。{exc}") from exc
                log(f"下载中断，正在重试（{attempt + 1}/2）")
                time.sleep(2 ** attempt)
    draft.replace(target)


def missing_models(vocals):
    if not HOME:
        return {}
    missing = {}
    for model in (["SenseVoiceSmall", "Demucs"] if vocals else ["SenseVoiceSmall"]):
        for name, (size, _) in _MODELS[model].items():
            path = HOME / "models" / model / name
            offline = HOME / "packages" / model / name
            if not any(p.is_file() and p.stat().st_size == size for p in (path, offline)):
                missing[model] = missing.get(model, 0) + size
    return missing


def ensure_model(model, log=print):
    folder = HOME / "models" / model
    with _lock:
        for name, (size, digest) in _MODELS[model].items():
            path = folder / name
            if path.is_file():
                stat = path.stat()
                if stat.st_size == size and _verified.get(path) == (size, stat.st_mtime_ns, digest):
                    continue
            download(path, _SOURCES[model] + name, size, digest, log, HOME / "packages" / model / name)
            _verified[path] = (size, path.stat().st_mtime_ns, digest)
    return folder


def prepare_models(log, vocals=True):
    if HOME:
        ensure_model("SenseVoiceSmall", log)
        if vocals:
            ensure_model("Demucs", log)
