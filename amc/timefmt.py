"""时间格式解析与格式化。

下列写法可混用，秒数均可带一位小数：
- HHMMSS 纯数字，如 005841 → 00:58:41
- HH:MM:SS 冒号分隔，如 01:09:26
- MM:SS 冒号分隔，如 58:41 → 00:58:41
"""

import math
import re
from decimal import Decimal, ROUND_HALF_UP

_PURE_DIGITS_RE = re.compile(r"^\d{6}$")


def parse_time(text):
    """解析时间字符串，返回秒数（float）。"""
    s = str(text).strip()
    whole, dot, fraction = s.partition(".")
    if dot and not re.fullmatch(r"\d", fraction):
        raise ValueError(f"秒数的小数部分须为一位数字: {s!r}")
    if _PURE_DIGITS_RE.fullmatch(whole):
        h, m, sec = int(whole[:2]), int(whole[2:4]), int(whole[4:6])
    else:
        parts = whole.split(":")
        if len(parts) not in (2, 3) or not all(re.fullmatch(r"\d+", p) for p in parts):
            raise ValueError(f"无法解析时间: {s!r}（支持 005841、00:58:41 或 58:41，秒可带一位小数）")
        if len(parts) == 3:
            h, m, sec = map(int, parts)
        else:
            h, m, sec = 0, int(parts[0]), int(parts[1])
    if not (0 <= m < 60 and 0 <= sec < 60):
        raise ValueError(f"时间非法: {s!r}")
    ticks = (h * 3600 + m * 60 + sec) * 10 + int(fraction or 0)
    if ticks > 2**53 - 1:
        raise ValueError("时间过大")
    return ticks / 10


def to_tenths(seconds):
    """从十进制秒数四舍五入，避免 round 的半偶舍入。"""
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("时间必须是非负有限数")
    return int((Decimal(str(seconds)) * 10).to_integral_value(rounding=ROUND_HALF_UP))


def segment_duration(start, end):
    return (to_tenths(end) - to_tenths(start)) / 10


def end_in_range(end, duration):
    # 旧整秒清单允许向上取整到下一秒。小数边界只容许最后一个十分之一秒。
    scale = 1 if end == int(end) else 10
    return end <= math.ceil(duration * scale) / scale


def format_time(seconds, *, short=False):
    """秒数 → HH:MM:SS.d，短格式仅在不足一小时时省略小时。"""
    whole, tenth = divmod(to_tenths(seconds), 10)
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    prefix = "" if short and not h else f"{h:02d}:"
    return f"{prefix}{m:02d}:{s:02d}.{tenth}"
