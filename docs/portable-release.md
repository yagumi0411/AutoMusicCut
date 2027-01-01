# Windows x64 轻量便携版

## 首次使用和离线部署

解压应用 ZIP，保留其目录层级。路径可含中文和空格，建议使用较短的本地路径，避免将大量依赖文件解压到同步盘或程序安装目录。应用不修改系统 Python 或全局 PATH。

双击 `启动歌切工具.bat`，使用期间保留启动窗口。关闭窗口会停止服务并中断运行中的任务。默认端口 8765 不可用时，服务会自动分配空闲端口，记录在本目录的 `.amc-runtime/last-port`，下次优先使用。浏览器按端口分别保存布局。若明确传入 `--port`，则使用指定值，传入 0 可临时选择空闲端口。

首次部署先检查已安装组件，再按需下载。离线时把 CPU 依赖、SoundFile 和一份 FFmpeg 原始包放入 `packages/`，无需解压或改名。无法确定目标机是否支持 7z 时请准备 ZIP。

| 文件 | 来源 | 用途 |
| --- | --- | --- |
| `Runtime-Python-CPU-v1.zip` | 项目的 `runtime-v1` Release | 固定版本的 CPU 依赖，约 150 MiB |
| `soundfile-0.14.0-py2.py3-none-win_amd64.whl` | [PyPI Windows x64 wheel](https://pypi.org/project/soundfile/0.14.0/#files) | SoundFile 及 libsndfile，约 1 MiB |
| `ffmpeg-9.0.2-essentials_build.7z` | [Gyan 7z](https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.0.2-essentials_build.7z) | 首选，约 34 MiB |
| `ffmpeg-9.0.2-essentials_build.zip` | [Gyan ZIP](https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.0.2-essentials_build.zip) | 兼容包，约 109 MiB |

启动器优先校验已部署的 FFmpeg、FFprobe 和许可文件，再检查 PATH 中同目录的工具是否支持抽轨、音量和导出所需的常用格式与编解码器。本机工具不会被修改。需要部署时先用已有的离线包，再考虑续传。系统 tar 支持 7z 或已安装可用的 7-Zip 时，优先下载 7z，无法解压时回退到 ZIP。两个压缩包的 SHA256 分别校验，解压后还会校验三个文件的 SHA256。两者复用相同的安装目录。

名称、来源、字节数与 SHA256 以该版 `app/version.json` 为准。校验不一致时先移出错误的压缩包。下载中断后重新运行启动器，支持 Range 的服务器可以续传。若出现缺少 MSVCP140.dll 等错误，请按微软说明安装 [Visual C++ x64 运行库](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist)。

演唱检测模型随包提供。其余模型在首次使用时提示下载。离线机器可复制相同版本的 `models/`，或在 `packages/SenseVoiceSmall/`、`packages/Demucs/` 分别放入 `app/amc/portable.py` 清单列出的原始文件，使用时自动校验并导入。离线状态下歌名的在线检索不可用。

先运行 `停止服务.bat` 再更新或修复。关闭浏览器不会自动停止后台任务。`环境修复.bat` 按校验通过的原始压缩包检查和修复依赖，并检查已经使用过的模型。若 Python 或启动器本身损坏，重新解压同一版本的启动包。保留 `work/`、`models/`、`packages/` 和用户清单，切勿将其混入分发文件。

## 维护者构建

构建基线为 Windows x64、CPython 3.10.11 和 PyTorch 2.11.0 CPU。构建机需要项目的 `.venv/Lib/site-packages`，除单独下载的 CPU torch wheel 外，已安装依赖须匹配 `scripts/requirements-portable.txt`。准备好 `pretrained_models/FireRedVAD/AED/` 中的原始权重和 cmvn.ark。无需把个人模型缓存打包。

```powershell
.\scripts\build-portable.ps1 -RebuildRuntime
```

脚本在 `build/portable/` 获取并校验嵌入式 Python 和单独的 wheel，其余文件按安装记录逐项校验。默认复用 `dist/` 已有的依赖包，日常更新直接运行 `.\scripts\build-portable.ps1`。任何公开的运行包都应保持内容不变。依赖变更时同步调整锁定清单、构建脚本中的依赖包文件名与发布标签、使用说明，发布新的独立运行包。应用版本由 `scripts/build_portable.py` 中的 `VERSION` 指定。

## 便携版依赖范围

- `scripts/requirements-portable.txt` 是构建清单。请勿在便携目录执行 pip 安装上游完整依赖，否则会带回训练、云端下载及其他未使用的模块。
- 构建器只向 ZIP 写入 FireRedVAD、FunASR 和 Demucs 在这三个模型上需要的模块。保留上游原始许可与元数据，包括完整发行版声明的可选或已排除依赖名称。修改只发生在经过哈希核对的文件副本上，源文件变更后须重新审查。
- 便携版不分发 `kaldiio`。FireRedVAD 只读取指定 AED 模型的 2×81 双精度统计矩阵，FunASR 接收项目已准备好的 16 kHz WAV。不要把该组件包用于其他 Kaldi 文件或模型。源码开发环境仍按上游包管理依赖。
- 使用 [ANTLR 4.9.3](https://github.com/antlr/antlr4/blob/4.9.3/LICENSE.txt) 和 [SentencePiece v0.2.2](https://github.com/google/sentencepiece/blob/v0.2.2/LICENSE) 的原始许可补齐对应 wheel 的许可证。SoundFile 和 libsndfile 由启动器单独下载，禁止打入 GitHub 发布附件。
- 启动器兼容版本为 2。保留原 ZIP 清单字段，旧启动器可继续使用增量更新和 ZIP。要获得 7z 和本机工具复用功能，请先停止服务，备份后将新版完整启动包解压到原位置，保留已有的组件目录和用户数据。SoundFile 使用 PyPI 固定版本直链，不调用系统 pip。第三方声明见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。

## 发布顺序

1. 确认待发布源码范围，核对依赖及随附许可。首次发布前将 `dist/Runtime-Python-CPU-v1.zip` 放在独立的 `runtime-v1` Release，不设为最新应用版。确认下载地址无需登录且哈希与应用清单一致。
2. 在空目录解压应用，检查首次联网启动、模型加载、服务退出及离线启动。检查公共下载源是否可达，避免误用开发机的 PATH 和缓存。不要上传构建目录、验证目录或项目工作目录。
3. 创建与 `v<VERSION>` 一致的应用版本。测试版标记为 Pre-release。只附上 `AutoMusicCut-v<VERSION>-Windows-x64.zip`、`AutoMusicCut-Update.zip`、`manifest.json` 和 `SHA256SUMS.txt`。普通用户下载第一个文件。SoundFile 和 FFmpeg 均由启动器从各自的原发布站获取。
4. 检查更新通过 GitHub Releases API 比较数字版本。测试版同时接收正式版，正式版忽略测试版。更新包必须带有 GitHub 提供的 SHA256 摘要。更新仅替换 `app/`，用新进程验证，验证失败恢复原目录。备份留在 `.amc-runtime/`。启动器或 Python 本身升级时，请提高启动器兼容版本并提供新启动包。

## 模型来源

- [FireRedTeam/FireRedVAD](https://huggingface.co/FireRedTeam/FireRedVAD) 的 AED，保留原始权重与 Apache-2.0 许可。
- [SenseVoiceSmall](https://modelscope.cn/models/iic/SenseVoiceSmall) 使用固定修订的原始权重，连同模型许可证、配置及词表一起下载。
- [Demucs](https://github.com/facebookresearch/demucs) 使用原有的单个 HTDemucs 检查点。
