"""AutoMusicCut Web 服务（本地工具）。

启动: .venv/Scripts/python.exe app.py [--port 8765]  或双击 start.bat
打开: http://localhost:8765

API 一览:
  GET  /api/browse?path=xxx       浏览目录（选视频）
  POST /api/analyze               启动检测任务（后台线程 + 轮询进度）
  POST /api/waveform/prepare      后台准备原始音轨峰值，复用相同素材任务
  GET  /api/waveform              按视区和显示宽度读取波形
  GET  /api/task/{id}             查询任务状态
  POST /api/task/{id}/control     暂停、继续或取消批量识别
  GET  /api/candidates?video=xxx  读取指定视频的候选清单
  POST /api/candidates/add        把候选段加入最终清单（请求体含 video）
  GET  /api/songs?video=xxx       读取指定视频的最终清单
  POST /api/songs                 保存最终清单（请求体含 video）
  POST /api/recognize             识别单个时间段的歌名（后台线程）
  POST /api/recognize-all         依次识别全部候选段歌名（后台线程）
  POST /api/cut                   按最终清单剪切（后台线程）
  POST /api/cut/preview           校验输出选项并生成命令预览
  GET  /api/stream?path=xxx       视频流（支持 Range，供播放器跳转）
  GET  /api/open?path=xxx         在资源管理器中打开路径
"""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from amc import batch as batch_store, portable, waveform
from amc.transcript import LANGUAGES, Transcript
from amc.cut import cut as do_cut, export_plan
from amc.export import command, profile, volume_profile
from amc.cut import parse_songlist, sanitize_filename, validate_cut_parameters, video_duration
from amc.detect import (
    MERGE_GAP,
    WIN_FRAC_MIN,
    WIN_SEC,
    WIN_THRESH,
    audio_cache_path,
    detect,
    validate_detection_parameters,
)
from amc.recognize import recognize_segment, transcribe_segment
from amc.timefmt import end_in_range, format_time, parse_time, segment_duration

APP_DIR = Path(__file__).resolve().parent
ROOT = portable.HOME or APP_DIR
VIDEO_EXTS = {".mp4", ".flv", ".mkv", ".ts", ".mov", ".avi", ".wmv", ".m4v", ".webm"}
PLAYABLE_EXTS = {".mp4", ".m4v", ".webm"}  # 浏览器内嵌播放支持的容器

app = FastAPI(title="AutoMusicCut")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")

# ---- 任务表: task_id -> {status, message, result, error} ----
TASKS = {}
TASKS_LOCK = threading.Lock()
_BATCH_CHANGED = threading.Condition(TASKS_LOCK)
_stopping = False
TASK_TTL_SEC = 3600        # 已完成任务保留时长
TASK_KEEP_MAX = 50         # 已完成任务最多保留条数
_MAX_MESSAGES = 500        # 单任务日志条数上限（长录播逐段剪切会刷很多行）


def _runtime_tasks(stopping=False):
    """在登记任务的同一把锁内决定是否退出，避免检查后又启动新任务。"""
    global _stopping
    with TASKS_LOCK:
        active = {}
        paused = 0
        for task in TASKS.values():
            if task["status"] != "running":
                continue
            if task.get("control") == "paused":
                paused += 1
                continue
            kind = task["kind"]
            active[kind] = active.get(kind, 0) + 1
        if stopping and not active:
            _stopping = True
        return {"active": active, "paused": paused}


def _new_task(kind):
    with TASKS_LOCK:
        return _new_task_locked(kind=kind)


def _new_task_locked(**metadata):
    if _stopping:
        raise HTTPException(503, "服务正在停止，请重新启动后再试")
    _gc_tasks_locked()
    task_id = uuid.uuid4().hex[:12]
    TASKS[task_id] = {"status": "running", "messages": [], "message_times": [], "result": None,
                      "error": None, "started": time.time(), **metadata}
    return task_id


def _gc_tasks_locked():
    """回收已完成任务，避免 TASKS 只增不减导致长跑进程内存持续增长。

    调用方需已持有 TASKS_LOCK。规则：先按 TTL 清，超量再按完成时间淘汰最旧的
    已完成任务；运行中的任务永不回收。
    """
    now = time.time()
    finished = [tid for tid, t in TASKS.items() if t["status"] != "running"]
    for tid in finished:
        if now - TASKS[tid]["finished"] > TASK_TTL_SEC:
            TASKS.pop(tid, None)
    finished = [tid for tid, t in TASKS.items() if t["status"] != "running"]
    if len(finished) > TASK_KEEP_MAX:
        finished.sort(key=lambda tid: TASKS[tid]["finished"])
        for tid in finished[:len(finished) - TASK_KEEP_MAX]:
            TASKS.pop(tid, None)


class _BatchCancelled(Exception):
    pass


def _run_task(task_id, fn):
    def wrapper():
        try:
            outcome = {"status": "done", "result": fn()}
        except _BatchCancelled:
            outcome = {"status": "cancelled"}
        except Exception as e:  # noqa: BLE001
            outcome = {"status": "error", "error": str(e)}
        with TASKS_LOCK:
            TASKS[task_id].update(outcome, finished=time.time())
    try:
        threading.Thread(target=wrapper, daemon=True).start()
    except RuntimeError as exc:
        with TASKS_LOCK:
            TASKS[task_id].update(status="error", error=str(exc), finished=time.time())
        raise


