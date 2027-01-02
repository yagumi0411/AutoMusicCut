"""从完整清单选取片段，顺序导出并在验证后发布。"""

import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .export import command, profile, volume_profile
from .timefmt import end_in_range, format_time, parse_time, segment_duration

_INVALID_FS_CHARS = re.compile(r'[\\/:*?"<>|\s]+')

# Windows 保留设备名，作为文件名会创建失败（追加下划线规避）
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
MAX_NAME_LEN = 80


def _run_cmd(cmd):
    """执行 ffmpeg/ffprobe；失败时把 stderr 末尾拼进异常，便于定位原因。"""
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-8:])
        raise RuntimeError(
            f"命令失败（退出码 {proc.returncode}）: {cmd[0]}\n"
            f"--- stderr 末尾 ---\n{tail or '(无输出)'}"
        )
    return proc


def ensure_ffmpeg():
    """预检 ffmpeg/ffprobe，缺失时给出安装指引。"""
    missing = [t for t in ("ffmpeg", "ffprobe") if shutil.which(t) is None]
    if missing:
        raise RuntimeError(
            f"未找到 {'/'.join(missing)}，请安装 ffmpeg 并加入 PATH。\n"
            "  Windows: winget install Gyan.FFmpeg\n"
            "  macOS:   brew install ffmpeg\n"
            "  Linux:   sudo apt install ffmpeg"
        )


def sanitize_filename(name):
    """歌名 → 安全的文件名片段（保留中文）。

    额外处理：Windows 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）加下划线前缀，
    并截断超长名称（避免路径超 260 字符导致 ffmpeg 写出失败）。
    """
    s = _INVALID_FS_CHARS.sub("_", str(name).strip()).strip("_")
    if not s:
        return s
    if s.lower() in _RESERVED_NAMES or s.lower().split(".")[0] in _RESERVED_NAMES:
        s = f"_{s}"
    if len(s) > MAX_NAME_LEN:
        s = s[:MAX_NAME_LEN].rstrip("_")
    return s


def parse_songlist(path, allow_empty=False):
    """解析最终清单 songs.txt。

    条目之间以空行分隔，每个条目 3 行：歌曲名、开始、结束。
    # 开头的行视为注释忽略。返回 [(歌名, 开始秒, 结束秒)]。
    allow_empty: Web 编辑器允许空清单；CLI 默认将空清单视为错误。
    """
    text = Path(path).read_text(encoding="utf-8")
    entries, block = [], []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            if block:
                entries.append((lineno - len(block), block))
                block = []
            continue
        block.append((lineno, line))
    if block:
        entries.append((lineno - len(block) + 1, block))

    songs = []
    for start_lineno, block in entries:
        if len(block) != 3:
            raise ValueError(
                f"清单条目行数错误（第 {start_lineno} 行起，应有 3 行：歌曲名/开始/结束，实际 {len(block)} 行）"
            )
        (_, name), (_, t_start), (_, t_end) = block
        s = parse_time(t_start)
        e = parse_time(t_end)
        if e <= s:
            raise ValueError(f"结束时间早于开始时间: {name!r} ({t_start} ~ {t_end})")
        songs.append((name, s, e))
    if not songs and not allow_empty:
        raise ValueError("清单为空，未找到任何条目")
    return songs


def validate_cut_parameters(pad, min_duration):
    for name, value in (("pad", pad), ("min_duration", min_duration)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or \
                not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} 必须是大于或等于 0 的有限数值")


def video_duration(video):
    """用 ffprobe 获取视频时长（秒）。"""
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(video),
    ]
    out = _run_cmd(cmd).stdout.strip()
    return float(out)


def _encode(cmd, length, progress):
    if not progress:
        return _run_cmd(cmd)
    with tempfile.TemporaryFile() as stderr:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=stderr, text=True,
                              encoding="utf-8", errors="replace") as proc:
            last = -1
            for line in proc.stdout:
                key, _, value = line.strip().partition("=")
                if key == "out_time_us" and value.isdigit():
                    percent = min(99, int(int(value) / 10000 / length))
                    if percent != last:
                        progress(percent)
                        last = percent
        if proc.returncode:
            stderr.seek(max(0, stderr.tell() - 1500))
            raise RuntimeError(stderr.read().decode("utf-8", errors="replace").strip()
                               or f"FFmpeg 退出码 {proc.returncode}")


