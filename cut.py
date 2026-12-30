"""用法: python cut.py <视频路径> <清单.txt> [选项]

按最终清单批量导出唱歌片段。

清单格式（条目间空行分隔，每条目 3 行：歌曲名、开始、结束；
时间支持 005841、00:58:41 或 58:41，秒可带一位小数，行首 # 为注释）:

    冬眠
    005841
    010309

    旅行的意义
    01:09:26
    01:13:40
"""

import argparse
import sys

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from amc.cut import cut  # noqa: E402


def main():
    p = argparse.ArgumentParser(description="按清单批量导出唱歌片段")
    p.add_argument("--mode", choices=["copy", "h264", "h265", "m4a", "mp3", "custom"], default="copy")
    p.add_argument("--params", help="自定义输出参数，例如 '-c:v libx264 -crf 18 -c:a aac'")
    p.add_argument("--container", choices=["mp4", "m4a", "mp3"])
    p.add_argument("--select", type=int, nargs="+", help="仅导出指定清单序号，从 1 开始")
    p.add_argument("video", help="视频文件路径")
    p.add_argument("songlist", help="最终清单 txt 路径")
    p.add_argument("--out-dir", default="output", help="输出目录（默认 output/）")
    p.add_argument("--pad", type=float, default=0.0,
                   help="起止边界外扩秒数（默认 0，流复制切点受关键帧限制）")
    p.add_argument("--min-duration", type=float, default=0.0,
                   help="最小时长秒数，短于此值的条目跳过（如 180 只剪 3 分钟以上的）")
    p.add_argument("--overwrite", action="store_true",
                   help="输出文件已存在时覆盖（默认跳过已存在的文件）")
    args = p.parse_args()

    config = {"mode": args.mode}
    if args.params is not None:
        config["params"] = args.params
    if args.container:
        config["container"] = args.container
    try:
        report = cut(video=args.video, songlist_path=args.songlist,
                     out_dir=args.out_dir, pad=args.pad, min_duration=args.min_duration,
                     overwrite=args.overwrite, export=config,
                     selected_indices=[n-1 for n in args.select] if args.select else None)
    except ValueError as exc:
        p.error(str(exc))
    if any(item.get("error") for item in report):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