def _task_progress(task_id):
    """保留原有文本回调。能度量的步骤另报完成量，不从日志推算进度。"""
    def cb(msg):
        with TASKS_LOCK:
            t = TASKS.get(task_id)
            if t is None:          # 已被 GC 回收
                return
            msgs = t["messages"]
            msgs.append(msg)
            t["message_times"].append(time.time())
            if len(msgs) > _MAX_MESSAGES:
                del msgs[:-_MAX_MESSAGES]
                del t["message_times"][:-_MAX_MESSAGES]

    def advance(current, total):
        if total > 0:
            with TASKS_LOCK:
                task = TASKS.get(task_id)
                if task is not None:
                    task["progress"] = {"current": min(current, total), "total": total}

    cb.advance = advance
    return cb


# ---- 会话目录：每个视频一个子文件夹 ----
CURRENT_VIDEO_REQ = None            # 最近选择的视频；清单 API 必须显式传入 video


def _session_dir(video):
    """当前视频的会话目录根：work/<视频名>_<路径哈希>/（temp 与 result 在下面）。

    目录名带绝对路径短哈希：不同目录下的同名视频（如 2024/录播.mp4 与
    2025/录播.mp4）此前会共用同一个 work/录播/，候选清单与剪切结果互相覆盖。
    """
    p = Path(video)
    stem = sanitize_filename(p.stem) or "video"
    try:
        key = str(p.resolve()).lower()
    except OSError:
        key = str(p).lower()
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    return ROOT / "work" / f"{stem}_{digest}"


def _session_paths(video):
    """返回当前视频的会话目录结构，确保目录存在。

    work/<视频名>_<路径哈希>/temp/   ← 清单与识别缓存等中间文件
    work/<视频名>_<路径哈希>/result/ ← 剪切输出的视频
    """
    base = _session_dir(video)
    temp, result = base / "temp", base / "result"
    temp.mkdir(parents=True, exist_ok=True)
    result.mkdir(parents=True, exist_ok=True)
    return {
        "temp": temp, "result": result,
        "candidates": temp / "candidates.txt",
        "songs": temp / "songs.txt",
    }


def _current_video():
    """当前会话视频的绝对路径。优先用最近的 select/analyze 状态，
    其次用 work/last_video.txt 兜底；都没有返回 None。"""
    if CURRENT_VIDEO_REQ:
        return CURRENT_VIDEO_REQ
    last = ROOT / "work" / "last_video.txt"
    if last.exists():
        return last.read_text(encoding="utf-8").strip()
    return None


def _current_session_paths(video=""):
    """解析当前视频的会话目录；video 传了就用它，否则用当前状态。"""
    if not video:
        cur = _current_video()
        if cur:
            video = cur
        else:
            return None
    return _session_paths(video)


def _current_candidates_path(video="", review=False, writing=False):
    sess = _current_session_paths(video)
    if sess and review:
        audio = audio_cache_path(sess["temp"], video)
        path = audio.with_name(audio.stem + "-review-v2.txt")
        if writing or path.is_file():
            return path
    return sess["candidates"] if sess else ROOT / "candidates.txt"


def _current_songs_path(video=""):
    sess = _current_session_paths(video)
    return sess["songs"] if sess else ROOT / "songs.txt"


def _require_video(video):
    if not isinstance(video, str) or not video.strip():
        raise HTTPException(400, "请指定视频路径")
    try:
        path = Path(video.strip()).resolve()
        if not path.is_file():
            raise ValueError("视频路径无效")
    except (OSError, ValueError):
        raise HTTPException(400, "视频路径无效")
    return str(path)


def _checked_video_duration(video):
    try:
        duration = video_duration(video)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("视频时长无效")
    except (OSError, RuntimeError, ValueError) as e:
        raise HTTPException(400, f"无法读取视频时长: {e}")
    return duration


def _validate_segment(start, end, duration):
    try:
        valid = math.isfinite(start) and math.isfinite(end) and 0 <= start < end
    except OverflowError:
        valid = False
    if not valid:
        raise HTTPException(400, "时间段非法：需要 0 <= 开始 < 结束，且时间必须为有限数值")
    if start >= duration or not end_in_range(end, duration):
        raise HTTPException(400, f"时间段超出视频时长 {format_time(duration)}")


