"""Small local desktop front end. All video processing stays on the computer."""
import concurrent.futures
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import dataclasses
import math
import os
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import uuid

from hdr_core import (
    ALL_HARDWARE_ENCODERS,
    BALANCED_BASE_NITS,
    BALANCED_GAMMA,
    BALANCED_PEAK_NITS,
    CUSTOM_BITRATE_MAX_MBPS,
    CUSTOM_BITRATE_MIN_MBPS,
    CUSTOM_CQ_MAX,
    CUSTOM_CQ_MIN,
    Cancelled,
    ConversionError,
    HARDWARE_PRIORITY,
    NATURAL_BASE_NITS,
    NATURAL_GAMMA,
    NATURAL_PEAK_NITS,
    Options,
    VERSION,
    check_container_compatibility,
    clear_rtx_hdr_cache,
    collect_dropped_video_files,
    convert,
    default_preview_window,
    detect_dv_tools,
    detect_encoders,
    detect_gpu_filter,
    detect_rtx_hdr_engine,
    estimate_eta_seconds,
    format_duration_clock,
    inspect_input,
    parse_timecode_seconds,
    resolve_curve_params,
    rtx_bin_directory,
    trigger_power_action,
)


ENCODER_LABELS = {
    "自动（优先显卡加速）": "auto",
    "NVIDIA 显卡 (NVENC)": "nvenc",
    "Intel 显卡 (QSV)": "qsv",
    "AMD 显卡 (AMF)": "amf",
    "Vulkan 编码（实验）": "vulkan",
    "CPU 软件编码 (x265)": "cpu",
}

STYLE_LABELS = {
    "影院均衡高光（推荐电影·1000 nit）": "balanced",
    "自适应高光（1000 nit）": "adaptive",
    "柔和暗室保护（450 nit）": "natural",
    "高对比风格（原版·动漫）": "vivid",
    "NVIDIA RTX AI HDR（外置引擎）": "rtx_hdr",
}

POWER_LABELS = {
    "无动作": "none",
    "完成后自动关机": "shutdown",
    "完成后进入待机（睡眠）": "sleep",
}

QUALITY_LABELS = {
    "极速轻量（小体积）": "fast",
    "标准画质": "standard",
    "精细画质": "fine",
    "接近原片大小（有损）": "source-size",
    "画面无损编码": "lossless",
}

RATE_CONTROL_LABELS = {
    "跟随档位预设": "preset",
    "自定义质量 (CQ/CRF)": "cq",
    "自定义码率 (Mbps)": "bitrate",
}

RESOLUTION_LABELS = {
    "保持原尺寸": "original",
    "2K · 短边 1440": "1440",
    "4K · 短边 2160": "2160",
}

AUDIO_EFFECT_LABELS = {
    "原声（保留）": "original",
    "虚拟环绕（双声道）": "surround",
}

STYLE_SHORT = {
    "balanced": "影院1000nit",
    "adaptive": "自适应1000nit",
    "natural": "柔和450nit",
    "vivid": "高对比",
    "rtx_hdr": "RTX AI",
}

QUALITY_SHORT = {
    "fast": "极速轻量",
    "standard": "标准",
    "fine": "精细",
    "source-size": "近原片大小",
    "lossless": "无损",
}

STYLE_CURVE_DEFAULTS = {
    "balanced": (BALANCED_GAMMA, BALANCED_BASE_NITS, BALANCED_PEAK_NITS),
    "adaptive": (BALANCED_GAMMA, BALANCED_BASE_NITS, BALANCED_PEAK_NITS),
    "natural": (NATURAL_GAMMA, NATURAL_BASE_NITS, NATURAL_PEAK_NITS),
}

SURFACE_BG = "#ffffff"
PANEL_BG = "#f8fafc"
BORDER_COLOR = "#d6dee9"
DIVIDER_BG = "#e5ebf3"
TEXT_PRIMARY = "#172132"
TEXT_MUTED = "#566273"
ACCENT_BLUE = "#2563eb"
ACCENT_BLUE_HOVER = "#1d4ed8"
ACCENT_BLUE_ACTIVE = "#1e40af"
PAUSE_AMBER = "#d97706"
PAUSE_AMBER_HOVER = "#b45309"


@dataclasses.dataclass
class QueueTask:
    """Single queued transcoding job snapshot."""
    task_id: str
    source: str
    output: str
    resolution: str = "original"
    hdr_style: str = "balanced"
    quality: str = "standard"
    encoder: str = "auto"
    audio_effect: str = "original"
    multipass: bool = False
    background_mode: bool = False
    denoise: bool = False
    deband: bool = False
    custom_cq: int | None = None
    target_bitrate_mbps: float | None = None
    curve_gamma: float | None = None
    curve_base_nits: float | None = None
    curve_peak_nits: float | None = None
    rtx_max_luminance: int = 1000
    rtx_middle_gray: int = 25
    rtx_contrast: int = 125
    rtx_saturation: int = 100
    audio_streams: list[int] | None = None
    subtitle_streams: list[int] | None = None
    summary: str = ""
    status: str = "pending"  # pending / running / paused / done / partial / failed / cancelled
    status_text: str = "等待中"
    error_message: str = ""
    result_output: str = ""
    report_path: str = ""


def format_queue_task_summary(output: str, hdr_style: str, quality: str, resolution: str,
                              audio_effect: str, audio_streams: list[int] | None,
                              subtitle_streams: list[int] | None,
                              curve_gamma: float | None = None,
                              curve_base_nits: float | None = None,
                              curve_peak_nits: float | None = None,
                              rtx_max_luminance: int = 1000,
                              custom_cq: int | None = None,
                              target_bitrate_mbps: float | None = None,
                              denoise: bool = False, deband: bool = False) -> str:
    """Build a compact human-readable parameter summary for a queued task row."""
    ext = Path(output).suffix.lstrip(".").upper() or "MP4"
    res_tag = {"original": "原尺寸", "1440": "2K", "2160": "4K"}.get(resolution, resolution)
    if hdr_style == "rtx_hdr":
        style_tag = f"RTX AI({int(rtx_max_luminance)}nit)"
    elif hdr_style in STYLE_CURVE_DEFAULTS and any(v is not None for v in (curve_gamma, curve_base_nits, curve_peak_nits)):
        cp = resolve_curve_params(hdr_style, curve_gamma, curve_base_nits, curve_peak_nits)
        prefix = {"balanced": "影院", "natural": "柔和", "adaptive": "自适应"}[hdr_style]
        style_tag = f"{prefix}{cp['peak_int']}nit(G{cp['gamma']:.2f})" if cp["customized"] else STYLE_SHORT[hdr_style]
    else:
        style_tag = STYLE_SHORT.get(hdr_style, hdr_style)
    q_tag = QUALITY_SHORT.get(quality, quality)
    if quality in ("fast", "standard", "fine"):
        if target_bitrate_mbps is not None:
            q_tag = f"{q_tag}({target_bitrate_mbps:g}M)"
        elif custom_cq is not None:
            q_tag = f"{q_tag}(CQ{int(custom_cq)})"
    parts = [ext, res_tag, style_tag, q_tag]
    if denoise:
        parts.append("轻度降噪")
    if deband:
        parts.append("去色带")
    if audio_effect == "surround":
        parts.append("环绕音效")
    elif audio_streams is not None:
        parts.append(f"音轨{len(audio_streams)}" if audio_streams else "无音轨")
    if subtitle_streams is not None:
        parts.append(f"字幕{len(subtitle_streams)}" if subtitle_streams else "无字幕")
    return " · ".join(parts)


def next_unique_output_path(source: Path, suffix: str, reserved: set[str] | None = None) -> str:
    """Generate a non-overwriting output path avoiding both existing files and queued targets."""
    ext = Path(suffix).suffix or ".mp4"
    stem_suffix = suffix[:-len(ext)] if suffix.lower().endswith(ext.lower()) else suffix
    return available_destination(source.with_name(source.stem + stem_suffix + ext), reserved)


def available_destination(requested: Path, reserved: set[str] | None = None) -> str:
    """Resolve collisions beside the chosen output, including a user-selected destination."""
    reserved_norm = {os.path.normcase(os.path.abspath(p)) for p in (reserved or set())}
    dest = requested
    count = 2
    while dest.exists() or os.path.normcase(os.path.abspath(str(dest))) in reserved_norm:
        dest = requested.with_name(f"{requested.stem}_{count}{requested.suffix}")
        count += 1
    return str(dest)


def format_video_path(plan: dict) -> str:
    """Describe the selected video path, independently of the available hardware."""
    encoder = plan.get("encoder")
    adaptive = plan.get("hdr_style") == "adaptive"
    if encoder != "vulkan" and not adaptive:
        return ""
    if adaptive:
        processing = "GPU 自适应高光" if plan.get("adaptive_gpu") else "自适应高光"
    elif plan.get("video_operation") == "dv_reencode":
        processing = "GPU 杜比视界还原"
    else:
        processing = "GPU 色彩转换" if plan.get("gpu_filter") else "CPU 色彩转换"
    if plan.get("vulkan_zero_copy"):
        return f"GPU 解码 → {processing} → Vulkan 编码（全程零拷贝）"
    decoder = "GPU 解码" if plan.get("vulkan_hwdec") else "软件解码"
    label = "Vulkan 编码" if encoder == "vulkan" else plan.get("encoder_label", "编码")
    return f"{decoder} → {processing} → {label}"


def format_progress_detail(seconds: float, total: float, speed: str = "",
                           elapsed: float | None = None,
                           eta_seconds: float | None = None) -> str:
    """Format progress timing string including processed seconds, speed, elapsed, and ETA."""
    base = (f"已处理 {seconds:.1f} / {total:.1f} 秒" if total and total > 0 else
            f"已处理 {seconds:.1f} 秒（原片时长未提供）")
    parts = [base]
    speed_text = str(speed or "").strip()
    if speed_text:
        parts.append(speed_text)
    if elapsed is not None and math.isfinite(elapsed) and elapsed >= 0:
        parts.append(f"已用 {format_duration_clock(elapsed)}")
    if total and total > 0:
        if eta_seconds is not None and math.isfinite(eta_seconds) and eta_seconds >= 0:
            parts.append(f"预计剩余 {format_duration_clock(eta_seconds)}")
        else:
            parts.append("预计剩余 计算中…")
    return "  ·  ".join(parts)


def format_track_summary(audio_tracks: list[dict], selected_audio: list[int] | None,
                         subtitle_tracks: list[dict], selected_subs: list[int] | None,
                         audio_effect: str = "original") -> str:
    """Build a concise 1-line summary of selected audio & embedded subtitle tracks."""
    if not audio_tracks:
        audio_part = "无音轨"
    else:
        sel_a = audio_tracks if selected_audio is None else [t for t in audio_tracks if t["stream_index"] in set(selected_audio)]
        if audio_effect == "surround":
            if sel_a:
                audio_part = f"音轨 {sel_a[0]['channel_label']} {sel_a[0]['codec']} → 双声道环绕"
            else:
                audio_part = f"音轨 0/{len(audio_tracks)}（环绕需至少勾选 1 条）"
        elif len(sel_a) == len(audio_tracks):
            audio_part = f"音轨 全部保留（{len(audio_tracks)} 条）"
        elif len(sel_a) == 0:
            audio_part = f"音轨 0/{len(audio_tracks)}（不保留音频）"
        else:
            audio_part = f"音轨 已选 {len(sel_a)}/{len(audio_tracks)} 条"

    if not subtitle_tracks:
        sub_part = "无内嵌字幕"
    else:
        sel_s = subtitle_tracks if selected_subs is None else [t for t in subtitle_tracks if t["stream_index"] in set(selected_subs)]
        if len(sel_s) == len(subtitle_tracks):
            sub_part = f"内嵌字幕 全部保留（{len(subtitle_tracks)} 条）"
        elif len(sel_s) == 0:
            sub_part = f"内嵌字幕 0/{len(subtitle_tracks)}（不保留）"
        else:
            sub_part = f"内嵌字幕 已选 {len(sel_s)}/{len(subtitle_tracks)} 条"

    return f"{audio_part}  ·  {sub_part}"


def compute_proportional_scale(vw: int, vh: int, dpi_scale: float,
                               base_w: float = 1000.0, base_h: float = 720.0) -> dict:
    """Compute edge-to-edge proportional UI scaling metrics with zero outer blank margins."""
    dpi = max(1.0, float(dpi_scale))
    lw = max(1.0, float(vw) / dpi)
    lh = max(1.0, float(vh) / dpi)
    raw = min(lw / base_w, lh / base_h)
    clamped = max(0.90, min(1.80, raw))
    scale = round(clamped * 20.0) / 20.0

    body_font = max(9, int(round(10.0 * scale)))
    sub_font = max(8, int(round(9.5 * scale)))
    title_font = max(15, int(round(18.0 * scale)))
    main_btn_font = max(10, int(round(11.0 * scale)))
    pad_x = max(14, int(round(22.0 * scale * dpi)))
    pad_y = max(10, int(round(14.0 * scale * dpi)))
    btn_pad_x = max(8, int(round(11.0 * scale)))
    btn_pad_y = max(4, int(round(6.0 * scale)))
    main_btn_pad_x = max(12, int(round(16.0 * scale)))
    main_btn_pad_y = max(6, int(round(8.0 * scale)))
    entry_pad = max(4, int(round(5.0 * scale)))
    progress_thickness = max(10, int(round(13.0 * scale)))
    tree_row_h = max(22, int(round(25.0 * scale * dpi)))

    return dict(
        scale=scale,
        body_font=body_font,
        sub_font=sub_font,
        title_font=title_font,
        main_btn_font=main_btn_font,
        pad_x=pad_x,
        pad_y=pad_y,
        btn_pad_x=btn_pad_x,
        btn_pad_y=btn_pad_y,
        main_btn_pad_x=main_btn_pad_x,
        main_btn_pad_y=main_btn_pad_y,
        entry_pad=entry_pad,
        progress_thickness=progress_thickness,
        tree_row_h=tree_row_h,
    )


class _WindowPlacement(ctypes.Structure):
    """Win32 restore bounds lost when Tk recreates a maximized fullscreen window."""
    _fields_ = [
        ("length", wintypes.UINT), ("flags", wintypes.UINT), ("showCmd", wintypes.UINT),
        ("minPosition", wintypes.POINT), ("maxPosition", wintypes.POINT),
        ("normalPosition", wintypes.RECT),
    ]


