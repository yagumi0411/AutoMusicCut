"""歌声片段歌名识别：SenseVoiceSmall ASR → 多源歌词搜索 → 相似度融合排序。

定位：**人工确认的辅助**，不自动填写歌名。
- 本地 ASR 把唱歌段转写成歌词文本（翻唱也能识别，绕开音频指纹"只能匹配原唱"的限制）；
- 可选用酷狗或网易云文字检索，未匹配时查询 LRCLIB 与可选的 Genius；
- 用多段歌词交叉核对候选，低证据时返回空列表。

LRCLIB 搜索字段为歌名、艺人和专辑。先按曲名检索，证据不足时用采样窗口的
高频词复查综合字段。返回歌词仅用于核验，不根据文件名、路灯或清单推断歌名。

人声分离按完整候选段执行一次；work_dir 可用时缓存分离人声与 ASR 文本，供
重复识别和 recognize-all 复用。

模型（SenseVoiceSmall）懒加载单例，一次加载、多段复用。
搜索结果可能为空/不准：冷门歌、纯音乐、BGM 太吵、主播明显改词时给不出答案，
此时返回空由人工处理即可。
"""

import asyncio
import concurrent.futures
import difflib
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from html.parser import HTMLParser
from pathlib import Path

import httpx

from . import portable

ASR_MODEL = "iic/SenseVoiceSmall"
LRCLIB_API = "https://lrclib.net/api/search"
GENIUS_API = "https://api.genius.com/search"
HTTP_TIMEOUT_SEC = 15
USER_AGENT = "AutoMusicCut/1.0 (local tool)"
HIGH_MIN_SCORE = 0.55     # 高置信度优先；无结果时再使用低阈值
RELAXED_MIN_SCORE = 0.20
MIN_EVIDENCE_CHARS = 24   # 短转写需要更多上下文，避免常见短语虚高
MAX_CANDIDATES = 10
MIN_LYRIC_COVERAGE = 0.10  # 不同三字符片段中，至少一成也出现在返回歌词里
QUERY_HIT_BONUS = 0.04
SOURCE_WEIGHTS = {"lrclib": 1.0, "genius": 0.9}
N_QUERIES = 5             # 短查询个数（每段歌词拆出多少个搜索词）
QUERY_WINDOW = 2          # 拉丁文字每个搜索窗口的词数
CJK_QUERY_WINDOW = 6      # 中日韩文字没有分词边界，使用字符窗口
SEARCH_TOP_K = 5          # 每次查询取回的候选上限
RECOGNITION_WINDOW_SEC = 35
RECOGNITION_SAMPLE_POSITIONS = (0.15, 0.5, 0.85)
TRANSCRIPTION_MAX_SEC = 30
TRANSCRIPTION_MIN_SEC = 15
CACHE_VERSION = "v1"
CACHE_MAX_ENTRIES = 64
CACHE_MAX_BYTES = 1024 ** 3


# ---- ASR：懒加载单例 ----

_SENSEVOICE = None
_SENSEVOICE_LOCK = threading.Lock()
_TRANSCRIBE_LOCK = threading.Lock()


def ensure_asr():
    """懒加载 SenseVoiceSmall 模型（单例，多段复用）。

    双重检查加锁：/api/recognize 与 /api/recognize-all 可能并发进入，
    无锁时两个线程会各自加载一次完整模型。
    """
    global _SENSEVOICE
    if _SENSEVOICE is None:
        with _SENSEVOICE_LOCK:
            if _SENSEVOICE is None:
                from funasr import AutoModel  # 延迟导入，避免拖慢启动
                model = ASR_MODEL
                if portable.HOME:
                    # 启动器将 cwd 固定在便携目录。SentencePiece 的 Windows 文件接口
                    # 无法可靠处理中文绝对路径，因此传入纯 ASCII 的相对路径。
                    model = os.path.relpath(portable.ensure_model("SenseVoiceSmall"))
                _SENSEVOICE = AutoModel(
                    model=model,
                    model_revision="master",
                    trust_remote_code=False,
                    disable_update=True,
                )
    return _SENSEVOICE


def transcribe(wav_path, lang="auto"):
    """ASR 转写给定 wav 的歌词，返回纯歌词文本（带事件标签剥离后）。

    wav 需为按时间段截取好的窗口（见 recognize_segment）。
    SenseVoice 结果可能是 dict 或 str，统一取文本；
    输出里可能混入 <|zh|>、<|BGM|>、<|withitn|> 等标签，全部剥离，
    只保留歌词本身（否则标签会污染搜索词与相似度比对）。
    """
    model = ensure_asr()
    # AutoModel.generate 会修改共享配置；避免不同任务的语言参数相互污染。
    with _TRANSCRIBE_LOCK:
        res = model.generate(
            input=str(wav_path),
            language=lang,      # auto 支持中/英/日/韩/粤自动识别
            use_itn=False,      # 保留歌词原文字形，不进行数字/日期转换
            batch_size_s=60,
        )
    text = ""
    for r in res:
        s = r.get("text") if isinstance(r, dict) else str(r)
        if s:
            text += s + " "
    text = re.sub(r"<\|[^>]*\|>", "", text)   # 剥离 SenseVoice 标签
    return " ".join(text.split())


_QUERY_UNIT_RE = re.compile(
    r"[一-鿿぀-ヿ가-힣]|[a-zA-Z0-9]+")
_QUERY_SENTENCE_RE = re.compile(r"[\n。！？!?；;]+")