def _segment_payload(payload, video):
    try:
        if isinstance(payload.get("start"), bool) or isinstance(payload.get("end"), bool):
            raise ValueError
        start, end = float(payload["start"]), float(payload["end"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise HTTPException(400, "start/end 必须是秒数")
    _validate_segment(start, end, _checked_video_duration(video))
    return start, end


def _song_blocks(items, duration, default_names=False):
    if not isinstance(items, list):
        raise HTTPException(400, "清单必须是数组")
    blocks = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise HTTPException(400, f"第 {i} 条必须是歌曲条目")
        name = item.get("name", "")
        if not isinstance(name, str):
            raise HTTPException(400, f"第 {i} 条歌曲名必须是文本")
        name = name.strip() or (f"歌曲{i}" if default_names else "")
        if not name or name.startswith("#") or "\n" in name or "\r" in name:
            raise HTTPException(400, f"第 {i} 条歌曲名不能为空，且不能以 # 开头或包含换行")
        try:
            start = parse_time(item.get("start_str"))
            end = parse_time(item.get("end_str"))
        except (TypeError, ValueError) as e:
            raise HTTPException(400, f"第 {i} 条时间格式错误: {e}")
        _validate_segment(start, end, duration)
        blocks.append(f"{name}\n{format_time(start)}\n{format_time(end)}")
    return blocks


# ---- 目录浏览 ----

@app.get("/api/browse")
def browse(path: str = Query(default="")):
    try:
        p = Path(path.strip().strip('"')).resolve() if path else ROOT
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(400, "目录路径无效")
    if p.is_file() or (not p.exists() and p.suffix.lower() in VIDEO_EXTS):
        p = p.parent
    if not p.exists():
        raise HTTPException(404, f"路径不存在: {p}")
    if not p.is_dir():
        raise HTTPException(400, f"不是目录: {p}")
    try:
        entries = []
        for child in p.iterdir():
            try:
                directory = child.is_dir()
                if not directory and (child.suffix.lower() not in VIDEO_EXTS or not child.is_file()):
                    continue
                size = None if directory else child.stat().st_size
            except OSError:
                continue
            entries.append({
                "name": child.name,
                "path": str(child),
                "is_dir": directory,
                "is_video": not directory,
                "size": size,
            })
    except PermissionError:
        raise HTTPException(403, "无权限访问该目录")
    except OSError:
        raise HTTPException(400, "目录不可用，请检查磁盘或输入其他目录")
    entries.sort(key=lambda item: (not item["is_dir"], item["name"].casefold()))
    drives = []
    if os.name == "nt":
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        drives = [f"{chr(65 + i)}:/" for i in range(26) if mask & (1 << i)]
    return {"path": str(p), "drives": drives, "parent": str(p.parent) if p.parent != p else None,
            "entries": entries}


# ---- 任务查询 ----

@app.get("/api/task/{task_id}")
def get_task(task_id: str, summary: bool = False):
    with TASKS_LOCK:
        t = TASKS.get(task_id)
        if t is None:
            raise HTTPException(404, "任务不存在")
        data = {k: t[k] for k in ("status", "result", "error", "kind", "started", "finished", "progress")
                if k in t}
        data["messages"] = list(t["messages"])
        data["message_times"] = list(t.get("message_times", ()))
        if "batch_scope" in t:
            data["control"] = t["control"] if t["status"] == "running" else t["status"]
            data["progress"] = {"current": len(t["partial"]), "total": len(t["clips"])}
        if "partial" in t:
            data["partial"] = list(t["partial"])
            if summary and "batch_scope" in t and t["status"] in ("done", "cancelled"):
                # 候选列表只展示歌名和时间，重连时无须传回整批转写。
                data["result"] = {"results": data.pop("partial")}
        return data


@app.post("/api/task/{task_id}/control")
def control_batch(task_id: str, payload: dict):
    action = payload.get("action")
    if action not in ("pause", "resume", "cancel"):
        raise HTTPException(400, "不支持的任务操作")
    with _BATCH_CHANGED:
        task = TASKS.get(task_id)
        if not task or "batch_scope" not in task:
            raise HTTPException(404, "找不到批量识别任务")
        if task["status"] != "running" or _stopping:
            raise HTTPException(409, "任务已结束或服务正在退出")
        if task["control"] == "cancelling" and action != "cancel":
            raise HTTPException(409, "任务正在取消")
        if action == "pause" and task["control"] == "running":
            task["control"] = "pausing"
        elif action == "resume":
            task["control"] = "running"
        elif action == "cancel":
            task["control"] = "cancelling"
        _BATCH_CHANGED.notify_all()
        return {"control": task["control"]}


def _batch_checkpoint(task_id):
    # 仅在片段之间等待，已完成的结果已写入磁盘，此时不持有模型锁。
    with _BATCH_CHANGED:
        task = TASKS[task_id]
        if task["control"] == "pausing":
            task["control"] = "paused"
        _BATCH_CHANGED.wait_for(lambda: task["control"] != "paused")
        if task["control"] == "cancelling":
            raise _BatchCancelled


# 每个页面只等待最近一次选定的素材。相同素材共用任务，限制 CPU 并发。
_WAVE_LOCK = threading.Lock()
_WAVE_SLOT = threading.Semaphore(1)
_WAVE_JOBS = {}


@app.post("/api/waveform/prepare")
def api_waveform_prepare(payload: dict):
    video = _require_video(payload.get("video"))
    work = _session_paths(video)["temp"]
    key = waveform.audio_cache_path(work, video)
    client = payload.get("client")
    if client is not None and (not isinstance(client, str) or not 1 <= len(client) <= 80):
        raise HTTPException(400, "页面标识无效")
    with _WAVE_LOCK:
        if client:
            for other, (_, users) in _WAVE_JOBS.items():
                if other != key:
                    users.discard(client)
        if key in _WAVE_JOBS:
            tid, users = _WAVE_JOBS[key]
            users.add(client)
            return {"task_id": tid}
        tid, users = _new_task("波形生成"), {client}
        _WAVE_JOBS[key] = (tid, users)

    def run():
        try:
            with _WAVE_SLOT:
                if not users:
                    raise InterruptedError("已切换素材")
                return waveform.prepare(work, video, _task_progress(tid), lambda: bool(users))
        finally:
            with _WAVE_LOCK:
                _WAVE_JOBS.pop(key, None)

    _run_task(tid, run)
    return {"task_id": tid}


@app.get("/api/waveform")
def api_waveform(video: str, start: float, end: float, width: int):
    video = _require_video(video)
    try:
        return waveform.read_range(_session_paths(video)["temp"], video, start, end, width)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))


# ---- 分析 ----