class App:
    def __init__(self, root):
        self.root = root
        root.title(f"SDR / 杜比视界转 HDR10 · 离线转换器 {VERSION}")
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        try:
            tk_scaling = float(root.tk.call("tk", "scaling"))
        except tk.TclError:
            tk_scaling = 96.0 / 72.0
        dpi_scale = max(1.0, tk_scaling / (96.0 / 72.0))
        init_w = min(int(round(1020 * dpi_scale)), max(820, screen_w - 80))
        min_w = min(max(840, int(round(820 * dpi_scale))), max(760, screen_w - 60))
        min_h = min(int(round(560 * dpi_scale)), max(480, screen_h - 90))
        root.minsize(min_w, min_h)
        root.configure(bg=SURFACE_BG)
        self.dpi_scale = dpi_scale

        self.queue = queue.Queue()
        self.cancel = threading.Event()
        self.keep_partial = threading.Event()
        self.pause_event = threading.Event()
        self.running = False
        self.queue_running = False
        self.paused = False
        self.job_started = None
        self.pause_started_at = None
        self.paused_total = 0.0
        self.last_progress_info = None
        self._last_clock_tick = -1
        self._active_task_id: str | None = None
        self._active_video_path = ""
        self._active_queue_pos = (0, 0)
        self._last_preview_duration = 30.0
        self._current_is_preview = False
        self.last_output = ""
        self.last_report = ""
        self._can_keep_partial = False
        self._queue_output_base = None
        self._queue_output_suggestion = None

        self.task_queue: list[QueueTask] = []

        self._scrollbar_visible = False
        self._applied_scale = None
        self._syncing = False
        self._fullscreen = False
        self._saved_placement = None
        self._pre_drawer_height = None
        self._last_wrap = 0
        self._last_box_size = None
        self._resize_after_id = None
        self._wrap_labels = []
        self._font_inputs = []
        self._dividers = []

        self.input = tk.StringVar()
        self.output = tk.StringVar()
        self.resolution = tk.StringVar(value="保持原尺寸")
        self.hdr_style = tk.StringVar(value="影院均衡高光（推荐电影·1000 nit）")
        self.quality = tk.StringVar(value="标准画质")
        self.encoder = tk.StringVar(value="自动（优先显卡加速）")
        self.audio_effect = tk.StringVar(value="原声（保留）")
        self.power_action = tk.StringVar(value="无动作")
        self.multipass = tk.BooleanVar(value=False)
        self.background_mode = tk.BooleanVar(value=False)
        self.denoise = tk.BooleanVar(value=False)
        self.deband = tk.BooleanVar(value=False)
        self.rate_control_mode = tk.StringVar(value="跟随档位预设")
        self.custom_cq_var = tk.IntVar(value=25)
        self.custom_cq_text = tk.StringVar(value="25（越大越小）")
        self.target_bitrate_var = tk.StringVar(value="7.5")
        self._drop_hwnd = None
        self._drop_old_wndproc = None
        self._drop_wndproc_cb = None

        self.curve_gamma = tk.DoubleVar(value=BALANCED_GAMMA)
        self.curve_base_nits = tk.DoubleVar(value=BALANCED_BASE_NITS)
        self.curve_peak_nits = tk.DoubleVar(value=BALANCED_PEAK_NITS)
        self.curve_gamma_text = tk.StringVar(value=f"{BALANCED_GAMMA:.2f}")
        self.curve_base_text = tk.StringVar(value=f"{int(BALANCED_BASE_NITS)} nit")
        self.curve_peak_text = tk.StringVar(value=f"{int(BALANCED_PEAK_NITS)} nit")
        self.curve_summary_text = tk.StringVar()

        self.rtx_max_luminance = tk.IntVar(value=1000)
        self.rtx_middle_gray = tk.IntVar(value=25)
        self.rtx_contrast = tk.IntVar(value=125)
        self.rtx_saturation = tk.IntVar(value=100)
        self.rtx_max_lum_text = tk.StringVar(value="1000 nit")
        self.rtx_mid_gray_text = tk.StringVar(value="25")
        self.rtx_contrast_text = tk.StringVar(value="125")
        self.rtx_saturation_text = tk.StringVar(value="100")
        self.rtx_status_text = tk.StringVar(value="正在检测外置 NVIDIA RTX AI HDR 引擎…")

        self.advanced_expanded = False
        self._updating_sliders = False
        self._last_curve_style = "balanced"
        self.advanced_controls = []

        self.detected_encoders = None
        self.dv_tools = None
        self.gpu_filter_caps = None
        self.rtx_hdr_info = None
        self.input_kind = "sdr"
        self.input_dv = None
        self.input_info = None
        self.input_duration = 0.0
        self.tracks_source_path: str | None = None
        self.audio_tracks_meta = []
        self.subtitle_tracks_meta = []
        self.selected_audio_indices = None
        self.selected_subtitle_indices = None

        self.track_summary = tk.StringVar(value="选择视频后可勾选保留音轨与内嵌字幕")
        self.queue_summary = tk.StringVar(value="暂无待转任务，可直接转换或加入列表")
        self.status = tk.StringVar(value="选择 SDR、杜比视界或 HDR 视频开始处理。")
        self.info = tk.StringVar(value="支持 MP4、MOV、MKV 等本地视频；自动识别 SDR 与杜比视界 Profile 5 / 7 / 8.1 / 8.4。")
        self.encoder_status = tk.StringVar(value="正在检测显卡硬件加速与杜比视界组件…")
        self.progress = tk.DoubleVar()
        self.percent_text = tk.StringVar(value="0.0%")
        self.detail = tk.StringVar(value="")
        self.controls = []
        self.queue_edit_buttons = []

        self.input.trace_add("write", self._on_input_var_changed)

        style = ttk.Style(root)
        style.theme_use("clam")
        self.style = style
        style.configure("TFrame", background=SURFACE_BG)
        style.configure("Card.TFrame", background=SURFACE_BG)
        style.configure("Panel.TFrame", background=PANEL_BG)
        style.configure("TLabel", background=SURFACE_BG, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", background=SURFACE_BG, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 18, "bold"))
        style.configure("Sub.TLabel", background=SURFACE_BG, foreground=TEXT_MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("Percent.TLabel", background=SURFACE_BG, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Section.TLabel", background=SURFACE_BG, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Panel.TLabel", background=PANEL_BG, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 9))
        style.configure("PanelSub.TLabel", background=PANEL_BG, foreground=TEXT_MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("PanelBold.TLabel", background=PANEL_BG, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("RtxOk.TLabel", background=PANEL_BG, foreground="#15803d", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("RtxWarn.TLabel", background=PANEL_BG, foreground="#b45309", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Panel.TCheckbutton", background=PANEL_BG, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 9))
        style.map("Panel.TCheckbutton", background=[("active", PANEL_BG)])
        style.configure("Panel.Horizontal.TScale", background=PANEL_BG)
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=(11, 6))
        style.configure("Small.TButton", font=("Microsoft YaHei UI", 9), padding=(8, 4))
        style.configure(
            "Main.TButton",
            font=("Microsoft YaHei UI", 11, "bold"),
            padding=(16, 8),
            foreground="#ffffff",
            background=ACCENT_BLUE,
            bordercolor=ACCENT_BLUE,
            lightcolor=ACCENT_BLUE,
            darkcolor=ACCENT_BLUE,
            focuscolor="#93c5fd",
        )
        style.map(
            "Main.TButton",
            background=[("disabled", "#cbd5e1"), ("pressed", ACCENT_BLUE_ACTIVE), ("active", ACCENT_BLUE_HOVER)],
            foreground=[("disabled", "#64748b"), ("active", "#ffffff")],
            bordercolor=[("disabled", "#cbd5e1"), ("pressed", ACCENT_BLUE_ACTIVE), ("active", ACCENT_BLUE_HOVER)],
            lightcolor=[("disabled", "#cbd5e1"), ("pressed", ACCENT_BLUE_ACTIVE), ("active", ACCENT_BLUE_HOVER)],
            darkcolor=[("disabled", "#cbd5e1"), ("pressed", ACCENT_BLUE_ACTIVE), ("active", ACCENT_BLUE_HOVER)],
        )
        style.configure(
            "Paused.TButton",
            font=("Microsoft YaHei UI", 10, "bold"),
            padding=(11, 6),
            foreground="#ffffff",
            background=PAUSE_AMBER,
            bordercolor=PAUSE_AMBER,
            lightcolor=PAUSE_AMBER,
            darkcolor=PAUSE_AMBER,
        )
        style.map(
            "Paused.TButton",
            background=[("disabled", "#cbd5e1"), ("active", PAUSE_AMBER_HOVER)],
            foreground=[("disabled", "#64748b"), ("active", "#ffffff")],
            bordercolor=[("disabled", "#cbd5e1"), ("active", PAUSE_AMBER_HOVER)],
            lightcolor=[("disabled", "#cbd5e1"), ("active", PAUSE_AMBER_HOVER)],
            darkcolor=[("disabled", "#cbd5e1"), ("active", PAUSE_AMBER_HOVER)],
        )
        style.configure("TEntry", padding=5, fieldbackground=SURFACE_BG)
        style.configure("TCombobox", padding=4, fieldbackground=SURFACE_BG)
        style.map("TCombobox", fieldbackground=[("readonly", SURFACE_BG), ("disabled", "#f1f5f9")])
        style.configure("TCheckbutton", background=SURFACE_BG, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 10))
        style.map("TCheckbutton", background=[("active", SURFACE_BG)])
        style.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor="#e5eaf1",
            background=ACCENT_BLUE,
            bordercolor=BORDER_COLOR,
            lightcolor=ACCENT_BLUE,
            darkcolor=ACCENT_BLUE,
            thickness=13,
        )
        style.configure(
            "Queue.Treeview",
            background=SURFACE_BG,
            fieldbackground=SURFACE_BG,
            foreground=TEXT_PRIMARY,
            bordercolor=BORDER_COLOR,
            rowheight=int(round(25 * dpi_scale)),
            font=("Microsoft YaHei UI", 9),
        )
        style.configure(
            "Queue.Treeview.Heading",
            background=PANEL_BG,
            foreground=TEXT_PRIMARY,
            font=("Microsoft YaHei UI", 9, "bold"),
            relief="flat",
        )
        style.map(
            "Queue.Treeview",
            background=[("selected", "#dbeafe")],
            foreground=[("selected", TEXT_PRIMARY)],
        )

        # Edge-to-edge full-bleed viewport (zero outer gray margin in windowed/maximized/fullscreen).
        viewport = tk.Canvas(root, bg=SURFACE_BG, highlightthickness=0)
        scrollbar = ttk.Scrollbar(root, orient="vertical", command=viewport.yview)
        viewport.pack(side="left", fill="both", expand=True)
        viewport.configure(yscrollcommand=scrollbar.set)

        box = ttk.Frame(viewport, style="Card.TFrame", padding=(22, 14, 22, 14))
        window_id = viewport.create_window((0, 0), window=box, anchor="nw")
        self.viewport = viewport
        self.scrollbar = scrollbar
        self.box = box
        self._window_id = window_id

        def wheel(event):
            widget = event.widget
            if widget == self.queue_tree:
                return
            if self._scrollbar_visible:
                viewport.yview_scroll(-int(event.delta / 120), "units")
        root.bind_all("<MouseWheel>", wheel)
        root.bind("<F11>", self.toggle_fullscreen)
        root.bind("<Escape>", lambda _e: self.exit_fullscreen())

        # Header
        header_row = ttk.Frame(box)
        header_row.pack(fill="x")
        ttk.Label(header_row, text="把画质和音效，一起写进视频", style="Title.TLabel").pack(side="left", anchor="w")
        ttk.Label(header_row, text=f"v{VERSION} · 按 F11 全屏", style="Sub.TLabel").pack(side="right", anchor="s", pady=(0, 3))
        ttk.Label(box, text="SDR 转 HDR10 · 杜比视界 (DV) 转 HDR10 · 已有 HDR10 无损加音效。", style="Sub.TLabel").pack(anchor="w", pady=(2, 10))

        # File path rows
        self.path_row(box, "原始视频", self.input, self.pick_input, "选择视频")
        info_lbl = ttk.Label(box, textvariable=self.info, style="Sub.TLabel")
        info_lbl.pack(anchor="w", pady=(1, 6))
        self.path_row(box, "导出文件", self.output, self.pick_output, "保存到…")

        div_top = tk.Frame(box, bg=DIVIDER_BG, height=1)
        div_top.pack(fill="x", pady=(4, 8))
        self._dividers.append(("top", div_top))

        # 3x2 Options grid (6 symmetric controls including post-job power action)
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(0, 6))
        row.columnconfigure(0, weight=10, uniform="opt")
        row.columnconfigure(1, weight=12, uniform="opt")
        row.columnconfigure(2, weight=11, uniform="opt")

        ttk.Label(row, text="输出尺寸").grid(row=0, column=0, sticky="w", padx=(0, 14))
        c1 = ttk.Combobox(row, textvariable=self.resolution, values=list(RESOLUTION_LABELS.keys()), state="readonly", width=16)
        c1.grid(row=1, column=0, sticky="ew", padx=(0, 14), pady=(3, 0))

        ttk.Label(row, text="HDR 风格").grid(row=0, column=1, sticky="w", padx=(0, 14))
        c_style = ttk.Combobox(row, textvariable=self.hdr_style, values=list(STYLE_LABELS.keys()), state="readonly", width=18)
        c_style.grid(row=1, column=1, sticky="ew", padx=(0, 14), pady=(3, 0))

        ttk.Label(row, text="音效").grid(row=0, column=2, sticky="w")
        c4 = ttk.Combobox(row, textvariable=self.audio_effect, values=list(AUDIO_EFFECT_LABELS.keys()), state="readonly", width=16)
        c4.grid(row=1, column=2, sticky="ew", pady=(3, 0))

        ttk.Label(row, text="转换方式").grid(row=2, column=0, sticky="w", padx=(0, 14), pady=(8, 0))
        c2 = ttk.Combobox(row, textvariable=self.quality, values=list(QUALITY_LABELS.keys()), state="readonly", width=16)
        c2.grid(row=3, column=0, sticky="ew", padx=(0, 14), pady=(3, 0))

        ttk.Label(row, text="编码器").grid(row=2, column=1, sticky="w", padx=(0, 14), pady=(8, 0))
        c3 = ttk.Combobox(row, textvariable=self.encoder, values=list(ENCODER_LABELS.keys()), state="readonly", width=16)
        c3.grid(row=3, column=1, sticky="ew", padx=(0, 14), pady=(3, 0))

        ttk.Label(row, text="完成后动作").grid(row=2, column=2, sticky="w", pady=(8, 0))
        c_power = ttk.Combobox(row, textvariable=self.power_action, values=list(POWER_LABELS.keys()), state="readonly", width=16)
        c_power.grid(row=3, column=2, sticky="ew", pady=(3, 0))

        self.option_grid = row
        self.resolution_combo, self.style_combo, self.quality_combo, self.encoder_combo, self.audio_combo = c1, c_style, c2, c3, c4
        self.power_combo = c_power
        self.controls += [c1, c_style, c2, c3, c4]
        self._font_inputs += [c1, c_style, c2, c3, c4, c_power]

        # Track selector + collapsible curve/advanced toggle + NVENC multipass row
        track_row = ttk.Frame(box)
        track_row.pack(fill="x", pady=(6, 4))
        self.track_row = track_row
        ttk.Label(track_row, text="轨道保留", width=8).pack(side="left")
        track_summary_lbl = ttk.Label(track_row, textvariable=self.track_summary, style="Sub.TLabel")
        track_summary_lbl.pack(side="left", fill="x", expand=True, padx=(8, 10))
        c_mp = ttk.Checkbutton(track_row, text="NVENC 双遍分析 (更慢)", variable=self.multipass, command=self.update_encoding_note)
        c_mp.pack(side="right", padx=(10, 0))
        self.advanced_toggle_button = ttk.Button(
            track_row, text="▸ 曲线微调 / 高级", style="Small.TButton", command=self.toggle_advanced_panel
        )
        self.advanced_toggle_button.pack(side="right", padx=(8, 0))
        self.tracks_button = ttk.Button(track_row, text="勾选音轨 / 字幕…", command=self.open_track_selector, state="disabled")
        self.tracks_button.pack(side="right")
        self.multipass_check = c_mp
        self.controls.append(c_mp)
        self.track_summary_label = track_summary_lbl

        # Collapsible Curve Fine-Tuning & Advanced / RTX AI Panel (packed directly after track_row when expanded -> zero ghost gap when collapsed)
        self.advanced_border = tk.Frame(box, bg=BORDER_COLOR, padx=1, pady=1)
        self.advanced_card = ttk.Frame(self.advanced_border, style="Panel.TFrame", padding=(12, 7, 12, 7))
        self.advanced_card.pack(fill="x")

        # Mode A: adjustable SDR curves.
        self.curve_panel = ttk.Frame(self.advanced_card, style="Panel.TFrame")
        curve_hdr = ttk.Frame(self.curve_panel, style="Panel.TFrame")
        curve_hdr.pack(fill="x", pady=(0, 5))
        self.reset_curve_btn = ttk.Button(
            curve_hdr, text="恢复预设默认", style="Small.TButton", command=self.reset_curve_defaults
        )
        self.reset_curve_btn.pack(side="right", padx=(8, 0))
        ttk.Label(
            curve_hdr,
            text="曲线微调（调低 Gamma 可提亮暗部，降低峰值可减弱亮部反差）",
            style="PanelBold.TLabel",
        ).pack(side="left", fill="x", expand=True)

        curve_grid = ttk.Frame(self.curve_panel, style="Panel.TFrame")
        curve_grid.pack(fill="x")
        for col in range(3):
            curve_grid.columnconfigure(col, weight=1, uniform="curve")

        def _make_slider_cell(parent, col, title, val_var, txt_var, lo, hi, cmd):
            cell = ttk.Frame(parent, style="Panel.TFrame")
            cell.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 14, 0))
            top = ttk.Frame(cell, style="Panel.TFrame")
            top.pack(fill="x")
            ttk.Label(top, text=title, style="Panel.TLabel").pack(side="left")
            ttk.Label(top, textvariable=txt_var, style="PanelBold.TLabel").pack(side="right")
            sc = ttk.Scale(cell, from_=lo, to=hi, variable=val_var, orient="horizontal",
                           style="Panel.Horizontal.TScale", command=cmd)
            sc.pack(fill="x", pady=(2, 0))
            return sc

        self.gamma_scale = _make_slider_cell(
            curve_grid, 0, "暗部通透 (Gamma)", self.curve_gamma, self.curve_gamma_text,
            2.00, 2.50, self._on_gamma_slider
        )
        self.base_scale = _make_slider_cell(
            curve_grid, 1, "基准亮度", self.curve_base_nits, self.curve_base_text,
            140.0, 300.0, self._on_base_slider
        )
        self.peak_scale = _make_slider_cell(
            curve_grid, 2, "峰值高光", self.curve_peak_nits, self.curve_peak_text,
            400.0, 1500.0, self._on_peak_slider
        )
        ttk.Label(self.curve_panel, textvariable=self.curve_summary_text, style="PanelSub.TLabel").pack(anchor="w", pady=(4, 0))

        # Mode B: Vivid fixed-curve notice
        self.vivid_panel = ttk.Frame(self.advanced_card, style="Panel.TFrame")
        ttk.Label(
            self.vivid_panel,
            text="高对比风格使用固定曲线。可切换到影院均衡、自适应或柔和暗室，调整暗部和高光。",
            style="PanelSub.TLabel",
        ).pack(anchor="w")

        # Mode C: NVIDIA RTX AI HDR (TrueHDR) 4-slider panel + setup guide (pack right buttons FIRST so long status text never clips them)
        self.rtx_panel = ttk.Frame(self.advanced_card, style="Panel.TFrame")
        rtx_hdr = ttk.Frame(self.rtx_panel, style="Panel.TFrame")
        rtx_hdr.pack(fill="x", pady=(0, 5))
        self.rtx_reset_btn = ttk.Button(rtx_hdr, text="恢复默认", style="Small.TButton", command=self.reset_rtx_defaults)
        self.rtx_reset_btn.pack(side="right", padx=(6, 0))
        self.rtx_redetect_btn = ttk.Button(rtx_hdr, text="重新检测", style="Small.TButton", command=self.redetect_rtx_engine)
        self.rtx_redetect_btn.pack(side="right", padx=(6, 0))
        self.rtx_guide_btn = ttk.Button(rtx_hdr, text="配置指引…", style="Small.TButton", command=self.open_rtx_setup_guide)
        self.rtx_guide_btn.pack(side="right", padx=(8, 0))
        self.rtx_status_label = ttk.Label(rtx_hdr, textvariable=self.rtx_status_text, style="RtxWarn.TLabel")
        self.rtx_status_label.pack(side="left", fill="x", expand=True)

        rtx_grid = ttk.Frame(self.rtx_panel, style="Panel.TFrame")
        rtx_grid.pack(fill="x")
        for col in range(4):
            rtx_grid.columnconfigure(col, weight=1, uniform="rtx")

        self.rtx_lum_scale = _make_slider_cell(
            rtx_grid, 0, "峰值亮度", self.rtx_max_luminance, self.rtx_max_lum_text,
            400, 1500, self._on_rtx_lum_slider
        )
        self.rtx_gray_scale = _make_slider_cell(
            rtx_grid, 1, "中灰参考", self.rtx_middle_gray, self.rtx_mid_gray_text,
            10, 50, self._on_rtx_gray_slider
        )
        self.rtx_contrast_scale = _make_slider_cell(
            rtx_grid, 2, "对比度", self.rtx_contrast, self.rtx_contrast_text,
            0, 200, self._on_rtx_contrast_slider
        )
        self.rtx_sat_scale = _make_slider_cell(
            rtx_grid, 3, "饱和度", self.rtx_saturation, self.rtx_saturation_text,
            0, 200, self._on_rtx_sat_slider
        )

        # Shared rate-control fine-tuning row inside advanced panel (custom CQ/CRF or target Mbps)
        self.rate_control_div = tk.Frame(self.advanced_card, bg=DIVIDER_BG, height=1)
        self.rate_control_row = ttk.Frame(self.advanced_card, style="Panel.TFrame")
        ttk.Label(self.rate_control_row, text="码控微调", style="PanelBold.TLabel").pack(side="left", padx=(0, 8))
        self.rate_mode_combo = ttk.Combobox(
            self.rate_control_row,
            textvariable=self.rate_control_mode,
            values=list(RATE_CONTROL_LABELS.keys()),
            state="readonly",
            width=17,
        )
        self.rate_mode_combo.pack(side="left", padx=(0, 10))
        self.rate_mode_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_rate_control_mode_changed())
        self._font_inputs.append(self.rate_mode_combo)

        self.rate_preset_hint = ttk.Label(
            self.rate_control_row,
            text="按所选转换方式默认质量编码（可切换自定义 CQ/CRF 或直接指定目标 Mbps）",
            style="PanelSub.TLabel",
        )
        self.rate_cq_frame = ttk.Frame(self.rate_control_row, style="Panel.TFrame")
        self.custom_cq_scale = ttk.Scale(
            self.rate_cq_frame, from_=CUSTOM_CQ_MIN, to=CUSTOM_CQ_MAX,
            variable=self.custom_cq_var, orient="horizontal",
            style="Panel.Horizontal.TScale", command=self._on_custom_cq_slider,
        )
        self.custom_cq_scale.pack(side="left", fill="x", expand=True, padx=(0, 10))
        ttk.Label(self.rate_cq_frame, textvariable=self.custom_cq_text, style="PanelBold.TLabel").pack(side="right")

        self.rate_bitrate_frame = ttk.Frame(self.rate_control_row, style="Panel.TFrame")
        self.target_bitrate_entry = ttk.Entry(self.rate_bitrate_frame, textvariable=self.target_bitrate_var, width=7)
        self.target_bitrate_entry.pack(side="left")
        self._font_inputs.append(self.target_bitrate_entry)
        ttk.Label(self.rate_bitrate_frame, text="Mbps", style="PanelBold.TLabel").pack(side="left", padx=(5, 10))
        self.bitrate_pill_buttons = []
        for mbps_val in ("6", "7.5", "10", "15"):
            btn = ttk.Button(
                self.rate_bitrate_frame, text=f"{mbps_val}M", style="Small.TButton", width=-1,
                command=lambda v=mbps_val: self._set_bitrate_preset(v),
            )
            btn.pack(side="left", padx=(0, 5))
            self.bitrate_pill_buttons.append(btn)
        self.target_bitrate_var.trace_add("write", lambda *_a: self._on_bitrate_var_changed())

        # Shared bottom row inside advanced panel: Background low-CPU throttling checkbox (hidden in RTX external-engine mode)
        self.adv_footer = ttk.Frame(self.advanced_card, style="Panel.TFrame")
        self.adv_footer.pack(fill="x", pady=(5, 0))
        self.bg_mode_check = ttk.Checkbutton(
            self.adv_footer,
            text="后台低占用（解码与滤镜 ≤4 线程）",
            variable=self.background_mode,
            style="Panel.TCheckbutton",
            command=self._on_processing_changed,
        )
        self.bg_mode_check.pack(side="left")
        self.denoise_check = ttk.Checkbutton(
            self.adv_footer, text="轻度降噪", variable=self.denoise,
            style="Panel.TCheckbutton", command=self._on_processing_changed,
        )
        self.deband_check = ttk.Checkbutton(
            self.adv_footer, text="去色带", variable=self.deband,
            style="Panel.TCheckbutton", command=self._on_processing_changed,
        )
        for control in (self.denoise_check, self.deband_check):
            control.pack(side="left", padx=(16, 0))

        self.advanced_controls = [
            self.reset_curve_btn, self.gamma_scale, self.base_scale, self.peak_scale,
            self.rtx_reset_btn, self.rtx_redetect_btn, self.rtx_lum_scale,
            self.rtx_gray_scale, self.rtx_contrast_scale, self.rtx_sat_scale,
            self.rate_mode_combo, self.custom_cq_scale, self.target_bitrate_entry,
            *self.bitrate_pill_buttons,
            self.bg_mode_check, self.denoise_check, self.deband_check,
        ]
        self.controls += self.advanced_controls

        self.encoding_note = tk.StringVar()
        enc_status_lbl = ttk.Label(box, textvariable=self.encoder_status, style="Sub.TLabel")
        enc_status_lbl.pack(anchor="w", pady=(2, 1))
        enc_note_lbl = ttk.Label(box, textvariable=self.encoding_note, style="Sub.TLabel")
        enc_note_lbl.pack(anchor="w", pady=(0, 2))
        c_style.bind("<<ComboboxSelected>>", lambda e: self._on_style_selected())
        c2.bind("<<ComboboxSelected>>", lambda e: self._on_quality_selected())
        c3.bind("<<ComboboxSelected>>", lambda e: self.update_encoding_note())
        c4.bind("<<ComboboxSelected>>", lambda e: self.update_track_summary())
        self._refresh_curve_summary()
        self._sync_rate_control_ui()
        self._sync_advanced_subpanel()

        div_mid = tk.Frame(box, bg=DIVIDER_BG, height=1)
        div_mid.pack(fill="x", pady=(4, 8))
        self._dividers.append(("mid", div_mid))

        # Action bar: direct convert + custom preview + queue controls on left; pause + stop&keep + cancel on right
        actions = ttk.Frame(box)
        actions.pack(fill="x")
        self.actions_frame = actions
        self.start_button = ttk.Button(actions, text="导出完整 HDR", style="Main.TButton", command=self.start)
        self.start_button.pack(side="left")
        self.preview_button = ttk.Button(actions, text="自定义试转…", command=self.open_preview_dialog)
        self.preview_button.pack(side="left", padx=(8, 0))
        self.add_queue_button = ttk.Button(actions, text="加入任务列表", command=self.add_to_queue)
        self.add_queue_button.pack(side="left", padx=(8, 0))
        self.start_queue_button = ttk.Button(actions, text="开始队列", command=self.start_queue, state="disabled")
        self.start_queue_button.pack(side="left", padx=(8, 0))

        self.stop_button = ttk.Button(actions, text="取消", command=self.stop, state="disabled")
        self.stop_button.pack(side="right")
        self.save_partial_button = ttk.Button(actions, text="停止并保留", command=self.stop_and_keep, state="disabled")
        self.save_partial_button.pack(side="right", padx=(0, 8))
        self.pause_button = ttk.Button(actions, text="暂停", command=self.toggle_pause, state="disabled")
        self.pause_button.pack(side="right", padx=(0, 8))

        # Progress bar + status
        progress_row = ttk.Frame(box)
        progress_row.pack(fill="x", pady=(10, 4))
        ttk.Progressbar(
            progress_row,
            variable=self.progress,
            maximum=100,
            style="Accent.Horizontal.TProgressbar",
        ).pack(side="left", fill="x", expand=True)
        ttk.Label(progress_row, textvariable=self.percent_text, style="Percent.TLabel", width=8, anchor="e").pack(side="right", padx=(10, 0))

        status_lbl = ttk.Label(box, textvariable=self.status)
        status_lbl.pack(anchor="w")
        detail_lbl = ttk.Label(box, textvariable=self.detail, style="Sub.TLabel")
        detail_lbl.pack(anchor="w", pady=(2, 6))

        # Expandable Batch Task Queue Panel (fills remaining height cleanly in windowed AND fullscreen!)
        queue_panel = ttk.Frame(box)
        queue_panel.pack(fill="both", expand=True, pady=(2, 6))
        self.queue_panel = queue_panel

        q_hdr = ttk.Frame(queue_panel)
        q_hdr.pack(fill="x", pady=(0, 4))
        self.queue_heading = ttk.Frame(q_hdr)
        self.queue_heading.grid(row=0, column=0, sticky="w")
        q_hdr.columnconfigure(0, weight=1)
        ttk.Label(self.queue_heading, text="任务列表", style="Section.TLabel").pack(side="left")
        ttk.Label(self.queue_heading, textvariable=self.queue_summary, style="Sub.TLabel").pack(side="left", padx=(10, 0))

        self.queue_toolbar = ttk.Frame(q_hdr)
        self.queue_toolbar.grid(row=1, column=0, columnspan=2, sticky="w")
        for label, action in (
            ("批量添加视频…", self.batch_add_to_queue),
            ("上移", lambda: self.move_selected_task(-1)),
            ("下移", lambda: self.move_selected_task(1)),
            ("移除", self.remove_selected_task),
            ("清理已完成", self.clear_completed_tasks),
            ("清空列表", self.clear_queue),
        ):
            button = ttk.Button(self.queue_toolbar, text=label, command=action, style="Small.TButton", width=-1)
            button.pack(side="left", padx=(0, 5))
            self.queue_edit_buttons.append(button)
        q_hdr.bind("<Configure>", self._layout_queue_toolbar)
        self.queue_heading.bind("<Configure>", self._layout_queue_toolbar)
        self.queue_toolbar.bind("<Configure>", self._layout_queue_toolbar)

        tree_border = tk.Frame(queue_panel, bg=BORDER_COLOR, padx=1, pady=1)
        tree_border.pack(fill="both", expand=True)
        tree_wrap = ttk.Frame(tree_border)
        tree_wrap.pack(fill="both", expand=True)
        cols = ("idx", "file", "params", "state")
        tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=3, style="Queue.Treeview", selectmode="browse")
        tree.heading("idx", text="#", anchor="center")
        tree.heading("file", text="视频文件", anchor="w")
        tree.heading("params", text="输出与参数", anchor="w")
        tree.heading("state", text="状态", anchor="w")
        tree.column("idx", width=44, minwidth=36, stretch=False, anchor="center")
        tree.column("file", width=360, minwidth=180, stretch=True, anchor="w")
        tree.column("params", width=290, minwidth=180, stretch=True, anchor="w")
        tree.column("state", width=140, minwidth=110, stretch=False, anchor="w")
        tree_sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=tree_sb.set)
        tree.pack(side="left", fill="both", expand=True)
        tree_sb.pack(side="right", fill="y")
        self.queue_tree = tree
        tree.bind("<Double-1>", self._show_task_details)
        tree.bind("<Return>", self._show_task_details)

        # Footer
        bottom_row = ttk.Frame(box)
        bottom_row.pack(fill="x", pady=(2, 0))
        self.open_button = ttk.Button(bottom_row, text="打开导出文件夹", command=self.open_folder)
        self.open_button.pack(side="left")
        self.report_button = ttk.Button(bottom_row, text="查看转换记录", command=self.open_report, state="disabled")
        self.report_button.pack(side="left", padx=(8, 0))
        footer_lbl = ttk.Label(
            bottom_row,
            text="双击任务查看详情。视频仅在本机处理。",
            style="Sub.TLabel",
        )
        footer_lbl.pack(side="left", padx=(12, 0))
        self.footer_label = footer_lbl

        self._wrap_labels = [info_lbl, enc_status_lbl, enc_note_lbl, status_lbl, detail_lbl]

        self._apply_proportional_metrics(compute_proportional_scale(init_w, int(round(720 * dpi_scale)), dpi_scale))
        self._apply_wrap_for_width(init_w, int(round(22 * dpi_scale)))

        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(100, self.poll)
        self.update_encoding_note()
        self.refresh_queue_ui()
        self.detect_encoders_async()

        viewport.itemconfigure(window_id, width=init_w)
        root.update_idletasks()
        req_h = box.winfo_reqheight()
        init_h = min(max(int(round(680 * dpi_scale)), req_h + int(round(12 * dpi_scale))), max(540, screen_h - 80))
        root.geometry(f"{init_w}x{init_h}")

        box.bind("<Configure>", self._schedule_sync_layout)
        viewport.bind("<Configure>", self._schedule_sync_layout)
        self.advanced_card.bind("<Configure>", self._schedule_sync_layout)
        if os.name == "nt":
            self.root.bind("<Destroy>", self._on_root_destroy, add="+")
        self.sync_layout()
        self._install_win32_drop_target()

        cli_paths = [p for p in sys.argv[1:] if Path(p).exists()]
        if cli_paths:
            root.after(200, lambda ps=cli_paths: self.handle_dropped_paths(ps))

    def _install_win32_drop_target(self):
        """Enable native Windows Explorer drag-and-drop (WM_DROPFILES) using pure ctypes."""
        if os.name != "nt":
            return
        try:
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            self.root.update_idletasks()
            hwnd = user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            if not hwnd:
                return
            GWLP_WNDPROC = -4
            WM_DROPFILES = 0x0233
            WM_COPYDATA = 0x004A
            WM_COPYGLOBALDATA = 0x0049
            MSGFLT_ALLOW = 1

            is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
            LONG_PTR = ctypes.c_longlong if is_64 else ctypes.c_long
            WNDPROC = ctypes.WINFUNCTYPE(LONG_PTR, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            set_wnd_proc = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
            set_wnd_proc.argtypes = [wintypes.HWND, ctypes.c_int, LONG_PTR]
            set_wnd_proc.restype = LONG_PTR
            user32.CallWindowProcW.argtypes = [LONG_PTR, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.CallWindowProcW.restype = LONG_PTR
            shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
            shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
            shell32.DragQueryFileW.restype = wintypes.UINT
            shell32.DragQueryPoint.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.POINT)]
            shell32.DragQueryPoint.restype = wintypes.BOOL
            shell32.DragFinish.argtypes = [wintypes.HANDLE]

            try:
                user32.ChangeWindowMessageFilterEx.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p]
                for msg_id in (WM_DROPFILES, WM_COPYDATA, WM_COPYGLOBALDATA):
                    user32.ChangeWindowMessageFilterEx(hwnd, msg_id, MSGFLT_ALLOW, None)
            except (AttributeError, OSError):
                pass

            shell32.DragAcceptFiles(hwnd, True)

            def _wndproc(h, msg, wparam, lparam):
                if msg == WM_DROPFILES:
                    hdrop = wintypes.HANDLE(wparam)
                    paths = []
                    pt = wintypes.POINT(0, 0)
                    try:
                        shell32.DragQueryPoint(hdrop, ctypes.byref(pt))
                        count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                        for i in range(count):
                            length = shell32.DragQueryFileW(hdrop, i, None, 0)
                            if length > 0:
                                buf = ctypes.create_unicode_buffer(length + 1)
                                shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                                if buf.value:
                                    paths.append(buf.value)
                    finally:
                        shell32.DragFinish(hdrop)
                    if paths:
                        self.root.after(0, lambda ps=paths, y=pt.y: self.handle_dropped_paths(ps, drop_y=y))
                    return 0
                old_proc = self._drop_old_wndproc
                if old_proc:
                    return user32.CallWindowProcW(old_proc, h, msg, wparam, lparam)
                return 0

            cb = WNDPROC(_wndproc)
            old_proc = set_wnd_proc(hwnd, GWLP_WNDPROC, ctypes.cast(cb, ctypes.c_void_p).value)
            if old_proc:
                self._drop_hwnd = hwnd
                self._drop_wndproc_cb = cb
                self._drop_old_wndproc = old_proc
        except Exception:
            self._drop_hwnd = None

    def _uninstall_win32_drop_target(self):
        if os.name != "nt" or not self._drop_hwnd or not self._drop_old_wndproc:
            return
        try:
            user32 = ctypes.windll.user32
            is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
            LONG_PTR = ctypes.c_longlong if is_64 else ctypes.c_long
            set_wnd_proc = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
            set_wnd_proc.argtypes = [wintypes.HWND, ctypes.c_int, LONG_PTR]
            set_wnd_proc.restype = LONG_PTR
            set_wnd_proc(self._drop_hwnd, -4, self._drop_old_wndproc)
        except Exception:
            pass
        finally:
            self._drop_hwnd = None
            self._drop_old_wndproc = None
            self._drop_wndproc_cb = None

    def _on_root_destroy(self, event):
        if event.widget is self.root:
            self._uninstall_win32_drop_target()

    def handle_dropped_paths(self, raw_paths: list[str], drop_y: int | None = None):
        if not raw_paths:
            return
        if self.running:
            messagebox.showinfo("正在转换", "当前任务正在执行，完成后或停止后再拖入新视频。")
            return
        videos = collect_dropped_video_files(raw_paths)
        if not videos:
            messagebox.showinfo("未识别到视频文件", "拖入的内容中未找到支持的视频文件（支持 MP4 / MKV / MOV / AVI / TS / WebM 等）。")
            return
        single_file_drop = len(raw_paths) == 1 and Path(raw_paths[0]).is_file() and len(videos) == 1
        dropped_on_queue = False
        if drop_y is not None and hasattr(self, "queue_panel"):
            try:
                queue_top = self.queue_panel.winfo_rooty() - self.root.winfo_rooty()
                dropped_on_queue = drop_y >= max(0, queue_top - 12)
            except tk.TclError:
                dropped_on_queue = False
        if single_file_drop and not dropped_on_queue:
            self.set_input(str(videos[0]))
            return
        added = self._append_files_to_queue(videos)
        if added:
            self.status.set(f"已拖入 {added} 个视频到任务列表（已按集数自然排序，共 {len(self._pending_tasks())} 项等待执行）。")

    def _on_input_var_changed(self, *_args):
        cur = self.input.get().strip().strip('"')
        if self.tracks_source_path is not None and cur != self.tracks_source_path:
            # User manually edited/pasted a different path: invalidate stale track selections immediately.
            self.tracks_source_path = None
            self.input_kind = "sdr"
            self.input_dv = None
            self.info.set("导出前将重新识别原片格式。")
            self.input_info = None
            self.input_duration = 0.0
            self.audio_tracks_meta = []
            self.subtitle_tracks_meta = []
            self.selected_audio_indices = None
            self.selected_subtitle_indices = None
            self.track_summary.set("路径已手动修改，将默认保留全部兼容音轨与内嵌字幕")
            if hasattr(self, "tracks_button"):
                self.tracks_button.configure(state="disabled")
                self.start_button.configure(text="导出完整 HDR")
                self.set_busy(self.running)
                self.update_encoding_note()

    def _apply_wrap_for_width(self, vw: int, pad_x: int) -> bool:
        wrap = max(460, vw - 2 * pad_x - 16)
        footer_wrap = max(320, vw - 2 * pad_x - int(round(190 * (self._applied_scale or 1.0) * self.dpi_scale)))
        if abs(wrap - self._last_wrap) < 6:
            return False
        self._last_wrap = wrap
        for lbl in self._wrap_labels:
            lbl.configure(wraplength=wrap)
        self.footer_label.configure(wraplength=footer_wrap)
        return True

    def _apply_proportional_metrics(self, metrics: dict) -> bool:
        scale = metrics["scale"]
        if self._applied_scale is not None and abs(scale - self._applied_scale) < 1e-6:
            return False
        self._applied_scale = scale
        body_font = ("Microsoft YaHei UI", metrics["body_font"])
        sub_font = ("Microsoft YaHei UI", metrics["sub_font"])
        bold_font = ("Microsoft YaHei UI", metrics["body_font"], "bold")

        self.style.configure("TLabel", font=body_font)
        self.style.configure("Title.TLabel", font=("Microsoft YaHei UI", metrics["title_font"], "bold"))
        self.style.configure("Sub.TLabel", font=sub_font)
        self.style.configure("Percent.TLabel", font=bold_font)
        self.style.configure("Section.TLabel", font=bold_font)
        self.style.configure("Panel.TLabel", font=sub_font)
        self.style.configure("PanelSub.TLabel", font=sub_font)
        self.style.configure("PanelBold.TLabel", font=("Microsoft YaHei UI", metrics["sub_font"], "bold"))
        self.style.configure("RtxOk.TLabel", font=("Microsoft YaHei UI", metrics["sub_font"], "bold"))
        self.style.configure("RtxWarn.TLabel", font=("Microsoft YaHei UI", metrics["sub_font"], "bold"))
        self.style.configure("Panel.TCheckbutton", font=sub_font)
        self.style.configure("TCheckbutton", font=body_font)
        self.style.configure("TButton", font=body_font, padding=(metrics["btn_pad_x"], metrics["btn_pad_y"]))
        self.style.configure(
            "Small.TButton",
            font=sub_font,
            padding=(max(6, int(round(8 * scale))), max(3, int(round(4 * scale)))),
        )
        self.style.configure(
            "Main.TButton",
            font=("Microsoft YaHei UI", metrics["main_btn_font"], "bold"),
            padding=(metrics["main_btn_pad_x"], metrics["main_btn_pad_y"]),
        )
        self.style.configure("Paused.TButton", font=bold_font, padding=(metrics["btn_pad_x"], metrics["btn_pad_y"]))
        self.style.configure("TEntry", padding=metrics["entry_pad"])
        self.style.configure("TCombobox", padding=max(3, metrics["entry_pad"] - 1))
        self.style.configure("Accent.Horizontal.TProgressbar", thickness=metrics["progress_thickness"])
        self.style.configure("Queue.Treeview", font=sub_font, rowheight=metrics["tree_row_h"])
        self.style.configure("Queue.Treeview.Heading", font=("Microsoft YaHei UI", metrics["sub_font"], "bold"))
        self.root.option_add("*TCombobox*Listbox.font", body_font)
        for widget in self._font_inputs:
            widget.configure(font=body_font)

        self.box.configure(padding=(metrics["pad_x"], metrics["pad_y"], metrics["pad_x"], metrics["pad_y"]))
        div_pad = max(4, int(round(6 * scale)))
        for _role, div in self._dividers:
            div.pack_configure(pady=(div_pad, div_pad + 2))
        self._last_wrap = 0
        return True

    def _layout_queue_toolbar(self, _event=None):
        width = self.queue_toolbar.master.winfo_width()
        needed = self.queue_heading.winfo_reqwidth() + self.queue_toolbar.winfo_reqwidth() + 10
        wrapped = width < needed
        if bool(int(self.queue_toolbar.grid_info()["row"])) == wrapped:
            return
        if wrapped:
            self.queue_toolbar.grid_configure(row=1, column=0, columnspan=2, sticky="w", pady=(3, 0))
        else:
            self.queue_toolbar.grid_configure(row=0, column=1, columnspan=1, sticky="e", pady=0)

    def _schedule_sync_layout(self, _event=None):
        if self._syncing or self._resize_after_id is not None:
            return
        self._resize_after_id = self.root.after_idle(self._run_scheduled_layout)

    def _run_scheduled_layout(self):
        self._resize_after_id = None
        self.sync_layout()

    @contextmanager
    def _batch_layout_paint(self):
        # Tk sends many separate resize/paint messages for the sliders, labels
        # and queue. Keep the last complete frame on screen until they settle.
        hwnd = wintypes.HWND(self.box.winfo_id()) if os.name == "nt" else None
        if not hwnd or not ctypes.windll.user32.IsWindowVisible(hwnd):
            yield
            return
        user32 = ctypes.windll.user32
        wm_setredraw = 0x000B
        user32.SendMessageW(hwnd, wm_setredraw, 0, 0)
        try:
            yield
            self.box.update_idletasks()
        finally:
            user32.SendMessageW(hwnd, wm_setredraw, 1, 0)
            # RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_FRAME
            user32.RedrawWindow(hwnd, None, None, 0x0485)

    def toggle_fullscreen(self, _event=None):
        # On Windows Tk replaces the native wrapper HWND for each transition.
        # Keep Explorer drops on the new handle and preserve the unzoomed bounds.
        if os.name == "nt" and not self._fullscreen and self.root.state() == "zoomed":
            placement = _WindowPlacement()
            placement.length = ctypes.sizeof(placement)
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(self.root.winfo_id())
            if user32.GetWindowPlacement(hwnd, ctypes.byref(placement)):
                self._saved_placement = placement
        self._uninstall_win32_drop_target()
        self._fullscreen = not self._fullscreen
        self.root.attributes("-fullscreen", self._fullscreen)
        if not self._fullscreen and self._saved_placement is not None:
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(self.root.winfo_id())
            user32.SetWindowPlacement(hwnd, ctypes.byref(self._saved_placement))
            self._saved_placement = None
        self._install_win32_drop_target()
        self._schedule_sync_layout()

    def exit_fullscreen(self, _event=None):
        if self._fullscreen:
            self.toggle_fullscreen()

    def sync_layout(self, _event=None):
        if self._syncing:
            return
        if self._resize_after_id is not None:
            self.root.after_cancel(self._resize_after_id)
            self._resize_after_id = None
        width, height = self.root.winfo_width(), self.root.winfo_height()
        vw, vh = self.viewport.winfo_width(), self.viewport.winfo_height()
        if vw <= 1 or vh <= 1:
            return
        # Scrollbar width must never participate in the font scale. Allow
        # space for the expanded controls before scaling up large windows.
        base_h = min(820.0, max(720.0, height / self.dpi_scale))
        metrics = compute_proportional_scale(width, height, self.dpi_scale, base_h=base_h)
        self._syncing = True
        try:
            if self._applied_scale != metrics["scale"]:
                with self._batch_layout_paint():
                    self._layout_viewport(vw, vh, metrics)
            else:
                self._layout_viewport(vw, vh, metrics)
        finally:
            self._syncing = False
            if ((vw, vh) != (self.viewport.winfo_width(), self.viewport.winfo_height())
                    or (width, height) != (self.root.winfo_width(), self.root.winfo_height())):
                self._last_box_size = None
                self._schedule_sync_layout()

    def _layout_viewport(self, vw, vh, metrics):
        self._apply_proportional_metrics(metrics)
        self._apply_wrap_for_width(vw, metrics["pad_x"])
        if self._last_box_size is None or self._last_box_size[0] != vw:
            self.viewport.itemconfigure(self._window_id, width=vw)
        self.box.update_idletasks()
        # Configure can arrive while Tk is measuring the text and toolbar.
        # Never commit a size from the old fullscreen or maximized window.
        if (vw, vh) != (self.viewport.winfo_width(), self.viewport.winfo_height()):
            return

        req_h = self.box.winfo_reqheight()
        target_h = max(vh, req_h)
        box_size = (vw, target_h)
        if box_size != self._last_box_size:
            self.viewport.coords(self._window_id, 0, 0)
            self.viewport.itemconfigure(self._window_id, width=vw, height=target_h)
            self._last_box_size = box_size

        # Keep column proportions balanced across window widths.
        idx_w = max(40, int(round(44 * metrics["scale"] * self.dpi_scale)))
        state_w = max(120, int(round(145 * metrics["scale"] * self.dpi_scale)))
        rem_w = max(320, vw - 2 * metrics["pad_x"] - idx_w - state_w - 28)
        self.queue_tree.column("idx", width=idx_w)
        self.queue_tree.column("file", width=int(rem_w * 0.52))
        self.queue_tree.column("params", width=int(rem_w * 0.48))
        self.queue_tree.column("state", width=state_w)

        self.viewport.configure(scrollregion=(0, 0, max(1, vw), target_h))
        need_scroll = vh > 1 and req_h > vh + 2
        if need_scroll != self._scrollbar_visible:
            if need_scroll:
                self.scrollbar.pack(side="right", fill="y", before=self.viewport)
                self._scrollbar_visible = True
            else:
                self.scrollbar.pack_forget()
                self.viewport.yview_moveto(0.0)
                self._scrollbar_visible = False

    def _current_curve_overrides(self) -> tuple[float | None, float | None, float | None]:
        style_key = STYLE_LABELS[self.hdr_style.get()]
        if style_key not in STYLE_CURVE_DEFAULTS:
            return (None, None, None)
        def_g, def_b, def_p = STYLE_CURVE_DEFAULTS[style_key]
        g = round(float(self.curve_gamma.get()), 2)
        b = round(float(self.curve_base_nits.get()), 1)
        p = round(float(self.curve_peak_nits.get()), 1)
        return (
            None if abs(g - def_g) < 1e-6 else g,
            None if abs(b - def_b) < 1e-6 else b,
            None if abs(p - def_p) < 1e-6 else p,
        )

    def _sdr_filters_enabled(self) -> bool:
        return self.input_kind == "sdr" and STYLE_LABELS[self.hdr_style.get()] != "rtx_hdr"

    def _current_rate_control_overrides(self, strict: bool = False) -> tuple[int | None, float | None]:
        quality_key = QUALITY_LABELS[self.quality.get()]
        if quality_key not in ("fast", "standard", "fine"):
            return (None, None)
        mode = RATE_CONTROL_LABELS.get(self.rate_control_mode.get(), "preset")
        if mode == "cq":
            return (int(round(float(self.custom_cq_var.get()))), None)
        if mode == "bitrate":
            raw = self.target_bitrate_var.get().strip()
            try:
                mbps = float(raw)
            except ValueError:
                if strict:
                    raise ConversionError(f"目标码率必须是有效数字（{CUSTOM_BITRATE_MIN_MBPS:g}–{CUSTOM_BITRATE_MAX_MBPS:g} Mbps）。") from None
                return (None, None)
            if not math.isfinite(mbps) or not (CUSTOM_BITRATE_MIN_MBPS <= mbps <= CUSTOM_BITRATE_MAX_MBPS):
                if strict:
                    raise ConversionError(f"目标码率需在 {CUSTOM_BITRATE_MIN_MBPS:g} 至 {CUSTOM_BITRATE_MAX_MBPS:g} Mbps 之间。")
                return (None, None)
            return (None, round(mbps, 2))
        return (None, None)

    def _sync_rate_control_ui(self):
        for w in (self.rate_preset_hint, self.rate_cq_frame, self.rate_bitrate_frame):
            w.pack_forget()
        mode = RATE_CONTROL_LABELS.get(self.rate_control_mode.get(), "preset")
        if mode == "cq":
            self.rate_cq_frame.pack(side="left", fill="x", expand=True)
        elif mode == "bitrate":
            self.rate_bitrate_frame.pack(side="left", fill="x", expand=True)
        else:
            self.rate_preset_hint.pack(side="left", fill="x", expand=True)

    def _update_rate_control_state(self):
        quality_key = QUALITY_LABELS[self.quality.get()]
        allowed = (
            not self.running
            and self.input_kind not in ("hdr10", "dv_strip")
            and quality_key in ("fast", "standard", "fine")
        )
        self.rate_mode_combo.configure(state="readonly" if allowed else "disabled")
        self.custom_cq_scale.configure(state="normal" if allowed else "disabled")
        self.target_bitrate_entry.configure(state="normal" if allowed else "disabled")
        for b in self.bitrate_pill_buttons:
            b.configure(state="normal" if allowed else "disabled")

    def _on_rate_control_mode_changed(self):
        self._sync_rate_control_ui()
        self._update_advanced_toggle_text()
        self.update_encoding_note()

    def _on_custom_cq_slider(self, val):
        if self._updating_sliders:
            return
        snapped = max(CUSTOM_CQ_MIN, min(CUSTOM_CQ_MAX, int(round(float(val)))))
        self._updating_sliders = True
        self.custom_cq_var.set(snapped)
        self._updating_sliders = False
        self.custom_cq_text.set(f"{snapped}（越大越小）")
        self._update_advanced_toggle_text()
        self.update_encoding_note()

    def _set_bitrate_preset(self, val: str):
        self.target_bitrate_var.set(val)
        self._update_advanced_toggle_text()
        self.update_encoding_note()

    def _on_bitrate_var_changed(self):
        if RATE_CONTROL_LABELS.get(self.rate_control_mode.get()) == "bitrate":
            self._update_advanced_toggle_text()
            self.update_encoding_note()

    def _on_quality_selected(self):
        self._update_rate_control_state()
        self._update_advanced_toggle_text()
        self.update_encoding_note()

    def _update_advanced_toggle_text(self):
        arrow = "▾ 收起微调 / 高级" if self.advanced_expanded else "▸ 曲线微调 / 高级"
        g_ov, b_ov, p_ov = self._current_curve_overrides()
        cq_ov, bps_ov = self._current_rate_control_overrides()
        has_custom = (
            any(v is not None for v in (g_ov, b_ov, p_ov, cq_ov, bps_ov))
            or bool(self.background_mode.get())
            or (self._sdr_filters_enabled() and (self.denoise.get() or self.deband.get()))
        )
        style_key = STYLE_LABELS[self.hdr_style.get()]
        if style_key == "rtx_hdr":
            tag = "（RTX 参数）"
        elif has_custom:
            tag = "（已调整）"
        else:
            tag = ""
        self.advanced_toggle_button.configure(text=arrow + tag)

    def _refresh_curve_summary(self):
        style_key = STYLE_LABELS[self.hdr_style.get()]
        if style_key not in STYLE_CURVE_DEFAULTS:
            self._update_advanced_toggle_text()
            return
        g_ov, b_ov, p_ov = self._current_curve_overrides()
        cp = resolve_curve_params(style_key, g_ov, b_ov, p_ov)
        self.curve_gamma_text.set(f"{cp['gamma']:.2f}")
        self.curve_base_text.set(f"{int(round(cp['base_nits']))} nit")
        self.curve_peak_text.set(f"{cp['peak_int']} nit")
        status_tag = "已自定义" if cp["customized"] else "预设默认"
        self.curve_summary_text.set(
            f"当前参数（{status_tag}）：Gamma {cp['gamma']:.2f} · 漫反射基准 {cp['base_nits']:.0f} nit · "
            f"峰值 {cp['peak_int']} nit · MaxFALL 未测量（0）"
        )
        self._update_advanced_toggle_text()

    def _on_gamma_slider(self, val):
        if self._updating_sliders:
            return
        snapped = round(float(val) * 20.0) / 20.0
        self._updating_sliders = True
        self.curve_gamma.set(snapped)
        self._updating_sliders = False
        self._refresh_curve_summary()
        self.update_encoding_note()

    def _on_base_slider(self, val):
        if self._updating_sliders:
            return
        snapped = round(float(val) / 5.0) * 5.0
        self._updating_sliders = True
        self.curve_base_nits.set(snapped)
        self._updating_sliders = False
        self._refresh_curve_summary()
        self.update_encoding_note()

    def _on_peak_slider(self, val):
        if self._updating_sliders:
            return
        snapped = round(float(val) / 50.0) * 50.0
        self._updating_sliders = True
        self.curve_peak_nits.set(snapped)
        self._updating_sliders = False
        self._refresh_curve_summary()
        self.update_encoding_note()

    def reset_curve_defaults(self):
        style_key = STYLE_LABELS[self.hdr_style.get()]
        def_g, def_b, def_p = STYLE_CURVE_DEFAULTS.get(style_key, (BALANCED_GAMMA, BALANCED_BASE_NITS, BALANCED_PEAK_NITS))
        self._updating_sliders = True
        self.curve_gamma.set(def_g)
        self.curve_base_nits.set(def_b)
        self.curve_peak_nits.set(def_p)
        self._updating_sliders = False
        self._refresh_curve_summary()
        self.update_encoding_note()

    def _on_rtx_lum_slider(self, val):
        if self._updating_sliders:
            return
        snapped = int(round(float(val) / 50.0) * 50)
        self._updating_sliders = True
        self.rtx_max_luminance.set(snapped)
        self._updating_sliders = False
        self.rtx_max_lum_text.set(f"{snapped} nit")
        self.update_encoding_note()

    def _on_rtx_gray_slider(self, val):
        if self._updating_sliders:
            return
        snapped = int(round(float(val)))
        self._updating_sliders = True
        self.rtx_middle_gray.set(snapped)
        self._updating_sliders = False
        self.rtx_mid_gray_text.set(str(snapped))

    def _on_rtx_contrast_slider(self, val):
        if self._updating_sliders:
            return
        snapped = int(round(float(val) / 5.0) * 5)
        self._updating_sliders = True
        self.rtx_contrast.set(snapped)
        self._updating_sliders = False
        self.rtx_contrast_text.set(str(snapped))

    def _on_rtx_sat_slider(self, val):
        if self._updating_sliders:
            return
        snapped = int(round(float(val) / 5.0) * 5)
        self._updating_sliders = True
        self.rtx_saturation.set(snapped)
        self._updating_sliders = False
        self.rtx_saturation_text.set(str(snapped))

    def reset_rtx_defaults(self):
        self._updating_sliders = True
        self.rtx_max_luminance.set(1000)
        self.rtx_middle_gray.set(25)
        self.rtx_contrast.set(125)
        self.rtx_saturation.set(100)
        self._updating_sliders = False
        self.rtx_max_lum_text.set("1000 nit")
        self.rtx_mid_gray_text.set("25")
        self.rtx_contrast_text.set("125")
        self.rtx_saturation_text.set("100")
        self.update_encoding_note()

    def _on_processing_changed(self):
        self._update_advanced_toggle_text()
        self.update_encoding_note()

    def _sync_rtx_status_banner(self):
        info = self.rtx_hdr_info
        if info is None:
            self.rtx_status_text.set("正在检测外置 NVIDIA RTX AI HDR 引擎…")
            self.rtx_status_label.configure(style="RtxWarn.TLabel")
        elif info.get("available"):
            self.rtx_status_text.set(f"● 已就绪：{Path(info['exe_path']).name} + nvngx_truehdr.dll（Tensor Core AI 推理）")
            self.rtx_status_label.configure(style="RtxOk.TLabel")
        elif not info.get("nvenc_available"):
            self.rtx_status_text.set("○ 未就绪：需要支持 10-bit HEVC 的 NVIDIA RTX 20/30/40/50 系显卡")
            self.rtx_status_label.configure(style="RtxWarn.TLabel")
        elif info.get("exe_path") and not info.get("dll_found"):
            self.rtx_status_text.set("○ 缺少 nvngx_truehdr.dll（点击右侧“配置指引…”放入 bin 文件夹）")
            self.rtx_status_label.configure(style="RtxWarn.TLabel")
        else:
            self.rtx_status_text.set("○ 未安装外置组件（点击右侧“配置指引…”将 2 个文件放入 bin 文件夹）")
            self.rtx_status_label.configure(style="RtxWarn.TLabel")

    def _sync_advanced_subpanel(self):
        for panel in (self.curve_panel, self.vivid_panel, self.rtx_panel,
                      self.rate_control_div, self.rate_control_row, self.adv_footer):
            panel.pack_forget()
        style_key = STYLE_LABELS[self.hdr_style.get()]
        if style_key in STYLE_CURVE_DEFAULTS:
            self.curve_panel.pack(fill="x")
            self.rate_control_div.pack(fill="x", pady=(6, 5))
            self.rate_control_row.pack(fill="x")
            self.adv_footer.pack(fill="x", pady=(5, 0))
        elif style_key == "rtx_hdr":
            self.rtx_panel.pack(fill="x")
            self.rate_control_div.pack(fill="x", pady=(6, 5))
            self.rate_control_row.pack(fill="x")
            self._sync_rtx_status_banner()
        else:
            self.vivid_panel.pack(fill="x")
            self.rate_control_div.pack(fill="x", pady=(6, 5))
            self.rate_control_row.pack(fill="x")
            self.adv_footer.pack(fill="x", pady=(5, 0))
        self._update_rate_control_state()
        self._update_advanced_toggle_text()

    def _fit_window_height_for_drawer(self, expanding: bool):
        if self._fullscreen or self.root.state() == "zoomed":
            if not expanding:
                self._pre_drawer_height = None
            return
        self.box.update_idletasks()
        cur_w = self.root.winfo_width()
        cur_h = self.root.winfo_height()
        if cur_w <= 1 or cur_h <= 1:
            return
        max_h = max(cur_h, self.root.winfo_screenheight() - max(0, self.root.winfo_rooty()) - 80)
        if expanding:
            target_h = min(max_h, self.box.winfo_reqheight() + int(round(12 * self.dpi_scale)))
            if target_h > cur_h:
                self._pre_drawer_height = (cur_h, target_h)
                self.root.geometry(f"{cur_w}x{target_h}")
        elif self._pre_drawer_height:
            previous, expanded = self._pre_drawer_height
            self._pre_drawer_height = None
            if cur_h == expanded:
                self.root.geometry(f"{cur_w}x{previous}")

    def toggle_advanced_panel(self, force: bool | None = None):
        target = (not self.advanced_expanded) if force is None else bool(force)
        if target == self.advanced_expanded:
            return
        with self._batch_layout_paint():
            self.advanced_expanded = target
            self.queue_tree.configure(height=1 if target else 3)
            if target:
                self._sync_advanced_subpanel()
                self.advanced_border.pack(fill="x", pady=(2, 6), after=self.track_row)
            else:
                self.advanced_border.pack_forget()
            self._update_advanced_toggle_text()
            self._fit_window_height_for_drawer(target)
            self._last_box_size = None
            self._schedule_sync_layout()

    def _on_style_selected(self):
        style_key = STYLE_LABELS[self.hdr_style.get()]
        if style_key in STYLE_CURVE_DEFAULTS and style_key != self._last_curve_style:
            self._last_curve_style = style_key
            self.reset_curve_defaults()
        if style_key == "rtx_hdr":
            if self.resolution.get() != "保持原尺寸":
                self.resolution.set("保持原尺寸")
            if not self.advanced_expanded:
                self.toggle_advanced_panel(force=True)
        self._sync_advanced_subpanel()
        self._refresh_curve_summary()
        self.set_busy(self.running)
        self.update_encoding_note()

    def redetect_rtx_engine(self):
        self.rtx_status_text.set("正在重新扫描外置 RTX AI HDR 组件…")
        self.rtx_status_label.configure(style="RtxWarn.TLabel")

        def worker():
            try:
                clear_rtx_hdr_cache()
                rtx = detect_rtx_hdr_engine(force=True, detected_encoders=self.detected_encoders)
                self.queue.put(dict(stage="rtx_detect", rtx_hdr=rtx))
            except Exception as e:
                self.queue.put(dict(stage="rtx_detect", error=str(e)))
        threading.Thread(target=worker, daemon=True).start()

    def open_rtx_setup_guide(self):
        bin_dir = rtx_bin_directory()
        dlg = tk.Toplevel(self.root)
        dlg.title("配置 NVIDIA RTX AI HDR 外置引擎")
        dlg.configure(bg=SURFACE_BG)
        dlg.transient(self.root)
        dlg.grab_set()
        w = int(round(620 * self.dpi_scale))
        h = int(round(410 * self.dpi_scale))
        x = self.root.winfo_rootx() + max(20, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_rooty() + max(20, (self.root.winfo_height() - h) // 2)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.minsize(int(round(520 * self.dpi_scale)), int(round(360 * self.dpi_scale)))

        card = ttk.Frame(dlg, style="Card.TFrame", padding=(20, 16, 20, 16))
        card.pack(fill="both", expand=True)

        ttk.Label(card, text="如何启用 NVIDIA RTX AI HDR（TrueHDR 外置插件）", style="Section.TLabel").pack(anchor="w")
        body_text = (
            "由于 NVIDIA 官方 RTX Video SDK（nvngx_truehdr.dll）受专有许可限制，不能随本开源工具打包分发；"
            "但本工具已内置自动探测与封包管线，放入所需文件即可一键体验 RTX Tensor Core 逐帧 AI 反色调映射。\n\n"
            "硬件要求：NVIDIA RTX 20 / 30 / 40 / 50 系显卡（需较新 GeForce 驱动）。\n\n"
            "配置步骤（2 步完成）：\n"
            "1. 下载开源命令行工具 RTXVideoProcessor.exe（GitHub: DrC0ns0le/RTXVideoProcessor Releases）。\n"
            "2. 从 NVIDIA 官方 RTX Video SDK 获取 nvngx_truehdr.dll，将上述两个文件放入下方同一目录：\n"
        )
        ttk.Label(card, text=body_text, style="TLabel", wraplength=w - 48, justify="left").pack(anchor="w", pady=(8, 4))

        path_var = tk.StringVar(value=str(bin_dir))
        path_entry = ttk.Entry(card, textvariable=path_var, state="readonly")
        path_entry.pack(fill="x", pady=(0, 8))

        status_var = tk.StringVar(value=self.rtx_status_text.get())
        ttk.Label(card, textvariable=status_var, style="Sub.TLabel", wraplength=w - 48).pack(anchor="w", pady=(0, 12))

        def open_bin():
            bin_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(bin_dir))

        def recheck():
            clear_rtx_hdr_cache()
            rtx = detect_rtx_hdr_engine(force=True, detected_encoders=self.detected_encoders)
            self.rtx_hdr_info = rtx
            self._sync_rtx_status_banner()
            status_var.set(self.rtx_status_text.get())
            self.update_encoding_note()

        btns = ttk.Frame(card)
        btns.pack(fill="x", side="bottom")
        ttk.Button(btns, text="打开 bin 文件夹", style="Main.TButton", command=open_bin).pack(side="left")
        ttk.Button(btns, text="立即重新检测", command=recheck).pack(side="left", padx=(8, 0))
        ttk.Button(btns, text="关闭", command=dlg.destroy).pack(side="right")
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

    def detect_encoders_async(self):
        def probe_worker():
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                    f_enc = pool.submit(detect_encoders)
                    f_dv = pool.submit(detect_dv_tools)
                    f_gpu = pool.submit(detect_gpu_filter)
                    encoders = f_enc.result()
                    dv_tools = f_dv.result()
                    gpu_filter = f_gpu.result()
                rtx_hdr = detect_rtx_hdr_engine(detected_encoders=encoders)
                self.queue.put(dict(stage="encoders", encoders=encoders, dv_tools=dv_tools,
                                    gpu_filter=gpu_filter, rtx_hdr=rtx_hdr))
            except Exception as e:
                self.queue.put(dict(stage="encoders", error=str(e)))
        threading.Thread(target=probe_worker, daemon=True).start()

    def update_multipass_state(self):
        enc_key = ENCODER_LABELS[self.encoder.get()]
        style_key = STYLE_LABELS[self.hdr_style.get()]
        allowed = (
            not self.running
            and self.input_kind not in ("hdr10", "dv_strip")
            and not (self.input_kind == "sdr" and style_key == "rtx_hdr")
            and self.quality.get() != "画面无损编码"
            and enc_key in ("auto", "nvenc")
        )
        self.multipass_check.configure(state="normal" if allowed else "disabled")

    def update_encoding_note(self):
        notes = []
        if self.input_kind == "dv_strip":
            if self.dv_tools is not None and not self.dv_tools.get("dovi_rpu"):
                notes.append("提示：" + (self.dv_tools.get("strip_reason") or "缺少 dovi_rpu 滤镜，无法无损直剥。"))
            else:
                notes.append("杜比视界无损直剥：画面直接复制不重编码，输出尺寸／HDR 风格／画质／编码器已自动锁定；仍可选音效。")
            self.encoding_note.set("\n".join(notes))
            self.update_multipass_state()
            return
        if self.input_kind == "hdr10":
            notes.append("已有标准 HDR10：将直接保留原视频轨道，仅按音效设置处理音频。")
            self.encoding_note.set("\n".join(notes))
            self.update_multipass_state()
            return
        if self.input_kind == "dv_reencode" and self.dv_tools is not None and not self.dv_tools.get("libplacebo"):
            notes.append("提示：" + (self.dv_tools.get("libplacebo_reason") or "当前环境不支持 libplacebo／Vulkan。"))

        style_key = STYLE_LABELS[self.hdr_style.get()]
        quality_key = QUALITY_LABELS[self.quality.get()]
        enc_key = ENCODER_LABELS[self.encoder.get()]

        if self.input_kind == "sdr":
            if style_key == "balanced":
                g_ov, b_ov, p_ov = self._current_curve_overrides()
                cp = resolve_curve_params("balanced", g_ov, b_ov, p_ov)
                if cp["customized"]:
                    notes.append(
                        f"影院均衡高光（已微调）：Gamma {cp['gamma']:.2f} · 基准 {cp['base_nits']:.0f} nit · 峰值 {cp['peak_int']} nit（零凹陷单调，MaxCLL {cp['peak_int']}）。"
                    )
                else:
                    notes.append("影院均衡高光：Gamma 2.2 通透暗部（纯黑 0 nit）+ 无凹陷云层雪地高光层次 + 等色度肤色保护，峰值直达 1000 nit。")
            elif style_key == "adaptive":
                params = resolve_curve_params(style_key, *self._current_curve_overrides())
                notes.append(f"自适应高光随画面明暗调节，峰值上限 {params['peak_int']} nit。降噪、去色带和左右对比会使用软件解码。")
            elif style_key == "natural":
                g_ov, b_ov, p_ov = self._current_curve_overrides()
                cp = resolve_curve_params("natural", g_ov, b_ov, p_ov)
                if cp["customized"]:
                    notes.append(
                        f"柔和暗室保护（已微调）：Gamma {cp['gamma']:.2f} · 基准 {cp['base_nits']:.0f} nit · 峰值 {cp['peak_int']} nit（MaxCLL {cp['peak_int']}）。"
                    )
                else:
                    notes.append("柔和暗室保护：BT.1886 (Gamma 2.4) 全黑暗室基准与 450 nits 峰值，适合全黑环境观影与保守高光控制。")
            elif style_key == "rtx_hdr":
                notes.append("RTX 外置引擎无法中途保留片段，取消将丢弃本次进度。")
                if self.rtx_hdr_info is not None and not self.rtx_hdr_info.get("available"):
                    notes.append("NVIDIA RTX AI HDR 尚未配置：请点击上方“配置指引…”将 RTXVideoProcessor.exe 与 nvngx_truehdr.dll 放入 bin 目录。")
                else:
                    notes.append(
                        f"NVIDIA RTX AI HDR（外置引擎）：调用 RTX Tensor Core 逐帧 AI 推理（峰值 {self.rtx_max_luminance.get()} nit），由外置引擎内置 NVENC 编码后自动封包音轨与 HDR10 元数据。"
                    )
            else:
                notes.append("高对比风格：原版对数曲线，暗部更沉、色彩更艳丽，适合动漫与暗景；明亮实拍人脸可能偏亮。")

        is_lossless = quality_key == "lossless"
        is_rtx_sdr = self.input_kind == "sdr" and style_key == "rtx_hdr"
        if not is_rtx_sdr and self.detected_encoders is not None and enc_key in ALL_HARDWARE_ENCODERS:
            info = self.detected_encoders.get(enc_key, {})
            if not info.get("available"):
                notes.append(f"提示：{info.get('label', enc_key)} 当前不可用（{info.get('reason') or '未检测到兼容硬件'}），请改用“自动”或“CPU 软件编码”。")
            elif is_lossless and not info.get("lossless"):
                notes.append(f"提示：{info.get('label', enc_key)} 不支持 10-bit HEVC 无损编码，画面无损档请改用“自动”或“CPU 软件编码”。")
        if is_rtx_sdr and is_lossless:
            notes.append("提示：NVIDIA RTX AI HDR 引擎仅支持有损档位，请改用“极速轻量”“标准画质”“精细画质”或“接近原片大小”。")
        elif is_lossless:
            notes.append("画面无损会逐帧保留 HDR 处理后的像素（输出体积常为原片 5～15 倍），导出后默认逐帧校验（可点“停止并保留”跳过）；若优先控制体积，请选择“接近原片大小（有损）”。")
        elif quality_key == "source-size":
            notes.append("接近原片大小（有损）：按原文件大小和所选音轨自动分配视频码率；试转按片段时长折算，实际体积随画面复杂度略有浮动。")
        else:
            cq_ov, bps_ov = self._current_rate_control_overrides()
            if bps_ov is not None:
                notes.append(f"自定义目标码率已启用：按 {bps_ov:g} Mbps VBR 编码（保留当前档位编码速度预设）。")
            elif cq_ov is not None:
                notes.append(f"自定义质量值已启用：CQ/ICQ/CQP/CRF = {cq_ov}（数值越大体积越小）。")
            elif not is_rtx_sdr and self.multipass.get() and enc_key in ("auto", "nvenc"):
                notes.append("NVENC 双遍分析已启用：码率分配更精细，耗时约增加 30%～80%。")
        if enc_key == "vulkan" and not is_rtx_sdr and not is_lossless:
            notes.append("支持零拷贝时可减少内存与显存间的数据传输，未必更快。NVIDIA 显卡建议先选“自动”。")
        if not is_rtx_sdr and self.background_mode.get():
            notes.append("后台低占用模式已开启：解码与滤镜限制 ≤4 线程（速度略降，前台更流畅）。")
        self.encoding_note.set("\n".join(notes))
        self.update_multipass_state()
        self._update_rate_control_state()

    def path_row(self, parent, title, var, command, label):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(0, 5))
        ttk.Label(row, text=title, width=8).pack(side="left")
        entry = ttk.Entry(row, textvariable=var)
        entry.pack(side="left", fill="x", expand=True, padx=(8, 0))
        button = ttk.Button(row, text=label, command=command)
        button.pack(side="right", padx=(9, 0))
        self.controls += [entry, button]
        self._font_inputs.append(entry)

    def pick_input(self):
        p = filedialog.askopenfilename(title="选择 SDR／杜比视界／HDR 视频", filetypes=[("视频", "*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.ts"), ("所有文件", "*.*")])
        if p:
            self.set_input(p)

    def _reserved_queue_outputs(self) -> set[str]:
        return {t.output for t in self.task_queue if t.status in ("pending", "running", "paused")}

    def _next_output_path(self, source: Path, suffix: str) -> str:
        return next_unique_output_path(source, suffix, self._reserved_queue_outputs())

    def update_track_summary(self):
        if self.input_info is None:
            self.tracks_button.configure(state="disabled")
            return
        audio_effect = AUDIO_EFFECT_LABELS[self.audio_effect.get()]
        self.track_summary.set(
            format_track_summary(
                self.audio_tracks_meta,
                self.selected_audio_indices,
                self.subtitle_tracks_meta,
                self.selected_subtitle_indices,
                audio_effect=audio_effect,
            )
        )
        has_tracks = bool(self.audio_tracks_meta or self.subtitle_tracks_meta)
        self.tracks_button.configure(state="normal" if (not self.running and has_tracks) else "disabled")

    def open_track_selector(self):
        if self.running or not (self.audio_tracks_meta or self.subtitle_tracks_meta):
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("勾选保留的音轨与内嵌字幕")
        dlg.configure(bg=SURFACE_BG)
        dlg.transient(self.root)
        dlg.grab_set()
        w = int(round(620 * self.dpi_scale))
        h = int(round(460 * self.dpi_scale))
        x = self.root.winfo_rootx() + max(20, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_rooty() + max(20, (self.root.winfo_height() - h) // 2)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.minsize(int(round(500 * self.dpi_scale)), int(round(360 * self.dpi_scale)))

        card = ttk.Frame(dlg, style="Card.TFrame", padding=(18, 14, 18, 14))
        card.pack(fill="both", expand=True)

        ttk.Label(card, text="勾选需要保留的音轨与内嵌字幕（取消勾选将丢弃）", style="TLabel").pack(anchor="w")
        audio_effect = AUDIO_EFFECT_LABELS[self.audio_effect.get()]
        if audio_effect == "surround":
            ttk.Label(
                card,
                text="提示：当前为“虚拟环绕（双声道）”模式，将仅对勾选的第一条音轨进行双声道环绕处理。",
                style="Sub.TLabel",
            ).pack(anchor="w", pady=(3, 0))

        scroll_wrap = ttk.Frame(card)
        scroll_wrap.pack(fill="both", expand=True, pady=(10, 10))
        canvas = tk.Canvas(scroll_wrap, bg=SURFACE_BG, highlightthickness=0)
        sb = ttk.Scrollbar(scroll_wrap, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, style="Card.TFrame")
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb_visible = [False]

        def sync_dlg(_e=None):
            cw = canvas.winfo_width()
            ch = canvas.winfo_height()
            if cw > 1:
                canvas.itemconfigure(win_id, width=cw)
            req_h = inner.winfo_reqheight()
            canvas.configure(scrollregion=(0, 0, max(1, cw), req_h))
            need = ch > 1 and req_h > ch + 2
            if need != sb_visible[0]:
                if need:
                    sb.pack(side="right", fill="y", before=canvas)
                else:
                    sb.pack_forget()
                    canvas.yview_moveto(0.0)
                sb_visible[0] = need
        inner.bind("<Configure>", sync_dlg)
        canvas.bind("<Configure>", sync_dlg)

        def on_wheel(event):
            if sb_visible[0]:
                canvas.yview_scroll(-int(event.delta / 120), "units")
        dlg.bind("<MouseWheel>", on_wheel)

        audio_vars = []
        sub_vars = []
        sel_a_set = set(self.selected_audio_indices) if self.selected_audio_indices is not None else {t["stream_index"] for t in self.audio_tracks_meta}
        sel_s_set = set(self.selected_subtitle_indices) if self.selected_subtitle_indices is not None else {t["stream_index"] for t in self.subtitle_tracks_meta}

        def build_section(title_text, tracks, sel_set, store_list, is_sub=False):
            hdr = ttk.Frame(inner)
            hdr.pack(fill="x", pady=(6, 4))
            ttk.Label(hdr, text=title_text, style="Percent.TLabel").pack(side="left")
            if tracks:
                ttk.Button(hdr, text="全不选", style="Small.TButton", command=lambda: [v.set(False) for _, v in store_list]).pack(side="right")
                ttk.Button(hdr, text="全选", style="Small.TButton", command=lambda: [v.set(True) for _, v in store_list]).pack(side="right", padx=(0, 6))
                for t in tracks:
                    var = tk.BooleanVar(value=(t["stream_index"] in sel_set))
                    if is_sub:
                        tag = "  [MP4/MKV]" if t.get("mp4_supported") else "  [仅 MKV 支持]"
                    else:
                        tag = "  [MP4/MKV 直拷]" if t.get("mp4_copyable") else "  [建议 MKV 直拷]"
                    cb = ttk.Checkbutton(inner, text=t["label"] + tag, variable=var)
                    cb.pack(anchor="w", padx=(8, 4), pady=2)
                    store_list.append((t, var))
            else:
                ttk.Label(inner, text="（原片未包含此类轨道）", style="Sub.TLabel").pack(anchor="w", padx=(8, 4), pady=(0, 4))

        build_section(f"音轨（共 {len(self.audio_tracks_meta)} 条）", self.audio_tracks_meta, sel_a_set, audio_vars, is_sub=False)
        tk.Frame(inner, bg=DIVIDER_BG, height=1).pack(fill="x", pady=(10, 6))
        build_section(f"内嵌字幕（共 {len(self.subtitle_tracks_meta)} 条）", self.subtitle_tracks_meta, sel_s_set, sub_vars, is_sub=True)

        btns = ttk.Frame(card)
        btns.pack(fill="x", pady=(4, 0))

        def confirm():
            self.selected_audio_indices = [t["stream_index"] for t, v in audio_vars if v.get()]
            self.selected_subtitle_indices = [t["stream_index"] for t, v in sub_vars if v.get()]
            self.update_track_summary()
            dlg.destroy()

        ttk.Button(btns, text="取消", command=dlg.destroy).pack(side="right")
        ttk.Button(btns, text="确定", style="Main.TButton", command=confirm).pack(side="right", padx=(0, 8))
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        dlg.wait_window()

    def open_preview_dialog(self):
        if self.running:
            return
        source = self.input.get().strip().strip('"')
        output = self.output.get().strip().strip('"')
        if not source or not output:
            messagebox.showinfo("选择视频", "请先选择输入视频和导出位置。")
            return

        total_dur = self.input_duration if (self.tracks_source_path == source and self.input_duration > 0) else 0.0
        def_start, def_dur = default_preview_window(total_dur, self._last_preview_duration)

        dlg = tk.Toplevel(self.root)
        dlg.title("自定义试转片段")
        dlg.configure(bg=SURFACE_BG)
        dlg.transient(self.root)
        dlg.grab_set()
        w = int(round(600 * self.dpi_scale))
        card = ttk.Frame(dlg, style="Card.TFrame", padding=(20, 16, 20, 16))
        card.pack(fill="both", expand=True)
        btns = ttk.Frame(card)
        btns.pack(fill="x", side="bottom")

        ttk.Label(card, text="选择要试转的视频片段（默认从视频正中截取）", style="Section.TLabel").pack(anchor="w")
        name = Path(source).name
        if len(name) > 48:
            name = f"{name[:24]}…{name[-20:]}"
        dur_text = (
            f"当前视频：{name}  ·  总时长 {format_duration_clock(total_dur)}（{total_dur:.1f} 秒）"
            if total_dur > 0 else f"当前视频：{name}  ·  总时长未提供"
        )
        ttk.Label(card, text=dur_text, style="Sub.TLabel", wraplength=w - 50).pack(anchor="w", pady=(4, 12))

        start_var = tk.StringVar(value=format_duration_clock(def_start))
        dur_var = tk.StringVar(value=f"{def_dur:g}")
        range_summary = tk.StringVar()
        slider_var = tk.DoubleVar(value=def_start)
        updating = [False]

        def refresh_summary(*_a):
            try:
                st = parse_timecode_seconds(start_var.get())
                du = float(dur_var.get().strip())
                if not math.isfinite(du) or du <= 0:
                    raise ValueError("时长需大于 0")
                if total_dur > 0 and st >= total_dur:
                    range_summary.set(f"提示：起点 {format_duration_clock(st)} 超出视频总时长 {format_duration_clock(total_dur)}。")
                    return
                end_t = min(total_dur, st + du) if total_dur > 0 else (st + du)
                actual_du = max(0.0, end_t - st) if total_dur > 0 else du
                range_summary.set(
                    f"将试转片段：{format_duration_clock(st)} ～ {format_duration_clock(end_t)}（共 {actual_du:.1f} 秒）"
                )
                if not updating[0] and total_dur > 0:
                    updating[0] = True
                    slider_var.set(min(total_dur, st))
                    updating[0] = False
            except ValueError as err:
                range_summary.set(f"请输入有效格式（如 01:30 或 90）：{err}")

        if total_dur > 1.0:
            ttk.Label(card, text="拖动时间轴定位试转起点：").pack(anchor="w")
            max_start = max(0.0, total_dur - 1.0)
            def on_slide(val):
                if updating[0]:
                    return
                updating[0] = True
                start_var.set(format_duration_clock(float(val)))
                updating[0] = False
                refresh_summary()
            slider = ttk.Scale(card, from_=0.0, to=max_start, variable=slider_var, orient="horizontal", command=on_slide)
            slider.pack(fill="x", pady=(4, 8))

            preset_row = ttk.Frame(card)
            preset_row.pack(fill="x", pady=(0, 10))
            ttk.Label(preset_row, text="快速定位：", style="Sub.TLabel").pack(side="left")
            def jump_frac(frac):
                try:
                    cur_du = max(1.0, float(dur_var.get().strip()))
                except ValueError:
                    cur_du = 30.0
                if frac <= 0:
                    st = 0.0
                else:
                    st = max(0.0, min(max_start, total_dur * frac - cur_du * 0.5))
                updating[0] = True
                slider_var.set(st)
                start_var.set(format_duration_clock(st))
                updating[0] = False
                refresh_summary()
            for lbl, frac in (("片头 0%", 0.0), ("前段 25%", 0.25), ("正中 50%", 0.50), ("后段 75%", 0.75)):
                ttk.Button(preset_row, text=lbl, style="Small.TButton", command=lambda f=frac: jump_frac(f)).pack(side="left", padx=(6, 0))

        inp_grid = ttk.Frame(card)
        inp_grid.pack(fill="x", pady=(2, 8))
        inp_grid.columnconfigure(1, weight=1)
        inp_grid.columnconfigure(3, weight=1)
        ttk.Label(inp_grid, text="开始时间").grid(row=0, column=0, sticky="w", padx=(0, 8))
        st_entry = ttk.Entry(inp_grid, textvariable=start_var, width=14)
        st_entry.grid(row=0, column=1, sticky="ew", padx=(0, 16))
        ttk.Label(inp_grid, text="试转时长（秒）").grid(row=0, column=2, sticky="w", padx=(0, 8))
        du_entry = ttk.Entry(inp_grid, textvariable=dur_var, width=10)
        du_entry.grid(row=0, column=3, sticky="ew")

        dur_pills = ttk.Frame(card)
        dur_pills.pack(fill="x", pady=(0, 8))
        ttk.Label(dur_pills, text="常用时长：", style="Sub.TLabel").pack(side="left")
        for secs in (10, 15, 30, 60):
            ttk.Button(
                dur_pills,
                text=f"{secs} 秒",
                style="Small.TButton",
                command=lambda s=secs: dur_var.set(str(s)),
            ).pack(side="left", padx=(6, 0))

        start_var.trace_add("write", refresh_summary)
        dur_var.trace_add("write", refresh_summary)
        refresh_summary()

        ttk.Label(card, textvariable=range_summary, style="Percent.TLabel", wraplength=w - 50).pack(anchor="w", pady=(6, 12))

        compare = tk.BooleanVar(value=False)
        if self._sdr_filters_enabled() and QUALITY_LABELS[self.quality.get()] != "lossless":
            ttk.Checkbutton(
                card, text="左右对比（左原片 / 右 HDR）", variable=compare,
            ).pack(anchor="w")
            ttk.Label(card, text="左侧以 240 nit 为白位，左右等比缩小。仅此次试转生效。", style="Sub.TLabel").pack(
                anchor="w", pady=(2, 10)
            )
        elif self.input_kind in ("hdr10", "dv_strip"):
            ttk.Label(
                card, text="为精确截取，试转将用 CPU 无损编码 HDR10 画面，可能耗时且占用较多空间。完整导出仍直接复制画面。",
                style="Sub.TLabel", wraplength=w - 50,
            ).pack(anchor="w", pady=(0, 10))
        chosen = [None]

        def confirm():
            try:
                st = parse_timecode_seconds(start_var.get())
                du = float(dur_var.get().strip())
                if not math.isfinite(du) or du <= 0:
                    raise ValueError("试转时长必须大于 0 秒。")
                if total_dur > 0 and st >= total_dur:
                    raise ValueError("开始时间不能超过视频总时长。")
            except ValueError as err:
                messagebox.showinfo("参数无效", str(err), parent=dlg)
                return
            self._last_preview_duration = du
            chosen[0] = (round(st, 2), round(du, 2))
            dlg.destroy()

        ttk.Button(btns, text="取消", command=dlg.destroy).pack(side="right")
        ttk.Button(btns, text="开始试转", style="Main.TButton", command=confirm).pack(side="right", padx=(0, 8))
        dlg.bind("<Return>", lambda _e: confirm())
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        dlg.update_idletasks()
        w = min(max(w, dlg.winfo_reqwidth()), self.root.winfo_screenwidth() - 40)
        h = min(dlg.winfo_reqheight() + 8, self.root.winfo_screenheight() - 80)
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 2)
        dlg.minsize(w, h)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.wait_window()

        if chosen[0] is not None:
            st, du = chosen[0]
            self.start(preview=True, preview_start=st, preview_duration=du, compare_preview=compare.get())

    def set_input(self, path):
        self.tracks_source_path = None
        self.input.set(path)
        self.input_kind = "sdr"
        self.input_dv = None
        self.start_button.configure(text="导出完整 HDR")
        self.set_busy(self.running)
        self.update_encoding_note()
        source = Path(path)
        default_ext = ".mkv" if source.suffix.lower() == ".mkv" else ".mp4"
        initial_output = self._next_output_path(source, f"_HDR{default_ext}")
        self.output.set(initial_output)
        self.input_info = None
        self.input_duration = 0.0
        self.audio_tracks_meta = []
        self.subtitle_tracks_meta = []
        self.selected_audio_indices = None
        self.selected_subtitle_indices = None
        self.track_summary.set("正在读取音轨与内嵌字幕…")
        self.tracks_button.configure(state="disabled")
        self.info.set("正在读取视频信息…")

        def read():
            try:
                inspected = inspect_input(source)
                kind = inspected["kind"]
                p = inspected["properties"]
                dv = inspected["dv"]
                audio = inspected.get("audio") or {}
                audio_tracks = inspected.get("audio_tracks") or []
                subtitle_tracks = inspected.get("subtitle_tracks") or []
                default_container = inspected.get("default_container") or ("mkv" if source.suffix.lower() == ".mkv" else "mp4")
                duration_label = f"{p['duration']:.1f} 秒" if p["duration"] else "时长未提供"
                if audio.get("count"):
                    ch_info = audio.get("primary_label") or "音频"
                    audio_tag = (
                        f"  ·  {audio['count']} 条音轨（{ch_info} 等）"
                        if audio["count"] > 1 else f"  ·  {ch_info}"
                    )
                else:
                    audio_tag = "  ·  无音轨"
                sub_tag = f"  ·  {len(subtitle_tracks)} 条字幕" if subtitle_tracks else ""
                base = f"{p['width']} × {p['height']}  ·  {p['fps']:g} 帧/秒  ·  {duration_label}{audio_tag}{sub_tag}  ·  "
                if kind == "dv_strip":
                    msg = base + f"杜比视界 {dv['profile_label']} → 秒级无损直剥 HDR10"
                    if dv.get("dv_profile") == 7:
                        msg += "\n说明：保留原生 10-bit HDR10 基础层并剥离增强层与 RPU，零重编码损失（不烘焙 FEL 增量）。"
                    else:
                        msg += "\n说明：直接剥离杜比视界 RPU 并保留原生 HDR10 码流，零重编码、零画质损失。"
                elif kind == "dv_reencode":
                    msg = base + f"杜比视界 {dv['profile_label']} → libplacebo 还原 + HDR10"
                elif kind == "hdr10":
                    msg = base + "HDR10 · 画面直拷（仅加音效）"
                else:
                    msg = base + "SDR → HDR10"
                    if p["guessed"]:
                        msg += "\n" + "；".join(p["guessed"])
                self.queue.put(dict(
                    stage="input",
                    path=path,
                    message=msg,
                    kind=kind,
                    dv=dv,
                    duration=float(p.get("duration") or 0.0),
                    info=inspected.get("info"),
                    audio_tracks=audio_tracks,
                    subtitle_tracks=subtitle_tracks,
                    default_container=default_container,
                    initial_output=initial_output,
                ))
            except Exception as e:
                self.queue.put(dict(
                    stage="input", path=path, message=str(e), kind="sdr", dv=None,
                    duration=0.0, info=None, audio_tracks=[], subtitle_tracks=[], default_container="mp4",
                ))
        threading.Thread(target=read, daemon=True).start()

    def pick_output(self):
        current = Path(self.output.get() or "output_HDR.mp4")
        default_ext = current.suffix.lower() if current.suffix.lower() in (".mp4", ".mkv") else ".mp4"
        filetypes = (
            [("MKV 视频 (*.mkv，完整保留 TrueHD/DTS-HD 与蓝光字幕)", "*.mkv"), ("MP4 视频 (*.mp4)", "*.mp4")]
            if default_ext == ".mkv" else
            [("MP4 视频 (*.mp4)", "*.mp4"), ("MKV 视频 (*.mkv，完整保留 TrueHD/DTS-HD 与蓝光字幕)", "*.mkv")]
        )
        p = filedialog.asksaveasfilename(title="保存 HDR 副本", defaultextension=default_ext, initialfile=current.name,
                                       filetypes=filetypes, confirmoverwrite=False)
        if p:
            self.output.set(p)

    def _collect_current_config(self) -> dict | None:
        source = self.input.get().strip().strip('"')
        output = self.output.get().strip().strip('"')
        if not source or not output:
            messagebox.showinfo("选择视频", "请先选择输入视频和导出位置。")
            return None
        resolution = RESOLUTION_LABELS[self.resolution.get()]
        hdr_style = STYLE_LABELS[self.hdr_style.get()]
        quality = QUALITY_LABELS[self.quality.get()]
        encoder = ENCODER_LABELS[self.encoder.get()]
        audio_effect = AUDIO_EFFECT_LABELS[self.audio_effect.get()]

        # Track-selection guard: only pass explicit stream lists if they match the current inspected source.
        tracks_valid = self.tracks_source_path == source and self.input_info is not None
        sel_audio = list(self.selected_audio_indices) if (tracks_valid and self.selected_audio_indices is not None) else None
        sel_subs = list(self.selected_subtitle_indices) if (tracks_valid and self.selected_subtitle_indices is not None) else None
        if audio_effect == "surround" and sel_audio is not None and len(sel_audio) == 0 and self.audio_tracks_meta:
            messagebox.showinfo("未勾选音轨", "虚拟环绕模式需要至少勾选 1 条音轨，请点击“勾选音轨 / 字幕…”重新勾选。")
            return None

        if Path(output).suffix.lower() == ".mp4" and tracks_valid:
            compat = check_container_compatibility(
                self.input_info,
                "mp4",
                audio_effect=audio_effect,
                audio_streams=sel_audio,
                subtitle_streams=sel_subs,
            )
            if compat["needs_warning"]:
                choice = messagebox.askyesnocancel(
                    "MP4 封装兼容提示",
                    compat["warning_message"]
                    + "\n\n• 点击「是」：自动改存为 .mkv（mov_text 字幕转为 SRT，样式可能变化）"
                    + "\n• 点击「否」：仍按 .mp4 导出"
                    + "\n• 点击「取消」：返回修改设置",
                )
                if choice is None:
                    return None
                if choice is True:
                    mkv_dest = Path(output).with_suffix(".mkv")
                    output = available_destination(mkv_dest, self._reserved_queue_outputs())
                    self.output.set(output)

        try:
            custom_cq, target_bitrate_mbps = self._current_rate_control_overrides(strict=True)
        except ConversionError as err:
            messagebox.showinfo("码控参数无效", str(err))
            return None
        g_ov, b_ov, p_ov = self._current_curve_overrides()
        return dict(
            source=source,
            output=output,
            resolution=resolution,
            hdr_style=hdr_style,
            quality=quality,
            encoder=encoder,
            audio_effect=audio_effect,
            multipass=bool(self.multipass.get()),
            background_mode=bool(self.background_mode.get()),
            denoise=self._sdr_filters_enabled() and self.denoise.get(),
            deband=self._sdr_filters_enabled() and self.deband.get(),
            custom_cq=custom_cq,
            target_bitrate_mbps=target_bitrate_mbps,
            curve_gamma=g_ov,
            curve_base_nits=b_ov,
            curve_peak_nits=p_ov,
            rtx_max_luminance=int(self.rtx_max_luminance.get()),
            rtx_middle_gray=int(self.rtx_middle_gray.get()),
            rtx_contrast=int(self.rtx_contrast.get()),
            rtx_saturation=int(self.rtx_saturation.get()),
            audio_streams=sel_audio,
            subtitle_streams=sel_subs,
        )

    def add_to_queue(self):
        if self.running:
            return
        cfg = self._collect_current_config()
        if cfg is None:
            return
        source_path = Path(cfg["source"])
        if not source_path.is_file():
            messagebox.showinfo("找不到视频", "原始视频文件不存在，请重新选择。")
            return
        output_path = Path(cfg["output"])
        if output_path.suffix.lower() not in (".mp4", ".mkv"):
            messagebox.showinfo("导出格式", "导出文件请使用 .mp4 或 .mkv 后缀。")
            return
        if output_path != self._queue_output_suggestion:
            self._queue_output_base = output_path
        cfg["output"] = available_destination(output_path, self._reserved_queue_outputs())

        task = QueueTask(
            task_id=uuid.uuid4().hex[:10],
            source=cfg["source"],
            output=cfg["output"],
            resolution=cfg["resolution"],
            hdr_style=cfg["hdr_style"],
            quality=cfg["quality"],
            encoder=cfg["encoder"],
            audio_effect=cfg["audio_effect"],
            multipass=cfg["multipass"],
            background_mode=cfg["background_mode"],
            denoise=cfg["denoise"],
            deband=cfg["deband"],
            custom_cq=cfg["custom_cq"],
            target_bitrate_mbps=cfg["target_bitrate_mbps"],
            curve_gamma=cfg["curve_gamma"],
            curve_base_nits=cfg["curve_base_nits"],
            curve_peak_nits=cfg["curve_peak_nits"],
            rtx_max_luminance=cfg["rtx_max_luminance"],
            rtx_middle_gray=cfg["rtx_middle_gray"],
            rtx_contrast=cfg["rtx_contrast"],
            rtx_saturation=cfg["rtx_saturation"],
            audio_streams=cfg["audio_streams"],
            subtitle_streams=cfg["subtitle_streams"],
            summary=format_queue_task_summary(
                cfg["output"], cfg["hdr_style"], cfg["quality"], cfg["resolution"],
                cfg["audio_effect"], cfg["audio_streams"], cfg["subtitle_streams"],
                curve_gamma=cfg["curve_gamma"],
                curve_base_nits=cfg["curve_base_nits"],
                curve_peak_nits=cfg["curve_peak_nits"],
                rtx_max_luminance=cfg["rtx_max_luminance"],
                custom_cq=cfg["custom_cq"],
                target_bitrate_mbps=cfg["target_bitrate_mbps"],
                denoise=cfg["denoise"], deband=cfg["deband"],
            ),
        )
        self.task_queue.append(task)
        self.refresh_queue_ui()
        # Advance output box suggestion so adding again won't collide.
        suggestion = available_destination(self._queue_output_base, self._reserved_queue_outputs())
        self._queue_output_suggestion = Path(suggestion)
        self.output.set(suggestion)
        self.status.set(f"已加入任务列表：{source_path.name}（共 {len(self._pending_tasks())} 项等待执行）。")

    def _append_files_to_queue(self, files: list[Path | str]) -> int:
        try:
            custom_cq, target_bitrate_mbps = self._current_rate_control_overrides(strict=True)
        except ConversionError as err:
            messagebox.showinfo("码控参数无效", str(err))
            return 0
        resolution = RESOLUTION_LABELS[self.resolution.get()]
        hdr_style = STYLE_LABELS[self.hdr_style.get()]
        quality = QUALITY_LABELS[self.quality.get()]
        encoder = ENCODER_LABELS[self.encoder.get()]
        audio_effect = AUDIO_EFFECT_LABELS[self.audio_effect.get()]
        multipass = bool(self.multipass.get())
        background_mode = bool(self.background_mode.get())
        denoise = self._sdr_filters_enabled() and self.denoise.get()
        deband = self._sdr_filters_enabled() and self.deband.get()
        g_ov, b_ov, p_ov = self._current_curve_overrides()
        rtx_lum = int(self.rtx_max_luminance.get())
        rtx_gray = int(self.rtx_middle_gray.get())
        rtx_con = int(self.rtx_contrast.get())
        rtx_sat = int(self.rtx_saturation.get())

        added = 0
        for raw_path in files:
            src = Path(raw_path)
            if not src.is_file():
                continue
            ext = ".mkv" if src.suffix.lower() == ".mkv" else ".mp4"
            out = self._next_output_path(src, f"_HDR{ext}")
            task = QueueTask(
                task_id=uuid.uuid4().hex[:10],
                source=str(src),
                output=out,
                resolution=resolution,
                hdr_style=hdr_style,
                quality=quality,
                encoder=encoder,
                audio_effect=audio_effect,
                multipass=multipass,
                background_mode=background_mode,
                denoise=denoise, deband=deband,
                custom_cq=custom_cq,
                target_bitrate_mbps=target_bitrate_mbps,
                curve_gamma=g_ov,
                curve_base_nits=b_ov,
                curve_peak_nits=p_ov,
                rtx_max_luminance=rtx_lum,
                rtx_middle_gray=rtx_gray,
                rtx_contrast=rtx_con,
                rtx_saturation=rtx_sat,
                audio_streams=None,
                subtitle_streams=None,
                summary=format_queue_task_summary(
                    out, hdr_style, quality, resolution, audio_effect, None, None,
                    curve_gamma=g_ov, curve_base_nits=b_ov, curve_peak_nits=p_ov,
                    rtx_max_luminance=rtx_lum,
                    custom_cq=custom_cq, target_bitrate_mbps=target_bitrate_mbps,
                    denoise=denoise, deband=deband,
                ),
            )
            self.task_queue.append(task)
            added += 1
        self.refresh_queue_ui()
        if added and self.task_queue:
            self.queue_tree.see(self.task_queue[-1].task_id)
        return added

    def batch_add_to_queue(self):
        if self.running:
            return
        files = filedialog.askopenfilenames(
            title="批量选择要加入任务列表的视频（应用当前画质／风格／编码器设置）",
            filetypes=[("视频", "*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.ts *.m2ts"), ("所有文件", "*.*")],
        )
        if not files:
            return
        videos = collect_dropped_video_files(list(files))
        added = self._append_files_to_queue(videos)
        if added:
            self.status.set(f"已批量加入 {added} 个视频到任务列表（按集数自然排序，共 {len(self._pending_tasks())} 项等待执行）。")

    def _pending_tasks(self) -> list[QueueTask]:
        return [t for t in self.task_queue if t.status == "pending"]

    def refresh_queue_ui(self):
        sel = self.queue_tree.selection()
        selected_id = sel[0] if sel else None
        for item in self.queue_tree.get_children():
            self.queue_tree.delete(item)
        for idx, task in enumerate(self.task_queue, 1):
            src_name = Path(task.source).name
            out_name = Path(task.result_output or task.output).name
            file_col = f"{src_name}  →  {out_name}"
            self.queue_tree.insert("", "end", iid=task.task_id, values=(idx, file_col, task.summary, task.status_text))
        if selected_id and self.queue_tree.exists(selected_id):
            self.queue_tree.selection_set(selected_id)

        pending_cnt = sum(1 for t in self.task_queue if t.status == "pending")
        done_cnt = sum(1 for t in self.task_queue if t.status in ("done", "partial"))
        fail_cnt = sum(1 for t in self.task_queue if t.status == "failed")
        total_cnt = len(self.task_queue)
        if total_cnt == 0:
            self.queue_summary.set("暂无任务 · 可直接拖入多个视频或整个文件夹加入队列")
        else:
            parts = [f"共 {total_cnt} 项", f"等待 {pending_cnt}"]
            if done_cnt:
                parts.append(f"完成 {done_cnt}")
            if fail_cnt:
                parts.append(f"失败 {fail_cnt}")
            self.queue_summary.set(" · ".join(parts))

        self.start_queue_button.configure(
            text=f"开始队列 ({pending_cnt})" if pending_cnt else "开始队列",
            state="normal" if (not self.running and pending_cnt > 0) else "disabled",
        )

    def _update_queue_row_status(self, task_id: str, status: str, status_text: str):
        for task in self.task_queue:
            if task.task_id == task_id:
                task.status = status
                task.status_text = status_text
                if self.queue_tree.exists(task_id):
                    vals = list(self.queue_tree.item(task_id, "values"))
                    if len(vals) == 4:
                        vals[3] = status_text
                        self.queue_tree.item(task_id, values=vals)
                break

    def _show_task_details(self, event):
        task_id = self.queue_tree.identify_row(event.y) if event.keysym != "Return" else self.queue_tree.focus()
        task = next((item for item in self.task_queue if item.task_id == task_id), None)
        if task is None:
            return
        lines = [task.status_text, task.summary, f"原片：{task.source}", f"导出：{task.result_output or task.output}"]
        if task.report_path:
            lines.append(f"转换记录：{task.report_path}")
        if task.error_message:
            lines.append(task.error_message[:1200])
        messagebox.showinfo("任务详情", "\n\n".join(lines), parent=self.root)

    def move_selected_task(self, delta: int):
        if self.running:
            return
        sel = self.queue_tree.selection()
        if not sel:
            return
        tid = sel[0]
        idx = next((i for i, t in enumerate(self.task_queue) if t.task_id == tid), None)
        if idx is None:
            return
        target = idx + delta
        if 0 <= target < len(self.task_queue):
            self.task_queue[idx], self.task_queue[target] = self.task_queue[target], self.task_queue[idx]
            self.refresh_queue_ui()
            self.queue_tree.selection_set(tid)

    def remove_selected_task(self):
        if self.running:
            return
        sel = self.queue_tree.selection()
        if not sel:
            return
        tid = sel[0]
        self.task_queue = [t for t in self.task_queue if t.task_id != tid]
        self.refresh_queue_ui()

    def clear_completed_tasks(self):
        if self.running:
            return
        self.task_queue = [t for t in self.task_queue if t.status not in ("done", "partial", "cancelled", "failed")]
        self.refresh_queue_ui()

    def clear_queue(self):
        if self.running:
            return
        self.task_queue.clear()
        self.refresh_queue_ui()

    def _prepare_opts_for_source(self, opts: Options) -> Options:
        inspected = inspect_input(Path(opts.source))
        kind = inspected["kind"]
        rtx = kind == "sdr" and opts.hdr_style == "rtx_hdr"
        if kind != "sdr" or rtx:
            opts.denoise = opts.deband = False
            if opts.compare_preview:
                raise ConversionError("左右对比仅支持内置 HDR 风格的 SDR 试转。")
        if kind == "hdr10":
            opts.copy_hdr_video = True
            opts.resolution = "original"
            if opts.audio_effect == "original":
                raise ConversionError("这个视频已经是标准 HDR10，无需重复转换。请选择“虚拟环绕（双声道）”，即可只处理声音并保留 HDR 画面。")
        elif kind == "dv_strip":
            opts.copy_hdr_video = False
            opts.resolution = "original"
            opts.dv_mode = "strip"
        elif kind == "dv_reencode":
            opts.copy_hdr_video = False
            opts.dv_mode = "reencode"
        else:
            opts.copy_hdr_video = False
            opts.dv_mode = "auto"
        self.queue.put(dict(stage="pipeline", can_keep_partial=not rtx))
        return opts

    def _begin_run_state(self, is_queue: bool, is_preview: bool):
        self.running = True
        self._active_video_path = ""
        self._can_keep_partial = False
        self.last_output = ""
        self.last_report = ""
        self.report_button.configure(state="disabled")
        self.queue_running = is_queue
        self._current_is_preview = is_preview
        self.paused = False
        self.job_started = time.monotonic()
        self.pause_started_at = None
        self.paused_total = 0.0
        self.last_progress_info = None
        self._last_clock_tick = -1
        self.cancel.clear()
        self.keep_partial.clear()
        self.pause_event.clear()
        self.progress.set(0)
        self.percent_text.set("0.0%")
        self.status.set("正在准备…")
        self.detail.set("转换速度取决于视频尺寸与所选显卡/处理器；原片保持不变。")
        self.set_busy(True)

    def start(self, preview=False, preview_start: float = 0.0, preview_duration: float | None = None,
              compare_preview: bool = False):
        if self.running:
            return
        cfg = self._collect_current_config()
        if cfg is None:
            return
        output = cfg["output"]
        start_sec = 0.0
        dur_sec = None
        if preview:
            start_sec = max(0.0, float(preview_start))
            dur_sec = float(preview_duration) if preview_duration is not None else 30.0
            p = Path(output)
            ext = p.suffix if p.suffix.lower() in (".mp4", ".mkv") else ".mp4"
            st_tag = format_duration_clock(start_sec).replace(":", "m") + "s"
            du_tag = f"{int(round(dur_sec))}s"
            tag = f"_左右对比_{st_tag}_{du_tag}" if compare_preview else f"_试转_{st_tag}_{du_tag}"
            candidate = p.with_name(f"{p.stem}{tag}{ext}")
            output = available_destination(candidate, self._reserved_queue_outputs())

        opts = Options(
            cfg["source"], output,
            resolution=cfg["resolution"],
            quality=cfg["quality"],
            start=start_sec,
            duration=dur_sec,
            compare_preview=preview and compare_preview,
            denoise=cfg["denoise"],
            deband=cfg["deband"],
            audio_effect=cfg["audio_effect"],
            encoder=cfg["encoder"],
            hdr_style=cfg["hdr_style"],
            multipass=cfg["multipass"],
            background_mode=cfg["background_mode"],
            custom_cq=cfg["custom_cq"],
            target_bitrate_mbps=cfg["target_bitrate_mbps"],
            curve_gamma=cfg["curve_gamma"],
            curve_base_nits=cfg["curve_base_nits"],
            curve_peak_nits=cfg["curve_peak_nits"],
            rtx_max_luminance=cfg["rtx_max_luminance"],
            rtx_middle_gray=cfg["rtx_middle_gray"],
            rtx_contrast=cfg["rtx_contrast"],
            rtx_saturation=cfg["rtx_saturation"],
            audio_streams=cfg["audio_streams"],
            subtitle_streams=cfg["subtitle_streams"],
        )
        self._active_task_id = None
        self._active_queue_pos = (0, 0)
        self._begin_run_state(is_queue=False, is_preview=preview)

        def run():
            try:
                prepared = self._prepare_opts_for_source(opts)
                result = convert(prepared, self.queue.put, self.cancel, self.keep_partial, self.pause_event)
                self.queue.put(dict(stage="finished", result=result))
            except Cancelled as e:
                self.queue.put(dict(stage="cancelled", message=str(e)))
            except Exception as e:
                self.queue.put(dict(stage="error", message=str(e)))
        threading.Thread(target=run, daemon=True).start()

    def start_queue(self):
        if self.running:
            return
        pending = self._pending_tasks()
        if not pending:
            messagebox.showinfo("任务列表为空", "当前没有等待执行的任务，请先点击“加入任务列表”或“批量添加视频…”。")
            return
        self._begin_run_state(is_queue=True, is_preview=False)
        snapshot = list(pending)

        def run_batch():
            succeeded = 0
            failed = 0
            partial_cnt = 0
            stopped_by_user = False
            last_output = ""
            total_n = len(snapshot)
            for idx, task in enumerate(snapshot, 1):
                if self.cancel.is_set() or self.keep_partial.is_set():
                    stopped_by_user = True
                    break
                self.queue.put(dict(stage="queue_task_start", task_id=task.task_id, index=idx, total_count=total_n, name=Path(task.source).name))
                opts = Options(
                    task.source, task.output,
                    resolution=task.resolution,
                    quality=task.quality,
                    audio_effect=task.audio_effect,
                    encoder=task.encoder,
                    hdr_style=task.hdr_style,
                    multipass=task.multipass,
                    background_mode=task.background_mode,
                    denoise=task.denoise,
                    deband=task.deband,
                    custom_cq=task.custom_cq,
                    target_bitrate_mbps=task.target_bitrate_mbps,
                    curve_gamma=task.curve_gamma,
                    curve_base_nits=task.curve_base_nits,
                    curve_peak_nits=task.curve_peak_nits,
                    rtx_max_luminance=task.rtx_max_luminance,
                    rtx_middle_gray=task.rtx_middle_gray,
                    rtx_contrast=task.rtx_contrast,
                    rtx_saturation=task.rtx_saturation,
                    audio_streams=list(task.audio_streams) if task.audio_streams is not None else None,
                    subtitle_streams=list(task.subtitle_streams) if task.subtitle_streams is not None else None,
                )
                try:
                    prepared = self._prepare_opts_for_source(opts)
                    result = convert(
                        prepared,
                        lambda ev, tid=task.task_id, i=idx, n=total_n: self.queue.put({**ev, "task_id": tid, "queue_index": i, "queue_total": n}),
                        self.cancel,
                        self.keep_partial,
                        self.pause_event,
                    )
                    last_output = result["output"]
                    if result.get("partial"):
                        partial_cnt += 1
                        stopped_by_user = True
                        self.queue.put(dict(stage="queue_task_done", task_id=task.task_id, result=result))
                        break
                    succeeded += 1
                    self.queue.put(dict(stage="queue_task_done", task_id=task.task_id, result=result))
                except Cancelled as e:
                    stopped_by_user = True
                    self.queue.put(dict(stage="queue_task_cancelled", task_id=task.task_id, message=str(e)))
                    break
                except Exception as e:
                    failed += 1
                    self.queue.put(dict(stage="queue_task_error", task_id=task.task_id, message=str(e)))
            self.queue.put(dict(
                stage="queue_finished",
                succeeded=succeeded,
                failed=failed,
                partial=partial_cnt,
                stopped_by_user=stopped_by_user,
                last_output=last_output,
            ))

        threading.Thread(target=run_batch, daemon=True).start()

    def set_busy(self, busy):
        for c in self.controls:
            if isinstance(c, ttk.Combobox):
                c.configure(state="disabled" if busy else "readonly")
            else:
                c.configure(state="disabled" if busy else "normal")
        self.start_button.configure(state="disabled" if busy else "normal")
        self.preview_button.configure(state="disabled" if busy else "normal")
        self.add_queue_button.configure(state="disabled" if busy else "normal")
        for b in self.queue_edit_buttons:
            b.configure(state="disabled" if busy else "normal")
        self.stop_button.configure(state="normal" if busy else "disabled")
        self._update_keep_partial_button()
        self.pause_button.configure(
            text="继续" if (busy and self.paused) else "暂停",
            style="Paused.TButton" if (busy and self.paused) else "TButton",
            state="normal" if busy else "disabled",
        )
        if not busy:
            if not self._sdr_filters_enabled():
                self.denoise_check.configure(state="disabled")
                self.deband_check.configure(state="disabled")
            if self.input_kind in ("hdr10", "dv_strip"):
                self.resolution_combo.configure(state="disabled")
                self.quality_combo.configure(state="disabled")
                self.encoder_combo.configure(state="disabled")
            if self.input_kind != "sdr":
                self.style_combo.configure(state="disabled")
            elif STYLE_LABELS[self.hdr_style.get()] == "rtx_hdr":
                self.resolution_combo.configure(state="disabled")
                self.encoder_combo.configure(state="disabled")
        self.tracks_button.configure(
            state="normal" if (not busy and bool(self.audio_tracks_meta or self.subtitle_tracks_meta)) else "disabled"
        )
        self.update_multipass_state()
        self._update_rate_control_state()
        self.refresh_queue_ui()

    def toggle_pause(self):
        if not self.running or self.cancel.is_set() or self.keep_partial.is_set():
            return
        if not self.paused:
            self.paused = True
            self.pause_started_at = time.monotonic()
            self.pause_event.set()
            self.pause_button.configure(text="继续", style="Paused.TButton")
            self.status.set("已暂停转换，点击“继续”可恢复编码。")
            if self._active_task_id:
                pct = self.progress.get()
                self._update_queue_row_status(self._active_task_id, "paused", f"已暂停 {pct:.1f}%")
        else:
            if self.pause_started_at is not None:
                self.paused_total += max(0.0, time.monotonic() - self.pause_started_at)
                self.pause_started_at = None
            self.paused = False
            self.pause_event.clear()
            self.pause_button.configure(text="暂停", style="TButton")
            self.status.set("正在恢复转换编码…")
            if self._active_task_id:
                pct = self.progress.get()
                self._update_queue_row_status(self._active_task_id, "running", f"转换中 {pct:.1f}%")

    def _active_elapsed(self) -> float | None:
        if self.job_started is None:
            return None
        now = time.monotonic()
        extra = max(0.0, now - self.pause_started_at) if self.pause_started_at is not None else 0.0
        return max(0.0, now - self.job_started - self.paused_total - extra)

    def stop(self):
        self.paused = False
        self.pause_event.clear()
        self.cancel.set()
        self.pause_button.configure(state="disabled", text="暂停", style="TButton")
        self.save_partial_button.configure(state="disabled")
        self.status.set("正在取消并清理未完成的视频…")

    def _update_keep_partial_button(self):
        enabled = self.running and self._can_keep_partial and not self.cancel.is_set() and not self.keep_partial.is_set()
        self.save_partial_button.configure(state="normal" if enabled else "disabled")

    def stop_and_keep(self):
        if not self.running or not self._can_keep_partial or self.cancel.is_set():
            return
        self.paused = False
        self.pause_event.clear()
        self.keep_partial.set()
        self.pause_button.configure(state="disabled", text="暂停", style="TButton")
        self.save_partial_button.configure(state="disabled")
        self.status.set("正在正常封包并保存已转换的视频片段（请勿强行关闭）…")

    def _maybe_schedule_power_action(self):
        if self.cancel.is_set() or self.keep_partial.is_set():
            return
        action = POWER_LABELS.get(self.power_action.get(), "none")
        if action == "none":
            return
        action_label = "自动关机" if action == "shutdown" else "进入待机（睡眠）"
        dlg = tk.Toplevel(self.root)
        dlg.title(f"任务已完成 — {action_label}倒计时")
        dlg.configure(bg=SURFACE_BG)
        dlg.transient(self.root)
        dlg.grab_set()
        try:
            dlg.attributes("-topmost", True)
        except tk.TclError:
            pass
        w = int(round(460 * self.dpi_scale))
        h = int(round(200 * self.dpi_scale))
        x = self.root.winfo_rootx() + max(20, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_rooty() + max(20, (self.root.winfo_height() - h) // 2)
        dlg.geometry(f"{w}x{h}+{x}+{y}")

        card = ttk.Frame(dlg, style="Card.TFrame", padding=(20, 18, 20, 16))
        card.pack(fill="both", expand=True)
        remaining = [60]
        cancelled = [False]
        after_id = [None]
        msg_var = tk.StringVar()

        ttk.Label(card, text="所有 HDR 转换任务均已顺利完成", style="Section.TLabel").pack(anchor="w")
        ttk.Label(card, textvariable=msg_var, wraplength=w - 44).pack(anchor="w", pady=(8, 16))

        def do_cancel():
            cancelled[0] = True
            if after_id[0] is not None:
                try:
                    dlg.after_cancel(after_id[0])
                except tk.TclError:
                    pass
            dlg.destroy()

        def do_now():
            if cancelled[0]:
                return
            cancelled[0] = True
            if after_id[0] is not None:
                try:
                    dlg.after_cancel(after_id[0])
                except tk.TclError:
                    pass
            dlg.destroy()
            try:
                trigger_power_action(action)
            except Exception as err:
                messagebox.showerror("电源操作失败", str(err))

        def tick():
            if cancelled[0]:
                return
            if remaining[0] <= 0:
                do_now()
                return
            msg_var.set(f"系统将在 {remaining[0]} 秒后{action_label}。如需继续使用电脑，请点击下方取消。")
            remaining[0] -= 1
            after_id[0] = dlg.after(1000, tick)

        btns = ttk.Frame(card)
        btns.pack(fill="x", side="bottom")
        cancel_btn = ttk.Button(btns, text="取消（保持开机）", style="Main.TButton", command=do_cancel)
        cancel_btn.pack(side="right")
        ttk.Button(btns, text=f"立即{action_label}", command=do_now).pack(side="right", padx=(0, 8))
        dlg.protocol("WM_DELETE_WINDOW", do_cancel)
        dlg.bind("<Escape>", lambda _e: do_cancel())
        cancel_btn.focus_set()
        tick()

    def poll(self):
        try:
            while True:
                p = self.queue.get_nowait()
                stage = p["stage"]
                if stage == "input":
                    if self.input.get() == p["path"]:
                        self.info.set(p["message"])
                        self.input_kind = p.get("kind", "sdr")
                        self.input_dv = p.get("dv")
                        self.input_info = p.get("info")
                        self.input_duration = float(p.get("duration") or 0.0)
                        if self.input_info is not None:
                            self.tracks_source_path = p["path"]
                            self.audio_tracks_meta = list(p.get("audio_tracks") or [])
                            self.subtitle_tracks_meta = list(p.get("subtitle_tracks") or [])
                            self.selected_audio_indices = [t["stream_index"] for t in self.audio_tracks_meta]
                            self.selected_subtitle_indices = [t["stream_index"] for t in self.subtitle_tracks_meta]
                        else:
                            # Probe failed: keep track selections as None so convert() never strips audio accidentally.
                            self.tracks_source_path = None
                            self.audio_tracks_meta = []
                            self.subtitle_tracks_meta = []
                            self.selected_audio_indices = None
                            self.selected_subtitle_indices = None
                            self.track_summary.set("读取轨道失败，转换时将默认保留原片音轨")
                        if self.input_kind in ("hdr10", "dv_strip"):
                            self.resolution.set("保持原尺寸")
                        if self.output.get() == p.get("initial_output"):
                            name = Path(p["path"])
                            ext = ".mkv" if p.get("default_container") == "mkv" else ".mp4"
                            if self.input_kind == "hdr10":
                                self.output.set(self._next_output_path(name, f"_环绕{ext}"))
                            elif self.input_kind in ("dv_strip", "dv_reencode"):
                                self.output.set(self._next_output_path(name, f"_HDR10{ext}"))
                        button_text = {
                            "dv_strip": "无损导出 HDR10",
                            "dv_reencode": "导出完整 HDR10",
                            "hdr10": "导出环绕 HDR",
                        }.get(self.input_kind, "导出完整 HDR")
                        self.start_button.configure(text=button_text)
                        self.set_busy(self.running)
                        self.update_track_summary()
                        self.update_encoding_note()
                elif stage == "rtx_detect":
                    if "error" in p:
                        self.rtx_status_text.set("检测失败：" + p["error"])
                    else:
                        self.rtx_hdr_info = p.get("rtx_hdr")
                        self._sync_rtx_status_banner()
                        self.update_encoding_note()
                elif stage == "encoders":
                    if "error" in p:
                        self.encoder_status.set("未能自动检测编码器（转换时将再次检查）：" + p["error"])
                    else:
                        self.detected_encoders = p["encoders"]
                        self.dv_tools = p.get("dv_tools")
                        self.gpu_filter_caps = p.get("gpu_filter")
                        self.rtx_hdr_info = p.get("rtx_hdr")
                        self._sync_rtx_status_banner()
                        hw_labels = []
                        for key in HARDWARE_PRIORITY:
                            info = self.detected_encoders.get(key, {})
                            if info.get("available"):
                                suffix = "（含无损）" if info.get("lossless") else "（无损需用 CPU）"
                                hw_labels.append(info["short_label"] + suffix)
                        if self.detected_encoders.get("vulkan", {}).get("available"):
                            hw_labels.append("Vulkan 编码（实验）")
                        if hw_labels:
                            enc_part = "显卡加速：" + "、".join(hw_labels)
                        else:
                            enc_part = "显卡加速：未检测到可用硬编（使用 CPU x265）"
                        if not hw_labels:
                            gpu_part = "；色彩管线：CPU 浮点滤镜"
                        elif (self.gpu_filter_caps or {}).get("libplacebo_shader"):
                            gpu_part = "；可用 GPU 滤镜：libplacebo"
                        else:
                            gpu_part = "；色彩管线：多线程 CPU SIMD"
                        dv_part = ""
                        if self.dv_tools:
                            if self.dv_tools.get("strip_available") and self.dv_tools.get("libplacebo"):
                                dv_part = "；杜比视界：8.1/7 直剥 + 5/8.4 还原"
                            elif self.dv_tools.get("strip_available"):
                                dv_part = "；杜比视界：仅 8.1/7 无损直剥"
                            else:
                                dv_part = "；杜比视界：缺 dovi_rpu／libplacebo"
                        rtx_part = "；RTX AI：已就绪" if (self.rtx_hdr_info or {}).get("available") else ""
                        self.encoder_status.set(enc_part + gpu_part + dv_part + rtx_part + "。")
                        self.update_encoding_note()
                elif stage == "pipeline":
                    self._can_keep_partial = p["can_keep_partial"]
                    self._update_keep_partial_button()
                    if not self._can_keep_partial:
                        self.detail.set("RTX 外置引擎无法中途保留片段，取消将丢弃本次进度。")
                elif stage == "queue_task_start":
                    self._active_video_path = ""
                    self._can_keep_partial = False
                    self._update_keep_partial_button()
                    self._active_task_id = p["task_id"]
                    self._active_queue_pos = (p["index"], p["total_count"])
                    self.job_started = time.monotonic()
                    self.pause_started_at = time.monotonic() if self.paused else None
                    self.paused_total = 0.0
                    self.last_progress_info = None
                    self._last_clock_tick = -1
                    self.progress.set(0)
                    self.percent_text.set("0.0%")
                    self._update_queue_row_status(p["task_id"], "running", "转换中 0.0%")
                    if self.queue_tree.exists(p["task_id"]):
                        self.queue_tree.see(p["task_id"])
                    self.status.set(f"[队列 {p['index']}/{p['total_count']}] 正在准备：{p['name']}…")
                elif stage == "queue_task_done":
                    tid = p["task_id"]
                    res = p["result"]
                    self._remember_output(res)
                    for task in self.task_queue:
                        if task.task_id == tid:
                            task.result_output = self.last_output
                            task.report_path = self.last_report
                            task.error_message = res.get("report_warning") or ""
                            break
                    if res.get("partial"):
                        self._update_queue_row_status(tid, "partial", "已保留片段")
                    elif res.get("skipped_lossless_verify"):
                        self._update_queue_row_status(tid, "done", "已完成(跳过校验)")
                    elif res.get("report_warning"):
                        self._update_queue_row_status(tid, "done", "完成（无记录）")
                    else:
                        self._update_queue_row_status(tid, "done", "已完成")
                    self.refresh_queue_ui()
                elif stage == "queue_task_cancelled":
                    self._update_queue_row_status(p["task_id"], "cancelled", "已取消")
                    for task in self.task_queue:
                        if task.task_id == p["task_id"]:
                            task.error_message = p.get("message", "")
                            break
                    self.refresh_queue_ui()
                elif stage == "queue_task_error":
                    self._update_queue_row_status(p["task_id"], "failed", "失败")
                    for t in self.task_queue:
                        if t.task_id == p["task_id"]:
                            t.error_message = p["message"]
                    self.detail.set(f"队列任务失败（已继续下一项）：{p['message'][:300]}")
                    self.refresh_queue_ui()
                elif stage == "paused":
                    self.status.set(p["message"])
                    if self._active_task_id:
                        self._update_queue_row_status(self._active_task_id, "paused", f"已暂停 {float(p.get('percent', 0)):.1f}%")
                elif stage == "resumed":
                    prefix = (
                        f"[队列 {self._active_queue_pos[0]}/{self._active_queue_pos[1]}] "
                        if self.queue_running and self._active_queue_pos[1] > 0 else ""
                    )
                    self.status.set(prefix + (self._active_video_path or p["message"]))
                elif stage == "stopping":
                    self.save_partial_button.configure(state="disabled")
                    self.pause_button.configure(state="disabled", text="暂停", style="TButton")
                    self.status.set(p["message"])
                    self.last_progress_info = dict(stage="stopping")
                elif stage in ("encoding", "verifying", "done"):
                    pct = max(0.0, min(100.0, float(p.get("percent", 0) or 0)))
                    self.progress.set(pct)
                    self.percent_text.set(
                        "已保留" if (stage == "done" and p.get("partial")) else f"{pct:.1f}%"
                    )
                    q_prefix = (
                        f"[队列 {self._active_queue_pos[0]}/{self._active_queue_pos[1]}] "
                        if self.queue_running and self._active_queue_pos[1] > 0 else ""
                    )
                    if stage == "encoding" and p.get("plan"):
                        self._active_video_path = format_video_path(p["plan"])
                    if not self.paused:
                        message = self._active_video_path if stage == "encoding" else ""
                        self.status.set(q_prefix + (message or p["message"]))
                    if self._active_task_id and stage in ("encoding", "verifying"):
                        lbl = f"已暂停 {pct:.1f}%" if self.paused else ("校验中 99%" if stage == "verifying" else f"转换中 {pct:.1f}%")
                        self._update_queue_row_status(self._active_task_id, "paused" if self.paused else "running", lbl)
                    live_elapsed = p.get("elapsed")
                    if live_elapsed is None:
                        live_elapsed = self._active_elapsed()
                    if stage == "verifying":
                        self.last_progress_info = dict(stage="verifying")
                        if live_elapsed is not None:
                            self.detail.set(f"已用 {format_duration_clock(live_elapsed)}  ·  正在校验导出文件…")
                    elif stage == "done":
                        self.last_progress_info = dict(stage="done")
                    else:
                        if p.get("plan") and p["plan"].get("encoder_note") and "seconds" not in p:
                            self.detail.set(p["plan"]["encoder_note"])
                        if "seconds" in p:
                            sec = float(p["seconds"])
                            tot = float(p.get("total") or 0)
                            spd = p.get("speed") or ""
                            eta = p.get("eta_seconds")
                            if eta is None and live_elapsed is not None:
                                eta = estimate_eta_seconds(sec, tot, live_elapsed, spd)
                            self.last_progress_info = dict(
                                stage="encoding",
                                seconds=sec,
                                total=tot,
                                speed=spd,
                            )
                            self.detail.set(format_progress_detail(sec, tot, spd, live_elapsed, eta))
                elif stage == "queue_finished":
                    self.running = False
                    self.queue_running = False
                    self.paused = False
                    self._active_task_id = None
                    self._active_queue_pos = (0, 0)
                    self.job_started = None
                    self.pause_started_at = None
                    self.paused_total = 0.0
                    self.last_progress_info = None
                    self._last_clock_tick = -1
                    self.set_busy(False)
                    succ = p.get("succeeded", 0)
                    fail = p.get("failed", 0)
                    part = p.get("partial", 0)
                    stopped = bool(p.get("stopped_by_user"))
                    if p.get("last_output"):
                        self.last_output = p["last_output"]
                    if stopped:
                        self.percent_text.set("已停止")
                        self.status.set(f"队列已停止：已完成 {succ} 项，保留片段 {part} 项，失败 {fail} 项。")
                    else:
                        self.progress.set(100.0)
                        self.percent_text.set("100.0%")
                        self.status.set(f"任务列表执行完成：成功 {succ} 项" + (f"，失败 {fail} 项。" if fail else "。"))
                        if succ > 0 and not fail and not part:
                            self._maybe_schedule_power_action()
                    if self.last_output:
                        self.detail.set("最近导出：" + self.last_output)
                elif stage in ("finished", "cancelled", "error"):
                    total_elapsed = None
                    if stage == "finished":
                        total_elapsed = p["result"].get("elapsed_seconds")
                    if total_elapsed is None:
                        total_elapsed = self._active_elapsed()
                    was_preview = self._current_is_preview
                    self.running = False
                    self.queue_running = False
                    self.paused = False
                    self._current_is_preview = False
                    self.job_started = None
                    self.pause_started_at = None
                    self.paused_total = 0.0
                    self.last_progress_info = None
                    self._last_clock_tick = -1
                    self.set_busy(False)
                    if stage == "finished":
                        self._remember_output(p["result"])
                        plan = p["result"].get("plan", {})
                        encoder_label = format_video_path(plan) or plan.get("encoder_label")
                        is_partial = bool(p["result"].get("partial"))
                        skipped_verify = bool(p["result"].get("skipped_lossless_verify"))
                        self.progress.set(100.0)
                        self.percent_text.set("已保留" if is_partial else "100.0%")
                        if is_partial:
                            prefix = f"已停止并保留片段（{encoder_label}）" if encoder_label else "已停止并保留片段"
                            self.status.set(f"{prefix}：可正常播放，HDR10 检查均通过。")
                        elif skipped_verify:
                            prefix = f"已完成（{encoder_label}）" if encoder_label else "已完成"
                            self.status.set(f"{prefix}：已跳过逐帧无损校验并保留完整文件，HDR10 检查均通过。")
                        else:
                            done_prefix = f"已完成（{encoder_label}）" if encoder_label else "已完成"
                            self.status.set(f"{done_prefix}：HDR 视频和文件检查均通过。")
                        elapsed_prefix = (
                            f"总耗时 {format_duration_clock(total_elapsed)}  ·  "
                            if total_elapsed is not None else ""
                        )
                        size = p["result"].get("size_result")
                        if size:
                            elapsed_prefix += (
                                f"目标 {size['target_bytes'] / 1048576:.1f} MiB · "
                                f"实际 {size['actual_bytes'] / 1048576:.1f} MiB（{size['ratio']:.0%}）  ·  "
                            )
                        detail = elapsed_prefix + self.last_output
                        if p["result"].get("report_warning"):
                            detail += "\n" + p["result"]["report_warning"]
                        self.detail.set(detail)
                        if not was_preview and not is_partial:
                            self._maybe_schedule_power_action()
                    else:
                        self.status.set("已取消。" if stage == "cancelled" else "转换未完成。")
                        self.detail.set(p["message"][:500])
                        if stage == "error":
                            messagebox.showerror("转换未完成", p["message"])
        except queue.Empty:
            pass
        if self.running and not self.paused and self.job_started is not None:
            live_elapsed = self._active_elapsed()
            if live_elapsed is not None:
                whole_sec = int(live_elapsed)
                if whole_sec != self._last_clock_tick:
                    self._last_clock_tick = whole_sec
                    info = self.last_progress_info
                    if info and info.get("stage") == "encoding":
                        eta = estimate_eta_seconds(
                            info["seconds"], info["total"], live_elapsed, info.get("speed")
                        )
                        self.detail.set(
                            format_progress_detail(
                                info["seconds"], info["total"], info.get("speed", ""),
                                live_elapsed, eta,
                            )
                        )
                    elif info and info.get("stage") == "verifying":
                        self.detail.set(f"已用 {format_duration_clock(live_elapsed)}  ·  正在校验导出文件…")
                    elif info and info.get("stage") == "stopping":
                        self.detail.set(f"已用 {format_duration_clock(live_elapsed)}  ·  正在封包保存已转换片段…")
        self.root.after(120, self.poll)

    def _remember_output(self, result):
        self.last_output = result["output"]
        self.last_report = result.get("report_path") or ""
        self.report_button.configure(state="normal" if self.last_report else "disabled")

    def open_report(self):
        if self.last_report and Path(self.last_report).is_file():
            try:
                os.startfile(self.last_report)
            except OSError as exc:
                messagebox.showerror("无法打开转换记录", f"{self.last_report}\n{exc}", parent=self.root)
        else:
            self.report_button.configure(state="disabled")
            messagebox.showinfo("转换记录", "找不到本次转换记录，文件可能已移动。", parent=self.root)

    def open_folder(self):
        path = Path(self.last_output or self.output.get())
        if path.parent.is_dir():
            os.startfile(str(path.parent))

    def close(self):
        if self.running:
            if not messagebox.askyesno("正在转换", "取消当前转换并关闭？原片不会受影响。"):
                return
            self.paused = False
            self.pause_event.clear()
            self.cancel.set()
            self.status.set("正在停止转换…")
            self.root.after(200, self.close_after_cancel)
        else:
            self._uninstall_win32_drop_target()
            self.root.destroy()

    def close_after_cancel(self):
        if self.running:
            self.root.after(200, self.close_after_cancel)
        else:
            self._uninstall_win32_drop_target()
            self.root.destroy()


def main():
    if os.name == "nt":
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except OSError:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
