# -*- coding: utf-8 -*-
"""
视频转换器 —— 图形界面(CustomTkinter)

布局(自上而下,五区):
  ① 顶部应用栏: 图标 + 名称 + 模式切换 + FFmpeg 环境状态(路径配置折叠在「环境设置」里)
  ② 任务区:     空态拖放区 / 任务列表(行内进度、状态、单条移除、多选批量移除、失败原因与重试)
  ③ 参数区:     视频 / 字幕 / 音频 三组页签
  ④ 控制区:     开始转换 / 转换 Demo / 重试失败 / 取消 + 总进度 + 当前文件 + 速度/耗时/剩余
  ⑤ 底部日志:   运行日志 / 命令预览与解释(可折叠、可拖高)

业务逻辑全部在 converter.py(本文件不生成任何 ffmpeg 命令)。
"""

import json
import os
import queue
import random
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

import converter
from converter import (
    DEFAULT_STYLE_KEY,
    MODE_MARUKO,
    MODE_TV,
    SPEED_PRESETS,
    SUB_STYLES,
    CancelledError,
    ConvertOptions,
    collect_videos,
    convert_file,
    default_tool_paths,
    output_path_for,
    preview_plan,
    probe_streams,
    style_desc,
)

try:  # 拖拽支持(可选依赖,缺失时自动降级为仅按钮添加)
    import tkinterdnd2
    DND_OK = True
except Exception:
    DND_OK = False

SETTINGS_FILE = Path.home() / ".tv_converter_gui.json"

# ---------------- 设计令牌 ----------------

SP = {"xs": 4, "s": 8, "m": 12, "l": 16, "xl": 20, "xxl": 24}
H_CTRL, H_BTN, H_PRIMARY = 32, 32, 40
R_CARD, R_CTRL = 10, 8

THEME = {
    "bg": "#f1f3f6", "card": "#ffffff", "panel": "#f6f8fb", "field": "#f1f3f6",
    "border": "#e3e6ec", "border_soft": "#edf0f4", "hover": "#f2f4f8", "sel_tint": "#e3ecff",
    "fg": "#1f2328", "muted": "#5f6673", "faint": "#9aa0a6",
    "accent": "#2563eb", "accent_hi": "#1d4ed8", "accent_soft": "#e3ecff",
    "ok": "#15803d", "ok_soft": "#e7f5ec", "warn": "#b45309", "warn_soft": "#fdf3e3",
    "err": "#dc2626", "err_soft": "#fdecec",
    "log_bg": "#fafbfc", "log_fg": "#3a3f45",
}

FONT_FAMILY = "Microsoft YaHei UI"
UI_FONT = (FONT_FAMILY, 12)
SMALL_FONT = (FONT_FAMILY, 11)
MONO_FONT = ("Consolas", 12)

SUB_MODE_CHOICES = [("封装软字幕(推荐)", "soft"),
                    ("烧录进画面", "burn"),
                    ("不处理字幕", "none")]
AUDIO_CHOICES = [("原样复制(无损)", "copy"),
                 ("压制 AAC", "aac")]
LEGACY_ENC_DISPLAY = {"x264 8bit(兼容性最好)": "libx264",
                      "x264 10bit(渐变更优)": "libx264_10bit",
                      "x265 10bit(体积最小,较慢)": "libx265"}

TASK_PENDING, TASK_RUN, TASK_OK, TASK_ERR, TASK_SKIP, TASK_CANCEL = (
    "待转换", "转换中", "已完成", "失败", "已跳过", "已取消")

STATUS_LOOK = {
    TASK_PENDING: ("待转换", "faint"),
    TASK_RUN: ("转换中", "accent"),
    TASK_OK: ("已完成", "ok"),
    TASK_ERR: ("失败", "err"),
    TASK_SKIP: ("已跳过", "muted"),
    TASK_CANCEL: ("已取消", "warn"),
}

PARAM_TABS = [("video", "视频"), ("sub", "字幕"), ("audio", "音频")]

FPS_CHOICES = ["保持原始帧率", "23.976", "24", "25", "30", "50", "60"]
DEMO_SECONDS = 10.0          # 「转换 Demo」截取中间片段的时长(秒)


def fps_value(display: str) -> str:
    """帧率下拉的显示值 -> 传给 ffmpeg 的 fps 参数;空串 = 保持原始帧率。"""
    if display == "23.976":
        return "24000/1001"
    if display not in FPS_CHOICES or display == FPS_CHOICES[0]:
        return ""
    return display