@app.post("/api/analyze")
def api_analyze(payload: dict):
    video = _require_video(payload.get("video"))
    try:
        validate_detection_parameters(
            payload.get("min_duration", 15.0), payload.get("win_sec", WIN_SEC),
            payload.get("win_thresh", WIN_THRESH), payload.get("merge_gap", MERGE_GAP),
            payload.get("win_frac_min", WIN_FRAC_MIN))
    except (ValueError, OverflowError) as e:
        raise HTTPException(400, str(e))
    if payload.get("device", "cpu") not in ("cpu", "cuda"):
        raise HTTPException(400, "device 必须是 cpu 或 cuda")
    sess = _session_paths(video)
    candidate_file = _current_candidates_path(video, payload.get("review") is True, writing=True)
    task_id = _new_task("演唱检测")
    log = _task_progress(task_id)

    def run():
        detect(
            video=video,
            work_dir=str(sess["temp"]),
            candidates_path=str(candidate_file),
            device=payload.get("device", "cpu"),
            min_duration=payload.get("min_duration", 15.0),
            win_sec=payload.get("win_sec", WIN_SEC),
            win_thresh=payload.get("win_thresh", WIN_THRESH),
            merge_gap=payload.get("merge_gap", MERGE_GAP),
            win_frac_min=payload.get("win_frac_min", WIN_FRAC_MIN),
            review=payload.get("review") is True,
            progress_cb=log,
        )
        return {"candidates_path": str(candidate_file)}

    _run_task(task_id, run)
    return {"task_id": task_id}


# ---- 候选清单 ----

CAND_RE = re.compile(
    r"^\s*(\d+)\s*\|\s*([\d:]+(?:\.\d)?)\s*\|\s*([\d:]+(?:\.\d)?)\s*\|"
    r"\s*[\d:]+(?:\.\d)?\s*\|\s*(\S+)\s*\|\s*([\d.]+)")


def _parse_candidates_file(path):
    """解析 candidates.txt → 候选段列表（api_candidates 与识别共用）。

    此前同一套 CAND_RE 解析逻辑在 api_candidates 与 _load_candidates_payload
    里各写了一遍，字段改动时容易漏改其中一处。
    """
    if not path.exists():
        return []
    cands = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = CAND_RE.match(line)
        if m:
            notes = line[m.end():].strip().split("|")
            s, e = parse_time(m.group(2)), parse_time(m.group(3))
            cands.append({
                "index": int(m.group(1)),
                "start": s, "start_str": format_time(s),
                "end": e, "end_str": format_time(e),
                "duration": segment_duration(s, e),
                "confidence": m.group(4),
                "score": float(m.group(5)),
                "review": notes[1].strip() if len(notes) > 1 else "",
                "split": len(notes) > 2 and notes[2].strip() == "拆分建议",
            })
    return cands


@app.get("/api/candidates")
def api_candidates(video: str = Query(...), review: bool = False):
    video = _require_video(video)
    path = _current_candidates_path(video, review)
    try:
        candidates = _parse_candidates_file(path)
        scope = (_source_id(video), review)
        batch, notice = _find_batch(scope, candidates, path.parent)
        return {"exists": path.exists(), "candidates": candidates, "batch": batch, "batch_notice": notice,
                "source_id": scope[0], "reviewed": path.name.endswith("-review-v2.txt")}
    except ValueError as e:
        raise HTTPException(400, f"候选清单格式错误: {e}")


@app.post("/api/candidates/add")
def api_candidates_add(payload: dict):
    """把候选段加入 songs.txt（歌名可留空）。"""
    video = _require_video(payload.get("video"))
    items = payload.get("candidates")
    if not isinstance(items, list):
        raise HTTPException(400, "candidates 必须是数组")
    try:
        songs = _load_songs(video)
    except ValueError as e:
        raise HTTPException(400, str(e))
    blocks = _song_blocks(songs + items, _checked_video_duration(video), default_names=True)
    _write_songs_text("\n\n".join(blocks) + ("\n" if blocks else ""), video)
    return {"count": len(items)}


# ---- 最终清单 ----

def _write_songs_text(text, video=""):
    """同步保存工作清单与 result 中便于交付的备份。"""
    sess = _current_session_paths(video)
    if not sess:
        _current_songs_path(video).write_text(text, encoding="utf-8")
        return
    sess["songs"].write_text(text, encoding="utf-8")
    (sess["result"] / "songs.txt").write_text(text, encoding="utf-8")

def _load_songs(video=""):
    songs_path = _current_songs_path(video)
    if not songs_path.exists():
        return []
    return [{"name": n, "start": s, "start_str": format_time(s),
             "end": e, "end_str": format_time(e), "duration": segment_duration(s, e)}
            for n, s, e in parse_songlist(songs_path, allow_empty=True)]


@app.get("/api/songs")
def api_songs(video: str = Query(...)):
    video = _require_video(video)
    try:
        return {"songs": _load_songs(video)}
    except ValueError as e:
        raise HTTPException(400, f"清单格式错误: {e}")


@app.post("/api/songs")
def api_songs_save(payload: dict):
    """保存最终清单（前端表格编辑后的完整列表）。"""
    video = _require_video(payload.get("video"))
    blocks = _song_blocks(payload.get("songs"), _checked_video_duration(video))
    _write_songs_text("\n\n".join(blocks) + ("\n" if blocks else ""), video)
    return {"count": len(blocks)}


# ---- 歌名识别 ----

def _confirm_models(payload, vocals=True):
    missing = portable.missing_models(vocals)
    if missing and payload.get("download_models") is not True:
        raise HTTPException(428, {"models": missing})


