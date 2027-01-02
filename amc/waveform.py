"""原始混合音轨的分块峰值缓存与可选的声音分区。"""

import json
import math
import tempfile
import wave
import zlib
from contextlib import ExitStack
from pathlib import Path

import numpy as np

from .detect import audio_cache_path, prepare_audio

RATE = 16000
STEPS = [80 * 4**i for i in range(6)]
VERSION = 1


def _folder(work, video):
    return Path(work) / "waveform" / audio_cache_path(work, video).stem


def _checksum(path):
    crc = 0
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(262144), b""):
            crc = zlib.crc32(chunk, crc)
    return crc


def metadata(work, video, verify=False):
    folder = _folder(work, video)
    try:
        data = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        frames = data["frames"]
        if (type(frames) is not int or frames <= 0 or data["version"] != VERSION
                or data["source"] != folder.name or data["steps"] != STEPS
                or data["rate"] != RATE or data["duration"] != frames / RATE):
            return None
        for i, step in enumerate(STEPS):
            path = folder / f"peaks_{i}.bin"
            if path.stat().st_size != math.ceil(frames / step) * 4:
                return None
            if verify and _checksum(path) != data["crc"][i]:
                return None
        return data
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError):
        return None


def prepare(work, video, log, wanted=lambda: True):
    folder = _folder(work, video)
    cached = metadata(work, video, verify=True)
    if cached:
        return cached
    log("正在准备音轨")
    audio = prepare_audio(work, video, log)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp, wave.open(str(audio), "rb") as wav:
        frames = wav.getnframes()
        paths = [Path(tmp) / f"peaks_{i}.bin" for i in range(len(STEPS))]
        # 每块恰好覆盖四个最大区间，仅末块需要填充，重复末样本不会引入伪零值。
        chunk_size = STEPS[-1] * 4
        percent = -1
        with ExitStack() as stack:
            files = [stack.enter_context(path.open("wb")) for path in paths]
            for offset in range(0, frames, chunk_size):
                if not wanted():
                    raise InterruptedError("已切换素材，停止生成旧波形")
                count = min(chunk_size, frames - offset)
                samples = np.frombuffer(wav.readframes(count), dtype="<i2")
                if samples.size != count:
                    raise ValueError("音轨读取不完整")
                if count < chunk_size:
                    samples = np.pad(samples, (0, chunk_size - count), mode="edge")
                low = high = samples
                for i, step in enumerate(STEPS):
                    group = 4 if i else step
                    low = low.reshape(-1, group).min(axis=1)
                    high = high.reshape(-1, group).max(axis=1)
                    size = math.ceil(count / step)
                    files[i].write(np.column_stack((low[:size], high[:size])).astype("<i2").tobytes())
                value = (offset + count) * 100 // frames
                if value != percent:
                    if hasattr(log, "advance"):
                        log.advance(offset + count, frames)
                    log(f"生成波形 {value}%")
                    percent = value
        if folder != _folder(work, video) or audio.stem != folder.name:
            raise ValueError("视频已更改，请重新打开")
        data = dict(version=VERSION, source=folder.name, frames=frames, rate=RATE,
                    duration=frames / RATE, steps=STEPS, crc=[_checksum(p) for p in paths])
        manifest = Path(tmp) / "metadata.json"
        manifest.write_text(json.dumps(data), encoding="utf-8")
        for path in paths + [manifest]:
            path.replace(folder / path.name)
        return data


def _sound_zones(work, data, start, end):
    """按视区读取分类，返回以 0.1 秒为单位的连续区间。旧缓存没有色条。"""
    path = Path(work) / (data["source"] + ".zones-v1.bin")
    first, last = math.floor(start * 10), math.ceil(end * 10)
    try:
        with path.open("rb") as f:
            # AED 末帧与 WAV 时长可能相差一个采样窗口。
            if abs(f.seek(0, 2) - data["duration"] * 10) > 2:
                return []
            f.seek(first)
            zones = np.frombuffer(f.read(last - first), dtype=np.uint8)
    except OSError:
        return []
    if not zones.size or zones.max() > 3:
        return []
    # 保留真实边界与未确定的间隔。请求会预取并超采样，实际像素宽度由画布决定。
    edges = np.r_[0, np.flatnonzero(np.diff(zones)) + 1, len(zones)].tolist()
    return [[first + i, first + j, int(zones[i])] for i, j in zip(edges, edges[1:])]


def read_range(work, video, start, end, width):
    data = metadata(work, video)
    if not data:
        raise ValueError("波形缓存不可用，请重试")
    if not (0 <= start < end and math.isfinite(end) and 1 <= width <= 8192):
        raise ValueError("波形视区参数无效")
    end = min(end, data["duration"])
    if start >= end:
        return {"start": start, "step": 0, "peaks": []}
    target = (end - start) * RATE / width
    i = max((j for j, s in enumerate(STEPS) if s <= target), default=0)
    step = STEPS[i]
    first = math.floor(start * RATE / step)
    last = math.ceil(min(end * RATE, data["frames"]) / step)
    path = Path(work) / "waveform" / data["source"] / f"peaks_{i}.bin"
    with path.open("rb") as f:
        f.seek(first * 4)
        peaks = np.fromfile(f, dtype="<i2", count=(last - first) * 2).reshape(-1, 2)
    stride = max(1, math.ceil(len(peaks) / width))
    if stride > 1:
        indices = np.arange(0, len(peaks), stride)
        peaks = np.column_stack((np.minimum.reduceat(peaks[:, 0], indices),
                                 np.maximum.reduceat(peaks[:, 1], indices)))
    return {"start": first * step / RATE, "step": step * stride / RATE,
            "peaks": peaks.ravel().tolist(),
            "zones": _sound_zones(work, data, start, end)}
