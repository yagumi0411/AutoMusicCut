<div align="center">

# 🎵 AutoMusicCut

**从一场直播录播中找出演唱片段，逐首试听，批量导出。**

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-必需-007808?logo=ffmpeg&logoColor=white)](https://ffmpeg.org/)
[![License MIT](https://img.shields.io/badge/License-MIT-2563EB)](LICENSE)

[快速开始](#快速开始) · [制作歌切](#制作歌切) · [导出设置](#导出设置) · [进阶用法](#进阶用法)

</div>

## 核心功能

AutoMusicCut 是一款在本机浏览器中使用的歌切工具。你可以让 AI 先找出值得试听的片段，也可以直接在波形上划选，手动完成剪辑。

| 功能 | 可以做什么 |
| :--- | :--- |
| 🎙️ 演唱检测 | 自动定位歌声，按时长和置信度筛选候选，复核连续演唱的长片段 |
| 🔎 歌名识别 | 分离人声，在本地转写歌词，联网检索可能的歌名 |
| 📝 全文转写 | 搜索整场录播中的报幕或歌词，点击文字跳转试听 |
| 🎚️ 波形精修 | 变速试听，拖动起止点，按 0.1 秒微调选区 |
| 🎬 批量导出 | 按清单导出 MP4 视频，或单独保存为 M4A、MP3 音频 |

## 快速开始

### Windows x64 轻量便携版

在 [Releases](https://github.com/yagumi0411/AutoMusicCut/releases) 选择带有 `AutoMusicCut-v…-Windows-x64.zip` 的应用版本。将整个文件夹解压到可写目录，双击 **启动歌切工具.bat**，使用时保持启动窗口打开。启动包自带 Python 和演唱检测模型，首次下载 CPU 依赖和 SoundFile 约 151 MiB。新版启动器优先复用已部署或系统可用的 FFmpeg 和 FFprobe，需要下载时优先选用约 34 MiB 的 7z 包，无法解压时使用约 109 MiB 的 ZIP。预留至少 3 GiB 空间，素材、缓存和导出另计。

首次全文转写会提示下载 SenseVoiceSmall，歌名识别和候选转写另需人声分离模型。取消下载后仍可手动剪切。关闭网页不会退出服务，关闭启动窗口则会停止服务并中断任务。先运行 **停止服务.bat**，再使用 **检查更新.bat** 或 **环境修复.bat**。更新时保留工作目录和模型。

网络不便时可将对应版本的 CPU 依赖 ZIP、SoundFile 原始 wheel 和 FFmpeg 压缩包放到 `packages/`，名称和校验值见 `app/version.json`。详见 [离线安装与发布说明](docs/portable-release.md)。

### 源码运行

支持 Windows、Linux 和 macOS。请先安装 **Python 3.10+** 和 [FFmpeg](https://ffmpeg.org/download.html)，确保终端能运行 `ffmpeg` 和 `ffprobe`。

### 1. 获取项目

```bash
git clone https://github.com/yagumi0411/AutoMusicCut.git
cd AutoMusicCut
python -m venv .venv
```

如果系统使用 `python3`，请用 `python3 -m venv .venv` 创建虚拟环境。

### 2. 安装依赖

**Windows · PowerShell**

```powershell
.\.venv\Scripts\python.exe -m pip install torch
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

<details>
<summary><strong>Linux / macOS 安装命令</strong></summary>

```bash
.venv/bin/python -m pip install torch
.venv/bin/python -m pip install -r requirements.txt
```

</details>

<details>
<summary>可选 · 使用 NVIDIA GPU 加速</summary>

如果显卡和驱动支持 CUDA 12.8，可将安装 `torch` 的命令替换为下方命令，再安装 `requirements.txt` 中的依赖。以下以 Windows 为例，Linux 请使用 `.venv/bin/python`。

```powershell
.\.venv\Scripts\python.exe -m pip install torch --index-url https://download.pytorch.org/whl/cu128
```

网页中的演唱检测使用 CPU。要用 GPU 检测，可在命令行使用 `analyze.py --device cuda` 并传入视频路径。

</details>

### 3. 启动工作区

**Windows** 双击 `start.bat` 即可打开工作区。**Linux / macOS** 在项目目录运行 `.venv/bin/python app.py`。

默认地址为 [http://localhost:8765](http://localhost:8765)。端口被占用时会自动选择并记住空闲端口，请以启动窗口显示的地址为准。首次使用相关功能时会联网下载模型，之后可复用本地缓存。

| 功能 | 所需模型 | 下载大小 |
| :--- | :--- | ---: |
| 演唱检测 | FireRedVAD AED | 约 2.3 MiB |
| 原声全文转写 | SenseVoiceSmall | 约 894 MiB，完整仓库缓存可能略大 |
| 歌名识别与候选段转写 | SenseVoiceSmall + HTDemucs | 在转写模型基础上另需约 80 MiB |

> [!TIP]
> 关闭网页后，服务和后台任务仍会运行。Windows 下双击 `start.bat` 可重新打开页面，双击 `status.bat` 可查看地址、运行中的任务及已暂停的批次数。使用 `stop.bat` 或 `python app.py --stop` 停止服务时，程序会先检查后台任务。仍有任务运行时会保留服务，等任务完成或批量识别暂停后再执行一次停止命令。直接关闭终端或按 `Ctrl+C` 会绕过这项检查。

## 制作歌切

1. **打开录播**。浏览选择视频或拖入单个文件。大文件建议通过浏览打开，避免拖入时额外复制一份。
2. **定位演唱**。点击「分析」，按时长和置信度筛选候选。点击开始或结束时间跳转试听。找不到短歌时，勾选「含待核对」查看折叠的片段。
3. **核对歌名**。点击「识别」查看建议，或用「批量识别歌名」处理当前筛选结果。也可以跳过识别，直接手填歌名。
4. **精修清单**。将候选拖入剪切清单，或点击「＋清单」。试听并调整起止点，按 `Ctrl+S` 保存。遇到漏检，直接在波形上划选并加入清单即可。
5. **导出成品**。点击单行「导出」，或勾选多首后点击「导出所选」。网页默认将成品及清单备份保存到 `work/<视频名>_<路径哈希>/result/`。

**最终剪切以 `songs.txt` 为准。** 每个视频都有独立清单。候选上的修改只保留在当前会话，刷新页面或切换视频前，请将需要的片段加入清单并保存。

### 恢复批量识别

- 在候选面板点「暂停」，程序会处理并保存当前片段，再暂停下一段。等待期间可点「撤回暂停」。显示「已暂停」后，点「继续」接着处理，或停止服务，稍后从保存的进度恢复。
- 点「取消本批」并确认后，程序在下一处可中断的处理步骤退出。已保存的建议仍可查看，未保存的片段可在下次继续识别时重新处理。
- 关闭网页后，后台继续识别。重开同一录播可查看进度，连接中断时点「重新连接」。
- 停止服务后，已处理片段的结果保存在本机。重启并打开原录播，点「继续识别」处理上次范围内未完成和失败的片段。处理完全部片段后，可点「重试失败」。未匹配到歌名的片段算作已处理。
- 续识别沿用原批次的候选范围和检索设置，忽略当前显示筛选。请按上次的设置勾选「酷狗文字检索」和「网易云文字检索」。旧批次保持酷狗关闭。要更改来源、识别范围或重新查找未匹配的片段，调整设置后点「批量识别歌名」。

每处理完一段，程序都会将进度与歌名建议写入素材会话的 `temp/` 目录。原始候选和连歌复核各保留最近一批，新批次会替换对应的记录。素材身份或原候选时间变化时需要重新核对。人工剪切清单独立保存。

> [!IMPORTANT]
> 演唱检测和转写在本机完成。识别歌名会将转写中的短词发送给在线检索服务，可能包含私人对话。处理敏感录播时，请只使用本地「转文字」或「转写原声」，手动填写歌名。

### 波形快捷键

打开视频后，工作区会自动准备波形，无需先运行 AI 分析。播放到演唱开始时按 <kbd>I</kbd>，结束时按 <kbd>O</kbd>，再点击「＋清单」。

运行 AI 分析后，概览和局部波形下方会显示「声音分区」。蓝色表示讲话，绿色表示演唱，紫色表示音乐，未确定的区域留空。点击「声音分区」可隐藏或显示色条，浏览器会记住选择。旧录播需要重新分析才能生成色条，请先保存剪切清单。色条仅供定位，最终边界由你试听确认。

| 操作 | 快捷键或手势 |
| :--- | :--- |
| 播放 / 暂停 | <kbd>Space</kbd> |
| 暂停并前后微调 0.1 秒 | <kbd>←</kbd> / <kbd>→</kbd> |
| 前后移动 5 秒 | <kbd>Shift</kbd> + <kbd>←</kbd> / <kbd>→</kbd> |
| 划选片段 | 按住 <kbd>Shift</kbd> 拖动波形 |
| 缩放 / 平移 | 滚动鼠标滚轮 / 左右拖动波形 |
| 撤销 / 重做 | <kbd>Ctrl</kbd> + <kbd>Z</kbd> / <kbd>Ctrl</kbd> + <kbd>Y</kbd> |

## 导出设置

**想快速保留原画质**，选默认的「快速无损剪切」。流复制的实际切点受关键帧限制。**想精确控制开头和结尾**，建议选「精确剪切 H.264」。

| 预设 | 格式 | 默认编码参数 |
| :--- | :--- | :--- |
| 快速无损剪切 | MP4 | 直接复制源流，源轨道需兼容 MP4 |
| 精确剪切 H.264 | MP4 | libx264 · CRF 18 · veryfast · AAC 192k |
| 高压缩 H.265 | MP4 | libx265 · CRF 23 · fast · AAC 192k |
| 仅音频 M4A | M4A | AAC 256k |
| 仅音频 MP3 | MP3 | libmp3lame 320k |

默认不向前后扩展片段，遇到已有文件会跳过。比较不同 MP4 预设时，建议分别选择输出目录，避免文件重名。

## 进阶用法

<details>
<summary><strong>命令行检测与批量剪切</strong></summary>

以下示例在项目目录执行，请先激活虚拟环境。Windows PowerShell 运行 `.\.venv\Scripts\Activate.ps1`，Linux / macOS 运行 `source .venv/bin/activate`。

**检测演唱片段**，生成供试听参考的 `candidates.txt`。

```bash
python analyze.py "data/录播.mp4"
```

**整理最终清单**。新建 `songs.txt`，每首歌依次填写歌名、开始时间和结束时间，歌曲之间空一行。

```text
冬眠
00:58:41.3
01:03:09.0

旅行的意义
01:09:26
01:13:40
```

时间支持 `HHMMSS`、`HH:MM:SS` 和 `MM:SS`，秒数可带一位小数。以 `#` 开头的行会被视为注释。

**按清单导出**。默认导出全部歌曲到 `output/`，也可以按序号指定歌曲和编码方式。

```bash
python cut.py "data/录播.mp4" songs.txt
python cut.py "data/录播.mp4" songs.txt --mode h264 --select 1 2 --out-dir output/h264
```

使用 `--pad 1.5` 可在片段前后各保留 1.5 秒。运行 `python analyze.py --help` 或 `python cut.py --help` 查看完整参数。

</details>

<details>
<summary><strong>演唱检测、连歌复核与参数调整</strong></summary>

[FireRedVAD](https://github.com/FireRedTeam/FireRedVAD) 的 AED 模型逐帧估计讲话、演唱和音乐的概率。程序按时间窗口汇总歌声概率，并检查歌声占主导的帧数，减少带背景音乐的聊天被误判为演唱的情况。

网页默认启用「连歌复核」。两首短歌被合并时，复核会检查停唱时是否同时出现讲话或伴奏中断，并确认两侧有持续演唱。只有伴奏间奏时，不触发这条短歌拆分规则。建议位置不改变人工剪切清单。

同场长片段较少时，复核会补查伴奏较响、讲话较少的演唱。缺少原始检测支持的补充段和疑似循环播放的片段保留在「含待核对」中，勾选后可试听。循环提示依据两段歌声的音量变化是否高度重复，无法可靠判断演唱者身份。旧候选不会自动重算，重新分析前请先保存工作。

同场有足够长歌作参照时，文件首尾不足两分钟的强歌声片段也可能进入主列表，方便检查被分段截断的演唱。长连唱中若出现短暂停唱、伴奏回落和明显音量骤降，复核也会建议拆分。伴奏持续时，短暂插话更倾向于保留在同一首内。各文件仍单独分析，跨文件的两段请分别试听。

| 遇到的问题 | 命令行调整建议 |
| :--- | :--- |
| 演唱漏检较多 | 调低 `--win-thresh`，默认 0.5 |
| 带伴奏的聊天误报较多 | 调高 `--win-frac-min`，默认 0.08 |
| 一首歌被分成多个片段 | 调大 `--merge-gap`，默认 30 秒 |

</details>

<details>
<summary><strong>全文搜索与歌名检索来源</strong></summary>

在「音频转文字」面板点击「转写原声」，可搜索整场录播。按 `Enter` 或 `Shift+Enter` 跳转到下一处或上一处匹配，点击时间即可回听。时间戳对应音频块，精剪时请结合波形确认边界。中断后可选择相同语言继续转写。

候选片段的「转文字」在自动或中文模式下，会对少数疑似漏词的中文片段分两半补听一次。日志显示「复核疑似漏词」时无需操作。补听沿用原时间戳，结果在本地缓存。仍有疑问时请点击时间回听，特别留意拖音和重复唱词。这项处理只用于候选转写，整场「转写原声」和歌名检索保持原流程。

歌名识别默认通过 LRCLIB 检索，再在本地比对歌词。可在启动前通过环境变量 `GENIUS_ACCESS_TOKEN` 启用 Genius。

翻唱识别可尝试勾选「酷狗文字检索」。也可单独勾选「网易云文字检索」。两项默认关闭，单首和批量识别均可用。两项都开启时，程序先查酷狗，未匹配再查网易云，最后回到默认来源。每个可选来源每段最多查询 5 次，服务异常时暂停该来源 5 分钟。遇到冷门歌曲或改词翻唱时，可用「转文字」查看候选段的完整转写，手动核对歌名。

酷狗首轮没有匹配且还有查询额度时，会从本地转写中选取同时出现在采样窗口和多个短块的短句补查。版本标注可能被简化，剪切前请核对曲名。

</details>

<details>
<summary><strong>端口设置、播放器兼容性与工作区布局</strong></summary>

- 每个项目目录只运行一个服务实例。更换端口前先停止服务，再在 PowerShell 运行 `.\start.bat --port 9000`。使用 `--port 0` 可自动选择空闲端口。
- 内嵌播放器依赖浏览器解码能力。遇到无法播放的 FLV、MKV 或 TS 文件，可使用外部播放器对照清单试听。
- 拖动面板标题可停靠或合并面板，关闭后可从「面板」菜单恢复。布局保存在当前浏览器中，更换端口后会使用独立的布局设置。

</details>

## 使用说明与许可

本工具仅供个人学习、整理和备份自存录播使用。请尊重创作者的权利，未经授权请勿传播剪切结果或用于商业用途。

[MIT License](LICENSE) · [产品定位与版本路线](docs/product-vision.md) · [剪辑升级计划](docs/editor-upgrade-plan.md)
