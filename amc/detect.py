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


def _audio_levels(wav):
    """每 0.1 秒取相对电平，仅保留统计值，每批读取一分钟。"""
    levels = []
    with wave.open(str(wav), "rb") as source:
        step = source.getframerate() // 10
        while block := source.readframes(step * 600):
            pcm = np.frombuffer(block, dtype="<i2")
            samples = pcm[:len(pcm) // step * step].reshape(-1, step).astype(np.float32)
            levels.append(10 * np.log10(np.mean(samples ** 2, axis=1) + 1))
    return np.concatenate(levels) if levels else np.array([])


def review_candidates(candidates, probs, min_duration=15, wav=None, merge_gap=MERGE_GAP):
    """复核原检测。用同场录音估计伴奏强度，保留疑似误报供人工回听。"""
    if not candidates:
        return []
    seconds = len(probs) // 100
    per_second = probs[:seconds * 100].reshape(seconds, 100, 3).mean(axis=1)
    intervals = [(r["start"], r["end"]) for r in candidates]

    def dominance(start, end):
        frames = probs[round(start * 100):round(end * 100)]
        return float((frames[:, 1] >= frames[:, 2]).mean())

    # 有些录播中伴奏分数长期压过歌声。只在有足够同场样本时补充持续唱歌、
    # 讲话稀少的窗口，避免对所有录播一律降低 AED 的唱声占优门槛。
    typical = [dominance(a, b) for a, b in intervals if b - a >= 150]
    soft = len(typical) >= 3 and np.median(typical) < .4
    if soft:
        for start in range(0, seconds - 19, 10):
            speech, singing, music = per_second[start:start + 20].mean(axis=0)
            if speech < .15 and singing >= .6 and music >= .9:
                intervals.append((start, start + 20))
    merged = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1] + merge_gap:
            merged[-1][1] = max(b, merged[-1][1])
        else:
            merged.append([a, b])

    output = []
    margin = max(120, math.ceil(min_duration))

    def emit(start, end, depth=0):
        frames = probs[round(start * 100):round(end * 100)]
        if not len(frames) or end - start < min_duration:
            return
        duration = end - start
        section = per_second[int(start):int(end)]
        if depth < 3 and len(section) >= max(330, 2 * margin + 1):
            speech, singing, music = section.T
            if (speech > .5).mean() < .3:
                activity = singing + .35 * (music - speech)
                smooth = np.convolve(activity, np.ones(20) / 20, mode="same")
                pos = margin + int(np.argmin(smooth[margin:-margin]))
                # 较短的长段需要更明显的停顿，避免拆开同一首歌的间奏。
                if smooth[pos] < (.35 if duration < 360 else .45):
                    cut = int(start) + pos
                    emit(start, cut, depth + 1)
                    emit(cut, end, depth + 1)
                    return
        talking = float((frames[:, 0] > .5).mean())
        weak = dominance(start, end) < .25
        note = ""
        if talking > .2 or (weak and (not soft or talking > .11 or duration < 150)):
            note = "疑似背景音乐或聊天"
        elif duration < 120:
            note = "短片段"
        output.append(dict(start=start, end=end, score=float(frames[:, 1].mean()),
                           review=note, split=depth > 0))

    for a, b in merged:
        emit(a, b)

    main = [row for row in output if not row["review"]]
    if wav and len(main) >= 5:
        levels = _audio_levels(wav)
        bands = [np.percentile(levels[round(r["start"]*10):round(r["end"]*10)], [50, 90])
                 for r in main]
        median, loud = np.median(bands, axis=0)
        for row, (mid, peak) in zip(main, bands):
            if peak < loud - 6 or (mid < median - 8 and peak < loud - 3):
                row["review"] = "相对音量低，可能是背景音乐"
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

    total = sum(c["end"] - c["start"] for c in candidates)
    log(f"      候选段 {len(candidates)} 个，合计 {format_time(total)}")
    log(f"      清单已写入: {candidates_path}")
    return candidates
