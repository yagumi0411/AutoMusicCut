"""歌声区间检测：FireRedVAD AED 帧级概率 → 滑窗聚合 → 候选清单。

核心思路：
- FireRedVAD 的 AED（Audio Event Detection）模型逐帧输出
  speech / singing / music 三类概率，直接区分唱歌、杂谈、音乐；
- 对 singing 概率做滑窗聚合（默认 20s 窗 / 10s 步 / 0.5 阈值），
  相邻唱歌窗间隔 30s 以内合并，得到完整歌曲的候选区间；
- 参数用真实录播 + 人工时间戳标定（13 首真值全部命中、覆盖唱歌时长 84.6%，
  候选区间精度 83.1%；加上 win_frac_min 判别项前覆盖率为 88%）。

旧版 demucs+pyin 特征管线已由 FireRedVAD 取代（见 git 历史）。
"""

import hashlib
import itertools
import math
import shutil
import subprocess
import threading
import tempfile
import wave
from pathlib import Path

import numpy as np

from . import portable
from .timefmt import format_time, segment_duration

# ---- 检测参数（用真实数据标定，可用 CLI 覆盖）----
WIN_SEC = 20.0            # 滑窗长度（秒）
WIN_HOP_SEC = 10.0        # 滑窗步长（秒）
WIN_THRESH = 0.5          # 窗内 singing 平均概率阈值
WIN_FRAC_MIN = 0.08       # 窗内 singing 压过 speech 与 music 的帧占比下限
MERGE_GAP = 30.0          # 相邻唱歌窗间隔小于该值（秒）时合并
DEFAULT_MODEL_DIR = str(portable.HOME / "models/FireRedVAD/AED") if portable.HOME else "pretrained_models/FireRedVAD/AED"
HF_REPO = "FireRedTeam/FireRedVAD"

_FFMPEG_HINT = (
    "未找到 {tool}。请安装 ffmpeg 并把 ffmpeg/ffprobe 加入 PATH：\n"
    "  Windows: winget install Gyan.FFmpeg  或到 https://ffmpeg.org/download.html 下载后配置 PATH\n"
    "  macOS:   brew install ffmpeg\n"
    "  Linux:   sudo apt install ffmpeg"
)


def ensure_ffmpeg(tools=("ffmpeg", "ffprobe")):
    """预检外部依赖，缺失时给出可操作的提示而不是裸 FileNotFoundError。"""
    missing = [t for t in tools if shutil.which(t) is None]
    if missing:
        raise RuntimeError(_FFMPEG_HINT.format(tool="/".join(missing)))


def run_cmd(cmd, progress_cb=None):
    """执行外部命令；失败时把 stderr 末尾几行拼进异常，避免只看到 exit status 1。

    ffmpeg/ffprobe 默认 capture_output 会吞掉 stderr，用户遇到"编码不支持/磁盘满/
    文件损坏"时完全无从定位，这里把真正的原因暴露出来。
    """
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-8:])
        raise RuntimeError(
            f"命令失败（退出码 {proc.returncode}）: {' '.join(map(str, cmd[:3]))} ...\n"
            f"--- stderr 末尾 ---\n{tail or '(无输出)'}"
        )
    return proc


def ensure_model(model_dir=DEFAULT_MODEL_DIR):
    """检查 AED 模型文件，缺失时自动从 Hugging Face 下载。"""
    model_dir = Path(model_dir)
    if portable.HOME and model_dir == Path(DEFAULT_MODEL_DIR):
        return portable.ensure_model("FireRedVAD/AED")
    if not (model_dir / "model.pth.tar").exists() or \
       not (model_dir / "cmvn.ark").exists():
        print(f"首次使用：从 Hugging Face 下载 FireRedVAD AED 模型到 {model_dir}")
        from huggingface_hub import hf_hub_download
        hf_hub_download(HF_REPO, "AED/model.pth.tar",
                        local_dir=str(model_dir.parent))
        hf_hub_download(HF_REPO, "AED/cmvn.ark",
                        local_dir=str(model_dir.parent))
    return model_dir


