<div align="center">

<img src="assets/icon.png" width="112" alt="tv_ffmpeg_converter 图标">

# tv_ffmpeg_converter

**一款基于 FFmpeg 的 Windows 视频转换工具：老电视兼容 × 小丸压制，双模式批量转换，编码器自动扫描、自由选择**

[![Platform](https://img.shields.io/badge/platform-Windows-blue)](#)
[![Python](https://img.shields.io/badge/python-3.8%2B-informational)](#)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-6.0%2B-green)](#)
[![GUI](https://img.shields.io/badge/GUI-CustomTkinter-orange)](#)

*界面预览（老电视兼容模式，编码器选为 NVIDIA NVENC · HEVC；码率默认保持原始码率、帧率默认保持原始帧率）*

![主界面](docs/screenshot-main.png)

</div>

---

## 这是什么

把下载到的任意视频（4K / 2K / 1080p …）转成目标格式。输出文件固定生成在**原视频的同一目录**（追加后缀），不需要额外配置输出路径。提供两套取向完全不同的模式：

| | 🖥 老电视兼容模式 | 🎞 小丸压制模式 |
|---|---|---|
| 目标 | **兼容性优先**：老电视、电视盒子、平板都能放 | **画质/体积优先**（参考小丸工具箱思路）：收藏、电脑、高清播放器 |
| 分辨率 | 任意输入 → 1920×1080，非 16:9 自动垫黑边，不拉伸变形 | 默认保持原分辨率，可选压到 1080p 信箱 |
| 视频码率 | 默认**保持原始码率**（自动探测源视频码率），也可关掉开关填固定码率（500–50000 kbps） | CRF 恒定质量，`自动` = x264 8bit（CRF 18 / medium），可任选已扫描到的编码器 |
| 帧率 | 默认**保持原始帧率**，可统一为 23.976 / 24 / 25 / 30 / 50 / 60 fps | 同左（两种模式共用） |
| 编码器选择 | 选定 ffmpeg 后自动扫描本机可用编码器，下拉框自选（硬件 / 软件都可），每个编码器带一句说明 | 同左（小丸模式还可选 x264 10bit / x265 10bit 等） |
| 音频 | 源是 AAC 立体声 → 原样复制；否则转 AAC 立体声（5.1 自动下混） | 默认原样复制（无损），可选压制 AAC |
| 字幕 | 自动挑简中轨**烧录**进画面（7 种预设样式，1px 描边等） | 默认**软字幕封装**进 MKV（能封装不烧录），也可选烧录 |
| 封装 | MP4 + faststart | MKV（保留章节、多轨道） |
| 输出命名 | `原名.1080p.老电视.mp4` | `原名.小丸压制.mkv` |

> 两套模式分开的原因：10bit、MKV 软字幕这些“收藏级”特性恰恰是老电视不兼容的——兼容性和画质体积不可兼得，所以拆成两个模式。
> 编码器的「自动」行为：没有手动选择时，老电视模式是“N 卡硬编优先，否则 x264”，小丸模式是 x264 8bit。

![命令与解释页](docs/screenshot-command.png)

## ✨ 主要功能

- **五区清晰布局**：顶部应用栏与环境状态 → 中央任务列表 → 转换参数（视频 / 字幕 / 音频 三页签）→ 转换控制 → 底部可折叠日志面板
- **编码器自动扫描 + 手动选择**：选定 ffmpeg 后逐个**试编探测**可用编码器（硬件编码必须实测通过才会列出，不信 `-encoders` 列表），下拉框自选；每个编码器下方实时显示一句解释（适用场景 / 兼容性 / 速度与体积取向）。当前版本内置识别：`h264_nvenc` / `hevc_nvenc` / `av1_nvenc` / `h264_qsv` / `hevc_qsv` / `av1_qsv` / `h264_amf` / `hevc_amf` / `av1_amf` / `h264_mf` / `libx264` / `libx264_10bit` / `libx265` / `libsvtav1`
- **码率默认保持原始**：老电视模式的码率默认勾选「保持原始码率」，转换时自动探测源视频码率（视频流码率 → 总码率减音频 → 按文件大小与时长估算，探测不到回退 6000 kbps 并在日志说明）。想指定固定码率时关掉开关，输入框即可编辑（500–50000 kbps）
- **帧率默认保持原始**：不做帧率转换；需要统一帧率时从下拉框选 23.976 / 24 / 25 / 30 / 50 / 60（23.976 按 `24000/1001` 处理），通过滤镜 `fps=` 重采样（丢帧 / 补帧），音频不变
- **转换 Demo**：位于「开始转换」旁边。从任务列表里随机取一个视频，截取**中间 10 秒**，按当前模式、编码器、码率 / CRF、字幕、音频、帧率设置试转一段，输出到原目录、文件名带 `.demo10s`（如 `原名.demo10s.1080p.老电视.mp4` / `原名.demo10s.小丸压制.mkv`）。用来快速验证编码器能不能跑、画质和字幕对不对；**不会改变任务列表中任何一行的状态**
- **任务列表**：显示文件名 / 格式 / 大小 / 分辨率 / 时长（由 ffprobe 真实探测，拿不到的不造假）、行内进度条、状态文字与颜色；单击选中、`Ctrl` 加减选、`Shift` 连选、批量移除（或行尾 × 单条移除）、拖放批量导入、失败原因直接显示在任务行上并支持「重试失败」
- **转换控制**：开始 / 转换 Demo / 重试失败 / 取消；开始按钮突出显示且无任务时禁用；实时总进度、当前文件、已用时间 / 预计剩余 / 速度 / fps；一键取消（等待 ffmpeg 进程实际退出并清理半成品）
- **输出规则**：固定输出到原视频同目录并追加后缀，界面不再提供输出目录 / 覆盖 / 后缀配置（命令行仍保留 `--out-dir` 等参数供脚本使用）；输出文件已存在时默认跳过并记录日志
- **FFmpeg 自动检测**：按 PATH 与常见安装位置查找；右上角环境按钮显示「FFmpeg 就绪 / 未找到」，点开才展开路径配置（浏览 / 重新检测 / 直接填路径），异常时给出明确红字提示
- **日志面板**：「运行日志」与「命令预览与解释」两个标签；运行日志彩色分级、错误突出；命令预览实时展示将要执行的完整命令与逐参数说明；支持复制、清空、折叠、拖拽调整高度、独立滚动
- **字幕**：简体中文轨自动识别（简体 > 中文 > 其他文本轨），7 种内置样式；位图字幕（PGS）在软字幕模式下可原样封装
- **界面细节**：浅灰底白面板、克制蓝色主色、统一控件高度与圆角、纯文字无多余装饰图标、数字参数实时校验（错误框 + 提示）、程序图标 / 头图随项目自带（缺失时自动降级）、快捷键

*关闭「保持原始码率」填固定码率 3000、帧率选 25 时的样子：*

![自定义码率与帧率](docs/screenshot-bitrate-fps.png)

![小丸压制模式参数](docs/screenshot-maruko.png)

## 🖥 环境要求

| 依赖 | 说明 |
|---|---|
| Windows 10/11 | 开发与测试平台 |
| [Python](https://www.python.org/) 3.8+ | 界面用；需安装 `customtkinter`（必需）与 `tkinterdnd2`（拖拽，可选） |
| [FFmpeg / FFprobe](https://www.gyan.dev/ffmpeg/builds/) 6.0+ | 建议全功能 GPL 构建（需含 libx264 / libx265；硬编需含 h264_nvenc 等） |
| NVIDIA / Intel / AMD 显卡驱动（可选） | 没有也能用，自动回退 CPU 软编；硬编编码器不可用时会自动从下拉框中隐藏 |

## 🚀 快速开始

```bat
git clone https://github.com/xyblue135/tv_ffmpeg_converter.git
cd tv_ffmpeg_converter
python -m pip install customtkinter tkinterdnd2
```

然后双击 **`启动转换器.bat`**（或 `python gui.py`）。

1. 启动后自动检测 FFmpeg；想手动指定就点右上角的「FFmpeg 就绪 / FFmpeg 未找到」展开环境设置，填 ffmpeg.exe 所在目录（需同时含 ffprobe.exe）→ 回车或「重新检测」
2. 拖入（或点「添加文件 / 添加文件夹」）视频文件
3. 顶部切换 老电视兼容 / 小丸压制 → 在「转换参数」里按需改编码器、码率（默认保持原始）/ 帧率（默认保持原始）/ CRF、字幕、音频 → 可先点 **转换 Demo** 试转中间 10 秒看效果 → **开始转换**
4. 完成后到原视频同目录找输出文件（`原名.1080p.老电视.mp4` / `原名.小丸压制.mkv`；Demo 为 `原名.demo10s.…`）

### 命令行批量（不打开界面）

```bat
rem 老电视兼容模式：默认保持原始码率、保持原始帧率
python converter.py "D:\剧集目录" --mode "老电视兼容模式"

rem 老电视兼容模式：改固定码率 6000k、统一 25 帧
python converter.py "D:\剧集目录" --mode "老电视兼容模式" --bitrate 6000 --fps 25

rem 小丸压制模式：x265 CRF20，软字幕，音频复制
python converter.py "D:\剧集目录" --mode "小丸压制模式" --enc x265 --crf 20 --speed slow

rem 指定编码器与输出目录（编码器 id 即界面下拉里的名字，如 h264_nvenc / libx265 / libsvtav1）
python converter.py "D:\剧集目录" --video-encoder libsvtav1 --crf 24 --out-dir "D:\转码输出"
```

常用 CLI 参数：`--bitrate 0` 表示保持原始码率（默认，也可写固定 kbps）、`--fps ""` 保持原始帧率或写 `25` / `24000/1001`、`--enc`（x264/x26410/x265）、`--video-encoder`、`--crf`、`--speed`、`--sub-mode`、`--mk-audio`、`--limit-1080p`、`--out-dir`、`--suffix`、`--overwrite`。

## ⚙️ 工作原理（以老电视兼容模式为例）

程序按三步执行，每一步都可在界面「命令预览与解释」页看到实时生成的完整命令：

1. **探测轨道** — `ffprobe -show_streams -show_format -of json`，自动选择简中字幕轨与音轨；码率保持原始时还会从流信息 / 文件大小与时长估算源视频码率
2. **提取字幕** — 内嵌字幕转纯文本 SRT，按所选样式重排为 `PlayRes=1920×1080` 的 ASS（样式数值即屏幕真实像素）
3. **主转码** —

```bat
ffmpeg -y -i "输入文件" -map 0:V:0 -map 0:<音轨号> -sn -dn ^
  -vf "scale=trunc(iw*max(sar,1)/2)*2:trunc(ih/2)*2,setsar=1,scale=1920:1080:force_original_aspect_ratio=decrease:flags=lanczos,scale=trunc(iw/2)*2:trunc(ih/2)*2,pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black,subtitles=subs.ass,format=yuv420p" ^
  -c:a copy -map_metadata 0 -movflags +faststart ^
  -c:v h264_nvenc -preset p5 -rc vbr -b:v 6000k -maxrate 9000k -bufsize 12000k ^
  -profile:v high -level 4.1 "输出.1080p.老电视.mp4"
```

上图以固定码率 6000k 为例；默认「保持原始码率」时 `-b:v` 填入探测到的源码率（`-maxrate` / `-bufsize` 按 1.5× / 2× 计算），命令预览中以 `<原码率>k` 占位说明。帧率保持原始时滤镜链里没有 `fps=`；选了目标帧率则追加 `fps=<值>`。

滤镜链逐段作用：非方形像素归一（防变形）→ 等比缩放进 1080p → 宽高取偶 → 居中垫黑边 → 烧录字幕 →（可选统一帧率）→ 统一像素格式。
不同编码器只是 `-c:v` 及其质量/码率参数不同（例如 NVENC 用 `-rc vbr -cq`，QSV 用 `-global_quality`，AMF 用 `-rc cqp -qp_i/-qp_p`，x264/x265 用 `-crf`，SVTAV1 用 `-crf` + `-preset`），由 `converter.py` 里的 `EncoderSpec` 表统一描述；小丸模式的等价命令与参数解释同理，见 `converter.py` 中的 `preview_plan()`。

**转换 Demo 的实现**：用 `demo_window()` 取视频正中间 10 秒（不足 10 秒则取全长），老电视模式直接以 `-ss <起点> -t <时长>` 转 MP4；小丸模式（MKV）先做最多 2 秒的输入预卷快速定位、再在输出端用 `-ss`/`-t` 精确裁剪，软字幕会把字幕轨同步前移并裁剪到片段范围后重新封装，保证 Demo 的时长与字幕时间轴都准确。

## ⌨️ 快捷键

| 快捷键 | 功能 |
|---|---|
| `Ctrl + O` | 添加文件 |
| `Ctrl + 1` / `Ctrl + 2` | 切换 老电视兼容 / 小丸压制 模式 |
| `Ctrl + Enter` | 开始转换 |
| `Esc` | 取消当前转换 |
| `Delete` | 移除选中的任务 |

## ❓ 常见问题

- **提示找不到 ffmpeg？** 点右上角「FFmpeg 未找到」展开环境设置，填写 ffmpeg.exe 所在目录（ffmpeg 与 ffprobe 必须同目录），或将其加入 PATH。也可以直接粘贴 ffmpeg.exe 的完整路径，会自动取所在目录
- **「保持原始码率」是怎么算的？** 优先读取视频流自带的码率；没有就读总码率并扣除音频码率；再不行按文件大小与时长估算。探测不到时回退 6000 kbps 并在日志和状态里说明。想要更小的体积，就关掉开关填一个固定码率（如 3000）
- **帧率保持原始是什么意思？** 不做任何帧变速，画面时间轴与源一致。只有选了具体数值（23.976 / 24 / 25 / 30 / 50 / 60）才会统一帧率
- **转换 Demo 会改动任务列表吗？** 不会。Demo 只是随机挑一个任务的文件试转中间 10 秒，任务行的状态、进度都保持原样；Demo 输出单独命名为 `原名.demo10s.…`，和正式输出互不干扰（重复点 Demo 会覆盖上一次的 Demo 文件）
- **输出文件在哪里？** 固定在原视频同一目录，老电视为 `原名.1080p.老电视.mp4`，小丸为 `原名.小丸压制.mkv`
- **下拉框里没有某个硬件编码器？** 硬件编码器需要同时满足「ffmpeg 带该编码器 + 本机有对应硬件与驱动」，并且必须实测试编通过才会列出。没有 NVIDIA 卡就不会出现 `*_nvenc`，没有 Intel 核显就没有 `*_qsv`，没有 AMD 卡就没有 `*_amf`；`h264_mf` 走 Windows 自带 Media Foundation，可用性因机器而异
- **这么多编码器怎么选？** 每个编码器下方都有一句说明。粗略建议：老电视 / 盒子求稳选 `自动`（N 卡硬编或 x264）或 `x264 8bit`；想更小体积且播放器支持 HEVC 选 `hevc_nvenc` / `x265 10bit`；追求新压缩率选 AV1（需要播放端支持）
- **HDR 片源转出来颜色发灰？** 当前版本未做 HDR→SDR 色调映射，只转格式；日志中会提示。计划支持
- **小丸模式输出的 MKV 老电视放不了？** 正常——10bit、软字幕本来就是收藏级特性，给老电视请用「老电视兼容模式」
- **拖拽不生效？** 确认安装了 `tkinterdnd2`；未安装时程序照常运行，只是没有拖拽（空状态提示会如实说明）
- **字幕轨是 PGS 位图？** 老电视模式无法烧录位图字幕，会跳过并在日志提示；小丸模式软字幕封装不受影响
- **输出文件已存在？** 默认跳过并记录日志；想重转请删除旧输出，或命令行加 `--overwrite`
- **转换失败 / 想重跑失败项？** 失败原因会显示在任务行上；点「重试失败」只重跑失败和已取消的任务

## 🗂 项目结构

```
tv_ffmpeg_converter/
├── converter.py        # 核心转换逻辑（轨道探测、字幕提取、SRT→ASS、滤镜链、编码器注册表与扫描、命令生成、Demo 片段），不依赖界面
├── gui.py              # CustomTkinter 界面（五区布局；主题令牌集中在 THEME / SP / 控件规格）
├── 启动转换器.bat       # 双击启动
├── assets/             # 程序图标：icon.ico（窗口/任务栏）、icon.png（README）、icon-96.png（界面头图）
└── docs/               # 界面截图（screenshot-main / command / bitrate-fps / maruko / min）
```

## 🛠 二次开发提示

- 界面与业务完全解耦：对 ffmpeg 的全部“接口”就是几条命令行，见 `convert_file()` / `preview_plan()`；界面不生成任何 ffmpeg 命令
- 新增编码器：在 `converter.py` 的 `ENCODERS` / `ENCODER_ORDER` 里加一条 `EncoderSpec`（含 `desc` 说明、质量参数规则），扫描、下拉框、说明标签、命令预览与参数拼装自动生效
- 帧率选项在 `gui.py` 的 `FPS_CHOICES` 与 `fps_value()`；字幕样式加在 `SUB_STYLES` / `ConvertOptions`，界面与命令预览自动跟随
- **移植 Java**：核心就是 ffprobe JSON 解析 + 命令拼装 + 进度行解析（`out_time_us` / `speed=`），README 与 `preview_plan()` 即接口文档；注意旧版 ffmpeg 的 `out_time_ms` 单位是微秒
- 运行期用户配置保存在 `~/.tv_converter_gui.json`（含所选编码器、模式、码率 / 保持原始、帧率、字幕与音频设置）

## 📄 许可证

暂未设置开源许可证（保留所有权利）。个人使用、学习不受限；如需引用或分发代码，请先开 Issue 联系。

---

<div align="center">用 FFmpeg 命令行攒出来的小工具，欢迎 Issue 与 Star ⭐</div>
