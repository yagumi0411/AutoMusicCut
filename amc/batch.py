"""单素材批量识别断点。只保存识别建议，不保存转写、查询词和日志。"""

import json
import math
import re
import tempfile
from pathlib import Path


def path_for(work, source, review):
    mode = "review" if review else "raw"
    return Path(work) / f"{source}-names-{mode}-v1.json"


def latest_mode(work, source):
    files = []
    for review in (False, True):
        try:
            files.append((path_for(work, source, review).stat().st_mtime_ns, review))
        except OSError:
            continue
    return max(files)[1] if files else None


def summary(row):
    result = {key: row[key] for key in (
        "index", "start", "end", "start_str", "end_str", "error", "reason", "notice"
    ) if key in row}
    fields = ("title", "artist", "original_title", "confidence", "sources",
              "support", "sim", "score", "hit_count")
    result["candidates"] = [
        {key: item[key] for key in fields if key in item} for item in row.get("candidates", [])
    ]
    return result


def save(path, task_id, clips, lang, use_netease, rows, *, use_kugou=False):
    # 异常可能带有本机路径或查询内容，详细错误只在当前服务中展示。
    results = [dict(row, error="上次识别失败") if row.get("error") else row for row in rows]
    data = dict(task_id=task_id, clips=clips, lang=lang, use_netease=use_netease,
                use_kugou=use_kugou, results=results)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        draft = Path(tmp) / "batch.json"
        draft.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf8")
        draft.replace(path)


def _clip_key(clip):
    index, start, end = clip
    if (type(index) is not int or type(start) not in (int, float) or type(end) not in (int, float)
            or not 0 <= start < end or not math.isfinite(end)):
        raise ValueError
    return index, start, end


def _validate_result(row):
    if not isinstance(row["candidates"], list):
        raise ValueError
    if any(not isinstance(row.get(key, ""), str) for key in ("error", "reason", "notice")):
        raise ValueError
    for item in row["candidates"]:
        sources = item.get("sources", [])
        if not isinstance(item.get("title"), str) or not isinstance(sources, list):
            raise ValueError
        if any(not isinstance(s, str) for s in sources):
            raise ValueError
        for key in ("support", "sim", "score", "hit_count"):
            if key in item and (type(item[key]) not in (int, float) or not math.isfinite(item[key])):
                raise ValueError
        if any(not isinstance(item.get(key, ""), str)
               for key in ("artist", "confidence", "original_title")):
            raise ValueError


def read(path, candidates):
    """以当前清单补齐时间显示。清单变化时拒绝将旧建议套到新范围。"""
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        if (not re.fullmatch(r"[a-f0-9]{12}", data["task_id"])
                or not isinstance(data["lang"], str) or type(data["use_netease"]) is not bool
                or type(data.get("use_kugou", False)) is not bool
                or not isinstance(data["results"], list)):
            raise ValueError
        clips = [_clip_key(c) for c in data["clips"]]
        selected = set(clips)
        if not clips or len(selected) != len(clips):
            raise ValueError
        available = {(c["index"], c["start"], c["end"]): c for c in candidates}
        if not selected.issubset(available):
            return None, "原候选范围已变化，请重新识别"
        results = {}
        for row in data["results"]:
            key = _clip_key((row["index"], row["start"], row["end"]))
            if key in results or key not in selected:
                raise ValueError
            _validate_result(row)
            results[key] = summary({**row, "start_str": available[key]["start_str"],
                                    "end_str": available[key]["end_str"]})
        return dict(task_id=data["task_id"], lang=data["lang"], use_netease=data["use_netease"],
                    use_kugou=data.get("use_kugou", False),
                    clips=clips, total=len(clips), results=[results[k] for k in clips if k in results]), ""
    except FileNotFoundError:
        return None, ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return None, "上次识别记录无法读取，请重新识别"