@app.post("/api/recognize")
def api_recognize(payload: dict):
    """识别一个时间段 [start, end) 的歌名候选（后台任务）。"""
    video = _require_video(payload.get("video"))
    start, end = _segment_payload(payload, video)
    _confirm_models(payload)
    task_id = _new_task("单段识别")
    log = _task_progress(task_id)
    lang = payload.get("lang", "auto")
    sess = _session_paths(video)

    def run():
        log(f"正在识别 {payload.get('name', '')} ({format_time(start)} ~ {format_time(end)})...")
        portable.prepare_models(log)
        return recognize_segment(video, start, end, lang=lang,
                                 use_netease=payload.get("use_netease") is True,
                                 use_kugou=payload.get("use_kugou") is True,
                                 work_dir=str(sess["temp"]), progress_cb=log)

    _run_task(task_id, run)
    return {"task_id": task_id}


_transcript_lock = threading.Lock()
_transcript_jobs = {}


def _transcript(video, lang):
    video = _require_video(video)
    if lang not in LANGUAGES:
        raise HTTPException(400, "不支持的转写语言")
    return Transcript(_session_paths(video)["temp"], video, lang)


@app.get("/api/transcript")
def read_transcript(video: str, lang: str = "auto", offset: int = 0, key: str = ""):
    item = _transcript(video, lang)
    with _transcript_lock:
        task_id = _transcript_jobs.get(item.folder)
    return dict(item.snapshot(offset if key == item.folder.name else 0), task_id=task_id)


@app.post("/api/transcript")
def start_transcript(payload: dict):
    item = _transcript(payload.get("video"), payload.get("lang", "auto"))
    with _transcript_lock:
        if item.folder in _transcript_jobs:
            return {"task_id": _transcript_jobs[item.folder]}
        if item.snapshot()["complete"]:
            return {"task_id": None}
        if _transcript_jobs:
            raise HTTPException(409, "已有原声转写任务，请等待完成")
        _confirm_models(payload, vocals=False)
        task_id = _new_task("全文转写")
        _transcript_jobs[item.folder] = task_id

    def run():
        try:
            log = _task_progress(task_id)
            portable.prepare_models(log, vocals=False)
            item.run(log)
        finally:
            with _transcript_lock:
                _transcript_jobs.pop(item.folder, None)

    _run_task(task_id, run)
    return {"task_id": task_id}


@app.post("/api/transcribe")
def api_transcribe(payload: dict):
    """仅转写候选段，供用户复制歌词自行搜索。"""
    video = _require_video(payload.get("video"))
    start, end = _segment_payload(payload, video)
    _confirm_models(payload)
    task_id = _new_task("候选转写")
    log = _task_progress(task_id)
    sess = _session_paths(video)
    lang = payload.get("lang", "auto")

    def run():
        log(f"正在转写 {format_time(start)} ~ {format_time(end)}...")
        segments = []
        portable.prepare_models(log)
        texts = transcribe_segment(video, start, end, lang=lang, segments=segments,
                                   work_dir=str(sess["temp"]), progress_cb=log)
        return {"transcript": "\n\n".join(texts), "window_count": len(segments), "segments": segments}

    _run_task(task_id, run)
    return {"task_id": task_id}


def _source_id(video):
    # 与音轨缓存使用相同的路径、文件大小和修改时间，避免同路径换片后串用结果。
    return audio_cache_path(ROOT, video).stem


def _clip_keys(candidates):
    return tuple((c["index"], c["start"], c["end"]) for c in candidates)


def _find_batch(scope, candidates, work):
    """按原始候选清单恢复最近一批。页面筛选不改变任务启动时的范围。"""
    available = set(_clip_keys(candidates))
    with TASKS_LOCK:
        _gc_tasks_locked()
        for tid, task in reversed(TASKS.items()):
            if task.get("batch_scope") != scope or task["status"] != "running":
                continue
            if not available.issuperset(task["clips"]):
                return None, "原候选范围已变化"
            return {"task_id": tid, "total": len(task["clips"]), "started": task["started"],
                    "status": task["status"], "control": task["control"]}, ""
    saved, notice = batch_store.read(batch_store.path_for(work, *scope), candidates)
    if saved:
        saved["status"] = "saved"
    return saved, notice


_batch_start_lock = threading.Lock()


def _start_batch(scope, path, clips, lang, use_netease, use_kugou, payload, cands):
    options = (lang, use_netease, use_kugou)
    # 将断点校验和任务登记串行化，文件读写期间允许其他任务报告进度。
    with _batch_start_lock:
        with TASKS_LOCK:
            for tid, task in TASKS.items():
                if task.get("batch_scope") != scope or task["status"] != "running":
                    continue
                if task["clips"] == clips and task["options"] == options:
                    return tid, task["started"], None
                raise HTTPException(409, "该素材正在识别另一批候选，请等待完成后再更改识别范围或来源")
        resume = payload.get("resume_from")
        retained = []
        if resume is None and "replace_batch" in payload:
            # 确认对话框打开期间，另一个标签页可能已完成新批次。
            saved, _ = batch_store.read(path, cands)
            if (saved and saved["task_id"]) != payload["replace_batch"]:
                raise HTTPException(409, "已有新的识别进度，请先重新连接")
        if resume is not None:
            saved, notice = batch_store.read(path, cands)
            if not saved or saved["task_id"] != resume or tuple(saved["clips"]) != clips:
                raise HTTPException(409, notice or "识别进度已变化，请重新连接")
            if (saved["lang"], saved["use_netease"], saved["use_kugou"]) != options:
                raise HTTPException(409, "请使用上次的识别语言和检索来源继续")
            retained = [row for row in saved["results"] if not row.get("error")]
            if len(retained) == len(clips):
                raise HTTPException(409, "该批识别已完成，请重新连接查看结果")
        with TASKS_LOCK:
            tid = _new_task_locked(kind="批量识别", control="running", batch_scope=scope,
                                   clips=clips, options=options,
                                   partial=list(retained))
            started = TASKS[tid]["started"]
        try:
            batch_store.save(path, tid, clips, lang, use_netease, retained, use_kugou=use_kugou)
        except (OSError, ValueError) as exc:
            with TASKS_LOCK:
                TASKS.pop(tid, None)
            raise HTTPException(500, "无法保存识别进度，请检查工作目录和磁盘空间") from exc
        return tid, started, retained


