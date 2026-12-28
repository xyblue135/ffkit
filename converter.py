# -*- coding: utf-8 -*-
"""
ffkit —— 核心转换逻辑(基于 FFmpeg,与界面解耦,便于日后移植到 Java)

流水线(即 GUI 里"老电视兼容模式"):
  1. 任意输入分辨率/比例 -> 归一方形像素 -> 等比缩进 1920x1080 -> 居中垫黑边(信箱/邮筒)
  2. 烧录字幕: 优先"简体中文"文本字幕轨 -> 提取为 SRT -> 按所选样式生成
     PlayRes=1920x1080 的 ASS(样式值即真实像素) -> libass 烧录
  3. 视频: H.264 High@4.1, 优先 NVIDIA 硬编(h264_nvenc),不可用自动回退 libx264
  4. 音频: 源自带 AAC 立体声则直接复制,否则转码为 AAC 192k 立体声(5.1 自动下混)
  5. 封装: MP4 + faststart(老电视友好)

命令行可独立使用:
  python converter.py 视频文件... [--style 样式名] [--bitrate 6000] [--no-sub] ...
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

# GUI(pythonw)下调用 ffmpeg/ffprobe 等控制台程序时不弹黑框
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

VIDEO_EXTS = {".mkv", ".mp4", ".ts", ".m2ts", ".avi", ".wmv", ".flv", ".mov", ".webm", ".mpg", ".mpeg"}

TEXT_SUB_CODECS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}
BITMAP_SUB_CODECS = {"hdmv_pgs_subtitle", "dvb_subtitle", "dvd_subtitle"}

TARGET_W, TARGET_H = 1920, 1080

# ---------------------------------------------------------------------------
# 字幕样式(PlayRes=1920x1080,字段值即屏幕像素)
# 全部由预览确认过的效果换算而来(288 空间 × 3.75),默认项与 P1a_1px细描边 完全一致
# ---------------------------------------------------------------------------

@dataclass
class SubStyle:
    key: str
    font: str = "Microsoft YaHei"
    size: int = 67
    primary: str = "&H00FFFFFF"        # 字体颜色 (ASS 为 &HAABBGGRR)
    outline_color: str = "&H00000000"  # 描边颜色;BorderStyle=3 时同时是衬底条颜色
    back: str = "&H96000000"           # 阴影颜色(柔和阴影样式用)
    bold: int = 0
    border_style: int = 1              # 1=描边 3=衬底条
    outline: float = 1.0               # 1.0 即 1 像素
    shadow: float = 0
    blur: float = 0                    # 边缘高斯模糊(柔和阴影样式用)
    margin_v: int = 131                # 距底部像素

    def ass_style_line(self) -> str:
        return (
            "Style: Sub,{font},{size},{primary},&H000000FF,{outline_color},{back},"
            "{bold},0,0,0,100,100,0,0,{border_style},{outline},{shadow},2,60,60,{margin_v},1,{blur}"
        ).format(
            font=self.font, size=self.size, primary=self.primary,
            outline_color=self.outline_color, back=self.back, bold=self.bold,
            border_style=self.border_style, outline=_fmt_num(self.outline),
            shadow=_fmt_num(self.shadow), margin_v=self.margin_v, blur=_fmt_num(self.blur),
        )


def _fmt_num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else ("%.2f" % v).rstrip("0").rstrip(".")


SUB_STYLES: Dict[str, SubStyle] = {s.key: s for s in [
    SubStyle("白字细描边 1px(推荐)"),
    SubStyle("白字粗描边(≈7px)", outline=7.5),
    SubStyle("大字加粗(老人友好)", size=86, bold=1, outline=9, shadow=4, margin_v=105),
    SubStyle("明黄字(老碟片风)", size=71, primary="&H0000FFFF", bold=1, outline=7.5),
    SubStyle("白字黑底条(流媒体风)", border_style=3, outline_color="&H66000000", outline=19),
    SubStyle("细描边柔和阴影", outline=4.5, shadow=7, blur=7.5),
    SubStyle("楷体(国产剧风)", font="KaiTi", size=75, outline=7.5, margin_v=120),
]}
DEFAULT_STYLE_KEY = "白字细描边 1px(推荐)"

# ---------------------------------------------------------------------------
# 两种模式
# ---------------------------------------------------------------------------

MODE_TV = "老电视兼容模式"      # ffmpeg 转码:1080p 信箱黑边 + 硬字幕 + MP4,兼容性优先
MODE_PRESS = "压制模式"     # x264/x265 CRF 恒定质量压制 + MKV 软字幕,画质/体积优先
MODE_MARUKO = MODE_PRESS     # 旧名兼容(值相同)

SPEED_PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast",
                 "medium", "slow", "slower", "veryslow", "placebo"]


def _capability(ffmpeg: str, test_args: List[str]) -> bool:
    """试编一小段,探测当前 ffmpeg 是否支持某个编码特性(结果缓存)。"""
    try:
        r = subprocess.run(
            [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=256x256:d=0.2", "-pix_fmt", "yuv420p"]
            + test_args + ["-f", "null", "-"],
            capture_output=True, timeout=120, creationflags=_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False


_CAP_CACHE: Dict[str, bool] = {}


def x264_10bit_ok(ffmpeg: str) -> bool:
    key = "x26410@" + os.path.abspath(ffmpeg)
    if key not in _CAP_CACHE:
        _CAP_CACHE[key] = _capability(ffmpeg, ["-c:v", "libx264", "-pix_fmt", "yuv420p10le"])
    return _CAP_CACHE[key]


# ---------------------------------------------------------------------------
# ffmpeg / ffprobe
# ---------------------------------------------------------------------------

def default_tool_paths() -> Tuple[str, str]:
    """定位 ffmpeg/ffprobe:PATH -> 常见安装位置(含多版本目录自动扫描)。"""
    ffmpeg = shutil.which("ffmpeg") or ""
    ffprobe = shutil.which("ffprobe") or ""
    if ffmpeg and ffprobe:
        return ffmpeg, ffprobe
    candidates = [
        r"C:\ffmpeg\bin",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "ffmpeg", "bin"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links"),
        r"C:\ProgramData\chocolatey\bin",
    ]
    # 多版本父目录(如 D:\4environment\ffmpeg-new\ffmpeg-7.1-full_build\bin):按名称倒序取第一个有效的
    for root in (r"D:\4environment\ffmpeg-new", r"D:\4environment\ffmpeg"):
        if os.path.isdir(root):
            try:
                subs = sorted((s for s in os.listdir(root) if os.path.isdir(os.path.join(root, s))), reverse=True)
            except OSError:
                subs = []
            for sub in subs:
                candidates.append(os.path.join(root, sub, "bin"))
                candidates.append(os.path.join(root, sub))
    for d in candidates:
        f1, f2 = os.path.join(d, "ffmpeg.exe"), os.path.join(d, "ffprobe.exe")
        if os.path.isfile(f1) and os.path.isfile(f2):
            return f1, f2
    return ffmpeg, ffprobe


def probe_streams(ffprobe: str, path: str) -> dict:
    cmd = [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", path]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                         creationflags=_NO_WINDOW)
    if out.returncode != 0:
        raise RuntimeError("ffprobe 失败: %s" % out.stderr.strip()[:400])
    return json.loads(out.stdout)


def detect_nvenc(ffmpeg: str) -> bool:
    """真正试编一帧,确认 NVENC 可用(仅列出但无 GPU 时会失败)。"""
    try:
        r = subprocess.run(
            [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=black:s=320x240:d=0.2",
             "-c:v", "h264_nvenc", "-f", "null", "-"],
            capture_output=True, timeout=60, creationflags=_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 轨道选择
# ---------------------------------------------------------------------------

def _tags(stream: dict) -> dict:
    return stream.get("tags") or {}


def pick_audio_track(streams: List[dict]) -> Tuple[Optional[int], str]:
    """优先 AAC 立体声直接复制;否则取第一条音轨转码为 AAC 立体声。"""
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not audios:
        return None, "no_audio"
    for s in audios:
        if s.get("codec_name") == "aac" and int(s.get("channels", 0) or 0) <= 2:
            return s["index"], "copy"
    return audios[0]["index"], "encode"


def pick_subtitle_track(streams: List[dict], allow_bitmap: bool = False) -> Tuple[Optional[int], str]:
    """简体中文优先,其次中文,再次任意文本字幕轨。返回 (绝对轨号, 说明)。

    allow_bitmap=True(软字幕封装场景)时位图字幕(PGS 等)也可选用,原样复制。
    """
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    if not subs:
        return None, "未找到字幕轨"

    def score(s: dict) -> int:
        lang = (_tags(s).get("language") or "").lower()
        title = _tags(s).get("title") or ""
        sc = 0
        if lang in ("chi", "zho", "zh"):
            sc += 4
        if "简" in title:
            sc += 4
        if "中" in title and "繁" not in title:
            sc += 1
        if "繁" in title:
            sc += 1
        if s.get("codec_name") in TEXT_SUB_CODECS:
            sc += 2
        return sc

    best = sorted(subs, key=score, reverse=True)[0]
    title = _tags(best).get("title") or best.get("codec_name", "")
    if best.get("codec_name") in BITMAP_SUB_CODECS:
        if allow_bitmap:
            return best["index"], "选用字幕轨 #%s %s(位图,原样封装)" % (best["index"], title)
        return None, "字幕轨是位图格式(%s),无法烧录成文字" % title
    if best.get("codec_name") not in TEXT_SUB_CODECS:
        return None, "字幕轨格式不支持(%s)" % best.get("codec_name")
    return best["index"], "选用字幕轨 #%s %s" % (best["index"], title)


def extract_srt(ffmpeg: str, src: str, sub_index: int, tmp_dir: str, log: Callable[[str], None]) -> Optional[str]:
    """把内嵌文本字幕轨转为 SRT(仅封包级操作,很快)。"""
    srt_path = os.path.join(tmp_dir, "subs.srt")
    cmd = [ffmpeg, "-y", "-v", "error", "-i", src, "-map", "0:%d" % sub_index, "-c:s", "srt", srt_path]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
                       creationflags=_NO_WINDOW)
    if r.returncode != 0 or not os.path.isfile(srt_path):
        log("  字幕提取失败:%s" % (r.stderr or "").strip()[:200])
        return None
    return srt_path


# ---------------------------------------------------------------------------
# SRT -> ASS(按所选样式,PlayRes=1920x1080)
# ---------------------------------------------------------------------------

_TS_RE = re.compile(r"(\d+):(\d{1,2}):(\d{1,2})[,.](\d{1,3})")
_TAG_RE = re.compile(r"\{[^}]*\}")
_HTML_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_ENTITIES = [("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'"), ("&nbsp;", " ")]


def _ts_to_ass(m: "re.Match[str]") -> str:
    h, mi, s, ms = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    cs = (h * 3600 + mi * 60 + s) * 100 + (ms // 10)
    return "%d:%02d:%02d.%02d" % (cs // 360000, (cs // 6000) % 60, (cs // 100) % 60, cs % 100)


def _clean_line(t: str) -> str:
    t = _TAG_RE.sub("", t)
    t = _HTML_RE.sub("", t)
    for a, b in _ENTITIES:
        t = t.replace(a, b)
    return t.strip()


def parse_srt(text: str) -> List[Tuple[str, str, str]]:
    events = []
    for block in re.split(r"\r?\n\r?\n+", text.strip()):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        ts_i = 0
        if "-->" not in lines[0] and len(lines) > 1 and "-->" in lines[1]:
            ts_i = 1
        if "-->" not in lines[ts_i]:
            continue
        seg = lines[ts_i].split("-->")
        if len(seg) != 2:
            continue
        m1, m2 = _TS_RE.search(seg[0]), _TS_RE.search(seg[1])
        if not m1 or not m2:
            continue
        body = [_clean_line(ln) for ln in lines[ts_i + 1:]]
        body = [ln for ln in body if ln]
        if not body:
            continue
        events.append((_ts_to_ass(m1), _ts_to_ass(m2), "\\N".join(body)))
    return events


def _ass_to_cs(t: str) -> int:
    """ASS 时间 "h:mm:ss.cc" -> 厘秒。"""
    h, m, rest = t.split(":")
    s, cs = rest.split(".")
    return (int(h) * 3600 + int(m) * 60 + int(s)) * 100 + int(cs)


def _cs_to_ass(cs: int) -> str:
    cs = max(0, int(cs))
    return "%d:%02d:%02d.%02d" % (cs // 360000, (cs // 6000) % 60, (cs // 100) % 60, cs % 100)


def srt_to_ass(srt_path: str, ass_path: str, style: SubStyle,
               offset_sec: float = 0.0, max_sec: Optional[float] = None) -> int:
    """SRT -> ASS。offset_sec/max_sec 用于 Demo 片段:把字幕时间整体前移并裁到片段时长内。"""
    with open(srt_path, "r", encoding="utf-8-sig", errors="replace") as f:
        text = f.read()
    events = parse_srt(text)
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: %d\n"
        "PlayResY: %d\n"
        "ScaledBorderAndShadow: yes\n"
        "WrapStyle: 0\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding, Blur\n"
        "%s\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    ) % (TARGET_W, TARGET_H, style.ass_style_line())
    off = int(round(offset_sec * 100))
    lim = int(round(max_sec * 100)) if max_sec else None
    written = 0
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(header)
        for start, end, body in events:
            s = _ass_to_cs(start) - off
            e = _ass_to_cs(end) - off
            if e <= 0:
                continue
            if lim is not None:
                if s >= lim:
                    continue
                if e > lim:
                    e = lim
            if s < 0:
                s = 0
            if e <= s:
                continue
            f.write("Dialogue: 0,%s,%s,Sub,,0,0,0,,%s\n" % (_cs_to_ass(s), _cs_to_ass(e), body))
            written += 1
    return written


def _cs_to_srt(cs: int) -> str:
    cs = max(0, int(cs))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return "%02d:%02d:%02d,%03d" % (h, m, s, c * 10)


def shift_srt(srt_path: str, out_path: str, offset_sec: float = 0.0,
              max_sec: Optional[float] = None) -> int:
    """把 SRT 时间整体前移 offset_sec 并裁到 max_sec 内(Demo 片段的软字幕用),写出新文件。"""
    with open(srt_path, "r", encoding="utf-8-sig", errors="replace") as f:
        text = f.read()
    events = parse_srt(text)
    off = int(round(offset_sec * 100))
    lim = int(round(max_sec * 100)) if max_sec else None
    lines: List[str] = []
    n = 0
    for start, end, body in events:
        s = _ass_to_cs(start) - off
        e = _ass_to_cs(end) - off
        if e <= 0:
            continue
        if lim is not None:
            if s >= lim:
                continue
            if e > lim:
                e = lim
        if s < 0:
            s = 0
        if e <= s:
            continue
        n += 1
        lines.append("%d\n%s --> %s\n%s\n" % (n, _cs_to_srt(s), _cs_to_srt(e), body.replace("\\N", "\n")))
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return n


# ---------------------------------------------------------------------------
# 滤镜链与编码参数
# ---------------------------------------------------------------------------

def build_video_filter(ass_name: Optional[str], fps: str = "") -> str:
    """任意输入 -> 1920x1080 信箱黑边 -> (可选帧率) -> 烧字幕 -> yuv420p

    ass_name 用相对文件名(如 "subs.ass"),配合 ffmpeg 的 cwd=临时目录,
    避开 Windows 绝对路径在滤镜里的冒号转义问题(libass 加载失败时会静默不出字)。
    fps 为空 = 保持原始帧率;否则按给定帧率(fps=25 / fps=24000/1001)重采样。
    """
    chain = (
        "scale=trunc(iw*max(sar\\,1)/2)*2:trunc(ih/2)*2,setsar=1,"
        "scale=%d:%d:force_original_aspect_ratio=decrease:flags=lanczos,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2,"
        "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black"
    ) % (TARGET_W, TARGET_H, TARGET_W, TARGET_H)
    if fps:
        chain += ",fps=%s" % fps
    if ass_name:
        chain += ",subtitles=%s" % ass_name
    chain += ",format=yuv420p"
    return chain


# ---------------------------------------------------------------------------
# 视频编码器注册表(界面「扫描可用编码器」与两种模式共用)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EncoderSpec:
    """一个可选视频编码器的元数据 + 适配不同编码模式的参数规则。"""
    id: str                  # 界面/设置里保存的 id
    name: str                # ffmpeg 的 -c:v 名称
    label: str               # 界面显示名
    codec: str               # H.264 / HEVC / AV1
    vendor: str              # NVIDIA / Intel / AMD / Windows / 软件
    hw: bool                 # 是否硬件编码
    desc: str                # 一句话解释(界面下方说明)
    log_name: str = ""       # 日志/命令预览里的名字
    qname: str = ""          # 压制(恒定质量)模式里的名字,空则用 label
    quality_pix: str = "yuv420p"      # 压制模式的像素格式
    probe_args: Tuple[str, ...] = ()  # 试编探测时附加参数
    tv_ok: bool = True       # 能否用于老电视兼容模式(码率模式)


ENCODER_ORDER: List[str] = [
    "h264_nvenc", "hevc_nvenc", "av1_nvenc",
    "h264_qsv", "hevc_qsv", "av1_qsv",
    "h264_amf", "hevc_amf", "av1_amf",
    "h264_mf",
    "libx264", "libx264_10bit", "libx265", "libsvtav1",
]

ENCODERS: Dict[str, EncoderSpec] = {s.id: s for s in [
    EncoderSpec("h264_nvenc", "h264_nvenc", "NVIDIA NVENC · H.264", "H.264", "NVIDIA", True,
                "N 卡专用硬件编码:速度极快、几乎不占 CPU;同码率画质略逊于 x264;H.264 兼容性最好,老电视可硬解。",
                log_name="NVIDIA 硬编 (h264_nvenc)"),
    EncoderSpec("hevc_nvenc", "hevc_nvenc", "NVIDIA NVENC · HEVC", "HEVC", "NVIDIA", True,
                "N 卡硬件 HEVC(H.265):同画质体积比 H.264 小约 30%;需要播放设备支持 HEVC(较老的电视/盒子不行)。",
                log_name="NVIDIA 硬编 (hevc_nvenc)"),
    EncoderSpec("av1_nvenc", "av1_nvenc", "NVIDIA NVENC · AV1", "AV1", "NVIDIA", True,
                "RTX 40 系起的 AV1 硬件编码:压缩率最高、同画质体积最小;仅新款播放设备/浏览器能解码。",
                log_name="NVIDIA 硬编 (av1_nvenc)"),
    EncoderSpec("h264_qsv", "h264_qsv", "Intel QSV · H.264", "H.264", "Intel", True,
                "Intel 核显 Quick Sync 硬件编码:有核显就能用,速度快、CPU 占用低;画质中规中矩。",
                log_name="Intel 硬编 (h264_qsv)"),
    EncoderSpec("hevc_qsv", "hevc_qsv", "Intel QSV · HEVC", "HEVC", "Intel", True,
                "Intel 核显硬件 HEVC 编码:体积更小,需要播放端支持 HEVC(通常 7 代酷睿以上核显才有)。",
                log_name="Intel 硬编 (hevc_qsv)"),
    EncoderSpec("av1_qsv", "av1_qsv", "Intel QSV · AV1", "AV1", "Intel", True,
                "Intel 核显(11 代以上 / Arc 独显)AV1 硬件编码:压缩率最高,仅新设备可解码。",
                log_name="Intel 硬编 (av1_qsv)"),
    EncoderSpec("h264_amf", "h264_amf", "AMD AMF · H.264", "H.264", "AMD", True,
                "AMD 显卡硬件编码(需安装完整显卡驱动):速度快、CPU 占用低;画质中等。",
                log_name="AMD 硬编 (h264_amf)"),
    EncoderSpec("hevc_amf", "hevc_amf", "AMD AMF · HEVC", "HEVC", "AMD", True,
                "AMD 显卡硬件 HEVC 编码:体积更小,需要播放端支持 HEVC。",
                log_name="AMD 硬编 (hevc_amf)"),
    EncoderSpec("av1_amf", "av1_amf", "AMD AMF · AV1", "AV1", "AMD", True,
                "AMD RX 7000 系起的 AV1 硬件编码:压缩率最高,仅新设备可解码。",
                log_name="AMD 硬编 (av1_amf)"),
    EncoderSpec("h264_mf", "h264_mf", "Windows 媒体基金会 · H.264", "H.264", "Windows", True,
                "Windows 自带 Media Foundation 编码:走系统/显卡驱动,可用性因机器而异;参数与画质最简陋,一般只作兜底。",
                log_name="Windows MF 编码 (h264_mf)"),
    EncoderSpec("libx264", "libx264", "x264 8bit(软件)", "H.264", "软件", False,
                "经典软件编码:画质与兼容性的标杆,所有设备都能播;速度取决于 CPU 核心数,恒定质量(CRF)模式。",
                log_name="软件编码 (libx264)", qname="x264 8bit"),
    EncoderSpec("libx264_10bit", "libx264", "x264 10bit(软件)", "H.264", "软件", False,
                "10bit 高位深 x264:渐变更平滑、暗部色带更少;多数老电视与盒子解不了 10bit,只适合电脑/新盒子播放。",
                log_name="软件编码 (libx264 10bit)", qname="x264 10bit",
                quality_pix="yuv420p10le", probe_args=("-pix_fmt", "yuv420p10le"), tv_ok=False),
    EncoderSpec("libx265", "libx265", "x265 10bit(软件)", "HEVC", "软件", False,
                "HEVC 软件编码(10bit):压缩率最高、体积最小,但最慢(1080p 通常 1–3x 速度);播放端需支持 HEVC。",
                log_name="软件编码 (libx265)", qname="x265 10bit (HEVC)", quality_pix="yuv420p10le"),
    EncoderSpec("libsvtav1", "libsvtav1", "SVT-AV1(软件)", "AV1", "软件", False,
                "软件 AV1 编码器:压缩率高于 x265、速度也快一些,但仍明显慢于 x264;只有支持 AV1 的新设备能播。",
                log_name="软件编码 (libsvtav1)", qname="SVT-AV1"),
]}

_SCAN_CACHE: Dict[str, List[str]] = {}
_NVENC_CACHE: Dict[str, bool] = {}


def scan_encoders(ffmpeg: str) -> List[EncoderSpec]:
    """逐个试编,找出当前 ffmpeg 真正可用的编码器(只认注册表里的)。结果按 ffmpeg 路径缓存。"""
    key = os.path.abspath(ffmpeg)
    if key not in _SCAN_CACHE:
        ids: List[str] = []
        if os.path.isfile(ffmpeg):
            for eid in ENCODER_ORDER:
                spec = ENCODERS[eid]
                if _capability(ffmpeg, ["-c:v", spec.name, *spec.probe_args]):
                    ids.append(eid)
        _SCAN_CACHE[key] = ids
    return [ENCODERS[i] for i in _SCAN_CACHE[key]]


def encoder_spec(eid: Optional[str]) -> Optional[EncoderSpec]:
    return ENCODERS.get(eid or "")


def _nvenc_cached(ffmpeg: str) -> bool:
    key = os.path.abspath(ffmpeg)
    if key not in _NVENC_CACHE:
        _NVENC_CACHE[key] = detect_nvenc(ffmpeg)
    return _NVENC_CACHE[key]


def resolve_tv_encoder(ffmpeg: str, video_encoder: str = "auto") -> EncoderSpec:
    """老电视模式实际使用的编码器:auto = 沿用旧行为(N 卡硬编优先,不可用回退 libx264)。"""
    spec = ENCODERS.get(video_encoder or "auto")
    if spec is not None:
        return spec
    return ENCODERS["h264_nvenc"] if _nvenc_cached(ffmpeg) else ENCODERS["libx264"]


def _bitrate_args(spec: EncoderSpec, kbps: int) -> List[str]:
    """老电视模式:按码率编码的参数。"""
    b, mx, bf = int(kbps), int(kbps * 1.5), int(kbps * 2)
    c = spec.name
    if c == "libx264":
        return ["-c:v", "libx264", "-preset", "medium", "-b:v", "%dk" % b,
                "-maxrate", "%dk" % mx, "-bufsize", "%dk" % bf,
                "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p"]
    if c == "libx265":
        return ["-c:v", "libx265", "-preset", "medium", "-b:v", "%dk" % b,
                "-maxrate", "%dk" % mx, "-bufsize", "%dk" % bf,
                "-profile:v", "main", "-pix_fmt", "yuv420p",
                "-x265-params", "log-level=error"]
    if c == "libsvtav1":
        return ["-c:v", "libsvtav1", "-preset", "8", "-b:v", "%dk" % b]
    if c.endswith("_nvenc"):
        args = ["-c:v", c, "-preset", "p5", "-rc", "vbr", "-b:v", "%dk" % b,
                "-maxrate", "%dk" % mx, "-bufsize", "%dk" % bf]
        if c == "h264_nvenc":
            args += ["-profile:v", "high", "-level", "4.1"]
        elif c == "hevc_nvenc":
            args += ["-profile:v", "main", "-pix_fmt", "yuv420p"]
        return args
    if c.endswith("_qsv"):
        return ["-c:v", c, "-preset", "medium", "-b:v", "%dk" % b,
                "-maxrate", "%dk" % mx, "-bufsize", "%dk" % bf]
    if c.endswith("_amf"):
        return ["-c:v", c, "-quality", "quality", "-rc", "vbr_peak", "-b:v", "%dk" % b,
                "-maxrate", "%dk" % mx, "-bufsize", "%dk" % bf]
    if c == "h264_mf":
        return ["-c:v", "h264_mf", "-b:v", "%dk" % b]
    return ["-c:v", c, "-b:v", "%dk" % b]


def _mf_quality(q: int) -> int:
    """CRF(0–51,越小越好) → Media Foundation 质量(0–100,越大越好)。"""
    return max(1, min(100, 100 - int(q) * 2))


def _quality_args(spec: EncoderSpec, q: int, speed: str) -> List[str]:
    """压制模式:恒定质量(CRF / CQ / global_quality / CQP)编码的参数。"""
    c = spec.name
    if c == "libx264":
        return ["-c:v", "libx264", "-preset", speed, "-crf", str(q), "-pix_fmt", spec.quality_pix]
    if c == "libx265":
        return ["-c:v", "libx265", "-preset", speed, "-crf", str(q),
                "-pix_fmt", spec.quality_pix, "-x265-params", "log-level=error"]
    if c == "libsvtav1":
        return ["-c:v", "libsvtav1", "-preset", "6", "-crf", str(min(int(q), 63)),
                "-pix_fmt", spec.quality_pix]
    if c.endswith("_nvenc"):
        args = ["-c:v", c, "-preset", "p5", "-rc", "vbr", "-cq", str(q), "-b:v", "0"]
        if c == "hevc_nvenc":
            args += ["-pix_fmt", "yuv420p"]
        return args
    if c.endswith("_qsv"):
        return ["-c:v", c, "-preset", "medium", "-global_quality", str(q)]
    if c.endswith("_amf"):
        return ["-c:v", c, "-quality", "quality", "-rc", "cqp",
                "-qp_i", str(q), "-qp_p", str(q)]
    if c == "h264_mf":
        return ["-c:v", "h264_mf", "-rate_control", "quality", "-quality", str(_mf_quality(q))]
    return ["-c:v", c, "-crf", str(q)]


def quality_note(spec: EncoderSpec, q: int, speed: str) -> str:
    """恒定质量模式的简短参数说明(日志/预览用)。"""
    c = spec.name
    if c in ("libx264", "libx265"):
        return "CRF%d preset=%s" % (q, speed)
    if c == "libsvtav1":
        return "CRF%d preset=6" % min(int(q), 63)
    if c.endswith("_nvenc"):
        return "CQ%d" % q
    if c.endswith("_qsv"):
        return "global_quality %d" % q
    if c.endswith("_amf"):
        return "CQP %d" % q
    if c == "h264_mf":
        return "质量 %d/100" % _mf_quality(q)
    return "CRF%d" % q


def encoder_args(ffmpeg: str, bitrate_kbps: int, video_encoder: str = "auto") -> Tuple[List[str], str]:
    """老电视模式视频编码参数;video_encoder="auto" 时 N 卡硬编优先,否则按指定编码器。"""
    spec = resolve_tv_encoder(ffmpeg, video_encoder)
    return _bitrate_args(spec, bitrate_kbps), spec.log_name


# ---------------------------------------------------------------------------
# 单文件转换
# ---------------------------------------------------------------------------

class CancelledError(Exception):
    pass


def _remove_partial(path: Path) -> None:
    """转码失败/取消时清掉半成品,避免下次被「输出已存在」误跳过。"""
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def output_path_for(src: str, opts: ConvertOptions) -> Path:
    """按当前模式计算输出文件路径(与 convert_file 内部逻辑一致)。

    demo_seconds>0(转换 Demo)时在原名后插入 ".demo{秒数}s",例如 片名.demo10s.1080p.老电视.mp4。
    """
    src_path = Path(src)
    base = Path(opts.out_dir) if getattr(opts, "out_dir", "") else src_path.parent
    demo = float(getattr(opts, "demo_seconds", 0) or 0)
    tag = (".demo%ds" % int(round(demo))) if demo > 0 else ""
    if opts.mode == MODE_PRESS:
        return base / (src_path.stem + tag + opts.suffix_m + ".mkv")
    return base / (src_path.stem + tag + opts.suffix + ".mp4")


def demo_window(opts: "ConvertOptions", duration: float) -> Tuple[float, float]:
    """Demo 片段窗口 (起点秒, 时长秒):取整段中间 demo_seconds 秒;非 Demo 返回 (0, duration)。"""
    d = float(getattr(opts, "demo_seconds", 0) or 0)
    if d <= 0:
        return 0.0, duration
    if duration <= 0:
        return 0.0, d
    clip = min(d, duration)
    return max(0.0, (duration - clip) / 2.0), clip


def _num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def source_bitrate_kbps(info: dict) -> int:
    """从 ffprobe 结果估算源视频码率(kbps):视频流 bit_rate -> 总码率减音频 -> 文件大小/时长。"""
    streams = info.get("streams", [])
    fmt = info.get("format") or {}
    video = None
    for s in streams:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            video = s
            break
    br = _num((video or {}).get("bit_rate"))
    if br <= 0:
        total = _num(fmt.get("bit_rate"))
        if total <= 0:
            size = _num(fmt.get("size"))
            dur = _num(fmt.get("duration"))
            if size > 0 and dur > 0:
                total = size * 8.0 / dur
        if total > 0:
            abr = sum(_num(s.get("bit_rate")) for s in streams if s.get("codec_type") == "audio")
            br = total - abr if 0 < abr < total else total
    kbps = int(round(br / 1000.0)) if br > 0 else 0
    if 0 < kbps < 300:
        kbps = 300
    return kbps


@dataclass
class ConvertOptions:
    ffmpeg: str
    ffprobe: str
    mode: str = MODE_TV
    # ---- 老电视兼容模式 ----
    style: SubStyle = field(default_factory=lambda: SUB_STYLES[DEFAULT_STYLE_KEY])
    bitrate_kbps: int = 0        # 0=保持原始码率(按源视频码率自动);>0=指定码率
    suffix: str = ".1080p.老电视"
    burn_sub: bool = True
    # ---- 压制模式 ----
    enc: str = "x264"          # 旧字段: x264 | x26410 | x265(video_encoder="auto" 时生效)
    crf: int = 18
    speed: str = "medium"      # x264/x265 的 preset
    keep_res: bool = True      # True=保持原分辨率 False=压到 1080p 信箱
    sub_mode: str = "soft"     # soft=封装软字幕 burn=烧录 none=不处理
    audio: str = "copy"        # copy=原样复制 aac=压制成 AAC
    aac_kbps: int = 192
    suffix_m: str = ".压制"
    # ---- 共用 ----
    overwrite: bool = False
    video_encoder: str = "auto"  # 编码器 id(见 ENCODERS);auto=按模式自动
    out_dir: str = ""            # 输出目录;空=与原视频相同目录
    fps: str = ""                # 输出帧率;空=保持原始帧率(如 "25"、"24000/1001")
    demo_seconds: float = 0.0    # >0 = 转换 Demo:只取视频中间 N 秒,输出名带 .demo{N}s


_LEGACY_PRESS_ENC = {"x264": "libx264", "x26410": "libx264_10bit", "x265": "libx265"}


def press_spec(opts: ConvertOptions) -> EncoderSpec:
    """压制模式实际使用的编码器:优先 video_encoder;"auto" 时沿用旧 enc 字段。"""
    spec = ENCODERS.get(opts.video_encoder or "")
    if spec is None:
        spec = ENCODERS.get(_LEGACY_PRESS_ENC.get(opts.enc, "libx264")) or ENCODERS["libx264"]
    return spec


def press_encoder_args(opts: ConvertOptions) -> Tuple[List[str], str]:
    """压制模式视频编码参数(恒定质量 CRF / CQ / global_quality)。"""
    spec = press_spec(opts)
    return _quality_args(spec, opts.crf, opts.speed), spec.qname or spec.label


def _convert_press(src: str, opts: ConvertOptions, dst_path: Path,
                    streams: List[dict], duration: float,
                    audio_idx: Optional[int], audio_mode: str,
                    log: Callable[[str], None],
                    progress: Callable[[Optional[float], Optional[dict]], None],
                    cancel_event) -> None:
    """压制模式:CRF/CQ 恒定质量压制,MKV 封装,软字幕优先。"""
    spec = press_spec(opts)
    enc_args, enc_name = press_encoder_args(opts)
    log("  视频:%s %s" % (enc_name, quality_note(spec, opts.crf, opts.speed)))

    clip_start, clip_dur = demo_window(opts, duration)
    is_demo = opts.demo_seconds > 0
    # MKV 输出对输入侧 -ss 的时间戳重排不彻底(会留下前导空白/时长变长):
    # 改为「输入端预卷 2 秒快速定位 + 输出端精确 -ss/-t 裁剪」,输出时间轴从 0 开始且时长准确。
    pre = min(clip_start, 2.0) if is_demo else 0.0
    in_ss, out_ss = clip_start - pre, pre
    if is_demo:
        log("  演示:取视频中间 %g 秒(从 %s 起)" % (clip_dur, _hms(clip_start)))

    sub_idx, sub_note = None, "不处理字幕"
    need_ass = False
    if opts.sub_mode == "soft":
        sub_idx, sub_note = pick_subtitle_track(streams, allow_bitmap=True)
        log("  字幕:" + sub_note + "(软字幕封装)")
    elif opts.sub_mode == "burn":
        sub_idx, sub_note = pick_subtitle_track(streams)
        log("  字幕:" + sub_note + "(烧录)")
    else:
        log("  字幕:" + sub_note)

    audio_args: List[str] = []
    if audio_idx is None:
        log("  音频:未找到音轨,输出将无声")
        audio_args = ["-an"]
    elif opts.audio == "copy":
        log("  音频:原样复制")
        audio_args = ["-map", "0:%d" % audio_idx, "-c:a", "copy"]
    else:
        log("  音频:压制 AAC %dkbps 立体声" % opts.aac_kbps)
        audio_args = ["-map", "0:%d" % audio_idx, "-c:a", "aac",
                      "-b:a", "%dk" % opts.aac_kbps, "-ac", "2"]

    tmp_dir = tempfile.mkdtemp(prefix="press_")
    try:
        ass_name = None
        demo_sub_path = None
        if sub_idx is not None and opts.sub_mode == "burn":
            srt_path = extract_srt(opts.ffmpeg, src, sub_idx, tmp_dir, log)
            if srt_path:
                ass_path = os.path.join(tmp_dir, "subs.ass")
                n = srt_to_ass(srt_path, ass_path, opts.style,
                               offset_sec=in_ss if is_demo else 0.0,
                               max_sec=(out_ss + clip_dur) if is_demo else None)
                ass_name = "subs.ass"
                log("  字幕:已按「%s」样式生成(%d 条)" % (opts.style.key, n))
        elif sub_idx is not None and opts.sub_mode == "soft" and is_demo:
            # Demo + 软字幕:输入 -ss 时复制字幕轨时间轴不会对齐,改为抽出字幕、裁剪时间后重新封装
            srt_path = extract_srt(opts.ffmpeg, src, sub_idx, tmp_dir, log)
            if srt_path:
                out_srt = os.path.join(tmp_dir, "demo.srt")
                n = shift_srt(srt_path, out_srt, clip_start, clip_dur)
                if n > 0:
                    demo_sub_path = out_srt
                    log("  字幕:演示片段字幕已按片段裁剪(%d 条)" % n)
                else:
                    log("  字幕:片段内没有字幕,本次不带字幕轨")
            else:
                log("  字幕:演示片段无法截取该字幕轨(位图等),本次不带字幕轨")

        vf_parts: List[str] = []
        if not opts.keep_res:
            vf_parts += ["scale=trunc(iw*max(sar\\,1)/2)*2:trunc(ih/2)*2,setsar=1",
                         "scale=%d:%d:force_original_aspect_ratio=decrease:flags=lanczos" % (TARGET_W, TARGET_H),
                         "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                         "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black" % (TARGET_W, TARGET_H)]
        if opts.fps:
            vf_parts.append("fps=%s" % opts.fps)
        pix = spec.quality_pix
        if ass_name:
            vf_parts.append("subtitles=subs.ass")
        if vf_parts:
            vf_parts.append("format=" + pix)
            vf = ",".join(vf_parts)
        else:
            vf = None

        cmd = [opts.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
               "-nostats", "-progress", "pipe:1"]
        if is_demo and in_ss > 0:
            cmd += ["-ss", "%.3f" % in_ss]
        cmd += ["-i", str(src), "-map", "0:V:0"]
        cmd += audio_args
        # Demo + 软字幕:先把正片转到临时 MKV,再与裁剪好的字幕单独封装(避免 -ss 与第二路字幕输入时间轴错位)
        demo_soft = is_demo and opts.sub_mode == "soft" and sub_idx is not None
        stage_out = os.path.join(tmp_dir, "demo_stage.mkv") if demo_soft else str(dst_path)
        if sub_idx is not None and opts.sub_mode == "soft" and not demo_soft:
            cmd += ["-map", "0:%d" % sub_idx, "-c:s", "copy", "-disposition:s:0", "default"]
            log("  轨道:字幕轨封装为默认轨(播放器可开关)")
        else:
            cmd += ["-sn"]
        cmd += ["-dn"]
        if vf:
            cmd += ["-vf", vf]
        cmd += ["-map_metadata", "0"] + enc_args
        if is_demo:
            cmd += ["-ss", "%.3f" % out_ss, "-t", "%.3f" % clip_dur]
        cmd += [stage_out]

        log("  容器:MKV(保留章节/多轨)")
        try:
            _run_with_progress(cmd, clip_dur if is_demo else duration, progress, cancel_event,
                               cwd=tmp_dir if ass_name else None)
            if demo_soft:
                if demo_sub_path:
                    rcmd = [opts.ffmpeg, "-y", "-v", "error", "-i", stage_out, "-i", demo_sub_path,
                            "-map", "0", "-map", "1:0", "-c", "copy", "-c:s", "srt",
                            "-disposition:s:0", "default", "-map_metadata", "0", str(dst_path)]
                    r = subprocess.run(rcmd, capture_output=True, text=True, encoding="utf-8",
                                       errors="replace", timeout=300, creationflags=_NO_WINDOW)
                    if r.returncode != 0 or not os.path.isfile(dst_path):
                        raise RuntimeError("字幕封装失败:%s" % (r.stderr or "").strip()[:300])
                    log("  轨道:字幕轨封装为默认轨(播放器可开关)")
                else:
                    shutil.move(stage_out, str(dst_path))
        except BaseException:
            _remove_partial(dst_path)
            raise
        log("  完成 -> %s" % dst_path.name)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _hms(sec: float) -> str:
    """秒 -> h:mm:ss(日志里显示片段时间点)。"""
    t = int(max(0, sec))
    return "%d:%02d:%02d" % (t // 3600, (t % 3600) // 60, t % 60)


def _terminate_proc(proc: subprocess.Popen) -> None:
    """结束子进程并确实等到它退出(先 terminate,超时再 kill)。"""
    try:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    except Exception:
        pass


def _run_with_progress(cmd: List[str], duration: float,
                       progress: Callable[[Optional[float], Optional[dict]], None],
                       cancel_event, cwd: Optional[str] = None) -> None:
    """跑 ffmpeg 主命令,解析 -progress 输出汇报进度(附带真实的 speed/fps);取消/失败抛异常。"""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", cwd=cwd,
                            creationflags=_NO_WINDOW)
    err_tail: List[str] = []

    def _drain_err():
        for line in proc.stderr:
            err_tail.append(line.rstrip())
            if len(err_tail) > 30:
                err_tail.pop(0)

    t_err = threading.Thread(target=_drain_err, daemon=True)
    t_err.start()

    if cancel_event is not None:
        # 看门狗:ffmpeg 尚未吐出进度行时也能及时响应取消
        def _watch_cancel():
            while proc.poll() is None:
                if cancel_event.wait(0.2):
                    _terminate_proc(proc)
                    return

        threading.Thread(target=_watch_cancel, daemon=True).start()

    info: dict = {}
    for line in proc.stdout:
        if cancel_event is not None and cancel_event.is_set():
            _terminate_proc(proc)
            raise CancelledError()
        if line.startswith("out_time_us="):
            try:
                secs = int(line.split("=", 1)[1]) / 1_000_000
                if duration > 0:
                    progress(min(1.0, max(0.0, secs / duration)), dict(info) if info else None)
            except ValueError:
                pass
        elif line.startswith("out_time_ms="):
            try:  # 旧版 ffmpeg 的 out_time_ms 实为微秒
                secs = int(line.split("=", 1)[1]) / 1_000_000
                if duration > 0:
                    progress(min(1.0, max(0.0, secs / duration)), dict(info) if info else None)
            except ValueError:
                pass
        elif line.startswith("speed="):
            info["speed"] = line.split("=", 1)[1].strip()
        elif line.startswith("fps="):
            info["fps"] = line.split("=", 1)[1].strip()
    t_err.join(timeout=5)
    proc.wait()
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError()
    if proc.returncode != 0:
        detail = "\n".join(err_tail[-8:])
        raise RuntimeError("ffmpeg 失败(代码 %d):\n%s" % (proc.returncode, detail))


def convert_file(src: str, opts: ConvertOptions,
                 log: Callable[[str], None] = print,
                 progress: Callable[[Optional[float], Optional[dict]], None] = lambda p, info=None: None,
                 cancel_event=None) -> str:
    """转换单个文件,返回输出路径。取消时抛 CancelledError,失败抛 RuntimeError。"""
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError()
    # 统一成绝对路径:主转码会在临时目录(cwd=tmp_dir)里跑,相对路径会找不到输入/把输出写进临时目录
    src_path = Path(os.path.abspath(src))
    src = str(src_path)
    dst_path = output_path_for(src, opts)
    log("转换:%s" % src_path.name)

    if opts.out_dir:
        try:
            os.makedirs(opts.out_dir, exist_ok=True)
        except OSError as e:
            raise RuntimeError("无法创建输出目录 %s:%s" % (opts.out_dir, e))

    is_demo = float(getattr(opts, "demo_seconds", 0) or 0) > 0
    if dst_path.exists() and not opts.overwrite and not is_demo:
        log("  跳过:输出文件已存在(%s)" % dst_path.name)
        progress(1.0, None)
        return str(dst_path)

    info = probe_streams(opts.ffprobe, str(src_path))
    streams = info.get("streams", [])
    duration = float((info.get("format") or {}).get("duration") or 0)

    audio_idx, audio_mode = pick_audio_track(streams)
    if audio_idx is None:
        log("  音频:未找到音轨,输出将无声")
    elif opts.mode == MODE_PRESS:
        pass  # 压制模式里按 sub/audio 选项自行记录
    elif audio_mode == "copy":
        log("  音频:AAC 立体声,直接复制")
    else:
        log("  音频:转码为 AAC 192k 立体声")

    if opts.mode == MODE_PRESS:
        _convert_press(str(src_path), opts, dst_path, streams, duration,
                        audio_idx, audio_mode, log, progress, cancel_event)
        progress(1.0, None)
        return str(dst_path)

    sub_idx, sub_note = (None, "未启用硬字幕")
    if opts.burn_sub:
        sub_idx, sub_note = pick_subtitle_track(streams)
        log("  字幕:" + sub_note)

    clip_start, clip_dur = demo_window(opts, duration)
    if is_demo:
        log("  演示:取视频中间 %g 秒(从 %s 起)" % (clip_dur, _hms(clip_start)))

    tmp_dir = tempfile.mkdtemp(prefix="tvconv_")
    try:
        ass_path = None
        if sub_idx is not None:
            srt_path = extract_srt(opts.ffmpeg, str(src_path), sub_idx, tmp_dir, log)
            if srt_path:
                ass_path = os.path.join(tmp_dir, "subs.ass")
                n = srt_to_ass(srt_path, ass_path, opts.style,
                               offset_sec=clip_start if is_demo else 0.0,
                               max_sec=clip_dur if is_demo else None)
                log("  字幕:已按「%s」样式生成(%d 条)" % (opts.style.key, n))
            else:
                log("  字幕:提取失败,改为不烧字幕")

        tv_spec = resolve_tv_encoder(opts.ffmpeg, opts.video_encoder)
        bitrate = int(opts.bitrate_kbps or 0)
        if bitrate <= 0:
            bitrate = source_bitrate_kbps(info)
            if bitrate > 0:
                log("  码率:保持原始码率(约 %dkbps)" % bitrate)
            else:
                bitrate = 6000
                log("  码率:未能探测到原始码率,回退 6000kbps")
        enc_args, enc_name = encoder_args(opts.ffmpeg, bitrate, opts.video_encoder)
        log("  视频:%s %s %dkbps%s" % (tv_spec.codec, enc_name, bitrate,
                                       (" · fps=%s" % opts.fps) if opts.fps else " · 保持原始帧率"))

        cmd = [opts.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
               "-nostats", "-progress", "pipe:1"]
        if is_demo:
            cmd += ["-ss", "%.3f" % clip_start, "-t", "%.3f" % clip_dur]
        cmd += ["-i", str(src_path), "-map", "0:V:0"]
        if audio_idx is not None:
            cmd += ["-map", "0:%d" % audio_idx]
            if audio_mode == "copy":
                cmd += ["-c:a", "copy"]
            else:
                cmd += ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
        else:
            cmd += ["-an"]
        cmd += ["-sn", "-dn",
                "-vf", build_video_filter("subs.ass" if ass_path else None, opts.fps),
                "-map_metadata", "0", "-movflags", "+faststart"]
        cmd += enc_args + [str(dst_path)]

        try:
            _run_with_progress(cmd, clip_dur if is_demo else duration, progress, cancel_event, cwd=tmp_dir)
        except BaseException:
            _remove_partial(dst_path)
            raise
        progress(1.0, None)
        log("  完成 -> %s" % dst_path.name)
        return str(dst_path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def collect_videos(inputs: List[str]) -> List[str]:
    """展开输入(文件或目录,目录取一层视频文件),去重保序。"""
    out: List[str] = []
    seen = set()
    for x in inputs:
        p = Path(x)
        if p.is_dir():
            for f in sorted(p.iterdir()):
                if f.is_file() and f.suffix.lower() in VIDEO_EXTS:
                    fp = str(f)
                    if fp not in seen:
                        seen.add(fp)
                        out.append(fp)
        elif p.is_file():
            fp = str(p)
            if fp not in seen:
                seen.add(fp)
                out.append(fp)
    return out


# ---------------------------------------------------------------------------
# 预设命令预览与解释(界面"命令与解释"页 / README 使用)
# ---------------------------------------------------------------------------

VF_EXPLAIN = [
    ("scale=trunc(iw*max(sar,1)/2)*2:trunc(ih/2)*2,setsar=1",
     "非方形像素归一(防变形),宽高取偶"),
    ("scale=1920:1080:force_original_aspect_ratio=decrease:flags=lanczos",
     "等比缩放到刚好装进 1080p(lanczos 高质量缩放算法)"),
    ("scale=trunc(iw/2)*2:trunc(ih/2)*2",
     "宽高取偶(H.264 色度抽样要求偶数)"),
    ("pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black",
     "居中垫黑边:宽银幕上下黑边、竖屏左右黑边,画面永不拉伸"),
    ("subtitles=subs.ass",
     "按所选样式烧录字幕(ASS 的 PlayRes=1920×1080,样式数值即屏幕真实像素)"),
    ("format=yuv420p",
     "像素格式,兼容性最广"),
]

def tv_flag_explain(spec: EncoderSpec) -> List[Tuple[str, str]]:
    """老电视模式的参数解释,编码器相关行按实际所选编码器生成。"""
    rows: List[Tuple[str, str]] = [
        ("-map 0:V:0", "取第一条视频轨(大写 V:排除 MKV 封面等附加图片流)"),
        ("-map 0:<音轨号>", "音频:源里是 AAC 立体声 → -c:a copy 直接复制零损失;否则 → -c:a aac -b:a 192k -ac 2(5.1 自动下混)"),
        ("-sn -dn", "字幕轨/数据轨不写入 MP4(字幕已经烧进画面)"),
        ("-c:v %s" % spec.name, "%s:%s" % ("硬件编码" if spec.hw else "软件编码", spec.desc)),
    ]
    c = spec.name
    if c.endswith("_nvenc"):
        rows.append(("-preset p5 -rc vbr", "NVENC p5 质量档 + VBR 动态码率,速度画质均衡"))
    elif c.endswith("_qsv"):
        rows.append(("-preset medium", "QSV 预设档(veryfast…veryslow),medium 折中"))
    elif c.endswith("_amf"):
        rows.append(("-quality quality -rc vbr_peak", "AMF 质量优先 + 峰值动态码率"))
    elif c in ("libx264", "libx265"):
        rows.append(("-preset medium", "软件编码预设档,medium 为质量/速度折中"))
    elif c == "libsvtav1":
        rows.append(("-preset 8", "SVT-AV1 速度档(0–13,越大越快),8 偏快"))
    rows.append(("-b:v/-maxrate/-bufsize", "平均码率 / 峰值 / 缓冲:勾选「保持原始码率」(默认)时按源视频原始码率自动填入,也可改为固定码率"))
    if spec.codec == "H.264":
        rows.append(("-profile:v high -level 4.1", "H.264 兼容档位,老电视时代的解码器都支持"))
    rows += [
        ("-movflags +faststart", "索引移到文件头:点开即播、支持边下边播"),
        ("-map_metadata 0", "保留源文件的标题等元数据"),
    ]
    return rows


# 兼容旧代码:未指定编码器时的解释列表 = 自动档(N 卡硬编优先)
FLAG_EXPLAIN = tv_flag_explain(ENCODERS["h264_nvenc"])


def style_desc(s: SubStyle) -> str:
    parts = [s.font, "字号%dpx" % s.size]
    if s.bold:
        parts.append("加粗")
    if s.border_style == 3:
        parts.append("半透明黑底条")
    else:
        parts.append("描边%spx" % _fmt_num(s.outline))
    if s.shadow:
        parts.append("阴影%spx" % _fmt_num(s.shadow))
    if s.blur:
        parts.append("边缘模糊")
    parts.append("距底%dpx(黑边内)" % s.margin_v)
    return "、".join(parts)


PRESS_FLAG_EXPLAIN = [
    ("-map 0:V:0", "取第一条视频轨(大写 V:排除 MKV 封面等附加图片流)"),
    ("-crf <数值>", "恒定质量压制:数值越小画质越高、体积越大。18≈接近无损观感;23≈通用;收藏压制常用 18~23"),
    ("-preset <速度>", "编码速度与压缩比权衡:slow 压得更小但更慢,medium 折中"),
    ("-pix_fmt yuv420p10le", "10bit 高位深:渐变更平滑、暗部不易色带,同画质体积更小;老设备可能不兼容(8bit 则为 yuv420p)"),
    ("-map 0:<字幕轨号> -c:s copy -disposition:s default", "软字幕:字幕轨原样封装进 MKV 并设为默认轨,播放时可开关,体积几乎不增加(收藏取向:能封装就不烧录)"),
    ("-c:a copy", "音频原样复制零损失;选压制则为 -c:a aac -b:a 192k -ac 2"),
    ("-map_metadata 0", "保留标题等元数据与章节"),
]


def _press_rows(opts: ConvertOptions) -> List[Tuple[str, str]]:
    rows: List[Tuple[str, str]] = []
    out_name = "视频名%s.mkv" % opts.suffix_m
    spec = press_spec(opts)
    enc_args, enc_name = press_encoder_args(opts)

    rows.append(("h1", "「压制模式」将执行以下流程"))
    rows.append(("exp", "目标:原分辨率(可选压到 1080p)恒定质量压制,MKV 封装,软字幕优先;"
                        "追求「体积小、画质好、可收藏」。注意:这不是老电视兼容取向,电视盒子多数放不了 MKV 软字幕。"))
    if opts.out_dir:
        rows.append(("exp", "输出目录:%s(文件名仍带后缀,便于与原文件区分)" % opts.out_dir))
    rows.append(("gap", ""))

    rows.append(("h1", "① 探测轨道"))
    rows.append(("cmd", 'ffprobe -v error -show_streams -show_format -of json "输入文件"'))
    rows.append(("exp", "· 字幕轨按 简体中文 > 中文 > 其他 自动选择;软字幕模式下位图字幕(PGS)也可原样封装"))
    rows.append(("gap", ""))

    if opts.sub_mode == "burn":
        rows.append(("h1", "② 提取并重排字幕(烧录时)"))
        rows.append(("cmd", 'ffmpeg -y -v error -i "输入文件" -map 0:<字幕轨号> -c:s srt subs.srt'))
        rows.append(("exp", "· 与老电视模式相同:抽成纯文本再按「%s」样式生成 ASS 烧进画面" % opts.style.key))
        rows.append(("gap", ""))

    rows.append(("h1", "③ 主转码"))
    vf_parts: List[str] = []
    if not opts.keep_res:
        vf_parts += ["scale=trunc(iw*max(sar,1)/2)*2:trunc(ih/2)*2,setsar=1",
                     "scale=1920:1080:force_original_aspect_ratio=decrease:flags=lanczos",
                     "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                     "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black"]
    if opts.fps:
        vf_parts.append("fps=%s" % opts.fps)
    if opts.sub_mode == "burn":
        vf_parts.append("subtitles=subs.ass")
    vf_display = ",".join(vf_parts + ["format=%s" % spec.quality_pix]) if vf_parts else ""
    vf_txt = '-vf "%s" ' % vf_display if vf_display else ""
    audio_txt = "-c:a copy" if opts.audio == "copy" else "-c:a aac -b:a %dk -ac 2" % opts.aac_kbps
    sub_txt = "-map 0:<字幕轨号> -c:s copy -disposition:s default" if opts.sub_mode == "soft" else "-sn"
    rows.append(("cmd", 'ffmpeg -y -i "输入文件" -map 0:V:0 -map 0:<音轨号> %s -dn %s%s '
                        '-map_metadata 0 %s "%s"' % (sub_txt, vf_txt, audio_txt, " ".join(enc_args), out_name)))
    if not vf_display:
        rows.append(("exp", "· 保持原分辨率且不烧字幕时,画面原样交给编码器,不经过任何滤镜(转码损耗最小)"))
    rows.append(("gap", ""))

    rows.append(("h1", "关键参数解释"))
    for flag, d in PRESS_FLAG_EXPLAIN:
        rows.append(("exp", "  %s   %s" % (flag, d)))
    rows.append(("exp", "  编码器:%s(%s,%s);输出 MKV 容器(保留章节/多轨,不需要 faststart)"
                 % (enc_name, "硬件编码" if spec.hw else "软件编码",
                    quality_note(spec, opts.crf, opts.speed))))
    if spec.id == "libx264_10bit":
        rows.append(("exp", "  提示:当前 ffmpeg %s 10bit x264 支持" % ("确认支持" if x264_10bit_ok(opts.ffmpeg) else "未确认支持,开始转换时如失败请改用 x264 8bit")))
    return rows


def preview_plan(opts: ConvertOptions, enc_note: Optional[str] = None) -> List[Tuple[str, str]]:
    """生成预设将执行的命令与逐项解释。返回 (类型, 文本) 列表:
    类型: h1=小标题 / cmd=命令 / exp=解释 / gap=空行
    """
    if opts.mode == MODE_PRESS:
        return _press_rows(opts)

    rows: List[Tuple[str, str]] = []
    out_name = "视频名%s.mp4" % opts.suffix
    tools_ready = os.path.isfile(opts.ffmpeg)

    spec = resolve_tv_encoder(opts.ffmpeg, opts.video_encoder)
    keep_br = int(opts.bitrate_kbps or 0) <= 0
    enc_args, enc_name = encoder_args(opts.ffmpeg, 6000 if keep_br else opts.bitrate_kbps, opts.video_encoder)
    if keep_br:
        # 保持原始码率:命令里的码率数值要按每个源视频探测,这里用占位符示意
        enc_args = [a.replace("6000k", "<原码率>k").replace("9000k", "<1.5×原码率>k")
                     .replace("12000k", "<2×原码率>k") for a in enc_args]
    auto_pick = (opts.video_encoder or "auto") not in ENCODERS
    if not tools_ready:
        enc_name = ("开始转换时自动检测(N 卡硬编优先)" if auto_pick
                    else "开始转换时按所选编码器执行(%s)" % spec.label)
    out_where = ("输出保存到指定目录:%s。" % opts.out_dir) if opts.out_dir else "输出保存在原视频同一目录。"

    rows.append(("h1", "「老电视兼容模式」将执行以下流程"))
    rows.append(("exp", "目标:任意输入 → 1920×1080 %s/%s MP4;画面不变形(非 16:9 自动垫黑边);"
                        "烧录简中字幕;老电视可硬解。%s" % (spec.codec, "AAC", out_where)))
    rows.append(("gap", ""))

    rows.append(("h1", "① 探测轨道"))
    rows.append(("cmd", 'ffprobe -v error -show_streams -show_format -of json "输入文件"'))
    rows.append(("exp", "· 读取轨道信息;字幕轨按 简体中文 > 中文 > 其他文本轨 自动选择,位图字幕(PGS 等)跳过并在日志提示"))
    rows.append(("gap", ""))

    if opts.burn_sub:
        rows.append(("h1", "② 提取并重排字幕"))
        rows.append(("cmd", 'ffmpeg -y -v error -i "输入文件" -map 0:<字幕轨号> -c:s srt subs.srt'))
        rows.append(("exp", "· 把内嵌字幕抽成纯文本 SRT:去掉字体/特效/\\pos 定位标签,避免烧出来位置错乱"))
        rows.append(("exp", "· 再按所选样式拼成 ASS:PlayRes=1920×1080,样式数值即屏幕真实像素"))
        rows.append(("exp", "· 当前样式「%s」:%s" % (opts.style.key, style_desc(opts.style))))
        rows.append(("gap", ""))

    rows.append(("h1", "③ 主转码"))
    rows.append(("cmd", 'ffmpeg -y -i "输入文件" -map 0:V:0 -map 0:<音轨号> -sn -dn '
                        '-vf "%s" -c:a <音频参数> -map_metadata 0 -movflags +faststart '
                        '%s "%s"' % (build_video_filter("subs.ass" if opts.burn_sub else None, opts.fps),
                                     " ".join(enc_args), out_name)))
    if keep_br:
        rows.append(("exp", "· 码率:保持原始码率的默认值 —— 转换时按每个源视频的原始码率自动填入 -b:v(探测不到时用 6000k);已关闭时按界面填写的码率"))
    else:
        rows.append(("exp", "· 码率:%dkbps(固定);勾选「保持原始码率」后改为按源视频码率自动" % int(opts.bitrate_kbps)))
    if opts.fps:
        rows.append(("exp", "· 帧率:统一输出为 %s fps(-vf fps=%s)" % (opts.fps, opts.fps)))
    else:
        rows.append(("exp", "· 帧率:保持原始帧率(滤镜链不加 fps)"))
    if not tools_ready:
        rows.append(("exp", "· 当前 ffmpeg 未就绪,以上仅为命令示意;开始转换时会按所选编码器的实际参数执行"))
    rows.append(("gap", ""))

    rows.append(("h1", "滤镜链逐段解释 -vf"))
    vf_rows = list(VF_EXPLAIN)
    if opts.fps:
        vf_rows.insert(4, ("fps=%s" % opts.fps, "统一帧率:按目标帧率重采样(丢帧/补帧),默认保持原始帧率"))
    for seg, d in vf_rows:
        if seg.startswith("subtitles") and not opts.burn_sub:
            continue
        rows.append(("cmd", "  " + seg))
        rows.append(("exp", "      ← " + d))
    rows.append(("gap", ""))

    rows.append(("h1", "关键参数解释"))
    for flag, d in tv_flag_explain(spec):
        rows.append(("exp", "  %s   %s" % (flag, d)))
    rows.append(("exp", "  编码器:%s" % enc_name))
    return rows


# ---------------------------------------------------------------------------
# 命令行入口(测试与批量用)
# ---------------------------------------------------------------------------

def main(argv: List[str]) -> int:
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:
            pass
    import argparse
    ap = argparse.ArgumentParser(description="ffkit 核心模块:老电视兼容 / 压制 双模式视频转换")
    ap.add_argument("inputs", nargs="+", help="视频文件或目录")
    ap.add_argument("--mode", default=MODE_TV, choices=[MODE_TV, MODE_PRESS], help="转换模式")
    ap.add_argument("--style", default=DEFAULT_STYLE_KEY, help="[老电视] 字幕样式: %s" % " | ".join(SUB_STYLES))
    ap.add_argument("--bitrate", type=int, default=0, help="[老电视] 视频码率 kbps,0=保持原始码率(默认)")
    ap.add_argument("--fps", default="", help="输出帧率(如 25 / 24000/1001),空=保持原始帧率(默认)")
    ap.add_argument("--suffix", default=".1080p.老电视", help="[老电视] 输出文件名后缀")
    ap.add_argument("--no-sub", action="store_true", help="[老电视] 不烧录字幕")
    ap.add_argument("--enc", default="x264", choices=["x264", "x26410", "x265"], help="[压制] 编码器(旧参数,video-encoder=auto 时生效)")
    ap.add_argument("--video-encoder", default="auto",
                    help="视频编码器 id:auto 或 %s" % " | ".join(ENCODER_ORDER))
    ap.add_argument("--out-dir", default="", help="输出目录(默认与原视频同目录)")
    ap.add_argument("--crf", type=int, default=18, help="[压制] CRF 质量值(越小画质越高),默认 18")
    ap.add_argument("--speed", default="medium", choices=SPEED_PRESETS, help="[压制] 编码速度档")
    ap.add_argument("--limit-1080p", action="store_true", help="[压制] 压到 1080p 信箱(默认保持原分辨率)")
    ap.add_argument("--sub-mode", default="soft", choices=["soft", "burn", "none"], help="[压制] 字幕处理:软字幕封装/烧录/不处理")
    ap.add_argument("--mk-audio", default="copy", choices=["copy", "aac"], help="[压制] 音频:复制或压制成 AAC")
    ap.add_argument("--aac-kbps", type=int, default=192, help="[压制] AAC 码率")
    ap.add_argument("--suffix-m", default=".压制", help="[压制] 输出文件名后缀")
    ap.add_argument("--overwrite", action="store_true", help="覆盖已存在的输出")
    ap.add_argument("--ffmpeg-dir", default="", help="ffmpeg 所在目录(默认自动探测)")
    args = ap.parse_args(argv)

    if args.ffmpeg_dir:
        ffmpeg = os.path.join(args.ffmpeg_dir, "ffmpeg.exe")
        ffprobe = os.path.join(args.ffmpeg_dir, "ffprobe.exe")
    else:
        ffmpeg, ffprobe = default_tool_paths()
    if not (os.path.isfile(ffmpeg) and os.path.isfile(ffprobe)):
        print("找不到 ffmpeg/ffprobe,请用 --ffmpeg-dir 指定")
        return 2

    style = SUB_STYLES.get(args.style)
    if style is None:
        print("未知字幕样式:%s" % args.style)
        return 2
    opts = ConvertOptions(ffmpeg=ffmpeg, ffprobe=ffprobe, mode=args.mode, style=style,
                          bitrate_kbps=args.bitrate, suffix=args.suffix,
                          burn_sub=not args.no_sub,
                          enc=args.enc, crf=args.crf, speed=args.speed,
                          keep_res=not args.limit_1080p, sub_mode=args.sub_mode,
                          audio=args.mk_audio, aac_kbps=args.aac_kbps,
                          suffix_m=args.suffix_m, overwrite=args.overwrite,
                          video_encoder=args.video_encoder, out_dir=args.out_dir,
                          fps=args.fps)

    files = collect_videos(args.inputs)
    if not files:
        print("没有找到视频文件")
        return 2
    ok = fail = 0
    for f in files:
        try:
            convert_file(f, opts)
            ok += 1
        except CancelledError:
            print("已取消")
            break
        except Exception as e:
            print("失败:%s" % e)
            fail += 1
    print("完成:成功 %d,失败 %d" % (ok, fail))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
