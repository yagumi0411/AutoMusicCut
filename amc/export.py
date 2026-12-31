"""受限的 FFmpeg 输出配置。路径、时间、映射和覆盖策略由程序负责。"""
import re
from dataclasses import dataclass

CONTAINERS = {"copy": "mp4", "h264": "mp4", "h265": "mp4", "m4a": "m4a", "mp3": "mp3"}
SPEEDS = "ultrafast superfast veryfast faster fast medium slow slower veryslow".split()
VIDEO = {"-crf", "-preset", "-b:v", "-pix_fmt"}
AUDIO = {"-b:a", "-ar", "-ac"}
FLAGS = {"-vn", "-an"}
ALLOWED = VIDEO | AUDIO | FLAGS | {"-c", "-c:v", "-c:a", "-movflags"}


@dataclass(frozen=True)
class Profile:
    extension: str
    args: tuple
    copy: bool = False
    # 视频复制而音频调音时，保留关键帧到指定起点之间的原始时间戳。
    source_time: bool = False


def _custom(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 1024:
        raise ValueError("请输入有效的 FFmpeg 输出参数，最多 1024 个字符")
    tokens = iter(text.split())
    opts = {}
    for key in tokens:
        if key not in ALLOWED or key in opts:
            raise ValueError(f"不支持或重复的参数：{key}")
        opts[key] = None if key in FLAGS else next(tokens, "")
        if opts[key] == "":
            raise ValueError(f"{key} 缺少参数值")
    return opts


def profile(config=None):
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("导出设置应为对象")
    mode = config.get("mode", "copy")
    if not isinstance(mode, str) or mode not in (*CONTAINERS, "custom"):
        raise ValueError("未知导出模式")
    ext = config.get("container", CONTAINERS.get(mode, "mp4"))
    if ext not in ("mp4", "m4a", "mp3") or ext != CONTAINERS.get(mode, ext):
        raise ValueError("输出容器与预设不兼容")
    keys = {"mode", "container"}
    if mode == "custom":
        keys.add("params")
        opts = _custom(config.get("params"))
    elif mode == "copy":
        opts = {"-c": "copy"}
    else:
        keys.add("audio_bitrate")
        if ext == "mp4":
            keys.update(("crf", "preset"))
            h264 = mode == "h264"
            opts = {"-c:v": "libx264" if h264 else "libx265",
                    "-crf": str(config.get("crf", 18 if h264 else 23)),
                    "-preset": config.get("preset", "veryfast" if h264 else "fast")}
        else:
            opts = {"-vn": None}
        opts["-c:a"] = "libmp3lame" if ext == "mp3" else "aac"
        opts["-b:a"] = config.get("audio_bitrate", {"mp4": "192k", "mp3": "320k", "m4a": "256k"}[ext])
    if set(config) - keys:
        raise ValueError("导出配置中有不适用的选项")
    for key, value in opts.items():
        if key not in FLAGS and not isinstance(value, str):
            raise ValueError(f"{key} 参数类型错误")
    if "-movflags" in opts and (opts["-movflags"] != "+faststart" or ext == "mp3"):
        raise ValueError("仅 MP4/M4A 支持 -movflags +faststart")
    if "-c" in opts:
        if ext != "mp4" or opts["-c"] != "copy" or set(opts) - {"-c", "-movflags"}:
            raise ValueError("全流复制仅支持 MP4，不能混用编码、码率或质量参数")
        return Profile(ext, tuple(v for pair in opts.items() for v in pair), True)
    video, audio = "-vn" not in opts, "-an" not in opts
    if not video and not audio:
        raise ValueError("不能同时禁用视频和音频")
    if not video and (VIDEO | {"-c:v"}) & opts.keys():
        raise ValueError("已禁用视频，请移除视频参数")
    if not audio and (AUDIO | {"-c:a"}) & opts.keys():
        raise ValueError("已禁用音频，请移除音频参数")
    if video and ext != "mp4":
        raise ValueError("仅音频容器需要 -vn")
    if video:
        codec = opts.setdefault("-c:v", "libx264")
        if codec not in ("libx264", "libx265", "copy"):
            raise ValueError("视频编码器仅支持 libx264、libx265 或 copy")
        if codec == "copy" and VIDEO & opts.keys():
            raise ValueError("视频流复制不能设置 CRF、码率、像素格式或编码速度")
    if audio:
        codec = opts.setdefault("-c:a", "libmp3lame" if ext == "mp3" else "aac")
        if codec not in (("libmp3lame",) if ext == "mp3" else ("aac", "copy")):
            raise ValueError("音频编码与容器不匹配，MP3 使用 libmp3lame，MP4/M4A 使用 aac")
        if codec == "copy" and AUDIO & opts.keys():
            raise ValueError("音频流复制不能设置码率、采样率或声道")
    if "-crf" in opts and "-b:v" in opts:
        raise ValueError("CRF 和视频码率请只设置一项")
    if "-crf" in opts and not re.fullmatch(r"(?:[0-9]|[1-4][0-9]|5[01])", opts["-crf"]):
        raise ValueError("CRF 须为 0 至 51 的整数")
    if "-preset" in opts and opts["-preset"] not in SPEEDS:
        raise ValueError("未知编码速度")
    if "-b:v" in opts and not re.fullmatch(r"(?:[1-9][0-9]{0,4}k|[1-9][0-9]?M)", opts["-b:v"]):
        raise ValueError("视频码率示例：4000k、8M")
    for key, values in {"-ar": ("32000", "44100", "48000"), "-ac": ("1", "2"),
                        "-pix_fmt": ("yuv420p", "yuv422p", "yuv444p"),
                        "-b:a": ("64k", "96k", "128k", "160k", "192k", "224k", "256k", "320k")}.items():
        if key in opts and opts[key] not in values:
            raise ValueError(f"{key} 可选值：{', '.join(values)}")
    return Profile(ext, tuple(v for pair in opts.items() for v in pair if v is not None))


def volume_profile(spec, start, end, ranges):
    """只调整与成品相交的第一条音轨，时间基与 command 的输入定位一致。"""
    if not ranges or "-an" in spec.args:
        return spec
    copy_video = spec.copy or ("-c:v" in spec.args and spec.args[spec.args.index("-c:v")+1] == "copy")
    origin = 0 if copy_video else start
    terms = []
    for a, b, percent in ranges:
        a, b = a / 10, b / 10
        if a >= end:
            break
        if b <= start:
            continue
        # 相邻区间共用同一条约 12.5 ms 的过渡，避免瞬间跳变。
        up = "1" if a <= origin else f"clip((t-{a-origin:.3f})*80,0,1)"
        down = "0" if b >= end else f"clip((t-{b-origin:.3f})*80,0,1)"
        terms.append(f"{(percent-100)/100:+.2f}*({up}-{down})")
    if not terms:
        return spec
    args = list(spec.args)
    if spec.copy:
        args += ["-c:a:0", "aac", "-b:a:0", "192k"]
    elif args[args.index("-c:a")+1] == "copy":
        args[args.index("-c:a")+1] = "aac"
        args += ["-b:a", "192k"]
    expr = "1" + "".join(terms)
    args += ["-filter:a:0", f"asetnsamples=n=128:p=0,volume='{expr}':eval=frame"]
    return Profile(spec.extension, tuple(args), spec.copy, source_time=copy_video)


def command(video, dest, start, end, spec):
    cmd = ["ffmpeg", "-n", "-ss", f"{start:.3f}"]
    if spec.source_time:
        # 用源时间指定终点，否则音频会少掉关键帧提前量，导致开头或结尾无声。
        streams = ["0"] if spec.copy else ["0:v:0", "-map", "0:a:0"]
        cmd += ["-copyts", "-start_at_zero", "-noaccurate_seek", "-i", str(video),
                "-to", f"{end:.3f}", "-map", *streams, *spec.args, "-avoid_negative_ts", "make_zero"]
    elif spec.copy:
        cmd += ["-to", f"{end:.3f}", "-i", str(video), "-map", "0",
                *spec.args, "-avoid_negative_ts", "make_zero"]
    else:
        cmd += ["-i", str(video), "-t", f"{end-start:.3f}"]
        if "-vn" not in spec.args:
            cmd += ["-map", "0:v:0"]
        if "-an" not in spec.args:
            cmd += ["-map", "0:a:0" if "-vn" in spec.args else "0:a:0?"]
        cmd += spec.args
    return cmd + ["-nostdin", "-loglevel", "error", "-progress", "pipe:1", str(dest)]