@app.post("/api/recognize-all")
def api_recognize_all(payload: dict):
    """依次识别所有候选段，逐段返回结果。

    一次任务跑完所有段，避免每个段都触发模型加载；进度按段数推进。
    """
    video = _require_video(payload.get("video"))
    review = payload.get("review") is True
    scope = (_source_id(video), review)
    if payload.get("source_id", scope[0]) != scope[0]:
        raise HTTPException(409, "视频文件已变化，请重新打开素材")
    try:
        cands = _load_candidates_payload(video, review)
        all_candidates = cands
        if payload.get("indices") is not None:
            indices = payload["indices"]
            if not isinstance(indices, list) or not all(type(i) is int for i in indices):
                raise HTTPException(400, "候选编号无效")
            selected = set(indices)
            cands = [c for c in cands if c["index"] in selected]
    except ValueError as e:
        raise HTTPException(400, f"候选清单格式错误: {e}")
    if not cands:
        raise HTTPException(400, "候选清单为空，请先执行分析")
    clips = _clip_keys(cands)
    if "clips" in payload and payload["clips"] != [list(clip) for clip in clips]:
        raise HTTPException(409, "候选范围已变化，请重新加载后再识别")
    duration = _checked_video_duration(video)
    for c in cands:
        _validate_segment(c["start"], c["end"], duration)
    lang = payload.get("lang", "auto")
    use_netease = payload.get("use_netease") is True
    use_kugou = payload.get("use_kugou") is True
    if lang not in LANGUAGES:
        raise HTTPException(400, "不支持的识别语言")
    if len(set(clips)) != len(clips):
        raise HTTPException(400, "候选编号和时间重复，请检查候选清单")
    sess = _session_paths(video)
    path = batch_store.path_for(sess["temp"], *scope)
    _confirm_models(payload)
    task_id, started, retained = _start_batch(
        scope, path, clips, lang, use_netease, use_kugou, payload, all_candidates)
    if retained is None:
        return {"task_id": task_id, "total": len(clips), "started": started, "reused": True}
    log = _task_progress(task_id)

    def progress(message):
        with TASKS_LOCK:
            if TASKS[task_id]["control"] == "cancelling":
                raise _BatchCancelled
        log(message)

    def run():
        results = dict(zip(_clip_keys(retained), retained))
        summaries = list(retained)
        if len(results) < len(clips):
            portable.prepare_models(progress)
        for key, c in zip(clips, cands):
            if key in results:
                continue
            _batch_checkpoint(task_id)
            if _source_id(video) != scope[0]:
                raise RuntimeError("视频文件已变化，已停止批量识别")
            log(f"[{len(results)+1}/{len(cands)}] 识别 {c['start_str']} ~ {c['end_str']}...")
            start, end = c["start"], c["end"]
            try:
                res = recognize_segment(video, start, end, lang=lang,
                                        use_netease=use_netease,
                                        use_kugou=use_kugou,
                                        work_dir=str(sess["temp"]), progress_cb=progress)
            except _BatchCancelled:
                raise
            except Exception as exc:
                progress(f"第 {c['index']} 段失败：{exc}")
                res = {"error": str(exc) or "识别失败", "candidates": []}
            if _source_id(video) != scope[0]:
                raise RuntimeError("视频文件已变化，已停止批量识别")
            results[key] = {**c, **res}
            summaries.append(batch_store.summary(results[key]))
            try:
                batch_store.save(path, task_id, clips, lang, use_netease, summaries, use_kugou=use_kugou)
            except (OSError, ValueError) as exc:
                raise RuntimeError("保存进度失败，请检查工作目录和磁盘空间后重新连接") from exc
            with TASKS_LOCK:
                TASKS[task_id]["partial"].append(summaries[-1])
        return {"results": [results[key] for key in clips]}

    _run_task(task_id, run)
    return {"task_id": task_id, "total": len(clips), "started": started, "reused": False}


def _load_candidates_payload(video_arg="", review=False):
    """从 candidates.txt 读取候选段（供识别复用，只取定位所需字段）。"""
    path = _current_candidates_path(video_arg, review)
    return [{"index": c["index"], "start": c["start"], "end": c["end"],
             "start_str": c["start_str"], "end_str": c["end_str"]}
            for c in _parse_candidates_file(path)]


# ---- 剪切 ----

def _volume_ranges(rows):
    """每项为 [起点, 终点, 百分比]。时间单位与波形一致，均为 0.1 秒。"""
    if not isinstance(rows, list):
        raise ValueError("音量区间格式错误")
    last = 0
    for row in rows:
        if (not isinstance(row, list) or len(row) != 3 or any(type(n) is not int for n in row)
                or not last <= row[0] < row[1] <= 2**31 - 1
                or not 0 <= row[2] <= 200 or row[2] == 100):
            raise ValueError("音量区间须按时间排列、互不重叠，音量为 0 至 200%")
        last = row[1]
    return rows


