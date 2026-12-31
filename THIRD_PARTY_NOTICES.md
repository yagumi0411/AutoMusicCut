# AutoMusicCut 第三方组件说明

项目自身代码采用 MIT 许可证。第三方代码、模型和媒体工具各自保留原始许可证。以下路径均相对于便携版根目录。

## 便携运行环境

- [CPython 3.10.11](https://www.python.org/downloads/release/python-31011/) 使用 Windows x64 嵌入式发行包，许可见 `runtime/python/LICENSE.txt`。
- 独立 CPU 包中的 `requirements-portable.txt` 列出随包提供的 Python 组件和版本。解压后可在 `runtime/deps-*/` 下查阅各组件的 `.dist-info` 许可文件。PyTorch 的 LICENSE 和 NOTICE、NumPy 与 SciPy 的附加库条款也在这些目录中。
- [ANTLR Python Runtime 4.9.3](https://github.com/antlr/antlr4/blob/4.9.3/LICENSE.txt) 和 [SentencePiece 0.2.2](https://github.com/google/sentencepiece/blob/v0.2.2/LICENSE) 的许可文本已补入相应的 `.dist-info/licenses/LICENSE`。
- [certifi](https://pypi.org/project/certifi/2026.7.22/) 和 [tqdm](https://pypi.org/project/tqdm/4.70.1/) 的 Python 源码随包提供。分别查阅对应目录中的 LICENSE 和 LICENCE。

## 本地 AI 推理

- [FireRedVAD](https://github.com/FireRedTeam/FireRedVAD) 及 [AED 权重](https://huggingface.co/FireRedTeam/FireRedVAD) 由 FireRedTeam 发布，采用 Apache-2.0。权重保持原样，许可见 `licenses/FireRedVAD.txt`。运行包裁剪了 VAD 入口，改由 AutoMusicCut 读取随包 AED 归一化矩阵。
- [FunASR](https://github.com/modelscope/FunASR) 使用 MIT 许可。运行包保留 SenseVoiceSmall 离线推理所需模块，裁剪了通用归档读取、额外重采样与其他前端。修改过的上游文件在文件头标注了修改内容。
- [SenseVoiceSmall](https://modelscope.cn/models/iic/SenseVoiceSmall) 由 FunAudioLLM 发布。首次转写时下载原始模型，模型条款见 `models/SenseVoiceSmall/MODEL_LICENSE.md`。
- [Demucs](https://github.com/adefossez/demucs) 代码使用 MIT 许可，保留版权声明。运行包只提供本地人声分离所需模块。HTDemucs 检查点 `955717e8-8726e21a.th` 在使用时从 Meta 下载。

## 音频读写

- [SoundFile 0.14.0](https://github.com/bastibe/python-soundfile/tree/0.14.0) 由启动器从 [PyPI](https://pypi.org/project/soundfile/0.14.0/#files) 下载完整的 Windows x64 wheel，保留上游版权、许可与 RECORD。Python 封装采用 BSD 三条款许可。Windows 二进制来自该版本的 [libsndfile-binaries 子模块](https://github.com/bastibe/libsndfile-binaries/tree/a3e6f9769d0c7e91d2d036cf0fdbe5b4bbf18b87)。
- [libsndfile 1.2.2](https://github.com/libsndfile/libsndfile/releases/tag/1.2.2) 的动态库位于 `runtime/soundfile-*/_soundfile_data/libsndfile_x64.dll`。LGPL 文本见同目录 COPYING，附属编码库的版权和来源见 `runtime/soundfile-*/licensing/license_notes.md`。可使用接口兼容的构建替换此 DLL。运行环境修复会从原始包还原文件，请先备份本地更改。
- FFmpeg 与 FFprobe 由启动器从 [Gyan Windows 构建站](https://www.gyan.dev/ffmpeg/builds/) 单独下载。构建随附许可位于 `runtime/ffmpeg-*/LICENSE`。