def human_size(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "—"


def human_duration(sec) -> str:
    try:
        sec = int(float(sec))
    except (TypeError, ValueError):
        return "—"
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


def truncate_middle(text: str, maxlen: int = 72) -> str:
    if len(text) <= maxlen:
        return text
    half = (maxlen - 1) // 2
    return text[:half] + "…" + text[-half:]


class App(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        self.settings = self._load_settings()
        ctk.set_appearance_mode("light")   # 仅浅色主题
        ctk.set_default_color_theme("blue")
        self.T = THEME

        self.title("视频转换器")
        self.geometry("1240x880")
        self.minsize(1060, 740)
        self._setup_icon()

        # ---- 运行期状态 ----
        self.queue: "queue.Queue[tuple]" = queue.Queue()
        self.media_q: "queue.Queue[tuple]" = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker = None
        self._run_active = False
        self._run_start = 0.0
        self._last_speed = ""
        self._log_h = 150
        self._applying = False
        self._last_click_idx = None
        self.selected: set = set()
        self.task_files: list = []          # 有序任务路径(运行顺序)
        self.task_meta: dict = {}           # path -> {"size","res","dur_s","probed"}
        self.task_states: dict = {}         # path -> 状态文本
        self.task_progress: dict = {}       # path -> 0..1
        self.task_errors: dict = {}         # path -> 失败原因
        self.row_widgets: dict = {}         # path -> 行内控件字典

        # ---- 编码器扫描状态 ----
        self._encoders: list = []           # 可用 EncoderSpec 列表
        self._enc_scanning = False
        self._enc_disp_to_id: dict = {}
        self._enc_id_to_disp: dict = {}
        self._rebuilding_enc = False
        self._pending_enc_id = ""
        self._enc_scanned = False          # 当前 ffmpeg 的扫描结果是否已到位
        self._ff_version = ""
        self._env_ok = False
        self.enc_name = "探测中…"

        # ---- 所有变量 ----
        s = self.settings
        self.var_ffdir = tk.StringVar(value=s.get("ffmpeg_dir", ""))
        if not self.var_ffdir.get().strip():
            f, _ = default_tool_paths()
            if f:
                self.var_ffdir.set(str(Path(f).parent))
        self.var_mode = tk.StringVar(value=s.get("mode", MODE_TV))
        if self.var_mode.get() not in (MODE_TV, MODE_MARUKO):
            self.var_mode.set(MODE_TV)
        self.var_style = tk.StringVar(value=s.get("style", DEFAULT_STYLE_KEY))
        if self.var_style.get() not in SUB_STYLES:
            self.var_style.set(DEFAULT_STYLE_KEY)
        self.var_bitrate = tk.StringVar(value=str(s.get("bitrate", 6000)))
        self.var_keep_bitrate = tk.BooleanVar(value=bool(s.get("keep_bitrate", True)))
        self.var_fps = tk.StringVar(value=s.get("fps_display", FPS_CHOICES[0]))
        if self.var_fps.get() not in FPS_CHOICES:
            self.var_fps.set(FPS_CHOICES[0])
        self.var_burn_sub = tk.BooleanVar(value=bool(s.get("burn_sub", True)))
        self.var_crf = tk.StringVar(value=str(s.get("crf", 18)))
        self.var_speed = tk.StringVar(value=s.get("speed", "medium"))
        if self.var_speed.get() not in SPEED_PRESETS:
            self.var_speed.set("medium")
        self.var_keep_res = tk.BooleanVar(value=bool(s.get("keep_res", True)))
        self.var_sub_mode = tk.StringVar(value=s.get("sub_mode_display", SUB_MODE_CHOICES[0][0]))
        if self.var_sub_mode.get() not in dict(SUB_MODE_CHOICES):
            self.var_sub_mode.set(SUB_MODE_CHOICES[0][0])
        self.var_audio = tk.StringVar(value=s.get("audio_display", AUDIO_CHOICES[0][0]))
        if self.var_audio.get() not in dict(AUDIO_CHOICES):
            self.var_audio.set(AUDIO_CHOICES[0][0])
        self.var_aac_kbps = tk.StringVar(value=str(s.get("aac_kbps", 192)))
        saved_enc = s.get("video_encoder") or LEGACY_ENC_DISPLAY.get(s.get("enc_display", ""), "auto")
        if saved_enc != "auto" and saved_enc not in converter.ENCODERS:
            saved_enc = "auto"
        self.var_enc_id = tk.StringVar(value=saved_enc)
        # 保存的编码器要等第一次扫描完成后再确认是否可用;扫描前先挂起,不能被钳成 auto
        self._pending_enc_id = saved_enc if saved_enc != "auto" else ""
        self.var_enc_disp = tk.StringVar(value="")
        self.var_status = tk.StringVar(value="就绪")
        self.var_pct = tk.StringVar(value="0%")

        self._submode_map = {d: c for d, c in SUB_MODE_CHOICES}
        self._submode_disp = {c: d for d, c in SUB_MODE_CHOICES}
        self._audio_map = {d: c for d, c in AUDIO_CHOICES}
        self._audio_disp = {c: d for d, c in AUDIO_CHOICES}

        self._build_ui()
        self._refresh_bitrate_state()
        self._bind_traces()
        self._bind_keys()
        self._setup_dnd()
        self._sync_env_status()
        self._refresh_mode_ui()
        self._sync_tasks()
        self._show_ptab("video")
        self._show_tab("log")
        self._rescan_encoders()
        if not self._env_ok:
            self.env_panel.grid()
        threading.Thread(target=self._probe_worker, daemon=True).start()
        self.after(100, self._poll_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ================= 图标资源 =================

    def _asset_path(self, *parts) -> str:
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(base, *parts)

    def _setup_icon(self) -> None:
        """窗口/任务栏图标与顶部应用栏图标;资源缺失时静默跳过,不影响启动。"""
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                    "xyblue135.tv_ffmpeg_converter")
            except Exception:
                pass
        self._icon_photo = None
        self._logo_img = None
        self._logo_small = None
        png = self._asset_path("assets", "icon-96.png")
        if os.path.isfile(png):
            try:
                self._icon_photo = tk.PhotoImage(file=png)
                self.iconphoto(True, self._icon_photo)
            except Exception:
                self._icon_photo = None
            try:
                self._logo_img = tk.PhotoImage(file=png).subsample(2)     # 96 -> 48
                self._logo_small = tk.PhotoImage(file=png).subsample(3)   # 96 -> 32
            except Exception:
                self._logo_img = None
                self._logo_small = None
        ico = self._asset_path("assets", "icon.ico")
        if os.path.isfile(ico):
            try:
                self.iconbitmap(ico)
            except Exception:
                pass

    # ================= 小控件工厂 =================

    def _f(self, size, weight=None):
        return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)

    def _optmenu(self, parent, values, var, width=160, command=None):
        T = self.T
        return ctk.CTkOptionMenu(parent, values=list(values), variable=var, width=width, height=H_CTRL,
                                 corner_radius=R_CTRL, font=UI_FONT, dropdown_font=UI_FONT,
                                 fg_color=T["field"], button_color=T["border"], button_hover_color=T["hover"],
                                 text_color=T["fg"], dropdown_fg_color=T["card"],
                                 dropdown_hover_color=T["hover"], dropdown_text_color=T["fg"],
                                 dynamic_resizing=False, command=command)

    def _switch(self, parent, text, var):
        T = self.T
        return ctk.CTkSwitch(parent, text=text, variable=var, font=UI_FONT, text_color=T["fg"],
                             fg_color=T["border"], progress_color=T["accent"],
                             button_color="#ffffff", button_hover_color="#ffffff",
                             switch_width=36, switch_height=18)

    def _entry(self, parent, var, width=90, justify="center"):
        T = self.T
        return ctk.CTkEntry(parent, textvariable=var, width=width, height=H_CTRL, corner_radius=R_CTRL,
                            font=UI_FONT, fg_color=T["field"], border_color=T["border"], border_width=1,
                            text_color=T["fg"], justify=justify)

    def _btn(self, parent, text, command, kind="ghost", width=84, height=30, font=None):
        T = self.T
        if kind == "primary":
            kw = dict(fg_color=T["accent"], hover_color=T["accent_hi"], text_color="#ffffff")
        elif kind == "soft":
            kw = dict(fg_color=T["accent_soft"], hover_color=T["accent_soft"], text_color=T["accent_hi"])
        else:
            kw = dict(fg_color=T["field"], hover_color=T["hover"], text_color=T["fg"])
        return ctk.CTkButton(parent, text=text, command=command, width=width, height=height,
                             corner_radius=R_CTRL, font=font or UI_FONT, **kw)

    def _lbl(self, parent, text="", font=UI_FONT, color="fg", **kw):
        return ctk.CTkLabel(parent, text=text, font=font, text_color=self.T[color], **kw)

    # ================= 界面构建 =================

    def _build_ui(self) -> None:
        T = self.T
        for w in self.winfo_children():
            w.destroy()
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # ---------- ① 顶部应用栏 ----------
        bar = tk.Frame(self, bg=T["card"], height=56)
        bar.grid(row=0, column=0, sticky="ew")
        bar.grid_propagate(False)

        left = ctk.CTkFrame(bar, fg_color="transparent")
        left.pack(side="left", padx=(16, 0), pady=10)
        if self._logo_small is not None:
            tk.Label(left, image=self._logo_small, bg=T["card"], bd=0,
                     highlightthickness=0).pack(side="left")
        ctk.CTkLabel(left, text="视频转换器", font=self._f(15, "bold"), text_color=T["fg"]).pack(side="left", padx=(10, 0))
        ctk.CTkLabel(left, text="FFmpeg 转码", font=SMALL_FONT, text_color=T["faint"]).pack(side="left", padx=(8, 0))

        seg = ctk.CTkFrame(bar, fg_color=T["field"], corner_radius=8)
        seg.pack(side="left", padx=(28, 0))
        self.mode_btns = {}
        for label, key in (("老电视兼容", MODE_TV), ("小丸压制", MODE_MARUKO)):
            b = ctk.CTkButton(seg, text=label, width=92, height=28, corner_radius=6, font=UI_FONT,
                              fg_color="transparent", hover_color=T["hover"], text_color=T["muted"],
                              command=lambda k=key: self.var_mode.set(k))
            b.pack(side="left", padx=2, pady=2)
            self.mode_btns[key] = b

        self.btn_env = ctk.CTkButton(bar, text="检测中…", width=168, height=30, corner_radius=8,
                                     font=SMALL_FONT, fg_color=T["field"], hover_color=T["hover"],
                                     text_color=T["muted"], command=self._toggle_env)
        self.btn_env.pack(side="right", padx=(0, 16))
        tk.Frame(bar, bg=T["border"], height=1).place(x=0, y=55, relwidth=1.0)

        # ---------- 环境设置面板(默认折叠) ----------
        self.env_panel = ctk.CTkFrame(self, fg_color=T["panel"], corner_radius=0)
        self.env_panel.grid(row=1, column=0, sticky="ew")
        inner = ctk.CTkFrame(self.env_panel, fg_color="transparent")
        inner.pack(fill="x", padx=16, pady=(10, 8))
        row = ctk.CTkFrame(inner, fg_color="transparent")
        row.pack(fill="x")
        ctk.CTkLabel(row, text="FFmpeg 目录", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(0, 10))
        self.ent_ffdir = ctk.CTkEntry(row, textvariable=self.var_ffdir, height=H_CTRL, corner_radius=R_CTRL,
                                      font=SMALL_FONT, fg_color=T["card"], border_color=T["border"],
                                      border_width=1, text_color=T["fg"])
        self.ent_ffdir.pack(side="left", fill="x", expand=True)
        self.ent_ffdir.bind("<Return>", lambda e: self._apply_ffdir_change())
        self._btn(row, "浏览…", self._browse_ffdir, width=70).pack(side="left", padx=(10, 6))
        self._btn(row, "重新检测", self._apply_ffdir_change, width=80).pack(side="left")
        self.lbl_env_hint = ctk.CTkLabel(inner, text="", font=SMALL_FONT, text_color=T["muted"],
                                         anchor="w", justify="left", wraplength=1120)
        self.lbl_env_hint.pack(fill="x", pady=(6, 0))
        tk.Frame(self.env_panel, bg=T["border"], height=1).pack(fill="x")
        self.env_panel.grid_remove()

        # ---------- 主区域 ----------
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=2, column=0, sticky="nsew", padx=16, pady=(12, 12))
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(0, weight=1, minsize=150)
        self.main = main
        main.bind("<Configure>", self._fit_log)

        self._build_tasks_card(main)
        self._build_params_card(main)
        self._build_control_card(main)
        self._build_log_panel(main)

    # ---------- ② 任务区 ----------

    def _build_tasks_card(self, main) -> None:
        T = self.T
        card = ctk.CTkFrame(main, fg_color=T["card"], corner_radius=R_CARD)
        card.grid(row=0, column=0, sticky="nsew")
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 8))
        ctk.CTkLabel(head, text="任务列表", font=self._f(13, "bold"), text_color=T["fg"]).pack(side="left")
        self.lbl_count = ctk.CTkLabel(head, text="", font=SMALL_FONT, text_color=T["muted"])
        self.lbl_count.pack(side="left", padx=(10, 0))

        self.btn_clear = self._btn(head, "清空", self._clear_tasks, width=60)
        self.btn_clear.pack(side="right")
        self.btn_remove = self._btn(head, "移除选中", lambda: self._remove_paths(self.selected), width=92)
        self.btn_remove.pack(side="right", padx=(0, 6))
        self.btn_add_folder = self._btn(head, "添加文件夹", self._add_folder, width=88)
        self.btn_add_folder.pack(side="right", padx=(0, 6))
        self.btn_add_file = self._btn(head, "添加文件", self._add_files, width=78)
        self.btn_add_file.pack(side="right", padx=(0, 6))

        area = ctk.CTkFrame(card, fg_color="transparent")
        area.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 8))
        self.task_area = area

        # 空态拖放区
        self.empty_state = ctk.CTkFrame(area, fg_color=T["panel"], corner_radius=8)
        ez = ctk.CTkFrame(self.empty_state, fg_color="transparent")
        ez.place(relx=0.5, rely=0.5, anchor="center")
        self.lbl_empty1 = ctk.CTkLabel(ez, text="把视频文件拖到这里", font=self._f(15, "bold"), text_color=T["fg"])
        self.lbl_empty1.pack()
        self.lbl_empty2 = ctk.CTkLabel(ez, text="", font=SMALL_FONT, text_color=T["muted"])
        self.lbl_empty2.pack(pady=(4, 14))
        eb = ctk.CTkFrame(ez, fg_color="transparent")
        eb.pack()
        self._btn(eb, "添加文件", self._add_files, kind="primary", width=104, height=32).pack(side="left", padx=4)
        self._btn(eb, "添加文件夹", self._add_folder, width=104, height=32).pack(side="left", padx=4)

        # 任务行容器
        self.list_wrap = ctk.CTkScrollableFrame(area, fg_color=T["card"], corner_radius=0,
                                                scrollbar_button_color=T["border"],
                                                scrollbar_button_hover_color=T["faint"])
        self.task_list = self.list_wrap

    # ---------- ③ 参数区 ----------

    def _build_params_card(self, main) -> None:
        T = self.T
        card = ctk.CTkFrame(main, fg_color=T["card"], corner_radius=R_CARD)
        card.grid(row=1, column=0, sticky="ew", pady=(12, 0))

        head = ctk.CTkFrame(card, fg_color="transparent")
        head.pack(fill="x", padx=14, pady=(10, 6))
        ctk.CTkLabel(head, text="转换参数", font=self._f(13, "bold"), text_color=T["fg"]).pack(side="left")

        tabbar = ctk.CTkFrame(card, fg_color="transparent")
        tabbar.pack(fill="x", padx=14)
        self.ptab_btns = {}
        for key, label in PARAM_TABS:
            b = ctk.CTkButton(tabbar, text=label, width=64, height=28, corner_radius=6, font=UI_FONT,
                              fg_color="transparent", hover_color=T["hover"], text_color=T["muted"],
                              command=lambda k=key: self._show_ptab(k))
            b.pack(side="left", padx=(0, 4))
            self.ptab_btns[key] = b

        host = ctk.CTkFrame(card, fg_color="transparent")
        host.pack(fill="x", padx=14, pady=(6, 12))
        self.tab_video = ctk.CTkFrame(host, fg_color="transparent")
        self.tab_sub = ctk.CTkFrame(host, fg_color="transparent")
        self.tab_audio = ctk.CTkFrame(host, fg_color="transparent")
        self._build_tab_video(self.tab_video)
        self._build_tab_sub(self.tab_sub)
        self._build_tab_audio(self.tab_audio)

    def _build_tab_video(self, tab) -> None:
        T = self.T
        row = ctk.CTkFrame(tab, fg_color="transparent")
        row.pack(fill="x")
        ctk.CTkLabel(row, text="编码器", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(0, 8))
        self.opt_enc = ctk.CTkOptionMenu(row, values=["正在扫描可用编码器…"], variable=self.var_enc_disp,
                                         width=236, height=H_CTRL, corner_radius=R_CTRL, font=UI_FONT,
                                         dropdown_font=UI_FONT, fg_color=T["field"],
                                         button_color=T["border"], button_hover_color=T["hover"],
                                         text_color=T["fg"], dropdown_fg_color=T["card"],
                                         dropdown_hover_color=T["hover"], dropdown_text_color=T["fg"],
                                         dynamic_resizing=False, command=self._on_enc_selected)
        self.opt_enc.pack(side="left")

        # 老电视模式:码率(默认保持原始码率)
        self.tv_video_ctl = ctk.CTkFrame(row, fg_color="transparent")
        ctk.CTkLabel(self.tv_video_ctl, text="码率", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(18, 8))
        self.sw_keep_bitrate = self._switch(self.tv_video_ctl, "保持原始码率", self.var_keep_bitrate)
        self.sw_keep_bitrate.pack(side="left")
        self.ent_bitrate = self._entry(self.tv_video_ctl, self.var_bitrate, width=72)
        self.ent_bitrate.pack(side="left", padx=(10, 0))
        self.lbl_bitrate_unit = ctk.CTkLabel(self.tv_video_ctl, text="kbps", font=SMALL_FONT, text_color=T["muted"])
        self.lbl_bitrate_unit.pack(side="left", padx=(4, 0))
        self.err_bitrate = ctk.CTkLabel(self.tv_video_ctl, text="", font=SMALL_FONT, text_color=T["err"])
        self.err_bitrate.pack(side="left", padx=(6, 0))
        ctk.CTkLabel(self.tv_video_ctl, text="输出 1920×1080", font=SMALL_FONT,
                     text_color=T["faint"]).pack(side="left", padx=(14, 0))

        # 小丸模式:CRF + 速度 + 保持原分辨率
        self.mk_video_ctl = ctk.CTkFrame(row, fg_color="transparent")
        ctk.CTkLabel(self.mk_video_ctl, text="CRF", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(18, 6))
        self.ent_crf = self._entry(self.mk_video_ctl, self.var_crf, width=52)
        self.ent_crf.pack(side="left")
        self.err_crf = ctk.CTkLabel(self.mk_video_ctl, text="", font=SMALL_FONT, text_color=T["err"])
        self.err_crf.pack(side="left", padx=(4, 0))
        ctk.CTkLabel(self.mk_video_ctl, text="速度", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(12, 6))
        self.opt_speed = self._optmenu(self.mk_video_ctl, SPEED_PRESETS, self.var_speed, width=104)
        self.opt_speed.pack(side="left")
        self.sw_keep_res = self._switch(self.mk_video_ctl, "保持原分辨率", self.var_keep_res)
        self.sw_keep_res.pack(side="left", padx=(14, 0))
        ctk.CTkLabel(self.mk_video_ctl, text="关=压到 1920×1080 信箱", font=SMALL_FONT,
                     text_color=T["faint"]).pack(side="left", padx=(8, 0))

        # 第二行:帧率(两种模式共用,默认保持原始帧率)
        row2 = ctk.CTkFrame(tab, fg_color="transparent")
        row2.pack(fill="x", pady=(10, 0))
        ctk.CTkLabel(row2, text="帧率", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(0, 8))
        self.opt_fps = self._optmenu(row2, FPS_CHOICES, self.var_fps, width=132)
        self.opt_fps.pack(side="left")
        self.lbl_fps_hint = ctk.CTkLabel(row2, text="", font=SMALL_FONT, text_color=T["faint"])
        self.lbl_fps_hint.pack(side="left", padx=(10, 0))

        self.lbl_enc_desc = ctk.CTkLabel(tab, text="", font=SMALL_FONT, text_color=T["muted"],
                                         anchor="w", justify="left", wraplength=980)
        self.lbl_enc_desc.pack(fill="x", pady=(8, 0))

    def _refresh_bitrate_state(self) -> None:
        """「保持原始码率」开关控制码率输入框可用状态。"""
        if not hasattr(self, "ent_bitrate"):
            return
        T = self.T
        keep = bool(self.var_keep_bitrate.get())
        self.ent_bitrate.configure(state="disabled" if keep else "normal",
                                   border_color=T["border"])
        self.lbl_bitrate_unit.configure(text_color=T["faint"] if keep else T["muted"])
        if keep:
            self.err_bitrate.configure(text="")
        else:
            self._validate_fields()

    def _build_tab_sub(self, tab) -> None:
        T = self.T
        row = ctk.CTkFrame(tab, fg_color="transparent")
        row.pack(fill="x")
        # 电视模式
        self.tv_sub_ctl = ctk.CTkFrame(row, fg_color="transparent")
        self.sw_burn = self._switch(self.tv_sub_ctl, "烧录字幕(简体中文优先)", self.var_burn_sub)
        self.sw_burn.pack(side="left")
        ctk.CTkLabel(self.tv_sub_ctl, text="样式", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(18, 6))
        self.opt_style_tv = self._optmenu(self.tv_sub_ctl, list(SUB_STYLES), self.var_style, width=236)
        self.opt_style_tv.pack(side="left")
        # 小丸模式
        self.mk_sub_ctl = ctk.CTkFrame(row, fg_color="transparent")
        ctk.CTkLabel(self.mk_sub_ctl, text="处理方式", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(0, 6))
        self.opt_submode = self._optmenu(self.mk_sub_ctl, [d for d, _ in SUB_MODE_CHOICES], self.var_sub_mode, width=168)
        self.opt_submode.pack(side="left")
        ctk.CTkLabel(self.mk_sub_ctl, text="样式(烧录时生效)", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(18, 6))
        self.opt_style_mk = self._optmenu(self.mk_sub_ctl, list(SUB_STYLES), self.var_style, width=236)
        self.opt_style_mk.pack(side="left")
        self.lbl_style_desc = ctk.CTkLabel(tab, text="", font=SMALL_FONT, text_color=T["muted"],
                                           anchor="w", justify="left", wraplength=980)
        self.lbl_style_desc.pack(fill="x", pady=(8, 0))

    def _build_tab_audio(self, tab) -> None:
        T = self.T
        row = ctk.CTkFrame(tab, fg_color="transparent")
        row.pack(fill="x")
        self.tv_audio_ctl = ctk.CTkFrame(row, fg_color="transparent")
        ctk.CTkLabel(self.tv_audio_ctl, text="老电视模式音频固定为自动处理:源音频是 AAC 立体声时直接复制(无损),"
                                            "否则转码为 AAC 192k 立体声(5.1 自动下混)。",
                     font=SMALL_FONT, text_color=T["muted"]).pack(side="left")
        self.mk_audio_ctl = ctk.CTkFrame(row, fg_color="transparent")
        ctk.CTkLabel(self.mk_audio_ctl, text="音频处理", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(0, 6))
        self.opt_audio = self._optmenu(self.mk_audio_ctl, [d for d, _ in AUDIO_CHOICES], self.var_audio, width=168)
        self.opt_audio.pack(side="left")
        ctk.CTkLabel(self.mk_audio_ctl, text="AAC 码率", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(18, 6))
        self.ent_aac = self._entry(self.mk_audio_ctl, self.var_aac_kbps, width=60)
        self.ent_aac.pack(side="left")
        ctk.CTkLabel(self.mk_audio_ctl, text="kbps", font=SMALL_FONT, text_color=T["muted"]).pack(side="left", padx=(4, 0))
        self.err_aac = ctk.CTkLabel(self.mk_audio_ctl, text="", font=SMALL_FONT, text_color=T["err"])
        self.err_aac.pack(side="left", padx=(6, 0))
        self.lbl_audio_desc = ctk.CTkLabel(tab, text="", font=SMALL_FONT, text_color=T["muted"],
                                           anchor="w", justify="left", wraplength=980)
        self.lbl_audio_desc.pack(fill="x", pady=(8, 0))

    # ---------- ④ 控制区 ----------

    def _build_control_card(self, main) -> None:
        T = self.T
        ctrl = ctk.CTkFrame(main, fg_color=T["card"], corner_radius=R_CARD)
        ctrl.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        r1 = ctk.CTkFrame(ctrl, fg_color="transparent")
        r1.pack(fill="x", padx=14, pady=(12, 6))
        self.btn_start = self._btn(r1, "开始转换", self._start, kind="primary", width=124,
                                   height=H_PRIMARY, font=self._f(14, "bold"))
        self.btn_start.pack(side="left")
        self.btn_demo = self._btn(r1, "转换 Demo", self._start_demo, kind="soft", width=104,
                                  height=H_PRIMARY)
        self.btn_demo.pack(side="left", padx=(8, 0))
        self.btn_retry = self._btn(r1, "重试失败", self._retry_failed, width=84, height=H_PRIMARY)
        self.btn_retry.pack(side="left", padx=(8, 0))
        self.btn_cancel = self._btn(r1, "取消", self._cancel, width=68, height=H_PRIMARY)
        self.btn_cancel.pack(side="left", padx=(8, 0))
        self.progress = ctk.CTkProgressBar(r1, height=8, corner_radius=4, progress_color=T["accent"],
                                           fg_color=T["field"])
        self.progress.pack(side="left", fill="x", expand=True, padx=(16, 12))
        self.progress.set(0)
        ctk.CTkLabel(r1, textvariable=self.var_pct, font=SMALL_FONT, text_color=T["muted"],
                     width=40, anchor="e").pack(side="left")
        r2 = ctk.CTkFrame(ctrl, fg_color="transparent")
        r2.pack(fill="x", padx=14, pady=(0, 10))
        self.lbl_status = ctk.CTkLabel(r2, textvariable=self.var_status, font=SMALL_FONT,
                                       text_color=T["muted"], anchor="w")
        self.lbl_status.pack(side="left")
        self.lbl_time = ctk.CTkLabel(r2, text="", font=SMALL_FONT, text_color=T["muted"], anchor="e")
        self.lbl_time.pack(side="right")

    # ---------- ⑤ 底部日志 ----------

    def _build_log_panel(self, main) -> None:
        T = self.T
        self.log_handle = ctk.CTkFrame(main, height=4, corner_radius=2, fg_color=T["border"])
        self.log_handle.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        try:
            self.log_handle._canvas.configure(cursor="sb_v_double_arrow")
        except Exception:
            pass
        self.log_handle.bind("<Button-1>", self._log_drag_start, add="+")
        self.log_handle.bind("<B1-Motion>", self._log_drag, add="+")

        head = ctk.CTkFrame(main, fg_color="transparent")
        head.grid(row=4, column=0, sticky="ew", pady=(8, 6))
        self.tab_log_btn = ctk.CTkButton(head, text="运行日志", width=88, height=28, corner_radius=6,
                                         font=UI_FONT, command=lambda: self._show_tab("log"))
        self.tab_log_btn.pack(side="left")
        self.tab_cmd_btn = ctk.CTkButton(head, text="命令预览与解释", width=124, height=28, corner_radius=6,
                                         font=UI_FONT, command=lambda: self._show_tab("cmd"))
        self.tab_cmd_btn.pack(side="left", padx=(6, 0))
        self.btn_fold = self._btn(head, "收起 ▾", self._toggle_log, width=68, height=28, font=SMALL_FONT)
        self.btn_fold.pack(side="right")
        self.btn_clear_log = self._btn(head, "清空", self._clear_log, width=56, height=28, font=SMALL_FONT)
        self.btn_clear_log.pack(side="right", padx=(0, 6))
        self.btn_copy = self._btn(head, "复制", self._copy_active, width=56, height=28, font=SMALL_FONT)
        self.btn_copy.pack(side="right", padx=(0, 6))

        self.log_wrap = ctk.CTkFrame(main, height=self._log_h, corner_radius=0, fg_color="transparent")
        self.log_wrap.grid(row=5, column=0, sticky="nsew")
        self.log_wrap.grid_propagate(False)
        self.log_wrap.grid_rowconfigure(0, weight=1)
        self.log_wrap.grid_columnconfigure(0, weight=1)
        panel = ctk.CTkFrame(self.log_wrap, fg_color=T["card"], corner_radius=R_CARD)
        panel.grid(row=0, column=0, sticky="nsew")
        panel.grid_rowconfigure(0, weight=1)
        panel.grid_columnconfigure(0, weight=1)
        content = ctk.CTkFrame(panel, fg_color=T["log_bg"], corner_radius=8)
        content.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        content.grid_rowconfigure(0, weight=1)
        content.grid_columnconfigure(0, weight=1)

        self.log_text = ctk.CTkTextbox(content, font=ctk.CTkFont(family="Consolas", size=12),
                                       fg_color=T["log_bg"], text_color=T["log_fg"], wrap="word")
        log_inner = getattr(self.log_text, "_textbox", self.log_text)
        for tag, color in [("step", T["accent"]), ("ok", T["ok"]), ("err", T["err"]),
                           ("warn", T["warn"]), ("dim", T["muted"]), ("normal", T["log_fg"])]:
            log_inner.tag_config(tag, foreground=color)

        self.cmd_text = ctk.CTkTextbox(content, font=ctk.CTkFont(family="Consolas", size=12),
                                       fg_color=T["log_bg"], text_color=T["log_fg"], wrap="none")
        cmd_inner = getattr(self.cmd_text, "_textbox", self.cmd_text)
        cmd_inner.tag_config("h1", foreground=T["fg"], font=("Consolas", 12, "bold"))
        cmd_inner.tag_config("cmd", foreground=T["accent_hi"], lmargin1=14, lmargin2=14)
        cmd_inner.tag_config("exp", foreground=T["muted"], lmargin1=14, lmargin2=14)
        cmd_inner.tag_config("gap", font=MONO_FONT)

    # ================= 环境检测 / 编码器扫描 =================

    def _tools(self):
        d = self.var_ffdir.get().strip()
        if d:
            return os.path.join(d, "ffmpeg.exe"), os.path.join(d, "ffprobe.exe")
        return default_tool_paths()

    def _toggle_env(self) -> None:
        if self.env_panel.winfo_ismapped():
            self.env_panel.grid_remove()
        else:
            self.env_panel.grid()

    def _browse_ffdir(self) -> None:
        cur = self.var_ffdir.get().strip()
        d = filedialog.askdirectory(title="选择 FFmpeg 所在目录(需同时含 ffmpeg.exe 与 ffprobe.exe)",
                                    initialdir=cur if os.path.isdir(cur) else None)
        if d:
            self.var_ffdir.set(d)
            self._apply_ffdir_change()

    def _apply_ffdir_change(self) -> None:
        f = self.var_ffdir.get().strip()
        if f and os.path.isfile(f):          # 允许直接填 ffmpeg.exe 的完整路径
            self.var_ffdir.set(os.path.dirname(f))
        self._rescan_encoders()

    def _sync_env_status(self) -> None:
        T = self.T
        ffmpeg, ffprobe = self._tools()
        ok = os.path.isfile(ffmpeg) and os.path.isfile(ffprobe)
        self._env_ok = ok
        self.btn_env.configure(text="FFmpeg 就绪  ▾" if ok else "FFmpeg 未找到  ▾",
                               text_color=T["ok"] if ok else T["err"])
        self._refresh_env_hint()

    def _refresh_env_hint(self) -> None:
        T = self.T
        ffmpeg, ffprobe = self._tools()
        missing = [n for n, p in (("ffmpeg.exe", ffmpeg), ("ffprobe.exe", ffprobe)) if not os.path.isfile(p)]
        if missing:
            self.lbl_env_hint.configure(
                text="未找到 %s —— 请选择同时包含 ffmpeg.exe 与 ffprobe.exe 的目录(当前:%s)"
                     % (" / ".join(missing), os.path.dirname(ffmpeg) or "未设置"),
                text_color=T["err"])
            return
        if self._enc_scanning:
            self.lbl_env_hint.configure(text="FFmpeg 已找到,正在扫描可用编码器…(逐个试编,几秒钟)", text_color=T["muted"])
            return
        hw = [s for s in self._encoders if s.hw]
        hw_txt = "、".join(s.label.split(" · ")[0] for s in hw) or "无"
        self.lbl_env_hint.configure(
            text="FFmpeg %s · ffprobe 就绪 · 扫描到可用编码器 %d 个 · 硬件编码:%s"
                 % (self._ff_version or "?", len(self._encoders), hw_txt),
            text_color=T["muted"])

    def _rescan_encoders(self) -> None:
        self._sync_env_status()
        ffmpeg, _ = self._tools()
        if not os.path.isfile(ffmpeg):
            self._encoders = []
            self._enc_scanning = False
            self._ff_version = ""
            self._rebuild_encoder_menu()
            self._refresh_env_hint()
            return
        self._enc_scanning = True
        self._enc_scanned = False
        self._ff_version = ""
        self._rebuild_encoder_menu()
        self._refresh_env_hint()
        threading.Thread(target=self._scan_worker, args=(ffmpeg,), daemon=True).start()

    def _scan_worker(self, ffmpeg: str) -> None:
        ver = ""
        try:
            r = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True, errors="replace",
                               timeout=15, creationflags=converter._NO_WINDOW)
            first = (r.stdout or "").strip().splitlines()[0] if r.stdout else ""
            ver = first.replace("ffmpeg version ", "").split(" ")[0]
        except Exception:
            pass
        try:
            specs = converter.scan_encoders(ffmpeg)
        except Exception:
            specs = []
        self.queue.put(("encoders", (ffmpeg, specs, ver)))

    def _allowed_enc_ids(self):
        ids = ["auto"]
        for s in self._encoders:
            if self.var_mode.get() == MODE_TV and not s.tv_ok:
                continue
            ids.append(s.id)
        return ids

    def _rebuild_encoder_menu(self) -> None:
        ids = self._allowed_enc_ids()
        disp_to_id, id_to_disp = {}, {}
        auto_disp = "自动(优先硬编)" if self.var_mode.get() == MODE_TV else "自动(x264 8bit)"
        for eid in ids:
            disp = auto_disp if eid == "auto" else converter.ENCODERS[eid].label
            disp_to_id[disp] = eid
            id_to_disp[eid] = disp
        self._enc_disp_to_id = disp_to_id
        self._enc_id_to_disp = id_to_disp
        cur = self.var_enc_id.get()
        if cur not in id_to_disp:
            pending = self._pending_enc_id
            if pending and pending in id_to_disp:
                # 扫描结果确认保存的编码器可用:恢复选择
                cur = pending
                self._pending_enc_id = ""
                self._rebuilding_enc = True
                try:
                    self.var_enc_id.set(cur)
                finally:
                    self._rebuilding_enc = False
            elif pending and not self._enc_scanned:
                # 扫描还没出结果:菜单先显示自动,var_enc_id 保留原选择,扫描完再定夺
                cur = "auto"
            else:
                self._pending_enc_id = ""
                cur = "auto"
                self._rebuilding_enc = True
                try:
                    self.var_enc_id.set(cur)
                finally:
                    self._rebuilding_enc = False
        else:
            self._pending_enc_id = ""
        self.opt_enc.configure(values=list(disp_to_id.keys()))
        self._rebuilding_enc = True
        try:
            self.var_enc_disp.set(id_to_disp[cur])
        finally:
            self._rebuilding_enc = False
        self._refresh_enc_ui()

    def _on_enc_selected(self, choice: str) -> None:
        eid = self._enc_disp_to_id.get(choice)
        if eid:
            self.var_enc_id.set(eid)

    def _refresh_enc_ui(self) -> None:
        if not hasattr(self, "lbl_enc_desc"):
            return
        T = self.T
        ffmpeg, _ = self._tools()
        if not os.path.isfile(ffmpeg):
            self.enc_name = "未就绪(未找到 ffmpeg)"
            self.lbl_enc_desc.configure(text="未找到 ffmpeg.exe,无法扫描编码器。请点右上角「FFmpeg 未找到」展开环境设置。",
                                        text_color=T["err"])
            return
        if self._enc_scanning:
            self.enc_name = "正在扫描可用编码器…"
            self.lbl_enc_desc.configure(text="正在逐个试编探测可用编码器(硬件编码必须实测通过才会列出)…", text_color=T["muted"])
            return
        eid = self.var_enc_id.get()
        mode = self.var_mode.get()
        if eid == "auto":
            if mode == MODE_TV:
                has_nv = any(s.id == "h264_nvenc" for s in self._encoders)
                if has_nv:
                    self.enc_name = "NVIDIA 硬编 (h264_nvenc)"
                    text = "自动:优先用检测到的 NVIDIA 硬编 h264_nvenc;没有 N 卡时自动回退 x264 软编。"
                else:
                    self.enc_name = "软件编码 (libx264)"
                    text = "自动:当前未检测到可用的 NVIDIA 硬编,使用 x264 软编(所有设备可播,速度取决于 CPU)。"
            else:
                self.enc_name = "x264 8bit"
                text = "自动:小丸模式默认用 x264 8bit(CRF 恒定质量),兼容性最好、最稳。"
            self.lbl_enc_desc.configure(text=text, text_color=T["muted"])
            return
        spec = converter.encoder_spec(eid)
        if spec is None:
            self.enc_name = "—"
            self.lbl_enc_desc.configure(text="", text_color=T["muted"])
            return
        self.enc_name = spec.log_name if mode == MODE_TV else (spec.qname or spec.label)
        kind = "硬件编码" if spec.hw else "软件编码"
        self.lbl_enc_desc.configure(
            text="%s · %s · %s —— %s" % (spec.vendor, spec.codec, kind, spec.desc),
            text_color=T["muted"])

    # ================= 参数区交互 =================

    def _show_ptab(self, key: str) -> None:
        T = self.T
        self._ptab = key
        for k, btn in self.ptab_btns.items():
            sel = (k == key)
            btn.configure(fg_color=T["accent_soft"] if sel else "transparent",
                          text_color=T["accent_hi"] if sel else T["muted"],
                          font=(self._f(12, "bold") if sel else UI_FONT))
        for k, frame in (("video", self.tab_video), ("sub", self.tab_sub), ("audio", self.tab_audio)):
            if k == key:
                frame.pack(fill="x", anchor="w")
            else:
                frame.pack_forget()

    def _bind_traces(self) -> None:
        for v in (self.var_style, self.var_bitrate, self.var_keep_bitrate, self.var_fps,
                  self.var_burn_sub, self.var_crf, self.var_speed, self.var_keep_res,
                  self.var_sub_mode, self.var_audio, self.var_aac_kbps):
            v.trace_add("write", self._on_param_changed)
        self.var_enc_id.trace_add("write", self._on_enc_id_change)
        self.var_mode.trace_add("write", lambda *a: self._on_mode_change())
        self.var_keep_bitrate.trace_add("write", lambda *a: self._refresh_bitrate_state())

    def _on_enc_id_change(self, *a) -> None:
        if self._rebuilding_enc:
            return
        self._pending_enc_id = ""
        eid = self.var_enc_id.get()
        if eid in self._enc_id_to_disp:
            disp = self._enc_id_to_disp[eid]
            if self.var_enc_disp.get() != disp:
                self._rebuilding_enc = True
                try:
                    self.var_enc_disp.set(disp)
                finally:
                    self._rebuilding_enc = False
            self._refresh_enc_ui()
        elif not self._enc_scanning:
            # 不在当前模式的可选列表里(如老电视模式选到 10bit x264):钳回 auto
            self._rebuild_encoder_menu()
        else:
            self._refresh_enc_ui()
        self._on_param_changed()

    def _on_param_changed(self, *a) -> None:
        if not hasattr(self, "ent_bitrate"):
            return
        self._validate_fields()
        self._refresh_dep_labels()
        self._update_preview()

    def _on_mode_change(self) -> None:
        self._refresh_mode_ui()
        self._on_param_changed()

    def _refresh_mode_ui(self) -> None:
        """按当前模式切换:分段按钮样式 + 各页签里 tv/mk 控件的显隐 + 编码器可选列表。"""
        T = self.T
        mode = self.var_mode.get()
        maruko = mode == MODE_MARUKO
        for key, btn in self.mode_btns.items():
            sel = (key == mode)
            btn.configure(fg_color=T["card"] if sel else "transparent",
                          text_color=T["accent_hi"] if sel else T["muted"],
                          font=(self._f(12, "bold") if sel else UI_FONT))

        def swap(tv_w, mk_w, pack_kw):
            tv_w.pack_forget()
            mk_w.pack_forget()
            (mk_w if maruko else tv_w).pack(**pack_kw)

        swap(self.tv_video_ctl, self.mk_video_ctl, {"side": "left"})
        swap(self.tv_sub_ctl, self.mk_sub_ctl, {"side": "left"})
        swap(self.tv_audio_ctl, self.mk_audio_ctl, {"side": "left"})
        self._rebuild_encoder_menu()
        self._refresh_dep_labels()

    def _refresh_dep_labels(self) -> None:
        if not hasattr(self, "lbl_style_desc"):
            return
        T = self.T
        key = self.var_style.get()
        s = SUB_STYLES.get(key, SUB_STYLES[DEFAULT_STYLE_KEY])
        style_txt = "样式「%s」:字体 %s。%s" % (key, style_desc(s), "")
        if self.var_mode.get() == MODE_MARUKO and self._submode_map.get(self.var_sub_mode.get()) != "burn":
            style_txt += " (当前未选「烧录进画面」,样式不生效)"
        self.lbl_style_desc.configure(text=style_txt.strip())
        aud = self._audio_map.get(self.var_audio.get(), "copy")
        if aud == "copy":
            self.lbl_audio_desc.configure(
                text="原样复制:音频流不重新编码、零损失;源是 AC3/DTS 等格式时 MKV 内仍保留原格式,少数老盒子可能不识别。")
        else:
            self.lbl_audio_desc.configure(
                text="压制 AAC:统一转成 AAC 立体声(5.1 自动下混),兼容性最好,但会有一次有损转码。")
        fps = fps_value(self.var_fps.get())
        if fps:
            self.lbl_fps_hint.configure(text="统一按 %s fps 重采样(丢帧/补帧),音频不变" % self.var_fps.get())
        else:
            self.lbl_fps_hint.configure(text="保持原始帧率:不做帧率转换")
        if self.var_mode.get() == MODE_MARUKO:
            burn = self._submode_map.get(self.var_sub_mode.get()) == "burn"
            self.opt_style_mk.configure(state="normal" if burn else "disabled")

    def _show_tab(self, name: str) -> None:
        T = self.T
        self._active_tab = name
        for btn, key in ((self.tab_log_btn, "log"), (self.tab_cmd_btn, "cmd")):
            sel = (key == name)
            btn.configure(fg_color=T["accent_soft"] if sel else "transparent",
                          text_color=T["accent_hi"] if sel else T["muted"],
                          hover_color=T["accent_soft"] if sel else T["hover"],
                          font=(self._f(12, "bold") if sel else UI_FONT))
        if name == "log":
            self.cmd_text.grid_remove()
            self.log_text.grid(row=0, column=0, sticky="nsew")
        else:
            self.log_text.grid_remove()
            self.cmd_text.grid(row=0, column=0, sticky="nsew")
        self.btn_clear_log.configure(state="normal" if name == "log" else "disabled")

    # ================= 任务列表 =================

    def _dnd_active(self) -> bool:
        return getattr(self, "_dnd_ok", False)

    def _setup_dnd(self) -> None:
        """CTk 不继承 tkinterdnd2 的混入类,把所需方法绑定到实例后注册拖放。"""
        self._dnd_ok = False
        if DND_OK:
            try:
                TD = tkinterdnd2.TkinterDnD
                TD._require(self)
                for name in ("_dnd_bind", "_substitute_dnd"):
                    setattr(self, name, getattr(TD.Tk, name).__get__(self))
                self._subst_format_str_dnd = TD.Tk._subst_format_str_dnd
                TD.Tk.drop_target_register(self, "*")
                TD.Tk.dnd_bind(self, "<<Drop>>", self._on_drop)
                self._dnd_ok = True
            except Exception:
                self._dnd_ok = False
        support = "支持 MKV / MP4 / TS / M2TS / AVI / WMV / FLV / MOV / WEBM"
        if self._dnd_ok:
            self.lbl_empty2.configure(text="或点击下方按钮添加文件夹/文件 · " + support)
        else:
            self.lbl_empty2.configure(text="点击下方按钮添加 · " + support + "(未安装拖拽组件)")

    def _on_drop(self, event) -> None:
        data = getattr(event, "data", "")
        try:
            paths = list(data) if isinstance(data, (tuple, list)) else list(self.tk.splitlist(data))
        except Exception:
            return
        self._append_paths(paths)

    def _add_files(self) -> None:
        paths = filedialog.askopenfilenames(
            title="选择视频文件",
            filetypes=[("视频文件", "*.mkv *.mp4 *.ts *.m2ts *.avi *.wmv *.flv *.mov *.webm *.mpg *.mpeg"),
                       ("所有文件", "*.*")])
        if paths:
            self._append_paths(paths)

    def _add_folder(self) -> None:
        d = filedialog.askdirectory(title="选择文件夹(取其中第一层的视频)")
        if d:
            self._append_paths([d])

    def _append_paths(self, paths) -> None:
        existing = set(self.task_files)
        added = 0
        for p in collect_videos(list(paths)):
            if p in existing:
                continue
            existing.add(p)
            self.task_files.append(p)
            self.task_states.setdefault(p, TASK_PENDING)
            self.task_meta[p] = {"size": os.path.getsize(p) if os.path.exists(p) else None,
                                 "res": "—", "dur_s": None, "probed": False}
            self.task_progress.setdefault(p, 0.0)
            self._make_row(p)
            self.media_q.put((p, self._tools()[1]))   # 后台探测真实媒体信息(主线程先取好路径)
            added += 1
        if added:
            self._sync_tasks()
            if not self._running():
                self._set_status("已添加 %d 个视频" % added, "muted")

    def _meta_text(self, path: str) -> str:
        m = self.task_meta.get(path, {})
        parts = []
        ext = Path(path).suffix.lstrip(".").upper()
        if ext:
            parts.append(ext)
        if m.get("size"):
            parts.append(human_size(m.get("size")))
        if m.get("res") and m.get("res") != "—":
            parts.append(m.get("res"))
        if m.get("dur_s"):
            parts.append(human_duration(m.get("dur_s")))
        return "  ·  ".join(parts) if parts else "读取信息中…"

    def _make_row(self, path: str) -> None:
        T = self.T
        row = tk.Frame(self.task_list, bg=T["card"], height=56, cursor="hand2")
        row.pack(fill="x")
        row.grid_propagate(False)
        row.grid_columnconfigure(0, weight=1)
        row.grid_rowconfigure(0, weight=1)
        inner = tk.Frame(row, bg=T["card"])
        inner.grid(row=0, column=0, sticky="nsew", padx=(14, 8), pady=(6, 2))
        left = tk.Frame(inner, bg=T["card"])
        left.pack(side="left", fill="both", expand=True)
        lbl_name = tk.Label(left, text=os.path.basename(path), font=(FONT_FAMILY, 12),
                            bg=T["card"], fg=T["fg"], anchor="w")
        lbl_name.pack(anchor="w")
        lbl_meta = tk.Label(left, text=self._meta_text(path), font=SMALL_FONT,
                            bg=T["card"], fg=T["muted"], anchor="w")
        lbl_meta.pack(anchor="w")
        lbl_state = tk.Label(inner, text="待转换", font=SMALL_FONT, bg=T["card"], fg=T["faint"],
                             anchor="e", width=10)
        lbl_state.pack(side="right", padx=(6, 2))
        lbl_x = tk.Label(inner, text="×", font=(FONT_FAMILY, 14), bg=T["card"], fg=T["faint"],
                         cursor="hand2", padx=4)
        lbl_x.pack(side="right")
        bar = tk.Canvas(row, height=3, bg=T["border_soft"], highlightthickness=0, bd=0)
        bar.grid(row=1, column=0, sticky="ew")
        fill = bar.create_rectangle(0, 0, 0, 3, width=0, fill=T["accent"])
        sep = tk.Frame(row, bg=T["border_soft"], height=1)
        sep.grid(row=2, column=0, sticky="ew")
        self.row_widgets[path] = {"row": row, "inner": inner, "left": left, "name": lbl_name,
                                  "meta": lbl_meta, "state": lbl_state, "x": lbl_x,
                                  "bar": bar, "fill": fill, "sep": sep}
        for widget in (row, inner, left, lbl_name, lbl_meta, lbl_state):
            widget.bind("<Button-1>", lambda e, p=path: self._on_row_click(p, e))
            widget.bind("<Enter>", lambda e, p=path: self._hover_row(p, True))
            widget.bind("<Leave>", lambda e, p=path: self._hover_row(p, False))
        lbl_x.bind("<Button-1>", lambda e, p=path: self._remove_paths([p]))
        lbl_x.bind("<Enter>", lambda e: lbl_x.configure(fg=T["err"]))
        lbl_x.bind("<Leave>", lambda e: lbl_x.configure(fg=T["faint"]))
        bar.bind("<Configure>", lambda e, p=path: self._draw_row_bar(p))
        self._refresh_row_state(path)

    def _hover_row(self, path: str, on: bool) -> None:
        if path in self.selected:
            return
        w = self.row_widgets.get(path)
        if not w:
            return
        T = self.T
        bg = T["hover"] if on else T["card"]
        for k in ("row", "inner", "left", "name", "meta", "state", "x"):
            w[k].configure(bg=bg)
        w["bar"].configure(bg=T["hover"] if on else T["border_soft"])

    def _paint_row(self, path: str) -> None:
        w = self.row_widgets.get(path)
        if not w:
            return
        T = self.T
        sel = path in self.selected
        bg = T["sel_tint"] if sel else T["card"]
        for k in ("row", "inner", "left", "name", "meta", "state", "x"):
            w[k].configure(bg=bg)
        w["bar"].configure(bg=T["sel_tint"] if sel else T["border_soft"])
        self._draw_row_bar(path)

    def _draw_row_bar(self, path: str) -> None:
        w = self.row_widgets.get(path)
        if not w:
            return
        T = self.T
        state = self.task_states.get(path, TASK_PENDING)
        p = self.task_progress.get(path, 0.0)
        if state == TASK_PENDING:
            frac, color = 0.0, T["accent"]
        elif state == TASK_OK:
            frac, color = 1.0, T["ok"]
        elif state == TASK_ERR:
            frac, color = 1.0, T["err"]
        elif state == TASK_SKIP:
            frac, color = 1.0, T["faint"]
        elif state == TASK_CANCEL:
            frac, color = p, T["warn"]
        else:
            frac, color = p, T["accent"]
        width = w["bar"].winfo_width()
        if width <= 1:
            width = 800
        w["bar"].itemconfigure(w["fill"], fill=color)
        w["bar"].coords(w["fill"], 0, 0, int(width * max(0.0, min(1.0, frac))), 3)

    def _refresh_row_state(self, path: str) -> None:
        w = self.row_widgets.get(path)
        if not w:
            return
        T = self.T
        state = self.task_states.get(path, TASK_PENDING)
        text, ck = STATUS_LOOK.get(state, ("待转换", "faint"))
        if state == TASK_RUN:
            p = self.task_progress.get(path, 0.0)
            text = ("转换中 %d%%" % int(p * 100)) if p > 0 else "转换中"
        w["state"].configure(text=text, fg=T[ck])
        self._draw_row_bar(path)

    def _refresh_row_meta(self, path: str) -> None:
        w = self.row_widgets.get(path)
        if not w:
            return
        T = self.T
        err = self.task_errors.get(path)
        if err and self.task_states.get(path) == TASK_ERR:
            lines = [ln.strip() for ln in str(err).splitlines() if ln.strip()]
            msg = lines[0] if lines else "未知错误"
            if msg.startswith("ffmpeg 失败"):
                msg = lines[1] if len(lines) > 1 else msg
            w["meta"].configure(text="失败:" + truncate_middle(msg, 96), fg=T["err"])
        else:
            w["meta"].configure(text=self._meta_text(path), fg=T["muted"])

    def _on_row_click(self, path: str, event) -> None:
        try:
            idx = self.task_files.index(path)
        except ValueError:
            return
        ctrl = bool(event.state & 0x0004)
        shift = bool(event.state & 0x0001)
        if ctrl:
            self.selected.symmetric_difference_update({path})
        elif shift and self._last_click_idx is not None:
            a, b = sorted((min(self._last_click_idx, len(self.task_files) - 1), idx))
            self.selected = set(self.task_files[a:b + 1])
        else:
            self.selected = {path}
        self._last_click_idx = idx
        for p in self.task_files:
            self._paint_row(p)
        self._refresh_buttons()

    def _probe_worker(self) -> None:
        while True:
            path, ffprobe = self.media_q.get()
            meta = self.task_meta.get(path)
            if meta is None or meta.get("probed"):
                continue
            info = {"probed": True}
            try:
                data = probe_streams(ffprobe, path)
                v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
                if v:
                    info["res"] = "%s×%s" % (v.get("width", "?"), v.get("height", "?"))
                info["dur_s"] = float((data.get("format") or {}).get("duration") or 0) or None
            except Exception:
                pass  # 探测失败:保留大小,其余显示 —
            self.task_meta[path] = {**meta, **info}
            self.queue.put(("media", path))

    def _apply_media(self, path: str) -> None:
        self._refresh_row_meta(path)

    def _remove_paths(self, paths) -> None:
        if self._running():
            self._set_status("转换进行中,暂不能移除任务", "warn")
            return
        changed = False
        for p in list(paths):
            if p in self.task_files:
                self.task_files.remove(p)
                self.task_meta.pop(p, None)
                self.task_states.pop(p, None)
                self.task_progress.pop(p, None)
                self.task_errors.pop(p, None)
                self.selected.discard(p)
                w = self.row_widgets.pop(p, None)
                if w:
                    w["row"].destroy()
                changed = True
        if changed:
            self._last_click_idx = None
            self._sync_tasks()

    def _clear_tasks(self) -> None:
        if self._running():
            self._set_status("转换进行中,暂不能清空任务", "warn")
            return
        self._remove_paths(list(self.task_files))

    def _counts_text(self) -> str:
        n = len(self.task_files)
        if not n:
            return "拖入视频文件,或点击右上角「添加文件」"
        states = [self.task_states.get(p, TASK_PENDING) for p in self.task_files]
        parts = ["共 %d 个任务" % n]
        pending = states.count(TASK_PENDING)
        if pending:
            parts.append("待处理 %d" % pending)
        ok = states.count(TASK_OK)
        if ok:
            parts.append("完成 %d" % ok)
        bad = states.count(TASK_ERR) + states.count(TASK_CANCEL)
        if bad:
            parts.append("异常 %d" % bad)
        skip = states.count(TASK_SKIP)
        if skip:
            parts.append("跳过 %d" % skip)
        return "  ·  ".join(parts)

    def _sync_count_label(self) -> None:
        self.lbl_count.configure(text=self._counts_text())

    def _sync_tasks(self) -> None:
        n = len(self.task_files)
        self._sync_count_label()
        if n == 0:
            self.list_wrap.pack_forget()
            self.empty_state.pack(fill="both", expand=True)
        else:
            self.empty_state.pack_forget()
            self.list_wrap.pack(fill="both", expand=True, padx=(0, 2), pady=(0, 2))
        self._refresh_buttons()
        self._update_preview()

    def _set_task_state(self, path: str, state: str) -> None:
        if path not in self.task_states:
            return
        self.task_states[path] = state
        if state in (TASK_PENDING, TASK_RUN, TASK_OK, TASK_SKIP):
            self.task_errors.pop(path, None)
        if state == TASK_PENDING:
            self.task_progress[path] = 0.0
        self._refresh_row_state(path)
        self._refresh_row_meta(path)
        self._sync_count_label()
        self._refresh_buttons()

    def _set_row_progress(self, path: str, p: float) -> None:
        self.task_progress[path] = max(0.0, min(1.0, float(p)))
        w = self.row_widgets.get(path)
        if not w:
            return
        if self.task_states.get(path) == TASK_RUN:
            w["state"].configure(text="转换中 %d%%" % int(self.task_progress[path] * 100))
            self._draw_row_bar(path)

    # ================= 参数校验 / 预览 =================

    def _current_opts(self) -> ConvertOptions:
        def _int(var, default):
            try:
                return int(str(var.get()).strip())
            except ValueError:
                return default
        ffmpeg, ffprobe = self._tools()
        keep_br = bool(self.var_keep_bitrate.get())
        return ConvertOptions(
            ffmpeg=ffmpeg, ffprobe=ffprobe,
            mode=self.var_mode.get(),
            style=SUB_STYLES.get(self.var_style.get(), SUB_STYLES[DEFAULT_STYLE_KEY]),
            bitrate_kbps=0 if keep_br else _int(self.var_bitrate, 6000),
            burn_sub=bool(self.var_burn_sub.get()),
            crf=_int(self.var_crf, 18),
            speed=self.var_speed.get(),
            keep_res=bool(self.var_keep_res.get()),
            sub_mode=self._submode_map.get(self.var_sub_mode.get(), "soft"),
            audio=self._audio_map.get(self.var_audio.get(), "copy"),
            aac_kbps=_int(self.var_aac_kbps, 192),
            video_encoder=self.var_enc_id.get() or "auto",
            fps=fps_value(self.var_fps.get()),
        )

    def _validate_fields(self) -> None:
        T = self.T
        if not hasattr(self, "ent_bitrate"):
            return

        def check(entry, label, var, lo, hi, msg):
            try:
                v = int(str(var.get()).strip())
                ok = lo <= v <= hi
            except ValueError:
                ok = False
            label.configure(text="" if ok else msg)
            entry.configure(border_color=T["err"] if not ok else T["border"])
        if self.var_keep_bitrate.get():
            self.err_bitrate.configure(text="")
            self.ent_bitrate.configure(border_color=T["border"])
        else:
            check(self.ent_bitrate, self.err_bitrate, self.var_bitrate, 500, 50000, "需 500–50000")
        check(self.ent_crf, self.err_crf, self.var_crf, 0, 51, "需 0–51")
        check(self.ent_aac, self.err_aac, self.var_aac_kbps, 32, 512, "需 32–512")

    def _update_preview(self) -> None:
        if not hasattr(self, "cmd_text"):
            return
        rows = preview_plan(self._current_opts())
        inner = getattr(self.cmd_text, "_textbox", self.cmd_text)
        inner.config(state="normal")
        inner.delete("1.0", "end")
        for kind, text in rows:
            inner.insert("end", text + "\n", kind if kind != "gap" else "gap")
        inner.config(state="disabled")

    # ================= 转换控制 =================

    def _running(self) -> bool:
        return bool(self._run_active)

    def _set_status(self, text: str, color: str = "muted") -> None:
        self.var_status.set(text)
        self.lbl_status.configure(text_color=self.T.get(color, self.T["muted"]))

    def _refresh_buttons(self) -> None:
        if not hasattr(self, "btn_start"):
            return
        running = self._running()
        has_tasks = bool(self.task_files)
        n_sel = len(self.selected)
        self.btn_start.configure(state="disabled" if (running or not has_tasks) else "normal",
                                 text="转换中…" if running else "开始转换")
        self.btn_demo.configure(state="disabled" if (running or not has_tasks) else "normal")
        self.btn_cancel.configure(state="normal" if running else "disabled")
        bad = any(self.task_states.get(p) in (TASK_ERR, TASK_CANCEL) for p in self.task_files)
        self.btn_retry.configure(state="normal" if (bad and not running) else "disabled")
        self.btn_remove.configure(state="normal" if (n_sel and not running) else "disabled",
                                  text=("移除选中(%d)" % n_sel) if n_sel else "移除选中")
        self.btn_clear.configure(state="normal" if (has_tasks and not running) else "disabled")

    def _preflight(self):
        """开始前检查 ffmpeg 与参数;通过返回 ConvertOptions,否则提示并返回 None。"""
        ffmpeg, ffprobe = self._tools()
        if not (os.path.isfile(ffmpeg) and os.path.isfile(ffprobe)):
            messagebox.showwarning("提示", "未找到 ffmpeg.exe / ffprobe.exe\n%s" % ffmpeg)
            if not self.env_panel.winfo_ismapped():
                self.env_panel.grid()
            return None
        opts = self._current_opts()
        if opts.mode == MODE_MARUKO:
            try:
                q = int(self.var_crf.get().strip())
                if not 0 <= q <= 51:
                    raise ValueError
            except ValueError:
                self._set_status("CRF 参数无效(0–51)", "err")
                self._show_ptab("video")
                return None
        elif not self.var_keep_bitrate.get():
            try:
                b = int(self.var_bitrate.get().strip())
                if not 500 <= b <= 50000:
                    raise ValueError
            except ValueError:
                self._set_status("码率参数无效(500–50000)", "err")
                self._show_ptab("video")
                return None
        return opts

    def _start(self, paths=None) -> None:
        if self._running():
            return
        targets = list(paths) if paths else list(self.task_files)
        if not targets:
            self._set_status("还没有任务:先添加视频文件", "warn")
            return
        opts = self._preflight()
        if opts is None:
            return
        self._save_settings()
        self.cancel_event.clear()
        self._run_start = time.time()
        self._run_active = True
        self._last_speed = ""
        for p in targets:
            self.task_errors.pop(p, None)
            self.task_progress[p] = 0.0
            self.task_states[p] = TASK_PENDING
            self._refresh_row_state(p)
            self._refresh_row_meta(p)
        self.progress.set(0)
        self.var_pct.set("0%")
        self.lbl_time.configure(text="")
        self._set_status("准备中…", "muted")
        self._sync_count_label()
        self._refresh_buttons()
        self.worker = threading.Thread(target=self._worker, args=(targets, opts), daemon=True)
        self.worker.start()

    def _start_demo(self) -> None:
        """转换 Demo:从任务列表任选一个视频,截取中间 10 秒,用当前模式与参数试转一份。"""
        if self._running():
            return
        if not self.task_files:
            self._set_status("还没有任务:先添加视频文件", "warn")
            return
        opts = self._preflight()
        if opts is None:
            return
        src = random.choice(list(self.task_files))
        opts.demo_seconds = DEMO_SECONDS
        self.cancel_event.clear()
        self._run_start = time.time()
        self._run_active = True
        self._last_speed = ""
        self.progress.set(0)
        self.var_pct.set("0%")
        self.lbl_time.configure(text="")
        self._set_status("Demo:取「%s」中间 %d 秒试转…" % (os.path.basename(src), int(DEMO_SECONDS)), "muted")
        self._log_line("step", "==== Demo:取「%s」中间 %d 秒,按当前参数试转 ====" % (
            os.path.basename(src), int(DEMO_SECONDS)))
        self._refresh_buttons()
        self.worker = threading.Thread(target=self._demo_worker, args=(src, opts), daemon=True)
        self.worker.start()

    def _demo_worker(self, src: str, opts: ConvertOptions) -> None:
        def log(msg):
            self.queue.put(("log", msg))

        def cb(p, info=None):
            self.queue.put(("progress", (p, info)))

        out, err = "", ""
        try:
            out = convert_file(src, opts, log=log, progress=cb, cancel_event=self.cancel_event)
        except CancelledError:
            err = "cancelled"
        except Exception as e:
            err = str(e)
            log("失败:%s" % e)
        self.queue.put(("demo_done", (out, err)))

    def _on_demo_done(self, payload) -> None:
        out, err = payload
        self._run_active = False
        self.worker = None
        elapsed = max(0.0, time.time() - (self._run_start or time.time()))
        if out and not err:
            self.progress.set(1.0)
            self.var_pct.set("100%")
            self._set_status("Demo 完成:%s(用时 %s)" % (os.path.basename(out), human_duration(elapsed)), "ok")
            self._log_line("ok", "==== Demo 完成 -> %s (用时 %s) ====" % (out, human_duration(elapsed)))
            self.lbl_time.configure(text="用时 %s" % human_duration(elapsed))
        elif err == "cancelled":
            self._set_status("Demo 已取消", "warn")
            self._log_line("warn", "==== Demo 已取消 ====")
        else:
            self._set_status("Demo 失败:%s" % truncate_middle((err or "").splitlines()[0] if err else "未知错误", 80), "err")
            self._log_line("err", "==== Demo 失败 ====")
        self._last_speed = ""
        self._refresh_buttons()

    def _worker(self, files, opts: ConvertOptions) -> None:
        total = len(files)

        def log(msg):
            self.queue.put(("log", msg))

        def make_progress(path, idx):
            def cb(p, info=None):
                overall = (idx + p) / total if total else p
                self.queue.put(("progress", (overall, info)))
                self.queue.put(("rowprog", (path, p)))
            return cb

        done = failed = skipped = 0
        try:
            for i, f in enumerate(files):
                if self.cancel_event.is_set():
                    break
                self.queue.put(("file", (i, i + 1, total, os.path.basename(f))))
                self.queue.put(("task", (f, TASK_RUN)))
                dst = output_path_for(f, opts)
                if dst.exists() and not opts.overwrite:
                    skipped += 1
                    log("跳过:输出文件已存在(%s)" % dst.name)
                    self.queue.put(("task", (f, TASK_SKIP)))
                    continue
                try:
                    convert_file(f, opts, log=log, progress=make_progress(f, i),
                                 cancel_event=self.cancel_event)
                    done += 1
                    self.queue.put(("task", (f, TASK_OK)))
                except CancelledError:
                    self.queue.put(("task", (f, TASK_CANCEL)))
                    log("已取消当前文件")
                    break
                except Exception as e:
                    failed += 1
                    self.queue.put(("taskerr", (f, str(e))))
                    self.queue.put(("task", (f, TASK_ERR)))
                    log("失败:%s" % e)
        finally:
            self.queue.put(("done", (done, failed, skipped, total)))

    def _cancel(self) -> None:
        if not self._running():
            return
        self.cancel_event.set()
        self._set_status("正在取消(等待 ffmpeg 退出)…", "warn")

    def _retry_failed(self) -> None:
        if self._running():
            return
        targets = [p for p in self.task_files if self.task_states.get(p) in (TASK_ERR, TASK_CANCEL)]
        if not targets:
            return
        for p in targets:
            self.task_errors.pop(p, None)
            self.task_states[p] = TASK_PENDING
            self.task_progress[p] = 0.0
            self._refresh_row_state(p)
            self._refresh_row_meta(p)
        self._sync_count_label()
        self._start(paths=targets)

    def _on_run_done(self, payload) -> None:
        done, failed, skipped, total = payload
        self._run_active = False
        self.worker = None
        elapsed = max(0.0, time.time() - (self._run_start or time.time()))
        if failed == 0 and skipped == 0 and total:
            self._set_status("全部完成:成功 %d / %d" % (done, total), "ok")
        elif failed == 0:
            self._set_status("完成:成功 %d,跳过 %d(共 %d)" % (done, skipped, total), "ok")
        else:
            extra = ",跳过 %d" % skipped if skipped else ""
            self._set_status("结束:成功 %d,失败 %d%s(共 %d)" % (done, failed, extra, total), "warn")
        if failed == 0 and total:
            self.progress.set(1.0)
            self.var_pct.set("100%")
        self._log_line("ok" if failed == 0 else "warn",
                       "==== 结束:成功 %d,失败 %d,跳过 %d,用时 %s ====" % (done, failed, skipped, human_duration(elapsed)))
        self._last_speed = ""
        self.lbl_time.configure(text="用时 %s" % human_duration(elapsed))
        self._sync_tasks()

    def _update_run_info(self, pct: float) -> None:
        if not self._run_start:
            return
        elapsed = time.time() - self._run_start
        parts = ["已用 %s" % human_duration(elapsed)]
        if 0.01 < pct < 1:
            parts.append("剩余约 %s" % human_duration(elapsed * (1 - pct) / pct))
        if self._last_speed:
            parts.append(self._last_speed)
        self.lbl_time.configure(text=" · ".join(parts))

    # ================= 日志 =================

    def _copy_active(self) -> None:
        tb = self.log_text if getattr(self, "_active_tab", "log") == "log" else self.cmd_text
        inner = getattr(tb, "_textbox", tb)
        text = inner.get("1.0", "end").strip()
        if not text:
            self._set_status("当前页没有可复制的内容", "muted")
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self._set_status("已复制到剪贴板(%d 字符)" % len(text), "muted")

    def _clear_log(self) -> None:
        if getattr(self, "_active_tab", "log") != "log":
            return
        inner = getattr(self.log_text, "_textbox", self.log_text)
        inner.delete("1.0", "end")

    def _toggle_log(self) -> None:
        if self.log_wrap.winfo_ismapped():
            self.log_wrap.grid_remove()
            self.log_handle.grid_remove()
            self.btn_fold.configure(text="展开 ▾")
        else:
            self.log_wrap.grid()
            self.log_handle.grid()
            self.btn_fold.configure(text="收起 ▴")

    def _log_drag_start(self, e) -> None:
        self._drag_y = e.y_root
        self._drag_h = self._log_h

    def _log_drag(self, e) -> None:
        dy = self._drag_y - e.y_root
        max_h = max(140, int(self.winfo_height() * 0.48))
        self._log_h = max(110, min(self._drag_h + dy, max_h))
        self.log_wrap.configure(height=self._log_h)

    def _fit_log(self, event=None) -> None:
        """窗口变矮时压缩日志区(下限 110px),保证任务区不被挤没。"""
        if not hasattr(self, "log_wrap"):
            return
        limit = max(110, int(self.winfo_height() * 0.28))
        self.log_wrap.configure(height=min(self._log_h, limit))

    def _log_line(self, tag: str, msg: str) -> None:
        inner = getattr(self.log_text, "_textbox", self.log_text)
        inner.insert("end", msg + "\n", tag)
        inner.see("end")

    def _log_classified(self, msg: str) -> None:
        if msg.startswith("转换:"):
            tag = "step"
        elif msg.startswith("失败"):
            tag = "err"
        elif msg.startswith("警告"):
            tag = "warn"
        elif msg.startswith("  完成") or msg.startswith("===="):
            tag = "ok"
        elif msg.startswith("跳过") or msg.strip().startswith("·"):
            tag = "dim"
        else:
            tag = "normal"
        self._log_line(tag, msg)

    # ================= 轮询 =================

    def _poll_queue(self) -> None:
        try:
            self._drain_queue()
        finally:
            self.after(100, self._poll_queue)

    def _drain_queue(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    self._log_classified(str(payload))
                elif kind == "progress":
                    pct, info = payload
                    self.progress.set(float(pct))
                    self.var_pct.set("%d%%" % int(round(pct * 100)))
                    if info:
                        parts = []
                        if info.get("speed"):
                            parts.append("速度 %s" % info["speed"])
                        if info.get("fps"):
                            parts.append("%s fps" % info["fps"])
                        self._last_speed = " · ".join(parts)
                    self._update_run_info(float(pct))
                elif kind == "rowprog":
                    path, p = payload
                    self._set_row_progress(path, float(p))
                elif kind == "file":
                    idx, i, total, name = payload
                    self._set_status("转换中 %d/%d · %s" % (i, total, name), "muted")
                elif kind == "task":
                    path, state = payload
                    self._set_task_state(path, state)
                elif kind == "taskerr":
                    path, msg = payload
                    self.task_errors[path] = msg
                    self._refresh_row_meta(path)
                elif kind == "media":
                    self._apply_media(payload)
                elif kind == "encoders":
                    ffmpeg, specs, ver = payload
                    if os.path.abspath(self._tools()[0]) != os.path.abspath(ffmpeg):
                        continue   # 已切换 ffmpeg,丢弃过期扫描结果
                    self._encoders = specs
                    self._enc_scanning = False
                    self._enc_scanned = True
                    self._ff_version = ver
                    self._rebuild_encoder_menu()
                    self._refresh_env_hint()
                    self._update_preview()
                    hw = [s.name for s in specs if s.hw]
                    self._log_line("dim", "FFmpeg %s 就绪 · 可用编码器 %d 个%s" % (
                        ver or "?", len(specs), (" · 硬件:" + " / ".join(hw)) if hw else " · 无硬件编码"))
                elif kind == "done":
                    self._on_run_done(payload)
                elif kind == "demo_done":
                    self._on_demo_done(payload)
        except queue.Empty:
            pass

    # ================= 快捷键 =================

    def _bind_keys(self) -> None:
        self.bind("<Control-o>", lambda e: self._add_files())
        self.bind("<Control-O>", lambda e: self._add_files())
        self.bind("<Control-Return>", lambda e: self._start())
        self.bind("<Escape>", lambda e: self._cancel())
        self.bind("<Delete>", self._on_delete_key)
        self.bind("<Control-Key-1>", lambda e: self.var_mode.set(MODE_TV))
        self.bind("<Control-Key-2>", lambda e: self.var_mode.set(MODE_MARUKO))

    def _on_delete_key(self, event=None):
        w = self.focus_get()
        if w is not None and str(w.winfo_class()) in ("Entry", "TEntry", "Text", "TCombobox"):
            return
        if self.selected and not self._running():
            self._remove_paths(self.selected)

    # ================= 设置持久化 =================

    def _load_settings(self) -> dict:
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_settings(self) -> None:
        data = {
            "ffmpeg_dir": self.var_ffdir.get().strip(),
            "mode": self.var_mode.get(),
            "style": self.var_style.get(),
            "bitrate": self.var_bitrate.get().strip(),
            "keep_bitrate": bool(self.var_keep_bitrate.get()),
            "fps_display": self.var_fps.get(),
            "burn_sub": bool(self.var_burn_sub.get()),
            "enc_display": self.var_enc_disp.get(),
            "video_encoder": self.var_enc_id.get(),
            "crf": self.var_crf.get().strip(),
            "speed": self.var_speed.get(),
            "keep_res": bool(self.var_keep_res.get()),
            "sub_mode_display": self.var_sub_mode.get(),
            "audio_display": self.var_audio.get(),
            "aac_kbps": self.var_aac_kbps.get().strip(),
        }
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _on_close(self) -> None:
        if self._running():
            if not messagebox.askyesno("退出", "正在转换,确定退出吗?"):
                return
            self.cancel_event.set()
        self._save_settings()
        self.destroy()


def main() -> None:
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
