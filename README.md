# AutoMusicCut

AutoMusicCut 是面向歌切用户的本地 AI 辅助工具。当前可从单场直播录播中找出演唱候选，辅助核对翻唱歌名，再按人工确认的清单批量剪切。

单录播工作区支持保存布局和手动波形精修。多录播项目和歌曲合集拼接仍在规划中。详见 [产品定位与版本路线](docs/product-vision.md) 和 [剪辑升级计划](docs/editor-upgrade-plan.md)。

检测基于 [FireRedVAD](https://github.com/FireRedTeam/FireRedVAD) 的 AED
（Audio Event Detection）模型，逐帧估计 speech / singing / music 概率，
辅助区分带背景音乐的聊天和演唱。对 singing 概率滑窗聚合得到候选区间，
人工确认歌名与起止时间后批量剪切，可选调用 ASR + 歌词库推荐歌名。

## 工作流程

```
① 分析    自动检测候选唱歌区间 → work/<视频名>_<路径哈希>/temp/candidates.txt
② 人工    对照原视频试听，整理最终清单 → temp/songs.txt 与 result/songs.txt
③ 导出    单段或勾选批量导出 → work/<视频名>_<路径哈希>/result/
```

- **候选清单只用于辅助定位**，最终以 `songs.txt` 为准；检测漏掉的唱歌段
  照样可以写进 `songs.txt` 剪切。
- 默认使用 `ffmpeg -c copy` 流复制，前后均不外扩。时间可编辑到 0.1 秒，流复制实际切点仍受关键帧限制。边界优先时可选择 CPU 重编码。

## 环境要求

- Windows / Linux / macOS，Python 3.10+
- [ffmpeg](https://ffmpeg.org/)（`ffmpeg` 与 `ffprobe` 需在 PATH 中）
- 首次运行自动下载 AED 模型（约 9MB）；歌名识别另需下载 SenseVoiceSmall
  转写模型（约 230MB）与 HTDemucs 人声分离模型（约 80MiB），并需要联网

## 安装

```bash
git clone https://github.com/yagumi0411/AutoMusicCut.git
cd AutoMusicCut
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux/macOS: source .venv/bin/activate

# 有 NVIDIA GPU 可选：
pip install torch --index-url https://download.pytorch.org/whl/cu128
# 无 GPU：
pip install torch

pip install -r requirements.txt
```

依赖：`fireredvad`、`funasr`、`fastapi` + `uvicorn`、`httpx`、`numpy`、
`soundfile`、`scipy`、`demucs`、`huggingface_hub`。

## 用法

### Web 界面（推荐）

```bash
# 双击 start.bat，或手动启动（--port 指定端口，--no-browser 不开浏览器）：
.venv\Scripts\python.exe app.py
```

浏览器打开 http://localhost:8765 ，在页面里完成全部流程：

1. **选视频**。浏览文件支持盘符、输入目录和按文件名筛选，已有视频时从它的父目录开始。
   也可以直接拖入单个视频。若浏览器隐藏绝对路径且常用目录无法匹配文件名、大小和修改时间，
   确认后会将文件流保存到本机 `work/imports/`，占用一份额外空间。大文件建议浏览打开原件。
   清空输入框不会关闭当前项目，按 Esc 可恢复当前路径。
2. **分析**：后台执行，右下角可拖动日志面板实时显示进度；候选段以表格展示
   （置信度着色 + 窗平均概率）。可按最短时长和最低置信度过滤显示，清除过滤可
   立即恢复全部候选；检测固定用 CPU，需要 GPU 时走命令行；
3. **试听**。点候选行的开始或结束时间可跳转播放。波形面板支持 0.5×～2× 倍速，
   按空格播放或暂停，按左右方向键微调 0.1 秒，按 Shift 加方向键移动 5 秒。
4. **整理清单**。拖动候选行或点「＋清单」加入 songs.txt，带入识别首选建议，未命名时使用 `歌曲N`，
   也可手动增删行、改时间；删除与追加会立即落盘；
5. **识别歌名**（可选）。点候选行「识别」或「批量识别歌名」。批量识别逐条更新当前筛选
   显示的候选。程序在本地转写后，用短词检索曲目并核对返回的歌词。默认使用 LRCLIB，
   可配置 Genius 或勾选「网易云文字检索」增加来源。点「转文字」可在本地转写并复制文本。
6. **导出**：点击清单行的「导出」，或勾选歌曲后点击「导出所选」。默认目录为
   `work/<视频名>_<路径哈希>/result/`。工具内一键打开功能只允许访问项目 work/ 下的目录，其他目录可从导出报告复制路径。

### 导出设置

| 预设 | 输出 | 初始参数 |
|---|---|---|
| 快速无损剪切 | MP4 | 复制源流，要求源轨道兼容 MP4 |
| 精确剪切 H.264 | MP4 | libx264，CRF 18，veryfast，AAC 192k |
| 高压缩 H.265 | MP4 | libx265，CRF 23，fast，AAC 192k |
| 仅音频 M4A | M4A | AAC 256k |
| 仅音频 MP3 | MP3 | libmp3lame 320k |

重编码使用第一条视频和第一条音轨（如有），仅音频模式要求源文件有音轨。实际边界按视频帧和音频时间基对齐，MP3 可能包含编码填充。开启重编码需要本机 FFmpeg 提供相应编码器。

选择「自定义 FFmpeg 参数」后，可通过问号查看允许的输出参数与组合示例。展开命令预览会在本机校验参数，预览中的 `.amc-TEMP` 表示执行时分配的临时目录。验证输出时长成功后才发布成品。默认跳过已有文件，显式选择覆盖才替换。输出格式不同但扩展名相同的成品可能重名，比较预设时建议分别指定目录。

开始导出前会保存完整清单并冻结本次范围，同名歌曲编号按完整清单确定。导出任务按顺序运行。浏览器本地保存上次使用的编码配置及命名预设，不自动恢复勾选范围、目录、覆盖选项或非零外扩。

### 波形审核

打开视频即在后台准备第一条音轨的波形，无需运行 AI。准备期间可继续播放、编辑和保存清单。遇到无音轨或解码失败时，可继续手工编辑。有可用音轨时可点击「重试」。

- 按空格播放或暂停，左右方向键暂停并移动 0.1 秒，Shift 加方向键移动 5 秒。在文本输入框中保留原有编辑行为。
- 点击「划选」后拖动波形，或按住 Shift 拖动。也可以在播放处按 I 设起点、按 O 设终点，点击「＋清单」。拖动青色竖线或用「选区微调」调整边界。
- 拖动橙色指针顶端到清单起点或终点，填入拖动开始时的播放时间。点击行内「起点」「终点」也可直接填入。按 Ctrl+S 保存。
- 滚轮以鼠标位置为中心缩放，左右拖动平移。点击上方概览快速定位，点击下方波形跳转播放位置。
- 从选区内明显拖出波形，在剪切清单内松开即可复制片段。从选区外开始时，按下位置与离开波形的位置决定新区间。松开在其他区域或按 Esc 取消。
- 候选修改仅保留在本次素材会话中。加入清单后可以独立编辑，切换视频或刷新前请保存清单。Ctrl+Z 撤销，Ctrl+Y 或 Ctrl+Shift+Z 重做，输入框内保留文字编辑快捷键。切换视频会清空编辑历史。
- 拖动面板标题可停靠或合并，关闭后可从「面板」菜单重新打开。布局保存在当前浏览器的同源本地存储中。

每个视频一个独立会话目录，切换视频互不覆盖：

```
work/<视频名>_<路径哈希>/
├── temp/    candidates.txt、songs.txt、audio_<哈希>.wav（16k 音轨缓存，可复用）
│   └── waveform/  按音轨版本保存多级峰值及元数据
└── result/  歌曲名.mp4（同名为歌曲名2.mp4）、songs.txt（最终清单备份）
```

> 内嵌播放器只支持浏览器可解码的容器（mp4/m4v 等）；flv/mkv/ts 请用外部
> 播放器对照清单试听。「打开输出目录」为 Windows 专属。

### 命令行

#### 1. 自动检测候选唱歌区间

```bash
python analyze.py data/录播.mp4
#   --work-dir work/       中间产物目录（16k 音轨缓存，可复用）
#   --candidates candidates.txt
#   --model-dir pretrained_models/FireRedVAD/AED   模型目录，缺失时自动下载
#   --device cuda|cpu      推理设备（默认 cpu）
#   --min-duration 15      候选段最小长度（秒）
#   --win-sec 20           滑窗长度（秒）
#   --win-thresh 0.5       窗内 singing 平均概率阈值，漏检多就调低
#   --win-frac-min 0.08    窗内 singing 压过 speech 与 music 的帧占比下限，
#                          误报多就调大，漏检多就调小或填 0 关闭
#   --merge-gap 30         相邻唱歌窗合并间隔（秒），候选太碎就调大
```

输出 `candidates.txt` 示例：

```
# AutoMusicCut 候选清单（仅供参考，最终以人工清单 songs.txt 为准）
# 视频: 录播.mp4（时长 03:41:20）
# 格式: 序号 | 开始 | 结束 | 时长 | 置信度 | 概率
  1 | 00:03:10 | 00:06:45 | 03:35 | 高 | 0.82
  2 | 00:58:41 | 01:03:09 | 04:28 | 高 | 0.78
  3 | 01:09:26 | 01:13:40 | 04:14 | 中 | 0.61
```

#### 2. 人工筛选

对照原视频试听候选段，整理最终清单 `songs.txt`（条目间空行分隔，每条目 3 行：
歌曲名、开始、结束；`#` 开头为注释行）：

```
冬眠
005841
010309

旅行的意义
01:09:26
01:13:40
```

时间支持 `HHMMSS`、`HH:MM:SS`、`MM:SS`，秒数可带一位小数，例如 `005841.3`、`00:58:41.3`、`58:41.3`。旧整秒清单可直接读取。网页保存时统一写为 `HH:MM:SS.d`，旧版程序无法读取带小数的清单。

在波形面板中，左右方向键会暂停并移动播放位置。清单行内的加减按钮调整对应起点或终点，每次 0.1 秒。

#### 3. 批量剪切

```bash
python cut.py data/录播.mp4 songs.txt
python cut.py data/录播.mp4 songs.txt --mode h264 --select 1 3 --out-dir output/h264
python cut.py data/录播.mp4 songs.txt --mode custom --container m4a --params "-vn -c:a aac -b:a 256k"
#   --mode copy|h264|h265|m4a|mp3|custom
#   --select 1 3          仅导出清单第 1、3 首，省略则导出全部
#   --overwrite           成功生成后替换同名文件
#   --out-dir output/     输出目录
#   --pad 1.5             显式指定前后各外扩 1.5 秒（默认 0）
#   --min-duration 180    最小时长过滤（秒），短于该值的条目跳过，
#                         例如 180 表示只剪 3 分钟以上的完整曲目
```

默认输出 `output/冬眠.mp4`、`output/旅行的意义.mp4`，并打印每段实际切出时长。

## 检测原理

1. **抽音轨**：ffmpeg 抽取 16kHz 单声道音轨。波形与检测按源路径、大小、修改时间和音频格式共享缓存。旧版 WAV 身份信息不足，升级后首次打开会重新提取，旧文件保留。每小时约占 110 MiB WAV 和 3.7 MiB 峰值空间。
2. **事件检测**：FireRedVAD AED 模型（DFSMN，约 588K 参数，支持 100+ 语言）
   逐帧（10ms）输出 speech / singing / music 三类概率；
3. **滑窗聚合**：对 singing 概率滑窗（默认 20s 窗 / 10s 步）取均值，超过阈值
   （0.5）的窗视为唱歌窗，间隔 30s 以内的相邻窗合并成候选区间；
4. **剔除带 BGM 杂谈的误报**：杂谈配 BGM 时 BGM 旋律会让 singing 概率同样偏高，
   但此时模型始终认为 music 才是主类；真唱时人声突出，singing 会压过 speech 与
   music。因此要求窗内"singing 同时不小于 speech 与 music"的帧占比不低于
   `--win-frac-min`（默认 0.08）。

默认参数用真实录播与人工时间戳标定：13 首真值歌曲全部命中、覆盖唱歌时长的
84.6%，候选区间精度 83.1%；在 2 小时杂谈录播上，用户标注的误报中最长的一处
被完全剔除。不同主播/混音风格下可微调 `--win-frac-min` 与 `--win-thresh`。

旧版 demucs+pyin 特征管线在中文声调语言下区分度不足，已被 FireRedVAD 取代。

## 连歌复核

网页默认启用「连歌复核」。根据同场 AED 数据判断伴奏是否持续盖过演唱，必要时补充低讲话占比的歌声窗口。
在至少 330 秒的长段内检查停唱、伴奏和说话信号，最多递归三层提出拆分建议。
疑似背景音乐、相对音量较低、讲话较多或不足 120 秒的片段默认折叠，
勾选「含待核对」可查看短歌、翻唱和疑似背景音乐。模型无法可靠判断演唱者身份，建议试听后决定。
复核候选单独存放在素材的 `temp/` 中，关闭复核可查看原始候选。只有旧缓存时，需开启复核重新分析一次。
人工剪切清单始终独立保存。

## 原声全文转写

打开素材，在「音频转文字」面板选择语言并点击「转写原声」。默认自动识别，
直接复用 16 kHz 单声道原声和 SenseVoiceSmall，覆盖讲话和演唱。打开素材只读取本地
缓存，不会自动启动转写。切换回相同语言可恢复进度，中断后点击「继续转写」。
每次只运行一个全文任务，切换素材不会取消已启动的任务。

分块通常为 15～30 秒，时间表示音频块的起止位置，不能用于逐句对齐。
搜索词按字面匹配，按 Enter 或 Shift+Enter 跳转到下一处或上一处所在片段的起点。
点击文字或时间可试听，手动滚动暂停跟随，重新勾选「跟随」即可恢复。
双击面板标题可放大阅读。点击「全文」可从候选段转写标签返回原声结果。
本地文字保存在素材会话的 `temp/transcript/` 下，按源文件身份、语言和版本隔离。

## 歌名识别与候选段转文字

定位是**人工确认的辅助**，不自动填写歌名：截取该时间段音轨用 SenseVoiceSmall
本地转写歌词。转写前先保留 44.1 kHz 立体声，用单个 HTDemucs 模型提取人声，
再转换成 16 kHz 单声道。首次使用会下载约 80 MiB 的权重到
`pretrained_models/Demucs`，后续复用；有 CUDA 时使用 GPU，否则使用 CPU。
人声提取按 60 秒块处理并保留边界上下文，分离失败会报告错误。

候选「转文字」覆盖完整选定区间，按最多 10 秒的人声块转写，点击时间可回听。复制仅保留文字。
不丢弃轻声片段，关闭数字/日期文本转换，避免改变歌词字形。
接口支持 `lang` 指定 `zh`、`en`、`ja`、`ko`、`yue`，默认 `auto`。
歌名识别复用一次人声分离的结果，结合前、中、后采样和连续短块转写。
识别会向 LRCLIB 发送短查询词，查找相似曲名，再在本地对照返回的歌词。
若没有可靠匹配且已有原声音轨缓存，会在本地转写附近报幕，
从演唱转写里选取报幕也出现过的短词补查。单独的报幕提示需要手动确认，
拖入清单时只携带已匹配的建议歌名。置信等级和支持块数不代表准确率。
可在 PowerShell 启动前设置 `$env:GENIUS_ACCESS_TOKEN = "..."` 启用 Genius
并行检索。未设置时只使用 LRCLIB。

候选面板可勾选「网易云文字检索」（默认关闭）。启用后单段和批量识别会优先
向网易云音乐发送筛选后的转写短词，每段最多 5 个，间隔至少 6 秒。未找到
匹配或服务不可用时回退到默认来源。服务拒绝请求后暂停该来源 5 分钟。
搜索只读取文字结果，版本原名保留在结果列表中。筛选无法保证排除所有私人对话，
含敏感内容的素材请仅使用本地转文字。

人声分离结果和 ASR 文本会缓存到视频会话的 `temp/recognition_cache/`，按视频
元数据、时间段和语言区分。`recognize-all` 重跑相同区间时可直接复用，缓存损坏
会自动重算，并设置条目数和容量上限。

lrclib 的中文曲库覆盖有限，冷门歌、纯音乐、BGM 太吵或主播改词时可能没有自动
候选。此时可使用「转文字」复制转写内容后手动搜索，或直接在最终清单填写歌名。

## 项目结构

```
AutoMusicCut/
├── app.py              Web 服务（FastAPI，仅监听 127.0.0.1；文件头有 API 一览）
├── analyze.py          命令行：检测候选唱歌区间
├── cut.py              命令行：按清单导出选定片段
├── amc/
│   ├── detect.py       FireRedVAD AED 检测 + 滑窗聚合
│   ├── waveform.py     分块生成、缓存和读取多级峰值
│   ├── recognize.py    SenseVoiceSmall 转写 + lrclib/Genius 多源检索
│   ├── vocals.py       HTDemucs 人声分离
│   ├── cut.py          清单解析、任务执行与成品发布
│   ├── export.py       导出预设、参数校验与命令构建
│   └── timefmt.py      时间解析/格式化
├── static/             原生 Web 前端，含工作区和波形编辑，无构建步骤
├── tests/
│   ├── test_recognize.py     识别、评分、缓存与转写测试
│   ├── test_regressions.py   API、检测与剪切回归测试
│   ├── test_waveform.py      音轨、峰值及接口测试
│   ├── test_waveform.js      波形视区与手势测试
│   ├── test_workspace.js     工作区布局测试
│   ├── test_export.py        导出参数、快照及实际编码测试
│   ├── test_export.js        勾选、导出配置及计数测试
│   └── test_frontend.js      前端状态与异步回归测试
├── docs/recognition-plan.md  歌名识别优化实现记录
└── start.bat           Windows 一键启动
```

测试：

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
node tests\test_frontend.js
node tests\test_workspace.js
node tests\test_waveform.js
node tests\test_export.js
```

## 免责声明

本工具仅供个人学习、整理备份自存录播使用。请尊重内容创作者的权利，
不要将剪切结果用于未经授权的传播或商业用途。

## License

[MIT](LICENSE)