def cut_segment(video, out_path, start, end, pad, duration, *, spec=None, overwrite=False, progress=None):
    s, e = max(0.0, start - pad), min(duration, end + pad)
    out_path = Path(out_path)
    # 同一文件系统内先验证成品，再发布。默认模式即使遇到并发写入也不覆盖。
    with tempfile.TemporaryDirectory(dir=out_path.parent, prefix=".amc-") as tmp:
        draft = Path(tmp) / out_path.name
        _encode(command(video, draft, s, e, spec or profile()), e-s, progress)
        actual = video_duration(draft)
        if not math.isfinite(actual) or actual <= 0:
            raise ValueError("成品时长无效")
        if overwrite:
            draft.replace(out_path)
        elif os.name == "nt":
            draft.rename(out_path)
        else:
            os.link(draft, out_path)
    return s, e, actual


def export_plan(video, songs, out_dir, duration, spec, pad=0, min_duration=0, selected_indices=None):
    """先为完整清单分配稳定文件名，再筛选本次范围。"""
    validate_cut_parameters(pad, min_duration)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("视频时长无效")
    if selected_indices is not None:
        if (not isinstance(selected_indices, list) or not selected_indices
                or any(type(i) is not int or not 0 <= i < len(songs) for i in selected_indices)
                or len(set(selected_indices)) != len(selected_indices)):
            raise ValueError("请勾选有效且不重复的清单行")
        selected_indices = set(selected_indices)
    names = [sanitize_filename(name) or f"歌曲{i}" for i, (name, _, _) in enumerate(songs, 1)]
    reserved = {name.casefold() for name in names}
    used, plan = set(), []
    for i, (name, s, e) in enumerate(songs):
        stem = base = names[i]
        number = 2
        while stem.casefold() in used:
            while f"{base}{number}".casefold() in reserved:
                number += 1
            stem = f"{base}{number}"
            number += 1
        used.add(stem.casefold())
        if selected_indices is not None and i not in selected_indices:
            continue
        if not 0 <= s < duration or not s < e or not end_in_range(e, duration):
            raise ValueError(f"{name!r} 的起止时间超出视频范围")
        dest = Path(out_dir) / f"{stem}.{spec.extension}"
        if dest.resolve() == Path(video).resolve():
            raise ValueError("输出文件不能与源视频相同")
        plan.append(dict(name=name, out=dest, requested=(s, e),
                         cut=(max(0, s-pad), min(duration, e+pad)),
                         filtered=segment_duration(s, e) < min_duration))
    return plan


def cut(video, songlist_path, out_dir="output", pad=0.0, min_duration=0.0,
        overwrite=False, progress_cb=None, *, export=None, snapshot=None, selected_indices=None,
        volumes=()):
    """按清单顺序执行，Web 任务可传入启动时冻结的片段。"""
    def log(msg):
        print(msg, flush=True)
        if progress_cb:
            progress_cb(msg)

    validate_cut_parameters(pad, min_duration)
    spec = profile(export)
    ensure_ffmpeg()
    video = Path(video)
    songs = parse_songlist(songlist_path) if snapshot is None else snapshot
    duration = video_duration(video)
    plan = export_plan(video, songs, out_dir, duration, spec, pad, min_duration, selected_indices)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    total = len(plan)
    advance = getattr(progress_cb, "advance", None)
    if advance:
        advance(0, total)
    log(f"视频时长 {format_time(duration)}，共 {total} 段，边界外扩 {pad}s")
    report = []
    for i, row in enumerate(plan, 1):
        path = row["out"]
        s, e = row["requested"]
        reason = "短于最小时长" if row["filtered"] else ""
        if path.exists() and not overwrite:
            reason = "文件已存在"
        if reason:
            log(f"[{i}/{total}] 跳过 {path.name}（{reason}）")
            if advance:
                advance(i, total)
            report.append(dict(row, skipped=True, reason=reason, actual=None))
            continue
        def progress(percent):
            overall = ((i-1)*100 + percent) // total
            if advance:
                advance((i-1)*100 + percent, total*100)
            log(f"[{i}/{total}] {path.name} · 当前 {percent}% · 整体 {overall}%")
        try:
            log(f"[{i}/{total}] {path.name} {format_time(s)} ~ {format_time(e)}")
            item_spec = volume_profile(spec, *row["cut"], volumes)
            _, _, actual = cut_segment(video, path, s, e, pad, duration, spec=item_spec,
                                       overwrite=overwrite, progress=progress if not spec.copy else None)
            report.append(dict(row, actual=actual, skipped=False))
            log(f"[{i}/{total}] {path.name} · 实际时长 {format_time(actual)} · 整体 {i*100//total}%")
        except (RuntimeError, OSError, ValueError) as exc:
            report.append(dict(row, actual=None, skipped=False, error=str(exc)))
            log(f"[{i}/{total}] {path.name} 导出失败：{exc}")
        if advance:
            advance(i, total)
    done = sum(r["actual"] is not None for r in report)
    log(f"成功导出 {done}/{total} 段，输出目录 {out_dir}")
    return report
