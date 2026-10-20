# AutoMusicCut

自动识别直播录播中的**唱歌片段**并批量无损剪切。

检测基于 [FireRedVAD](https://github.com/FireRedTeam/FireRedVAD) 的 AED
（Audio Event Detection）模型，逐帧区分 speech / singing / music，直接
解决"带 BGM 杂谈 vs 唱歌"的判别问题。对 singing 概率滑窗聚合得到候选区间，
人工确认歌名与起止时间后批量剪切，可选调用 ASR + 歌词库推荐歌名。

## 工作流程

```
① 分析    自动检测候选唱歌区间 → work/<视频名>_<路径哈希>/temp/candidates.txt
② 人工    对照原视频试听，整理最终清单 → temp/songs.txt 与 result/songs.txt
③ 剪切    按清单批量无损剪切 → work/<视频名>_<路径哈希>/result/歌曲名.mp4
```

- **候选清单只用于辅助定位**，最终以 `songs.txt` 为准；检测漏掉的唱歌段
  照样可以写进 `songs.txt` 剪切。
- 剪切用 `ffmpeg -c copy` 无损流复制，不重编码；关键帧对齐的 ±1~2 秒误差
  由边界外扩（默认 1.5s）补偿。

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

# 有 NVIDIA GPU 可选（AED 在 CPU 上已约 500 倍实时）：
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

1. **选视频**：点「浏览」选文件、直接拖文件进页面，或手动填路径（记在浏览器
   本地，刷新后自动恢复）；
2. **分析**：后台执行，右下角可拖动日志面板实时显示进度；候选段以表格展示
   （置信度着色 + 窗平均概率）。可按最短时长和最低置信度过滤显示，清除过滤可
   立即恢复全部候选；检测固定用 CPU，需要 GPU 时走命令行；
3. **试听**：勾选「内嵌播放器」后，点候选行的**开始/结束单元格**分别跳到该
   时间点；播放器带 ±1/5/10 秒微调与 0.5×~2× 倍速，便于对齐歌曲起止；
4. **整理清单**：点「＋清单」加入 songs.txt（歌名默认 `歌曲N`，可直接编辑），
   也可手动增删行、改时间；删除与追加会立即落盘；
5. **识别歌名**（可选）：点候选行「识别」或「全部识别」，自动转写歌词并在
   lrclib 与可选 Genius 中检索，按歌词相似度、来源和多查询命中统一排序后给出
   候选；也可点「转文字」仅转写并一键复制文本，自行搜索歌名；
6. **剪切**：按清单批量无损剪切到 `work/<视频名>_<路径哈希>/result/`，完成后
   可一键打开输出目录。

每个视频一个独立会话目录，切换视频互不覆盖：

```
work/<视频名>_<路径哈希>/
├── temp/    candidates.txt、songs.txt、audio_<哈希>.wav（16k 音轨缓存，可复用）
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
#   --device cuda|cpu      推理设备（默认 cpu，模型很小、约 500 倍实时）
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

时间支持 `HHMMSS`（`005841`）、`HH:MM:SS`（`00:58:41`）、`MM:SS`（`58:41`）。

#### 3. 批量剪切

```bash
python cut.py data/录播.mp4 songs.txt
#   --out-dir output/     输出目录
#   --pad 1.5             起止边界外扩秒数
#   --min-duration 180    最小时长过滤（秒），短于该值的条目跳过，
#                         例如 180 表示只剪 3 分钟以上的完整曲目
```

输出 `output/冬眠_005841-010309.mp4`、`output/旅行的意义_010926-011340.mp4`……并打印每段实际切出时长。

## 检测原理

1. **抽音轨**：ffmpeg 抽取 16kHz 单声道音轨（按视频名+文件大小哈希缓存，重复
   分析直接复用）；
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

## 歌名识别与转文字

定位是**人工确认的辅助**，不自动填写歌名：截取该时间段音轨用 SenseVoiceSmall
本地转写歌词。转写前先保留 44.1 kHz 立体声，用单个 HTDemucs 模型提取人声，
再转换成 16 kHz 单声道。首次使用会下载约 80 MiB 的权重到
`pretrained_models/Demucs`，后续复用；有 CUDA 时使用 GPU，否则使用 CPU。
人声提取按 60 秒块处理并保留边界上下文，分离失败会报告错误。

「转文字」覆盖完整选定区间，在人声低能量停顿处切成最多 30 秒的小段，依次转写；
不丢弃轻声片段，关闭数字/日期文本转换，避免改变歌词字形。
接口支持 `lang` 指定 `zh`、`en`、`ja`、`ko`、`yue`，默认 `auto`。
较长歌名识别候选先对完整区间执行一次人声分离，再从前、中、后抽取窗口转写，
避免重复运行 Demucs。转写优先按 SenseVoice 标点切句，并生成带重叠的短查询；
中日韩文本按字符检索，其他语言按词检索。

歌词检索默认使用 lrclib，并可选启用 Genius。设置环境变量
`GENIUS_ACCESS_TOKEN` 后，Genius 与 lrclib 会并发查询；token 缺失时自动跳过
Genius，不影响 lrclib。候选按归一化的歌名与艺人去重，以转写和歌词局部窗口的
字符级 F1、来源权重及多查询命中次数统一排序。先返回高置信度结果，无结果时再
放宽阈值。PowerShell 可在启动前设置 `$env:GENIUS_ACCESS_TOKEN = "..."`。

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
├── cut.py              命令行：按清单批量无损剪切
├── amc/
│   ├── detect.py       FireRedVAD AED 检测 + 滑窗聚合
│   ├── recognize.py    SenseVoiceSmall 转写 + lrclib/Genius 多源检索
│   ├── vocals.py       HTDemucs 人声分离
│   ├── cut.py          清单解析与 ffmpeg 无损剪切
│   └── timefmt.py      时间解析/格式化
├── static/index.html   Web 前端（单文件，无构建步骤）
├── tests/
│   ├── test_recognize.py     识别、评分、缓存与转写测试
│   ├── test_regressions.py   API、检测与剪切回归测试
│   └── test_frontend.js      前端状态与异步回归测试
├── docs/recognition-plan.md  歌名识别优化实现记录
└── start.bat           Windows 一键启动
```

测试：

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
node tests\test_frontend.js
```

## 免责声明

本工具仅供个人学习、整理备份自存录播使用。请尊重内容创作者的权利，
不要将剪切结果用于未经授权的传播或商业用途。

## License

[MIT](LICENSE)
