AutoMusicCut  Windows x64 CPU 轻量便携版

1. 把整个 AutoMusicCut 文件夹解压到可写的短路径，例如 D:\AutoMusicCut。不要在 ZIP 内运行。
2. 双击“启动歌切工具.bat”，使用期间保持启动窗口打开。首次下载 CPU 依赖和 SoundFile 共约 151 MiB。
   已部署的 FFmpeg 或系统 PATH 中合格的 FFmpeg 和 FFprobe 可直接使用。否则优先下载约 34 MiB
   的 7z 包，不支持解压时自动使用约 109 MiB 的 ZIP 包。无需自行安装解压软件。
   请预留至少 3 GiB 空间，视频副本、波形缓存和导出另计。后续直接启动。
3. 打开录播，分析演唱片段，确认起止时间和歌名后批量导出。
   全文转写首次需要下载 SenseVoiceSmall（约 894 MiB）。
   候选转写和歌名识别另需 HTDemucs（约 80 MiB）。可取消下载，继续剪切。
   本地处理音视频。联网检索歌名时会发送转写短词。
4. 默认端口 8765 被占用时会自动选用空闲端口并记住它。用“查看状态.bat”查询地址。
   关闭网页后服务继续运行。关闭启动窗口会停止服务并中断任务。建议用“停止服务.bat”安全停止。
5. 停止服务后再运行“检查更新.bat”或“环境修复.bat”。前者从 GitHub 检查版本，
   后者从已校验的压缩包重新部署依赖并检查本地模型。请保留 work、models 和 packages。
   如果提示缺少 MSVCP140.dll，请安装微软 Visual C++ x64 运行库后重试。
   https://aka.ms/vs/17/release/vc_redist.x64.exe

离线部署
把 CPU 依赖、SoundFile 和一份 FFmpeg 原始包放进 packages 文件夹，无需解压。校验信息见 app/version.json。
Runtime-Python-CPU-v1.zip
https://github.com/yagumi0411/AutoMusicCut/releases/download/runtime-v1/Runtime-Python-CPU-v1.zip
soundfile-0.14.0-py2.py3-none-win_amd64.whl
https://pypi.org/project/soundfile/0.14.0/#files
FFmpeg 二选一。不确定电脑能否解压 7z 时请准备 ZIP。
ffmpeg-9.0.2-essentials_build.7z
https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.0.2-essentials_build.7z
ffmpeg-9.0.2-essentials_build.zip
https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.0.2-essentials_build.zip
可复制另一台同版本电脑的 models 文件夹，或将官方模型文件分别放在 packages/SenseVoiceSmall、
packages/Demucs。启动器不会改动系统 PATH 或全局 Python。

第三方组件
Python 3.10.11 许可见 runtime/python/LICENSE.txt。
FireRedVAD AED 原始模型来自 FireRedTeam，Apache-2.0，见 licenses/FireRedVAD.txt。
https://huggingface.co/FireRedTeam/FireRedVAD
Python 依赖版本及随附许可见 runtime/deps-*/requirements-portable.txt 和各包的 dist-info。
便携版仅提供本地推理。FireRedVAD 使用项目自有的 AED 归一化矩阵读取器。
FunASR 仅保留本地 SenseVoiceSmall 使用的离线 WAV 路径，修改记录见各文件头部。
SoundFile 由启动器从 PyPI 获取，许可与来源见 runtime/soundfile-*/ 下的 dist-info、_soundfile_data/COPYING 和 licensing/license_notes.md。
自动下载的 FFmpeg 来自 Gyan Windows 构建，随附许可见 runtime/ffmpeg-*/LICENSE。
SenseVoiceSmall 来自 FunAudioLLM，见 models/SenseVoiceSmall/MODEL_LICENSE.md。
HTDemucs 来自 Meta 的 Demucs 项目。