def _read_volume(temp, source):
    try:
        data = json.loads((temp / "volume.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("无法识别音量记录")
    return _volume_ranges(data.get("ranges")) if data.get("source") == source else []


@app.post("/api/volume")
def api_volume(payload: dict):
    video = _require_video(payload.get("video"))
    source = _source_id(video)
    if payload.get("source") != source:
        raise HTTPException(409, "原视频已变化，请重新打开素材")
    try:
        rows = _volume_ranges(payload.get("ranges"))
        temp = _session_paths(video)["temp"]
        record = {"version": 1, "source": source, "ranges": rows}
        with tempfile.TemporaryDirectory(dir=temp) as folder:
            draft = Path(folder) / "volume.json"
            draft.write_text(json.dumps(record), encoding="utf-8")
            draft.replace(temp / "volume.json")
    except (OSError, ValueError) as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


def _cut_request(payload, preview=False):
    video = _require_video(payload.get("video"))
    pad = payload.get("pad", 0.0)
    min_duration = payload.get("min_duration", 0.0)
    try:
        validate_cut_parameters(pad, min_duration)
    except (ValueError, OverflowError) as e:
        raise HTTPException(400, str(e))
    if not isinstance(payload.get("overwrite", False), bool):
        raise HTTPException(400, "overwrite 必须是布尔值")
    if payload.get("out_dir") is not None and not isinstance(payload["out_dir"], str):
        raise HTTPException(400, "out_dir 必须是目录路径文本")
    sess = _session_paths(video)
    if not preview and not sess["songs"].exists():
        raise HTTPException(400, "songs.txt 不存在，请先保存最终清单")
    duration = _checked_video_duration(video)
    out_dir = payload.get("out_dir") or str(sess["result"])
    if not out_dir.strip() or "\0" in out_dir or "://" in out_dir:
        raise HTTPException(400, "请输入本地输出目录")
    try:
        if Path(out_dir).exists() and not Path(out_dir).is_dir():
            raise ValueError("输出路径不是目录")
        songs = payload["songs"] if preview and "songs" in payload else _load_songs(video)
        blocks = _song_blocks(songs, duration)
        if not blocks:
            raise ValueError("清单为空，请先添加歌曲")
        if not preview and "songs" in payload and blocks != _song_blocks(payload["songs"], duration):
            raise HTTPException(409, "清单内容已变化，请重新打开导出设置")
        snapshot = tuple((r["name"].strip(), parse_time(r["start_str"]), parse_time(r["end_str"])) for r in songs)
        spec = profile(payload.get("export"))
        source = _source_id(video)
        volumes = _read_volume(sess["temp"], source)
        if "volume" in payload and payload["volume"] != {"source": source, "ranges": volumes}:
            raise HTTPException(409, "素材或音量已变化，请重新打开素材后导出")
        plan = export_plan(video, snapshot, out_dir, duration, spec, pad, min_duration,
                           payload.get("selected_indices"))
    except (ValueError, OSError, OverflowError) as exc:
        raise HTTPException(400, str(exc))
    options = dict(video=video, songlist_path=sess["songs"], out_dir=out_dir, pad=pad,
                   min_duration=min_duration, overwrite=payload.get("overwrite", False),
                   export=payload.get("export"), snapshot=snapshot, selected_indices=payload.get("selected_indices"),
                   volumes=volumes)
    return options, spec, plan


@app.post("/api/cut/preview")
def api_cut_preview(payload: dict):
    options, spec, plan = _cut_request(payload, preview=True)
    return {"items": [{
        "file": row["out"].name, "path": str(row["out"]),
        "skip": row["filtered"] or (row["out"].exists() and not options["overwrite"]),
        "command": subprocess.list2cmdline(command(
            options["video"], row["out"].parent / ".amc-TEMP" / row["out"].name, *row["cut"],
            volume_profile(spec, *row["cut"], options["volumes"])))
    } for row in plan]}


_EXPORT_SLOT = threading.Lock()


@app.post("/api/cut")
def api_cut(payload: dict):
    options, _, _ = _cut_request(payload)
    task_id = _new_task("剪切导出")
    log = _task_progress(task_id)

    def run():
        with _EXPORT_SLOT:
            report = do_cut(**options, progress_cb=log)
        return {
            "out_dir": options["out_dir"],
            "items": [{
                "name": r["name"],
                "file": r["out"].name,
                "path": str(r["out"]),
                "actual": r["actual"],
                "actual_str": format_time(r["actual"]) if r["actual"] is not None else "",
                "skipped": r.get("skipped", False),
                "error": r.get("error"),
                "reason": r.get("reason"),
                "requested_str": format_time(segment_duration(*r["requested"])),
                "target_str": format_time(r["cut"][1] - r["cut"][0]),
            } for r in report],
        }

    _run_task(task_id, run)
    return {"task_id": task_id}


@app.post("/api/select-video")
def api_select_video(payload: dict):
    """前端切换/选定视频时调用，设定当前会话（可立即建 temp/result 目录）。"""
    video = _require_video(payload.get("video"))
    global CURRENT_VIDEO_REQ
    CURRENT_VIDEO_REQ = str(Path(video))
    sess = _session_paths(video)
    source = _source_id(video)
    with TASKS_LOCK:
        _gc_tasks_locked()
        batch_review = next((t["batch_scope"][1] for t in reversed(TASKS.values())
                             if "batch_scope" in t and t["batch_scope"][0] == source
                             and t["status"] == "running"), None)
    if batch_review is None:
        batch_review = batch_store.latest_mode(sess["temp"], source)
    try:
        volume = {"source": source, "ranges": _read_volume(sess["temp"], source)}
    except (OSError, ValueError):
        volume = {"source": source, "ranges": [], "error": "音量记录无法读取，已按原声试听，请核对后重新保存音量"}
    return {"video": video, "dir": str(_session_dir(video)),
            "temp": str(sess["temp"]), "result": str(sess["result"]),
            "batch_review": batch_review, "volume": volume}


# ---- 拖入定位：按文件名在本地磁盘找视频路径 ----

@app.post("/api/locate-video")
def api_locate_video(payload: dict):
    """浏览器拖入文件时只能拿到文件名，此接口在常用目录里定位绝对路径。

    只检查提示目录、当前素材目录、下载目录、上次目录及项目目录。
    拖入时同时校验大小与修改时间，找不到时由浏览器提供本机副本。
    """
    name = payload.get("name")
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise HTTPException(400, "缺少文件名")
    if any(k in payload and type(payload[k]) is not int for k in ("size","modified")):
        raise HTTPException(400, "文件信息无效")
    if not name.lower().endswith(tuple(VIDEO_EXTS)):  # 不是视频文件
        raise HTTPException(400, f"不是视频文件: {name}")

    candidates = []
    hint = (payload.get("hint_dir") or "").strip()
    if hint:
        candidates.append(Path(hint))
    if CURRENT_VIDEO_REQ:
        candidates.append(Path(CURRENT_VIDEO_REQ).parent)
    candidates.append(Path.home() / "Downloads")
    last_video = ROOT / "work" / "last_video.txt"
    if last_video.exists():
        prev = Path(last_video.read_text(encoding="utf-8").strip())
        if prev.parent.is_dir():
            candidates.append(prev.parent)
    candidates.append(ROOT)

    for base in candidates:
        try:
            hit = base / name
            if not hit.is_file():
                continue
            stat = hit.stat()
            if payload.get("size", stat.st_size) != stat.st_size:
                continue
            if abs(payload.get("modified", stat.st_mtime_ns // 1000000) - stat.st_mtime_ns // 1000000) > 1:
                continue
        except OSError:
            continue
        hit = hit.resolve()  # 一律返回绝对路径，避免 cwd 变化导致前端路径失效
        (ROOT / "work").mkdir(parents=True, exist_ok=True)
        last_video.write_text(str(hit), encoding="utf-8")
        return {"path": str(hit)}
    raise HTTPException(404, f"在常用目录中未找到 {name!r}，请在浏览中手动选择")


@app.post("/api/import-video")
async def import_video(request: Request, name: str):
    """浏览器不提供绝对路径时将文件流写入独立目录，不覆盖原素材。"""
    if request.headers.get("x-amc-import") != "local":
        raise HTTPException(403, "仅支持本地工作区导入")
    if (Path(name).name != name or Path(name).suffix.lower() not in VIDEO_EXTS
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or Path(name).is_reserved()):
        raise HTTPException(400, "无效视频文件名")
    size = request.headers.get("content-length", "")
    if not size.isdecimal() or not int(size):
        raise HTTPException(400, "文件大小无效")
    folder = ROOT / "work" / "imports"
    folder.mkdir(parents=True, exist_ok=True)
    if int(size) + 512 * 1024**2 > shutil.disk_usage(folder).free:
        raise HTTPException(507, "磁盘空间不足，请用浏览文件直接打开原件")
    try:
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            draft = Path(tmp) / "import.part"
            with draft.open("xb") as out:
                async for block in request.stream():
                    out.write(block)
            if draft.stat().st_size != int(size):
                raise HTTPException(400, "文件导入不完整")
            target = folder / uuid.uuid4().hex / name
            target.parent.mkdir()
            draft.rename(target)
            return {"path": str(target)}
    except OSError as exc:
        raise HTTPException(400, "无法保存本地副本，请通过浏览文件打开原件") from exc


# ---- 视频流与本地打开 ----

@app.get("/api/stream")
def api_stream(path: str = Query(...)):
    p = Path(path)
    if not p.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(p, media_type="video/mp4")


@app.get("/api/open")
def api_open(path: str = Query(...)):
    """在资源管理器中打开路径（Windows）。

    安全约束：只允许打开本项目 work/ 会话目录及其子目录。此接口是 GET 且会
    触发本机程序，若不加限制，任意网页都能用 <img src="http://localhost:8765/
    api/open?path=C:\\Windows\\System32\\calc.exe"> 静默拉起本机程序。
    """
    if os.name != "nt":
        return {"ok": False, "message": "仅 Windows 支持"}
    target = Path(path)
    if not _is_within_work(target):
        raise HTTPException(403, "仅允许打开本工具 work/ 目录下的路径")
    if not target.exists():
        raise HTTPException(404, f"路径不存在: {target}")
    os.startfile(str(target))
    return {"ok": True}


def _is_within_work(target):
    """判断路径是否位于 work/ 会话目录内（解析符号链接后再比前缀）。"""
    try:
        t = Path(target).resolve()
        base = (ROOT / "work").resolve()
    except OSError:
        return False
    return t == base or base in t.parents


@app.get("/")
def index():
    # no-cache 确保每次打开都拉到最新版 HTML（否则浏览器缓存旧页，
    # 导致新功能按钮（如识别、全部识别）看不到）
    return FileResponse(APP_DIR / "static" / "index.html",
                        headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    from amc.runtime import main

    raise SystemExit(main(app, ROOT / ".amc-runtime", task_snapshot=_runtime_tasks))