def audio_cache_path(work_dir, video):
    """音轨版本与源文件身份绑定，避免复用同名同大小的旧内容。"""
    video = Path(video).resolve()
    stat = video.stat()
    key = f"{video}|{stat.st_size}|{stat.st_mtime_ns}|pcm16-mono-16000-v1"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]
    return Path(work_dir) / f"audio_{digest}.wav"


_AUDIO_LOCK = threading.Lock()


def _valid_audio(path):
    try:
        with wave.open(str(path), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                return False
            if not wav.getnframes():
                return False
            wav.setpos(wav.getnframes() - 1)
            return len(wav.readframes(1)) == 2
    except (OSError, EOFError, wave.Error):
        return False


def prepare_audio(work_dir, video, progress_cb=None):
    """检测与波形共用。单进程内串行抽取，完成前不暴露目标文件。"""
    path = audio_cache_path(work_dir, video)
    if _valid_audio(path):
        return path
    with _AUDIO_LOCK:
        if _valid_audio(path):
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            draft = Path(tmp) / "audio.wav"
            ffmpeg_extract_audio(video, draft, progress_cb=progress_cb)
            if not _valid_audio(draft) or path != audio_cache_path(work_dir, video):
                raise ValueError("音轨不完整或视频已更改，请重试")
            draft.replace(path)
    return path


def ffmpeg_extract_audio(video, out_wav, sr=16000, progress_cb=None):
    """用 ffmpeg 抽取 16kHz 单声道音轨（AED 输入）。"""
    def log(msg):
        print(msg, flush=True)
        if progress_cb:
            progress_cb(msg)

    log(f"[1/2] 抽取音轨: {video}")
    ensure_ffmpeg()
    cmd = [
        "ffmpeg", "-y", "-i", str(video),
        "-vn", "-map", "0:a:0",
        "-ac", "1", "-ar", str(sr),
        "-f", "wav", str(out_wav),
    ]
    run_cmd(cmd)
    log(f"      完成: {out_wav}")


_AED_CACHE = {}
_AED_LOCK = threading.Lock()


def load_aed(model_dir, use_gpu):
    """按 (model_dir, device) 缓存 AED 实例。

    此前 detect() 每次都 from_pretrained 重新加载，Web 上连续分析多个视频
    要反复付加载开销；缓存后同一进程内只加载一次。
    """
    from fireredvad import FireRedAed, FireRedAedConfig

    key = (str(Path(model_dir).resolve()), bool(use_gpu))
    if key not in _AED_CACHE:
        with _AED_LOCK:
            if key not in _AED_CACHE:
                _AED_CACHE[key] = FireRedAed.from_pretrained(
                    str(ensure_model(model_dir)),
                    FireRedAedConfig(use_gpu=use_gpu))
    return _AED_CACHE[key]


def singing_probs(wav_path, model_dir, use_gpu, progress_cb=None):
    """跑 AED，返回 (帧级概率 [N,3], 时长秒)。帧移 10ms。

    概率列顺序为 speech / singing / music。
    """
    def log(msg):
        print(msg, flush=True)
        if progress_cb:
            progress_cb(msg)

    log(f"[2/2] FireRedVAD 歌声检测 ({'cuda' if use_gpu else 'cpu'})...")
    aed = load_aed(model_dir, use_gpu)
    result, probs = aed.detect(str(wav_path))
    probs = probs.numpy()
    log(f"      完成，音频 {result['dur']:.0f}s")
    return probs, result["dur"]


def _merge_short_zones(zones):
    """仅合并不足一秒的显示标签。两侧不同取较长一侧，等长取前一侧。"""
    edges = np.r_[0, np.flatnonzero(np.diff(zones)) + 1, len(zones)].tolist()
    left = start = 0
    for i, end in enumerate(edges[1:]):
        if start and zones[start] == zones[left]:
            start = end
            continue
        if end - start < 10:
            has_next = end < len(zones)
            if start and (not has_next or zones[left] == zones[end]
                          or start - left >= edges[i + 2] - end):
                zones[start:end] = zones[left]
            elif has_next:
                zones[start:end] = zones[end]
                continue
        if zones[start] != zones[left]:
            left = start
        start = end
    return zones


def _save_sound_zones(audio, probs):
    """仅供波形显示，每 0.1 秒保存一个类别，0 未确定、1 讲话、2 演唱、3 音乐。"""
    if not len(probs):
        return
    frames = len(probs) // 10 * 10
    ticks = probs[:frames].reshape(-1, 10, 3).mean(axis=1)
    if frames < len(probs):
        ticks = np.vstack((ticks, probs[frames:].mean(axis=0)))
    # 约一秒平滑，避免换气时频繁跳色。伴奏与人声可以同时存在。
    padded = np.pad(ticks, ((5, 5), (0, 0)), mode="edge")
    speech, singing, music = (np.convolve(col, np.ones(11) / 11, "valid") for col in padded.T)
    vocal = (singing >= .5) & (singing > speech) & (singing > music * .7)
    zones = np.select([vocal, speech >= .46, music >= .48], [2, 1, 3], default=0).astype(np.uint8)
    _merge_short_zones(zones)
    target = Path(audio).with_suffix(".zones-v1.bin")
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        draft = Path(tmp) / target.name
        draft.write_bytes(zones.tobytes())
        draft.replace(target)


def validate_detection_parameters(min_duration, win_sec, win_thresh, merge_gap,
                                  win_frac_min, hop_sec=WIN_HOP_SEC):
    limits = {
        "min_duration": (min_duration, 0, None),
        "win_sec": (win_sec, 0.01, None),
        "hop_sec": (hop_sec, 0.01, None),
        "win_thresh": (win_thresh, 0, 1),
        "merge_gap": (merge_gap, 0, None),
        "win_frac_min": (win_frac_min, 0, 1),
    }
    for name, (value, minimum, maximum) in limits.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or \
                not math.isfinite(value) or value < minimum or \
                (maximum is not None and value > maximum):
            bound = f"{minimum}~{maximum}" if maximum is not None else f">= {minimum}"
            raise ValueError(f"{name} 必须是 {bound} 的有限数值")


def window_candidates(singing_p, speech_p=None, music_p=None,
                      win_sec=WIN_SEC, hop_sec=WIN_HOP_SEC, thresh=WIN_THRESH,
                      win_frac_min=WIN_FRAC_MIN, merge_gap=MERGE_GAP,
                      min_duration=15.0):
    """滑窗聚合 singing 概率 → 候选段列表 [{"start","end","score"}]。

    帧级概率帧移 10ms，返回秒单位的候选区间。

    判别项 win_frac_min：杂谈配 BGM 时，BGM 的旋律会让 singing 概率也很高，
    但模型始终认为 music 才是主类；真唱时人声突出，singing 会压过 speech 与
    music。实测（2 小时录播 + 13 首真值视频）要求"唱赢"帧占比不低于 0.08，
    可在不损失召回的前提下剔除大部分误报。传 0 关闭该判别项。
    """
    validate_detection_parameters(min_duration, win_sec, thresh, merge_gap,
                                  win_frac_min, hop_sec)
    frame_hop = 0.01
    n = len(singing_p)
    if not n:
        return []
    win_f = min(n, int(win_sec / frame_hop))
    hop_f = max(1, int(hop_sec / frame_hop))
    use_frac = win_frac_min > 0 and speech_p is not None and music_p is not None

    clusters = []  # [start_sec, end_sec, [窗得分]]
    last_start = n - win_f
    # 短输入使用实际长度；末尾补一个右对齐完整窗口，避免漏掉不足一个步长的尾部。
    starts = itertools.chain(range(0, last_start + 1, hop_f),
                             [last_start] if last_start % hop_f else [])
    for start in starts:
        sl = slice(start, start + win_f)
        w_singing = singing_p[sl]
        score = float(w_singing.mean())
        if score < thresh:
            continue
        if use_frac:
            win_frac = float(((w_singing >= speech_p[sl]) &
                              (w_singing >= music_p[sl])).mean())
            if win_frac < win_frac_min:
                continue
        t = start * frame_hop
        end = (start + win_f) * frame_hop
        if clusters and t - clusters[-1][1] <= merge_gap:
            clusters[-1][1] = end
            clusters[-1][2].append(score)
        else:
            clusters.append([t, end, [score]])

    candidates = []
    for t0, t1, scores in clusters:
        if t1 - t0 < min_duration:
            continue
        candidates.append({
            "start": t0,
            "end": min(t1, n * frame_hop),
            "score": float(np.mean(scores)),
        })
    return candidates


def confidence_of(score):
    """窗平均概率 → 置信度档位。"""
    if score >= 0.6:
        return "高"
    if score >= 0.45:
        return "中"
    return "低"


def _audio_levels(wav, start, end):
    """只读取候选范围内的音频，每分钟分批计算 0.1 秒相对电平。"""
    levels = []
    with wave.open(str(wav), "rb") as source:
        step = source.getframerate() // 10
        source.setpos(min(round(start * 10) * step, source.getnframes()))
        remaining = min(round(end * 10) * step, source.getnframes()) - source.tell()
        while remaining >= step:
            block = source.readframes(min(remaining, step * 600))
            pcm = np.frombuffer(block, dtype="<i2")
            if len(pcm) < step:
                break
            remaining -= len(pcm)
            samples = pcm[:len(pcm) // step * step].reshape(-1, step).astype(np.float32)
            levels.append(10 * np.log10(np.mean(samples ** 2, axis=1) + 1))
    return np.concatenate(levels) if levels else np.array([])


def _repeated_audio(levels, singing):
    """每 20 秒抽查一次，检查相隔 30～150 秒的两处歌声音量起伏是否几乎一致。"""
    # 比较 0.1 秒电平的变化量，避免把两段音量相近的平稳伴奏或静音判成循环。
    changes = np.diff(levels.astype(np.float64))
    width = 300
    for start in range(0, len(changes) - 2 * width + 1, 200):
        sample = changes[start:start + width]
        energy = sample @ sample
        if (energy < width or np.count_nonzero(np.abs(sample) > 1) < 30
                or singing[start // 10:start // 10 + 30].mean() < .5):
            continue
        later = changes[start + width:start + 1500 + width]
        power = np.r_[0., np.cumsum(later * later)]
        norms = np.sqrt(energy * np.maximum(width, power[width:] - power[:-width]))
        matches = np.correlate(later, sample, mode="valid") / norms
        if matches.max() > .95:
            other = (start + width + int(matches.argmax())) // 10
            if singing[other:other + 30].mean() >= .5:
                return True
    return False


def _brief_pause(wav, start, end, singing, music, margin):
    """长连唱的短暂停顿可能被 20 秒平滑掩盖。要求伴奏回落、音量骤降且两侧持续演唱。"""
    pad = max(150, margin)
    dips = np.flatnonzero((singing < .2) & (music < .9))
    dips = dips[(dips >= pad) & (dips < len(singing) - pad)]
    if not len(dips):
        return None
    levels = _audio_levels(wav, int(start), int(end))
    volume = levels[:len(levels) // 10 * 10].reshape(-1, 10).mean(axis=1)
    dips = dips[dips < len(volume)]
    if len(dips):
        pos = int(dips[np.argmin(volume[dips])])
        # 伴奏与歌声同时中断数秒时，新歌前奏可能占去换歌后的一部分时间。
        near = slice(pos - 4, pos + 5)
        silence = (singing[near] < .2) & (music[near] < .3)
        minimum = .5 if silence.sum() >= 3 else .6
        if (np.median(volume) - volume[pos] >= 24
                and singing[pos-60:pos].mean() > minimum and singing[pos:pos+60].mean() > minimum):
            return pos
    return None


def review_candidates(candidates, probs, min_duration=15, wav=None, merge_gap=MERGE_GAP):
    """复核原检测。用同场录音估计伴奏强度，保留疑似误报供人工回听。"""
    seconds = len(probs) // 100
    per_second = probs[:seconds * 100].reshape(seconds, 100, 3).mean(axis=1)
    intervals = [(r["start"], r["end"]) for r in candidates]

    def dominance(start, end):
        frames = probs[round(start * 100):round(end * 100)]
        return float((frames[:, 1] >= frames[:, 2]).mean())

    # 伴奏可能长期压过歌声。缺少同场参照时只补讲话更少、歌声更强的窗口。
    typical = [dominance(a, b) for a, b in intervals if b - a >= 150]
    soft = len(typical) >= 3 and np.median(typical) < .4
    sparse = len(typical) < 3
    if soft or sparse:
        max_speech, min_singing = (.05, .7) if sparse else (.15, .6)
        for start in range(0, seconds - 19, 10):
            speech, singing, music = per_second[start:start + 20].mean(axis=0)
            if speech < max_speech and singing >= min_singing and music >= .9:
                intervals.append((start, start + 20))
    merged = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1] + merge_gap:
            merged[-1][1] = max(b, merged[-1][1])
        else:
            merged.append([a, b])

    output = []
    borderline = []
    margin = max(120, math.ceil(min_duration))

    def emit(start, end, depth=0):
        frames = probs[round(start * 100):round(end * 100)]
        if not len(frames) or end - start < min_duration:
            return
        duration = end - start
        anchored = not sparse or any(c["start"] < end and c["end"] > start for c in candidates)
        if not anchored and duration < 120:
            return
        section = per_second[int(start):int(end)]
        if depth < 3 and len(section) >= 2 * margin + 1:
            speech, singing, music = section.T
            if (speech > .5).mean() < .3:
                activity = singing + .35 * (music - speech)
                smooth = np.convolve(activity, np.ones(20) / 20, mode="same")
                pos = margin + int(np.argmin(smooth[margin:-margin]))
                # 两首短歌也可能被合并。不到 330 秒时，必须有明显的停唱和
                # 伴奏中断或讲话，不能只凭间奏，且两侧都要有持续演唱。
                separate = smooth[pos] < (.35 if duration < 360 else .45)
                gap = slice(pos - 10, pos + 10)
                if duration < 330:
                    quiet = (singing[gap] < .2) & ((music[gap] < .3) | (speech[gap] > .6))
                    separate = (quiet.sum() >= 12 and singing[:pos].mean() >= .6
                                and singing[pos:].mean() >= .6)
                elif (separate and music[gap].mean() >= .9 and music[gap].min() >= .6
                      and (singing[gap] < .2).sum() < 18):
                    # 持续伴奏中的短插话可能是单曲间奏，仍允许下方查找独立的换歌证据。
                    separate = False
                if not separate and wav and duration >= 360:
                    pos = _brief_pause(wav, start, end, singing, music, margin)
                    separate = pos is not None
                if separate:
                    cut = int(start) + pos
                    emit(start, cut, depth + 1)
                    emit(cut, end, depth + 1)
                    return
        talking = float((frames[:, 0] > .5).mean())
        strength = dominance(start, end)
        weak = strength < .25
        score = float(frames[:, 1].mean())
        # 分隔处的报幕会占到短歌的一成。排除两端再核对主体，整段仍限制讲话占比。
        inside = section[10:-10] if depth and duration >= 120 else section
        supported = (sparse and duration >= (120 if depth else 150) and strength >= .08
                     and talking < .11 and inside[:, 0].mean() < .05 and inside[:, 1].mean() >= .7)
        note = ""
        if not anchored:
            note = "伴奏较强，疑似漏检演唱"
        elif talking > .2 or (weak and not supported and (not soft or talking > .11 or duration < 150)):
            note = "疑似背景音乐或聊天"
            # 讲话与歌声可同时出现。仅在歌声占优、单独讲话很少时再核对同场电平。
            mixed = (talking > .2 and not weak and score >= .6
                     and ((frames[:, 0] > .5) & (frames[:, 1] < .2)).mean() < .11)
            if duration >= 150 and (mixed or (talking <= .2 and strength >= WIN_FRAC_MIN and score >= .65)):
                borderline.append(len(output))
        elif duration < 120:
            # 仅对有同场长歌参照的录播放宽首尾限制，避免把整个短音频当成跨分P歌曲。
            at_edge = start <= WIN_SEC or end >= seconds - WIN_SEC
            if sparse or not at_edge or duration < 60 or score < .7 or talking >= .1 or weak:
                note = "短片段"
        output.append(dict(start=start, end=end, score=score,
                           review=note, split=depth > 0))

    for a, b in merged:
        emit(a, b)

    main = [row for row in output if not row["review"]]
    if wav and main:
        bands = []
        for row in main:
            levels = _audio_levels(wav, row["start"], row["end"])
            singing = per_second[int(row["start"]):int(row["end"]), 1]
            if _repeated_audio(levels, singing):
                row["review"] = "音量变化高度重复，疑似循环背景音乐"
            elif len(levels):
                bands.append((row, np.percentile(levels, [50, 90])))
        if len(bands) >= 5:
            median, loud = np.median([values for _, values in bands], axis=0)
            for row, (mid, peak) in bands:
                if peak < loud - 6 or (mid < median - 8 and peak < loud - 3):
                    row["review"] = "相对音量低，可能是背景音乐"
            # 伴奏强且混有少量讲话时，检测分数相近的真唱和 BGM 往往音量不同。
            # 只恢复中位电平和高电平均达到同场典型演唱水平的片段。
            for index in borderline:
                row = output[index]
                levels = _audio_levels(wav, row["start"], row["end"])
                if not len(levels):
                    continue
                mid, peak = np.percentile(levels, [50, 90])
                singing = per_second[int(row["start"]):int(row["end"]), 1]
                if mid >= median and peak >= loud and not _repeated_audio(levels, singing):
                    row["review"] = ""
    return output


def detect(video, work_dir="work", candidates_path="candidates.txt",
           model_dir=DEFAULT_MODEL_DIR, device="cpu", min_duration=15.0,
           win_sec=WIN_SEC, win_thresh=WIN_THRESH, merge_gap=MERGE_GAP,
           win_frac_min=WIN_FRAC_MIN, progress_cb=None, review=False):
    """检测主流程：产出候选清单文件，返回候选列表。

    progress_cb: 可选的进度回调，参数为日志字符串（供 Web 轮询展示）。
    """
    def log(msg):
        print(msg, flush=True)
        if progress_cb:
            progress_cb(msg)

    validate_detection_parameters(min_duration, win_sec, win_thresh, merge_gap, win_frac_min)
    if device not in ("cpu", "cuda"):
        raise ValueError("device 必须是 cpu 或 cuda")
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    video = Path(video)

    audio_wav = prepare_audio(work_dir, video, progress_cb)

    use_gpu = (device == "cuda")
    if use_gpu:
        import torch
        if not torch.cuda.is_available():
            log("警告: CUDA 不可用，回退到 CPU")
            use_gpu = False
    probs, dur = singing_probs(audio_wav, model_dir, use_gpu,
                               progress_cb=progress_cb)
    candidates = window_candidates(
        probs[:, 1], speech_p=probs[:, 0], music_p=probs[:, 2],
        win_sec=win_sec, thresh=win_thresh, win_frac_min=win_frac_min,
        merge_gap=merge_gap, min_duration=min_duration)
    if review:
        candidates = review_candidates(candidates, probs, min_duration, audio_wav, merge_gap)
        log(f"拆分后片段 {sum(c['split'] for c in candidates)} 段，待核对 {sum(bool(c['review']) for c in candidates)} 段")
    for c in candidates:
        c["confidence"] = confidence_of(c["score"])

    lines = [
        "# AutoMusicCut 候选清单（仅供参考，最终以人工清单 songs.txt 为准）",
        f"# 视频: {video.name}（时长 {format_time(dur)}）",
        "# 格式: 序号 | 开始 | 结束 | 时长 | 置信度 | 概率",
    ]
    for i, c in enumerate(candidates, 1):
        d = segment_duration(c["start"], c["end"])
        extra = (" | " + c["review"] + " | " + ("拆分建议" if c["split"] else "")) if review else ""
        lines.append(
            f"{i:3d} | {format_time(c['start'])} | {format_time(c['end'])} "
            f"| {format_time(d, short=True)} | {c['confidence']} | {c['score']:.2f}{extra}"
        )
    target = Path(candidates_path)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        draft = Path(tmp) / "candidates.txt"
        draft.write_text("\n".join(lines) + "\n", encoding="utf-8")
        draft.replace(target)

    try:
        _save_sound_zones(audio_wav, probs)
    except OSError:
        log("声音分区缓存写入失败，候选清单已保留")

    total = sum(c["end"] - c["start"] for c in candidates)
    log(f"      候选段 {len(candidates)} 个，合计 {format_time(total)}")
    log(f"      清单已写入: {candidates_path}")
    return candidates