def build_queries(text, n=N_QUERIES, window=QUERY_WINDOW):
    """优先按 ASR 标点切句，再从句子内生成带重叠的短查询。

    拉丁文字按词窗口切分；中日韩文字按字符窗口切分。标点不可用时仍按完整
    转写生成窗口，保持对无标点 ASR 输出的兼容。
    """
    sentences = [s for s in _QUERY_SENTENCE_RE.split(text or "") if s.strip()]
    if not sentences:
        return []
    candidates = []
    for sentence in sentences:
        units = _QUERY_UNIT_RE.findall(sentence)
        if not units:
            continue
        cjk = any(len(unit) == 1 and not unit.isascii() for unit in units)
        size = CJK_QUERY_WINDOW if cjk else window
        joiner = "" if cjk else " "
        if len(units) <= size + 2:
            windows = [units]
        else:
            step = max(1, size // 2)
            starts = list(range(0, len(units) - size + 1, step))
            if starts[-1] != len(units) - size:
                starts.append(len(units) - size)
            windows = [units[i:i + size] for i in starts]
        for part in windows:
            query = joiner.join(part)
            if query and query not in candidates:
                candidates.append(query)
    if len(candidates) <= n:
        return candidates
    if n <= 1:
        return candidates[:1]
    indexes = [round(k * (len(candidates) - 1) / (n - 1)) for k in range(n)]
    return [candidates[i] for i in indexes]


class _GeniusLyricsParser(HTMLParser):
    """从 Genius 歌曲页中提取 data-lyrics-container 的文本。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self._depth:
            if tag == "div":
                self._depth += 1
                self.parts.append("\n")
            elif tag == "br":
                self.parts.append("\n")
        elif tag == "div" and "data-lyrics-container" in attrs:
            self._depth = 1

    def handle_startendtag(self, tag, attrs):
        if self._depth and tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self._depth and tag == "div":
            self._depth -= 1
            if self._depth:
                self.parts.append("\n")

    def handle_data(self, data):
        if self._depth:
            self.parts.append(data)

    def text(self):
        return " ".join("".join(self.parts).split())


def _genius_token():
    return os.environ.get("GENIUS_ACCESS_TOKEN", "").strip() or None


def _normalize_hit(source, item, query_index):
    if source == "lrclib":
        title = item.get("trackName") or item.get("name") or ""
        artist = item.get("artistName") or ""
        lyrics = item.get("plainLyrics") or ""
        source_id = item.get("id")
        url = ""
    else:
        title = item.get("title") or ""
        artist = item.get("artist_names") or item.get("artist") or ""
        lyrics = item.get("plainLyrics") or ""
        source_id = item.get("id")
        url = item.get("url") or ""
    return {
        "title": title,
        "artist": artist,
        "plainLyrics": lyrics,
        "source": source,
        "source_id": source_id,
        "url": url,
        "query_index": query_index,
    }


async def _search_lrclib_async(client, query, query_index, top_k, field="q"):
    try:
        response = await client.get(LRCLIB_API, params={field: query})
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError("LRCLIB 请求失败") from exc
    if not isinstance(data, list):
        raise ValueError("LRCLIB 响应格式错误")
    out = []
    for item in data or []:
        if item.get("plainLyrics"):
            out.append(_normalize_hit("lrclib", item, query_index))
        if len(out) >= top_k:
            break
    return out


async def _search_genius_async(client, query, query_index, top_k, token):
    try:
        response = await client.get(
            GENIUS_API,
            params={"q": query},
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError("Genius 请求失败") from exc
    if not isinstance(data, dict):
        raise ValueError("Genius 响应格式错误")
    hits = (data.get("response") or {}).get("hits") or []
    out = []
    for hit in hits:
        item = hit.get("result") or {}
        if not item.get("id") or not item.get("title"):
            continue
        primary = item.get("primary_artist") or {}
        normalized = {
            "id": item.get("id"),
            "title": item.get("title"),
            "artist_names": primary.get("name") or "",
            "url": item.get("url") or "",
        }
        out.append(_normalize_hit("genius", normalized, query_index))
        if len(out) >= top_k:
            break
    return out


async def _fetch_genius_lyrics_async(client, url):
    if not url:
        return ""
    try:
        response = await client.get(url)
        response.raise_for_status()
    except Exception:  # noqa: BLE001 歌词网页不可用则降级到标题/艺人
        return ""
    parser = _GeniusLyricsParser()
    try:
        parser.feed(response.text)
        return parser.text()
    except Exception:  # noqa: BLE001
        return ""


async def _search_many_async(client, queries, top_k, token, title_terms=None):
    tasks = []
    task_meta = []
    slots = asyncio.Semaphore(2)

    async def lookup(term, index):
        async with slots:
            try:
                if title_terms is None:
                    return await _search_lrclib_async(client, term, index, top_k)
                return await _search_lrclib_async(client, term, index, 20, field="track_name")
            finally:
                await asyncio.sleep(.4)

    for query_index, query in enumerate(queries if title_terms is None else title_terms):
        tasks.append(lookup(query, query_index))
        task_meta.append(("lrclib", query_index))
    if token:
        for query_index, query in enumerate(queries):
            tasks.append(
                _search_genius_async(client, query, query_index, top_k, token)
            )
            task_meta.append(("genius", query_index))

    responses = await asyncio.gather(*tasks, return_exceptions=True)
    if responses and all(isinstance(item, Exception) for item in responses):
        raise RuntimeError("歌词检索服务不可用，请检查网络后重试")
    lrclib_results = []
    genius_results = []
    for (source, _), result in zip(task_meta, responses):
        if isinstance(result, Exception):
            continue
        if source == "lrclib":
            lrclib_results.extend(result)
        else:
            genius_results.extend(result)

    if not genius_results:
        return lrclib_results

    unique = {}
    for item in genius_results:
        key = item["source_id"] or item["url"]
        unique.setdefault(key, item)
    semaphore = asyncio.Semaphore(4)

    async def fill_lyrics(item):
        async with semaphore:
            return await _fetch_genius_lyrics_async(client, item["url"])

    keys = list(unique)
    lyrics_list = await asyncio.gather(
        *(fill_lyrics(unique[key]) for key in keys), return_exceptions=True
    )
    lyrics_by_id = {}
    for key, lyrics in zip(keys, lyrics_list):
        if not isinstance(lyrics, Exception):
            lyrics_by_id[key] = lyrics
    for item in genius_results:
        item["plainLyrics"] = lyrics_by_id.get(
            item["source_id"] or item["url"], ""
        )
    return lrclib_results + genius_results


def search_lyrics_many(queries, top_k=SEARCH_TOP_K, title_terms=None, lrclib_only=False):
    """并发检索 lrclib 与可选的 Genius，返回带查询索引的统一候选。"""
    queries = list(queries)
    if not queries and not title_terms:
        return []
    headers = {"User-Agent": USER_AGENT}
    token = None if lrclib_only else _genius_token()

    async def run():
        async with httpx.AsyncClient(
                headers=headers, timeout=HTTP_TIMEOUT_SEC,
                follow_redirects=True) as client:
            return await _search_many_async(client, queries, top_k, token, title_terms)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(run())
    # 调用方已有事件循环时不能嵌套 asyncio.run，转到独立线程执行。
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(run())).result()

_KEEP_CHARS_RE = re.compile(r"[^A-Za-z一-鿿぀-ヿ가-힣0-9]+")


def _text_sim(a, b):
    """转写片段与歌词局部窗口的字符级 F1，范围 0~1。

    在歌词中寻找与转写长度相近的最佳窗口，避免整首歌词拉低片段分数。
    窗口至少包含 MIN_EVIDENCE_CHARS 个字符，使两三个常见字的偶然命中无法
    得到满分。F1 定义为 2 * 匹配字符数 / (转写长度 + 窗口长度)。
    """
    def compact(s):
        return _KEEP_CHARS_RE.sub("", unicodedata.normalize("NFKC", s)).lower()

    a, b = compact(a), compact(b)
    if not a or not b:
        return 0.0
    window_len = min(len(b), max(len(a), MIN_EVIDENCE_CHARS))
    if len(b) <= window_len:
        windows = [b]
    else:
        starts = set()
        gram_len = min(3, len(a))
        for i in range(max(1, len(a) - gram_len + 1)):
            gram = a[i:i + gram_len]
            pos = b.find(gram)
            occurrences = 0
            while pos >= 0 and occurrences < 8:
                starts.add(max(0, min(len(b) - window_len, pos - i)))
                occurrences += 1
                pos = b.find(gram, pos + 1)
        matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
        block = matcher.find_longest_match(0, len(a), 0, len(b))
        if block.size:
            starts.add(max(0, min(len(b) - window_len, block.b - block.a)))
        if not starts:
            starts.update((0, len(b) - window_len))
        windows = [b[start:start + window_len] for start in sorted(starts)[:256]]

    best = 0.0
    for window in windows:
        blocks = difflib.SequenceMatcher(
            None, a, window, autojunk=False
        ).get_matching_blocks()
        matched = sum(block.size for block in blocks)
        score = 2.0 * matched / (len(a) + len(window))
        if score > best:
            best = score
    return min(1.0, best)


def confidence_of_score(score):
    if score >= 0.7:
        return "高"
    if score >= 0.4:
        return "中"
    return "低"


def segment_wav(video, start, end, out_wav, samplerate=16000, channels=1):
    """截取 [start, end) 秒；人声分离使用 44.1k 立体声，ASR 使用 16k 单声道。"""
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{start:.3f}", "-i", str(video), "-t", f"{end - start:.3f}",
        "-vn", "-map", "0:a:0", "-ac", str(channels), "-ar", str(samplerate),
        "-f", "wav", str(out_wav),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True,
                   encoding="utf-8", errors="replace")
    return out_wav


def recognition_windows(start, end):
    """为长候选段挑选多个转写窗口，避开首尾切换噪声。

    候选段常含前奏、间奏或主播说话。对超过一个窗口的片段，在其前、中、后部
    各抽取约 35 秒；窗口彼此独立评分，只要任一窗口转写到歌词即可召回曲目。
    """
    duration = end - start
    if duration <= RECOGNITION_WINDOW_SEC:
        return [(start, end)]
    travel = duration - RECOGNITION_WINDOW_SEC
    return [
        (start + travel * pos, start + travel * pos + RECOGNITION_WINDOW_SEC)
        for pos in RECOGNITION_SAMPLE_POSITIONS
    ]


def transcription_chunks(audio, samplerate):
    """完整覆盖人声；优先在 15~30 秒之间的低能量停顿切分，不丢弃轻声唱歌。"""
    import numpy as np

    maximum = int(TRANSCRIPTION_MAX_SEC * samplerate)
    minimum = int(TRANSCRIPTION_MIN_SEC * samplerate)
    frame = max(1, int(0.02 * samplerate))
    start = 0
    while start < len(audio):
        end = min(start + maximum, len(audio))
        # 避免末尾仅剩几秒，短到缺少识别上下文。
        if maximum < len(audio) - start < maximum + minimum:
            end = start + (len(audio) - start) // 2
        if end < len(audio):
            section = audio[start + minimum:end]
            usable = len(section) // frame * frame
            if usable:
                energies = np.mean(np.square(section[:usable].reshape(-1, frame)), axis=1)
                # 有明显停顿才移动切点；持续唱歌仍按最大时长切分。
                quiet = np.flatnonzero(
                    energies <= max(1e-8, float(np.median(energies)) * 0.1))
                if len(quiet):
                    end = start + minimum + int(quiet[-1]) * frame + frame // 2
        yield start, end
        start = end


_VOCALS_CACHE_LOCK = threading.Lock()


def _video_identity(video):
    path = Path(video)
    try:
        stat = path.stat()
        resolved = path.resolve()
        return f"{resolved}|{stat.st_size}|{stat.st_mtime_ns}"
    except OSError:
        return str(path)


def _cache_root(video, work_dir):
    digest = hashlib.sha256(_video_identity(video).encode("utf-8")).hexdigest()[:16]
    return Path(work_dir) / "recognition_cache" / digest


def _range_key(start, end, suffix=""):
    start_ms = int(round(start * 1000))
    end_ms = int(round(end * 1000))
    raw = f"{CACHE_VERSION}|{start_ms}|{end_ms}|{suffix}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _valid_soundfile(path):
    import soundfile as sf

    try:
        info = sf.info(path)
        if info.frames > 0 and info.samplerate > 0:
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass
    return False


def _transcript_cache_path(video, start, end, lang, work_dir):
    if not work_dir:
        return None
    key = _range_key(start, end, f"asr|{lang}")
    return _cache_root(video, work_dir) / "transcripts" / f"{key}.json"


def _load_cached_transcript(video, start, end, lang, work_dir):
    path = _transcript_cache_path(video, start, end, lang, work_dir)
    if not path or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        text = data.get("text")
        return text if isinstance(text, str) else None
    except (OSError, ValueError, TypeError):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def _save_cached_transcript(video, start, end, lang, work_dir, text):
    path = _transcript_cache_path(video, start, end, lang, work_dir)
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(
        f".{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        temp.write_text(
            json.dumps(
                {"text": text, "version": CACHE_VERSION}, ensure_ascii=False
            ),
            encoding="utf-8",
        )
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _prune_cache(root, keep=None):
    """限制会话缓存占用的条目数与总字节数，优先删除最旧文件。"""
    root = Path(root)
    keep = Path(keep) if keep else None
    if not root.exists():
        return
    files = [p for p in root.rglob("*") if p.is_file()]
    try:
        files.sort(key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    total = 0
    sizes = {}
    for path in files:
        try:
            sizes[path] = path.stat().st_size
            total += sizes[path]
        except OSError:
            continue
    removable = list(files)
    while removable and (
            len(files) > CACHE_MAX_ENTRIES * 2 or total > CACHE_MAX_BYTES):
        path = removable.pop(0)
        if keep and path == keep:
            continue
        try:
            path.unlink()
            total -= sizes.get(path, 0)
            files.remove(path)
        except OSError:
            continue


def _ensure_cached_vocals(video, start, end, work_dir, progress_cb):
    from .vocals import extract_vocals

    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    root = _cache_root(video, work_dir)
    vocals_path = root / "vocals" / f"{_range_key(start, end, 'vocals')}.wav"
    with _VOCALS_CACHE_LOCK:
        if vocals_path.exists() and _valid_soundfile(vocals_path):
            return vocals_path
        vocals_path.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix=".amc_vocals_", dir=work_dir))
        mix_path = temp_dir / "mix.wav"
        temp_vocals = temp_dir / "vocals.wav"
        try:
            segment_wav(video, start, end, mix_path,
                        samplerate=44100, channels=2)
            extract_vocals(mix_path, temp_vocals, progress_cb=progress_cb)
            if not _valid_soundfile(temp_vocals):
                raise RuntimeError("人声分离结果为空")
            os.replace(temp_vocals, vocals_path)
            _prune_cache(root, keep=vocals_path)
            return vocals_path
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _with_vocals(video, start, end, work_dir, progress_cb, callback):
    """复用整段人声；无 work_dir 时使用调用期临时目录。"""
    if work_dir:
        return callback(
            _ensure_cached_vocals(video, start, end, work_dir, progress_cb)
        )
    with tempfile.TemporaryDirectory(prefix=".amc_vocals_") as temp_dir:
        temp_dir = Path(temp_dir)
        mix_path, vocals_path = temp_dir / "mix.wav", temp_dir / "vocals.wav"
        segment_wav(video, start, end, mix_path, samplerate=44100, channels=2)
        from .vocals import extract_vocals

        extract_vocals(mix_path, vocals_path, progress_cb=progress_cb)
        return callback(vocals_path)


def _retry_sparse_block(text, audio, sr, wav, lang, video, start, end, work_dir, progress_cb):
    """仅为候选转文字补听疑似漏词的中文块。保留首轮缓存供歌名检索复用。"""
    seconds = len(audio) / sr
    if lang not in ("auto", "zh") or not 8 <= seconds <= 10:
        return text
    original = _candidate_key(text, "")[0]
    if (len(original) < 4 or len(original) > 2.5 * seconds
            or len(re.findall(r"[一-鿿]", original)) < .8 * len(original)):
        return text
    sparse = len(original) < seconds
    if not sparse and not re.search(r"([一-鿿]{1,4})\1", original):
        return text

    import numpy as np
    import soundfile as sf

    # 排除大段静音。按 50 毫秒统计，避免少量响声触发整块重试。
    step = sr // 20
    frames = audio[:len(audio) // step * step].reshape(-1, step)
    if np.mean(np.mean(frames ** 2, axis=1) > .003 ** 2) < .4:
        return text
    cache_tag = f"{lang}|sparse-v1"
    cached = _load_cached_transcript(video, start, end, cache_tag, work_dir)
    if cached is not None:
        return cached
    if progress_cb:
        progress_cb(f"复核疑似漏词 {start:.1f} ~ {end:.1f} 秒...")
    mid = len(audio) // 2
    parts = []
    try:
        for half in (audio[:mid], audio[mid:]):
            sf.write(wav, half, sr, subtype="FLOAT")
            parts.append(transcribe(wav, lang=lang))
    except (OSError, RuntimeError, ValueError):
        if progress_cb:
            progress_cb("补转写未完成，保留首轮文字")
        return text
    retry = "".join(parts)
    candidate = _candidate_key(retry, "")[0]
    if len(original) + 2 <= len(candidate) <= 7 * seconds:
        matches = difflib.SequenceMatcher(None, original, candidate, autojunk=False)
        if sum(m.size for m in matches.get_matching_blocks()) >= (.6 if sparse else .7) * len(original):
            text = retry
    _save_cached_transcript(video, start, end, cache_tag, work_dir, text)
    return text


def _transcribe_vocals(video, vocals_path, segment_start, windows, lang="auto",
                       work_dir=None, progress_cb=None, short_chunks=False, segments=None,
                       retry_sparse=False):
    """从整段人声读取指定窗口并转写，结果按绝对时间段缓存。"""
    import soundfile as sf

    texts = []
    temp_parent = str(work_dir) if work_dir else None
    if work_dir:
        Path(work_dir).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
            prefix=".amc_chunk_", dir=temp_parent) as temp_name:
        chunk_wav = Path(temp_name) / "chunk.wav"
        with sf.SoundFile(vocals_path) as source:
            samplerate = source.samplerate
            lookahead_frames = int(
                (TRANSCRIPTION_MAX_SEC + TRANSCRIPTION_MIN_SEC) * samplerate
            )
            for window_start, window_end in windows:
                start_frame = max(
                    0, int(round((window_start - segment_start) * samplerate))
                )
                end_frame = min(
                    len(source),
                    int(round((window_end - segment_start) * samplerate)),
                )
                if end_frame <= start_frame:
                    continue
                cursor = 0
                while start_frame + cursor < end_frame:
                    source.seek(start_frame + cursor)
                    audio = source.read(
                        min(lookahead_frames, end_frame - start_frame - cursor),
                        dtype="float32",
                    )
                    if short_chunks:
                        count = min(len(audio), 10 * samplerate)
                        if count < len(audio) < 15 * samplerate:
                            count = len(audio) // 2
                    else:
                        _, count = next(transcription_chunks(audio, samplerate))
                    chunk_start = window_start + cursor / samplerate
                    chunk_end = window_start + (cursor + count) / samplerate
                    text = _load_cached_transcript(
                        video, chunk_start, chunk_end, lang, work_dir
                    )
                    if text is None:
                        sf.write(
                            chunk_wav, audio[:count],
                            samplerate, subtype="FLOAT",
                        )
                        if progress_cb:
                            progress_cb(
                                f"转写人声 {chunk_start:.1f} ~ "
                                f"{chunk_end:.1f} 秒..."
                            )
                        text = transcribe(chunk_wav, lang=lang)
                        _save_cached_transcript(
                            video, chunk_start, chunk_end, lang, work_dir, text
                        )
                    if retry_sparse:
                        text = _retry_sparse_block(
                            text, audio[:count], samplerate, chunk_wav, lang, video,
                            chunk_start, chunk_end, work_dir, progress_cb,
                        )
                    if segments is not None:
                        segments.append(dict(start=chunk_start, end=chunk_end, text=text))
                    if text:
                        texts.append(text)
                    cursor += count
                    if retry_sparse and hasattr(progress_cb, "advance"):
                        progress_cb.advance(cursor, end_frame - start_frame)
    return texts


def _candidate_key(title, artist):
    def compact(value):
        value = unicodedata.normalize("NFKC", value or "").casefold()
        return _KEEP_CHARS_RE.sub("", value)

    return compact(title), compact(artist)


_LATIN_STOP = set("""
have that this with from your they when what will know been just want like into
where because then every would could them there only about really sing give make
come more never yeah baby very some here going wanna gonna
""".split())
_CJK_EDGE = frozenset("的了是也就很把在有都和着个又却还让那吗呢吧啊对我你他她怎么为不没去就这")
_SKIP_QUERY = re.compile(
    r"@|https?|www\.|\d{4,}|微信|电话|账号|住址|直播|弹幕|关注|谢谢|礼物|房间号|主播|榜一|粉丝|欢迎|二维码|支付宝|快递|联系方式",
    re.I,
)


def title_queries(texts, limit=24):
    """LRCLIB 查的是曲目元数据。优先选跨窗口重复、前后搭配多样的短语。"""
    counts = Counter()
    boundaries = Counter()
    windows, left, right = defaultdict(set), defaultdict(set), defaultdict(set)
    latin = Counter()
    phrases = Counter()
    for i, text in enumerate(texts):
        text = unicodedata.normalize("NFKC", text).casefold()
        for line in re.findall(r"[a-z]+(?:[ ']+[a-z]+){2,}", text):
            words = line.split()
            for n in (3, 4, 5, 6):
                for j in range(len(words) - n + 1):
                    group = words[j:j + n]
                    if len(set(group)) >= 3:
                        phrases[" ".join(group)] += 1
        for word in re.findall(r"[a-z]{4,}", text):
            if word not in _LATIN_STOP:
                latin[word] += 1
                windows[word].add(i)
        for line in re.findall(r"[一-鿿぀-ヿ가-힣]+", text):
            for n in range(2, 9):
                for j in range(len(line) - n + 1):
                    phrase = line[j:j + n]
                    if len(set(phrase)) < 2:
                        continue
                    counts[phrase] += 1
                    windows[phrase].add(i)
                    left[phrase].add(line[j - 1] if j else "")
                    right[phrase].add(line[j + n:j + n + 1])
                    if not j or j + n == len(line):
                        boundaries[phrase] += 1

    def weight(phrase):
        return (1.1 * len(windows[phrase]) + .25 * min(4, counts[phrase])
                + .45 * min(4, len(phrase))
                + .55 * (len(left[phrase]) + len(right[phrase]) + min(3, boundaries[phrase]))
                - 1.6 * (phrase[0] in _CJK_EDGE) - 2.1 * (phrase[-1] in _CJK_EDGE)
                - 3 * all(c in _CJK_EDGE for c in phrase))

    probes = []
    words = sorted((w for w in latin if latin[w] > 1),
                   key=lambda w: (len(windows[w]), min(5, latin[w]), len(w)), reverse=True)
    for word in words[:5]:
        probes.append(word)
        if len(word) >= 5 and not word.endswith("s"):
            probes.append(word + "s")
    probes = probes[:8]
    for phrase, count in sorted(phrases.items(), key=lambda x: (x[1], len(x[0])), reverse=True):
        if len(probes) >= 12 or count < 2:
            break
        if not any(phrase in other for other in probes):
            probes.append(phrase)
    # 保留少量较长的重复短语，避免标题中的常见虚词被全部降权。
    short = [g for g in counts if len(g) <= 6]
    repeated = [g for g in short if len(g) >= 5 and len(windows[g]) >= 2]
    for phrase in sorted(repeated, key=lambda g: (len(windows[g]), len(g)), reverse=True):
        if len(probes) >= 4 or len(probes) >= limit:
            break
        if not any(phrase in other for other in probes):
            probes.append(phrase)
    for phrase in sorted(short, key=weight, reverse=True):
        if len(probes) >= limit:
            break
        if any((phrase in other or other in phrase) and counts[phrase] == counts[other]
               for other in probes):
            continue
        probes.append(phrase)
    # 最多替换末尾一个查询。长句需要跨块复现且有多种搭配，避免截取固定句子的中间部分。
    if limit >= 12 and len(probes) == limit:
        long = [g for g in counts if len(g) > 6 and len(windows[g]) >= 4
                and len(set(g)) >= 4 and max(len(left[g]), len(right[g])) >= 4
                and not _SKIP_QUERY.search(g)]
        if long:
            probes[-1] = max(long, key=lambda g: (len(windows[g]), len(left[g])+len(right[g]), len(g)))
    return [q for q in probes[:limit] if not _SKIP_QUERY.search(q)]


def _sample_terms(texts, limit=12):
    """保留原始采样窗口的重复词，避免全段加入的大量短块淹没弱线索。"""
    counts, windows = Counter(), defaultdict(set)
    for i, text in enumerate(texts):
        for line in re.findall(r"[一-鿿぀-ヿ가-힣]+", text):
            for width in range(2, 6):
                for j in range(len(line) - width + 1):
                    token = line[j:j+width]
                    if (len(set(token)) < 2 or token[0] in "的了是也就很把在有都和我你他她吧么而着"
                            or token[-1] in "的了是也就很把在有都和着个又却还让那"):
                        continue
                    counts[token] += 1
                    windows[token].add(i)
    terms = []
    for term in sorted(counts, key=lambda t: (len(windows[t]), min(5, counts[t]), len(t)), reverse=True):
        if counts[term] < 2 or len(terms) >= limit:
            break
        if _SKIP_QUERY.search(term) or any(term in t and counts[term] == counts[t] for t in terms):
            continue
        terms.append(term)
    return terms


def _word_sequences(text):
    words = re.findall(r"[a-z]+", text.casefold())
    return set(zip(words, words[1:], words[2:]))


def _display_title(title):
    """仅折叠曲名本身的重复括注，保留版本、外语别名等有意义的内容。"""
    match = re.fullmatch(r"(.+?)\s*[(（]([^()（）]+)[)）]", title.strip())
    if match and _candidate_key(match[1], "") == _candidate_key(match[2], ""):
        return match[1].strip()
    return title.strip()


def _spoken_context(video, work_dir, start, end, lang):
    """只用已有的原声音轨。在内存中处理候选附近的短报幕，不写聊天文本缓存。"""
    if not work_dir:
        return []
    from .detect import audio_cache_path
    import soundfile as sf

    try:
        audio = audio_cache_path(work_dir, video)
        if not audio.is_file():
            return []
        blocks = []
        with sf.SoundFile(audio) as source, tempfile.TemporaryDirectory(dir=work_dir) as tmp:
            wav = Path(tmp) / "context.wav"
            for left, right in ((start - 90, start + 10), (end - 5, end + 35)):
                for pos in range(int(left), int(right), 20):
                    if pos < 0 or pos * source.samplerate >= len(source):
                        blocks.append("")
                        continue
                    source.seek(pos * source.samplerate)
                    sf.write(wav, source.read(source.samplerate * 20, dtype="float32"),
                             source.samplerate, subtype="FLOAT")
                    blocks.append(transcribe(wav, lang=lang))
        return blocks
    except (OSError, sf.LibsndfileError):
        return []


def cross_terms(spoken, sung, limit=12):
    """从演唱转写中筛选报幕也出现过的片段。不会把独有的聊天内容发给检索服务。"""
    counts = Counter()
    for text in [''.join(sung)]:
        for line in re.findall(r"[一-鿿぀-ヿ가-힣]+", text):
            for width in range(2, min(8, len(line)) + 1):
                counts.update(line[i:i+width] for i in range(len(line)-width+1))
    support = Counter()
    for text in spoken:
        text = re.sub(r'\s+', '', text)
        if not text:
            continue
        for term, n in counts.items():
            if (term not in text or len(set(term)) < 2 or _SKIP_QUERY.search(term)
                    or len(term) == 2 and any(c in _CJK_EDGE for c in term)):
                continue
            support[term] += 2 + min(n, 3) + len(term) + (len(text) <= 20)
    terms = []
    for term, _ in support.most_common():
        if len(terms) >= limit:
            break
        if not any(term in other and len(term) >= 3 for other in terms):
            terms.append(term)
    return terms


def announced_title(spoken):
    """只在整句是明确简短的报幕时保留本地提示。"""
    for text in reversed(spoken[:5]):
        sentence = text.strip().strip("。！？!?，,. ")
        match = re.fullmatch(
            r"(?:好[的了]?|接下来|下面|那就|来)?(?:给大家|为大家)?"
            r"(?:下一首(?:歌)?|来一首|唱一首|带来一首|这首歌叫做?)"
            r"(?:是|叫做?|唱)?([一-鿿ぁ-ヿ]{2,8})", sentence)
        if not match:
            continue
        title = match[1]
        if not re.search("什么|哪首|一首|大家|你们|一下|怎么|有没有|然后|这个|那个|谢谢|好的|不会|想听|可以|还有|要不要|[吗呢吧呀啊哦]$", title):
            return title
    return ""


def _grams(text, width=3):
    text = _KEEP_CHARS_RE.sub("", unicodedata.normalize("NFKC", text).casefold())
    return {text[i:i + width] for i in range(len(text) - width + 1)}


def _verify_tracks(results, texts):
    """在多个转写块中核对歌词。歌名相似、反复查到同一结果均不能单独作为依据。"""
    pieces = [_grams(text) for text in texts]
    all_grams = set().union(*pieces)
    long_grams = set().union(*(_grams(t, 6) for t in texts))
    phrases = set().union(*(_word_sequences(t) for t in texts))
    letters = sum(len(re.findall("[a-zA-Z]", t)) for t in texts)
    latin = len(phrases) >= 10 and letters > sum(map(len, texts)) / 2
    merged = {}
    for item in results:
        lyrics = item.get("plainLyrics") or ""
        if not lyrics:
            continue
        title, artist = _display_title(item["title"]), item["artist"]
        key = _candidate_key(title, artist)
        if not key[0]:
            continue
        hits = all_grams & _grams(lyrics)
        if len(hits) < 6:
            continue
        shared = [len(block & hits) for block in pieces]
        support = sum(n >= 3 for n in shared)
        longer = len(long_grams & _grams(lyrics, 6))
        if not support or (not longer and len(hits) < 10):
            continue
        if len(hits) < MIN_LYRIC_COVERAGE * len(all_grams):
            continue
        if latin:
            # 英文的三字母组合非常常见，要求有独立的连续单词证据。
            matched = len(phrases & _word_sequences(lyrics))
            if matched < 5:
                continue
        coverage = sum(min(.8, n / max(24, len(block))) for n, block in zip(shared, pieces))
        if coverage + .15 * support < .35:
            continue
        strength = coverage + .15 * support + .05 * min(80, longer)
        if latin:
            strength = matched / 3 + .01 * longer
        entry = merged.setdefault(key, dict(title=title, artist=artist, strength=0.,
                                            sources=set(), queries=set()))
        entry["sources"].add(item["source"])
        entry["queries"].add(item["query_index"])
        if strength > entry["strength"]:
            entry.update(strength=strength, support=support, sim=len(hits) / len(all_grams))

    ranked = sorted(merged.values(), key=lambda x: (-x["strength"], -x["sim"]))
    selected = []
    seen = set()
    for entry in ranked:
        title = _candidate_key(entry["title"], "")[0]
        if title in seen:
            continue
        seen.add(title)
        score = entry["strength"] / (entry["strength"] + 2)
        selected.append(dict(title=entry["title"], artist=entry["artist"],
                             score=round(score, 3), sim=round(entry["sim"], 3),
                             confidence=confidence_of_score(score), support=entry["support"],
                             sources=sorted(entry["sources"]), hit_count=len(entry["queries"])))
        if len(selected) >= MAX_CANDIDATES:
            break
    return selected


def _rank_candidates(results, texts):
    merged = {}
    for item in results:
        title, artist = item.get("title", ""), item.get("artist", "")
        key = _candidate_key(title, artist)
        if not any(key):
            continue
        entry = merged.setdefault(key, {
            "title": title,
            "artist": artist,
            "sources": set(),
            "query_hits": set(),
            "best_sim": 0.0,
        })
        entry["sources"].add(item.get("source", ""))
        query_index = item.get("query_index")
        if query_index is not None:
            entry["query_hits"].add(query_index)
        evidence = item.get("plainLyrics") or f"{title} {artist}"
        sim = max(_text_sim(text, evidence) for text in texts)
        entry["best_sim"] = max(entry["best_sim"], sim)

    candidates = []
    for entry in merged.values():
        weights = [
            SOURCE_WEIGHTS.get(source, 0.5) for source in entry["sources"]
        ]
        hit_count = max(1, len(entry["query_hits"]))
        score = min(
            1.0,
            entry["best_sim"] * max(weights, default=0.5)
            + QUERY_HIT_BONUS * min(3, hit_count - 1),
        )
        candidates.append({
            "title": entry["title"],
            "artist": entry["artist"],
            "sim": round(entry["best_sim"], 3),
            "score": round(score, 3),
            "confidence": confidence_of_score(score),
            "sources": sorted(entry["sources"]),
            "hit_count": hit_count,
        })

    precise = [c for c in candidates if c["score"] >= HIGH_MIN_SCORE]
    selected = precise or [
        c for c in candidates if c["score"] >= RELAXED_MIN_SCORE
    ]
    selected.sort(
        key=lambda c: (-c["score"], -c["sim"], -c["hit_count"],
                       c["title"].casefold(), c["artist"].casefold())
    )
    return selected[:MAX_CANDIDATES]


def transcribe_segment(video, start, end, lang="auto", work_dir=None, progress_cb=None, segments=None):
    """提取整段人声，按不超过十秒的小块转写，返回非空文本列表。"""
    return _with_vocals(
        video, start, end, work_dir, progress_cb,
        lambda vocals_path: _transcribe_vocals(
            video, vocals_path, start, [(start, end)], lang=lang,
            work_dir=work_dir, progress_cb=progress_cb, short_chunks=True, segments=segments,
            retry_sparse=True,
        ),
    )


_KUGOU_API = "https://mobileservice.kugou.com/api/v3/lyric/search"
_kugou_lock = threading.Lock()
_kugou_next = 0.
_NETEASE_API = "https://music.163.com/api/search/get/web"
_netease_lock = threading.Lock()
_netease_next = 0.


def _lyric_window(text):
    return not (_SKIP_QUERY.search(text) or re.search(
        "老师|哥哥|姐姐|同学|宝宝|老板|粉丝|唱一首|礼物|这个歌|这首歌|下一个|名字|朋友们|大家好|点歌|地址|手机号|身份证", text))


def _lyric_terms(texts, limit=5):
    """轮流选各采样窗口中的短句，整块过滤明显的聊天和联系方式。"""
    groups = [build_queries(text) for text in texts if _lyric_window(text)]
    terms = []
    for i in range(N_QUERIES):
        for group in groups:
            if i >= len(group):
                continue
            query = group[i]
            if (5 <= len(query) <= 34 and len(set(query)) >= 4
                    and not re.search(r"\d|@|https|www|[^\w ]", query, re.I)
                    and not _SKIP_QUERY.search(query) and query not in terms):
                terms.append(query)
                if len(terms) >= limit:
                    return terms
    return terms


def _kugou_terms(probes, short):
    """首词缺少短块印证时，优先查多个短块共有的词。保留原词和查询上限。"""
    terms = [t for t in probes if re.fullmatch(r"[一-鿿ぁ-ヿ가-힣]{5,8}|[a-zA-Z ]{5,24}", t)
             and not re.search("加群|联系|号码|私信|用户名|昵称|下播|我叫", t)]
    if len(terms) < 2 or not short:
        return terms
    blocks = [text.casefold() for text in short]
    if any(terms[0].casefold() in b for b in blocks):
        return terms
    return sorted(terms, key=lambda t: sum(t.casefold() in b for b in blocks), reverse=True)


def _kugou_backfill(texts, short, used):
    """首轮无结果时，仅用剩余额度补查采样和多个短块都出现的词。"""
    if not used or len(used) >= 5 or len(short) < 2:
        return []
    windows = [s.casefold() for s in texts if _lyric_window(s)]
    blocks = [s.casefold() for s in short if _lyric_window(s)]
    seen = {t.casefold() for t in used}
    ranked = []
    for term in _kugou_terms(_lyric_terms(short, limit=30), []):
        word = term.casefold()
        if word in seen:
            continue
        seen.add(word)
        repeats = sum(word in s for s in blocks)
        support = sum(word in s for s in windows)
        if repeats >= 2 and support:
            ranked.append((term, repeats, support))
    ranked.sort(key=lambda v: (-v[1], -v[2], -len(v[0])))
    return [term for term, _, _ in ranked[:5 - len(used)]]


def _kugou_hits(client, term):
    """只读取检索返回的文本片段。所有单首、批量任务共享间隔和冷却时间。"""
    global _kugou_next
    with _kugou_lock:
        delay = _kugou_next - time.monotonic()
        if delay > 1:
            raise RuntimeError("酷狗文字检索暂不可用")
        if delay > 0:
            time.sleep(delay)
        _kugou_next = time.monotonic() + 1
        try:
            response = client.get(_KUGOU_API, params=dict(
                keyword=term, highlight=1, pagesize=8, page=1))
            response.raise_for_status()
            result = response.json()
            rows = result["data"]["info"]
            if result.get("status") != 1 or not isinstance(rows, list):
                raise ValueError()
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            _kugou_next = time.monotonic() + 300
            raise RuntimeError("酷狗文字检索暂不可用") from None
    for row in rows[:8]:
        if not isinstance(row, dict):
            continue
        track = row.get("hash") or row.get("album_audio_id")
        name, text = row.get("filename"), row.get("lyric")
        if not track or not isinstance(name, str) or not isinstance(text, str):
            continue
        title = name.split(" - ", 1)[-1].strip()
        excerpt = re.sub(r"<[^>]+>", "", html.unescape(text)).strip()
        if title and excerpt:
            yield str(track), title, str(row.get("singername") or ""), excerpt


def _search_kugou(terms, evidence, progress_cb):
    # 同一录音的多次查询可互补。同名不同录音绝不拼接。
    snippets = defaultdict(dict)
    candidates = []
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=10) as client:
        for index, term in enumerate(terms):
            if progress_cb:
                progress_cb(f"酷狗文字检索 {index+1}/{len(terms)}，正在核对歌词…")
            try:
                for track, title, artist, excerpt in _kugou_hits(client, term):
                    snippets[track, title, artist].setdefault(excerpt, index)
            except RuntimeError:
                if not candidates:
                    raise
                if progress_cb:
                    progress_cb("酷狗文字检索暂不可用，保留已有结果")
                break
            # 用非歌词字符隔开片段，防止首尾拼接虚增连续匹配。
            hits = [dict(title=title, artist=artist, source="kugou",
                         query_index=min(parts.values()), plainLyrics="000000".join(parts))
                    for (_, title, artist), parts in snippets.items()]
            candidates = [c for c in _verify_tracks(hits, evidence) if c["sim"] >= .13]
            if candidates and candidates[0]["sim"] >= .22 and candidates[0]["score"] >= .68:
                break
    return _song_versions(candidates)


def _netease_hits(client, query, index):
    """只读取公开搜索的文字结果，不拉取音频或访问歌曲页。"""
    global _netease_next
    with _netease_lock:
        delay = _netease_next - time.monotonic()
        if delay > 6:
            raise RuntimeError("网易云文字检索暂不可用")
        if delay > 0:
            time.sleep(delay)
        try:
            response = client.get(_NETEASE_API, params=dict(s=query, type=1006, limit=12, offset=0))
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or data.get("code") != 200:
                raise ValueError()
        except (ValueError, httpx.HTTPError):
            _netease_next = time.monotonic() + 300
            raise RuntimeError("网易云文字检索暂不可用") from None
        _netease_next = time.monotonic() + 6
    result = data.get("result")
    songs = result.get("songs") if isinstance(result, dict) else None
    hits = []
    for song in songs if isinstance(songs, list) else []:
        if not isinstance(song, dict) or not isinstance(song.get("name"), str):
            continue
        lines = song.get("lyrics")
        if not isinstance(lines, list):
            continue
        text = " ".join(line for line in lines if isinstance(line, str))
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
        artists = song.get("artists") if isinstance(song.get("artists"), list) else []
        artist = next((a["name"] for a in artists if isinstance(a, dict)
                       and isinstance(a.get("name"), str)), "")
        if text:
            hits.append(dict(title=song["name"], artist=artist or "", source="netease",
                             query_index=index, plainLyrics=text))
    return hits


def _song_versions(candidates):
    """同等歌词证据下优先展示已有的无版本标注曲名，保留原始曲名。"""
    seen, selected = set(), []
    for item in candidates:
        raw = item["title"]
        title = re.sub(r"\s*[(（](?:live(?:版)?|dj[^()（）]*|现场版|翻唱版|伴奏版)[)）]$",
                       "", raw, flags=re.I).strip() or raw
        if "kugou" in item.get("sources", []):
            title = re.sub(r"\s*[(（](?:demo version|[日英中韩]文版)[)）]$",
                           "", title, flags=re.I).strip() or title
        key = _candidate_key(title, "")[0]
        if key not in seen:
            seen.add(key)
            selected.append(dict(item, title=title, original_title=raw))
    if len(selected) < 2:
        return selected

    # 翻唱、现场、主题曲等可能占满前几名。仅比较通过核验且证据相近的版本。
    first = selected[0]
    close = [v for v in selected if first["score"] - v["score"] <= .02
             and v["sim"] >= first["sim"] * .85]
    kugou = "kugou" in first.get("sources", [])
    keys = {_candidate_key(v["title"], "")[0]: v for v in close}
    if kugou:
        # 多个不同括注都指向同一原名，且有明确翻唱署名时才折叠。保留原始曲名。
        labels = [re.fullmatch(r"([^()（）]+?)\s*[(（]([^()（）]+)[)）]", v["title"]) for v in close]
        if (len(labels) >= 3 and len(labels) == len(selected) and all(labels)
                and len({m[1] for m in labels}) == 1
                and any(re.search(r"\bcover\.?$", m[2], re.I) for m in labels)):
            return [dict(first, title=labels[0][1])]
    variants = Counter()
    top_base = None
    for item in close:
        parts = re.split(r"[(（【\[]|--+|——+|\s+-\s+", item["title"], maxsplit=1)
        if len(parts) == 1:
            continue
        key = _candidate_key(parts[0], "")[0]
        # 不同版本返回的酷狗片段长度有差异，仅对首选自身的原名放宽分差。
        if kugou and item is first and key and key not in keys:
            for other in selected[1:]:
                if (_candidate_key(other["title"], "")[0] == key
                        and first["score"] - other["score"] <= .06
                        and other["sim"] >= first["sim"] * .7):
                    keys[key] = other
                    break
        if key in keys and keys[key] is not item:
            variants[key] += 1
            if item is first:
                top_base = key
        if kugou:
            # 同曲的简繁体写法可能不同。只在两条证据完全打平、主体字形相近时
            # 优先不带括注的现成曲名，避免根据接口返回次序选中带署名的版本。
            if item is first and not top_base and len(close) == 2 and len(key) >= 4:
                other = close[1]
                bare = _candidate_key(other["title"], "")[0]
                if (len(bare) == len(key) and re.fullmatch(r"[一-鿿]+", key + bare)
                        and not re.search(r"[(（【\[]", other["title"])
                        and sum(a == b for a, b in zip(key, bare)) * 2 >= len(key)
                        and all(item[f] == other[f] for f in ("score", "sim", "support"))):
                    top_base = bare
                    variants[bare] += 1
            alias = _candidate_key(parts[1], "")[0]
            if alias != key and alias in keys and keys[alias] is not item:
                variants[alias] += 1
                # A（B）有时把译名放在括号外。只在两个独立曲名都已通过
                # 核验，且括号内曲名的三项证据都更强时，才改变原名优先级。
                if (item is first and top_base == key
                        and re.fullmatch(r"[^()（）]+[(（][^()（）]+[)）]", item["title"])
                        and all(keys[alias][field] > keys[key][field]
                                for field in ("score", "sim", "support"))):
                    top_base = alias
    if variants:
        best, count = variants.most_common(1)[0]
        # 首选与独立原名几乎持平时，一个同样通过核验的版本也能佐证原名。
        tied = (kugou and keys[best]["support"] >= first["support"]
                and first["score"] - keys[best]["score"] <= .01
                and keys[best]["sim"] >= first["sim"] * .95)
        if top_base or ((count >= 2 or tied) and list(variants.values()).count(count) == 1):
            preferred = keys[top_base or best]
            selected.remove(preferred)
            selected.insert(0, preferred)
    return selected


def _search_netease(terms, evidence, progress_cb):
    results, candidates = [], []
    with httpx.Client(headers={"Referer": "https://music.163.com/"}, timeout=7) as client:
        for index, term in enumerate(terms):
            if progress_cb:
                progress_cb(f"网易云文字检索 {index + 1}/{len(terms)}，正在核对歌词…")
            try:
                results.extend(_netease_hits(client, term, index))
            except RuntimeError:
                if not candidates:
                    raise
                if progress_cb:
                    progress_cb("网易云文字检索暂不可用，保留已有结果")
                break
            candidates = _verify_tracks(results, evidence)
            if candidates and candidates[0]["sim"] >= .22 and candidates[0]["score"] >= .68:
                break
    return _song_versions(candidates)


def recognize_segment(video, start, end, lang="auto", work_dir=None, progress_cb=None,
                      use_netease=False, use_kugou=False):
    """识别单个 [start, end) 秒段的歌名。

    整段人声只分离一次，结合采样窗口和连续短块统一检索。返回
    {"transcript", "query", "candidates"}，候选按综合得分降序。
    """
    windows = recognition_windows(start, end)

    def read_windows(vocals_path):
        def read(ranges, short):
            return _transcribe_vocals(video, vocals_path, start, ranges, lang=lang,
                                      work_dir=work_dir, progress_cb=progress_cb,
                                      short_chunks=short)
        sampled = read(windows, False)
        short = read([(start, end)], True) if end - start > 10 else []
        return sampled, short

    texts, short = _with_vocals(video, start, end, work_dir, progress_cb, read_windows)
    return identify_texts(texts, short, progress_cb,
                          lambda: _spoken_context(video, work_dir, start, end, lang),
                          use_netease=use_netease, use_kugou=use_kugou)


def identify_texts(texts, short, progress_cb=None, context=None, use_netease=False, use_kugou=False):
    """根据本地转写查找歌名。仅接收文本，避免把素材文件名用作检索线索。"""
    evidence = short + texts
    terms = title_queries(evidence)
    queries = []
    for text in texts:
        for query in build_queries(text):
            if query not in queries and not _SKIP_QUERY.search(query):
                queries.append(query)

    transcript = " / ".join(texts or short)
    notice = ""
    probes = _lyric_terms(texts) if use_kugou or use_netease else []
    for enabled, name, search in ((use_kugou, "酷狗", _search_kugou),
                                  (use_netease, "网易云", _search_netease)):
        if not enabled or not probes:
            continue
        selected = probes
        if name == "酷狗":
            selected = _kugou_terms(probes, short)
            if not selected:
                continue
        try:
            matches = search(selected, evidence, progress_cb)
            if name == "酷狗" and not matches:
                extra = _kugou_backfill(texts, short, selected)
                if extra:
                    if progress_cb:
                        progress_cb("酷狗首轮未匹配，正在补查重复短句…")
                    matches = search(extra, evidence, progress_cb)
                    selected = selected + extra
        except RuntimeError:
            following = "网易云" if name == "酷狗" and use_netease else "默认来源"
            notice = f"{name}暂不可用，已切换{following}"
            if progress_cb:
                progress_cb(notice)
            continue
        if matches:
            return {"transcript": transcript, "query": " | ".join(selected),
                    "reason": "", "notice": notice, "candidates": matches}
    if not terms and not queries:
        return {"transcript": transcript, "query": "", "candidates": [],
                "reason": "没有可用的查询词" if transcript else "未识别到歌词"}

    if progress_cb:
        progress_cb("人声转写完成，正在检索歌名并核对歌词…")
    terms = terms or queries[:5]
    results = search_lyrics_many(queries, title_terms=terms)
    candidates = _verify_tracks(results, evidence)
    if not candidates:
        extra = _sample_terms(texts)
        if extra:
            if progress_cb:
                progress_cb("首轮证据不足，复查采样窗口中的重复词…")
            # q 同时检索专辑等元数据，与只查 track_name 的返回顺序不同。
            results.extend(search_lyrics_many(extra, top_k=20, lrclib_only=True))
            candidates = _verify_tracks(results, evidence)
            terms.extend(q for q in extra if q not in terms)
    if not candidates and _genius_token():
        candidates = _rank_candidates([r for r in results if r["source"] == "genius"], texts or short)
    if not candidates and context:
        if progress_cb:
            progress_cb("未找到可靠曲目，正在本地核对报幕…")
        spoken = context()
        hints = cross_terms(spoken, evidence)
        if hints:
            matched = search_lyrics_many([], title_terms=hints)
            results.extend(matched)
            candidates = _verify_tracks(matched, evidence)
            terms.extend(q for q in hints if q not in terms)
        title = announced_title(spoken)
        if not candidates and title:
            candidates = [dict(title=title, artist="", score=0., sim=0., confidence="低",
                               sources=["announcement"], hit_count=1)]
    return {
        "transcript": transcript,
        "query": " | ".join(terms),
        "reason": "" if candidates else ("歌词证据不足" if results else "未检索到可用曲目"),
        "notice": notice,
        "track_count": len(results),
        "candidates": candidates,
    }
