"""歌声片段歌名识别：SenseVoiceSmall ASR → 多源歌词搜索 → 相似度融合排序。

定位：**人工确认的辅助**，不自动填写歌名。
- 本地 ASR 把唱歌段转写成歌词文本（翻唱也能识别，绕开音频指纹"只能匹配原唱"的限制）；
- 从歌词里挑若干短片段并发查询 lrclib.net 与可选的 Genius；
- 用歌词局部字符 F1、来源权重和多查询命中次数融合候选，返回 Top-N 与置信度。

搜索策略（实证校准）：
长句的歌词检索召回差，且 ASR 转写有同音/词形偏差。因此从转写中抽取多个
短窗口分别查询；中日韩文本没有天然空格，按字符窗口切分，避免把整段歌词当成
一个查询词。SenseVoice 标点优先用于切句，窗口之间保留重叠。候选评分在完整
歌词中寻找与转写长度相近的局部窗口，避免拿片段与整首歌词做全局比较。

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
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from html.parser import HTMLParser
from pathlib import Path

import httpx

ASR_MODEL = "iic/SenseVoiceSmall"
LRCLIB_API = "https://lrclib.net/api/search"
GENIUS_API = "https://api.genius.com/search"
HTTP_TIMEOUT_SEC = 15
USER_AGENT = "AutoMusicCut/1.0 (local tool)"
HIGH_MIN_SCORE = 0.55     # 高置信度优先；无结果时再使用低阈值
RELAXED_MIN_SCORE = 0.20
MIN_EVIDENCE_CHARS = 24   # 短转写需要更多上下文，避免常见短语虚高
MAX_CANDIDATES = 10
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
    无锁时两个线程都会各自 AutoModel(...) 一次，白白多占约 230MB 内存。
    """
    global _SENSEVOICE
    if _SENSEVOICE is None:
        with _SENSEVOICE_LOCK:
            if _SENSEVOICE is None:
                from funasr import AutoModel  # 延迟导入，避免拖慢启动
                _SENSEVOICE = AutoModel(
                    model=ASR_MODEL,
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


async def _search_lrclib_async(client, query, query_index, top_k):
    try:
        response = await client.get(LRCLIB_API, params={"q": query})
        response.raise_for_status()
        data = response.json()
    except Exception:  # noqa: BLE001 单个检索源失败不应打断识别
        return []
    if not isinstance(data, list):
        return []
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
    except Exception:  # noqa: BLE001 单个检索源失败不应打断识别
        return []
    if not isinstance(data, dict):
        return []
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


async def _search_many_async(client, queries, top_k, token):
    tasks = []
    task_meta = []
    for query_index, query in enumerate(queries):
        tasks.append(_search_lrclib_async(client, query, query_index, top_k))
        task_meta.append(("lrclib", query_index))
        if token:
            tasks.append(
                _search_genius_async(client, query, query_index, top_k, token)
            )
            task_meta.append(("genius", query_index))

    responses = await asyncio.gather(*tasks, return_exceptions=True)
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


def search_lyrics_many(queries, top_k=SEARCH_TOP_K):
    """并发检索 lrclib 与可选的 Genius，返回带查询索引的统一候选。"""
    queries = list(queries)
    if not queries:
        return []
    headers = {"User-Agent": USER_AGENT}
    token = _genius_token()

    async def run():
        async with httpx.AsyncClient(
                headers=headers, timeout=HTTP_TIMEOUT_SEC,
                follow_redirects=True) as client:
            return await _search_many_async(client, queries, top_k, token)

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


def _transcribe_vocals(video, vocals_path, segment_start, windows, lang="auto",
                       work_dir=None, progress_cb=None):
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
                    _, count = next(
                        transcription_chunks(audio, samplerate)
                    )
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
                    if text:
                        texts.append(text)
                    cursor += count
    return texts


def _candidate_key(title, artist):
    def compact(value):
        value = unicodedata.normalize("NFKC", value or "").casefold()
        return _KEEP_CHARS_RE.sub("", value)

    return compact(title), compact(artist)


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


def transcribe_segment(video, start, end, lang="auto", work_dir=None, progress_cb=None):
    """提取整段人声，按停顿分段转写，返回非空文本列表。"""
    return _with_vocals(
        video, start, end, work_dir, progress_cb,
        lambda vocals_path: _transcribe_vocals(
            video, vocals_path, start, [(start, end)], lang=lang,
            work_dir=work_dir, progress_cb=progress_cb,
        ),
    )


def recognize_segment(video, start, end, lang="auto", work_dir=None, progress_cb=None):
    """识别单个 [start, end) 秒段的歌名。

    整段人声只分离一次，再从前、中、后窗口转写并统一检索。返回
    {"transcript", "query", "candidates"}，候选按综合得分降序。
    """
    windows = recognition_windows(start, end)
    texts = _with_vocals(
        video, start, end, work_dir, progress_cb,
        lambda vocals_path: _transcribe_vocals(
            video, vocals_path, start, windows, lang=lang,
            work_dir=work_dir, progress_cb=progress_cb,
        ),
    )
    queries = []
    for text in texts:
        for query in build_queries(text):
            if query not in queries:
                queries.append(query)

    if not queries:
        return {"transcript": " / ".join(texts), "query": "", "candidates": []}

    results = search_lyrics_many(queries)
    candidates = _rank_candidates(results, texts)
    return {
        "transcript": " / ".join(texts),
        "query": " | ".join(queries),
        "candidates": candidates,
    }
