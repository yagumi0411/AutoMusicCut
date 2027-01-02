"""单素材原声转写。分块边界以音轨采样点为准，静音也记录进度。"""
import json
import tempfile
import threading
from pathlib import Path

from . import recognize
from .detect import audio_cache_path, prepare_audio

RATE = 16000
LANGUAGES = ("auto", "zh", "en", "ja", "ko", "yue")
_cache_lock = threading.Lock()


class Transcript:
    def __init__(self, work, video, lang):
        if lang not in LANGUAGES:
            raise ValueError("不支持的转写语言")
        self.work, self.video, self.lang = work, video, lang
        self.audio = audio_cache_path(work, video)
        self.folder = Path(work) / "transcript" / f"{self.audio.stem}-{lang}-v1"
        self.meta = self.folder / "metadata.json"
        self.lines = self.folder / "segments.jsonl"
        self.identity = dict(audio=self.audio.name, model=recognize.ASR_MODEL,
                             language=lang, version=1, rate=RATE)

    def _read(self):
        rows = []
        total = cursor = 0
        try:
            meta = json.loads(self.meta.read_text(encoding="utf8"))
            if not isinstance(meta, dict) or any(meta.get(k) != v for k, v in self.identity.items()):
                return 0, []
            if type(meta.get("frames")) is not int or meta["frames"] <= 0:
                return 0, []
            total = meta["frames"]
            with self.lines.open("rb") as source:
                for line in source:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        break
                    a, b = row.get("start"), row.get("end")
                    if (type(a) is not int or type(b) is not int or a != cursor
                            or not a < b <= min(total, a + RATE * recognize.TRANSCRIPTION_MAX_SEC)
                            or not isinstance(row.get("text"), str)):
                        break
                    rows.append(row)
                    cursor = b
        except (FileNotFoundError, ValueError, UnicodeError, RecursionError):
            pass  # 中断写入时只保留连续、可验证的前缀。
        return total, rows

    def snapshot(self, offset=0):
        with _cache_lock:
            total, rows = self._read()
        cursor = rows[-1]["end"] if rows else 0
        if not 0 <= offset <= len(rows):
            offset = 0
        return dict(key=self.folder.name, offset=offset, count=len(rows),
                    processed=cursor / RATE, duration=total / RATE,
                    complete=bool(total and cursor == total),
                    segments=[dict(start=r["start"] / RATE, end=r["end"] / RATE,
                                   text=r["text"]) for r in rows[offset:] if r["text"]])

    def run(self, log):
        import soundfile as sf

        if self.snapshot()["complete"]:
            return
        path = prepare_audio(self.work, self.video, log)
        if path != self.audio:
            raise ValueError("素材已改变，请重新打开")
        self.folder.mkdir(parents=True, exist_ok=True)
        with sf.SoundFile(path) as stream, tempfile.TemporaryDirectory(dir=self.folder) as tmp:
            total = len(stream)
            if stream.samplerate != RATE or stream.channels != 1 or not total:
                raise ValueError("原声音轨格式异常")
            with _cache_lock:
                frames, rows = self._read()
                if frames != total:
                    rows = []
                draft = Path(tmp) / "draft"
                draft.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf8")
                draft.replace(self.lines)
                draft.write_text(json.dumps(dict(self.identity, frames=total)), encoding="utf8")
                draft.replace(self.meta)
            cursor = rows[-1]["end"] if rows else 0
            chunk = Path(tmp) / "chunk.wav"
            lookahead = RATE * (recognize.TRANSCRIPTION_MAX_SEC + recognize.TRANSCRIPTION_MIN_SEC)
            while cursor < total:
                stream.seek(cursor)
                audio = stream.read(lookahead, dtype="float32")
                _, size = next(recognize.transcription_chunks(audio, RATE))
                sf.write(chunk, audio[:size], RATE, subtype="FLOAT")
                text = recognize.transcribe(chunk, lang=self.lang)
                if audio_cache_path(self.work, self.video) != self.audio:
                    raise ValueError("素材已改变，请重新打开")
                row = dict(start=cursor, end=cursor + size, text=text)
                with _cache_lock, self.lines.open("a", encoding="utf8") as out:
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")
                cursor += size
                if hasattr(log, "advance"):
                    log.advance(cursor, total)
                log(f"原声转写 {cursor / total:.0%}")
