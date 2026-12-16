"""Offline SDR / Dolby Vision to HDR10 transcoder.

Built-in SDR-to-HDR styles:
- adaptive: blend protected and specular curves using local and frame luminance.
- balanced (default): colorimetric Gamma 2.2 linear BT.709->BT.2020 luminance-preserving
  zero-trough expansion with transparent shadow detail, rich cloud/snow highlight
  gradation, and specular headroom up to 1000 nits.
- natural: softer colorimetric BT.1886 luminance-preserving curve capped at 450 nits
  for dark-room viewing and conservative highlight protection.
- vivid (legacy): fixed logarithmic expansion in nonlinear RGB for stylized high-contrast
  presentations such as anime and dark scenes.
"""
from __future__ import annotations

import concurrent.futures
import ctypes
import dataclasses
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from fractions import Fraction
from typing import Callable

import adaptive

VERSION = "1.8.2"
SUPPORTED_OUTPUT_CONTAINERS = (".mp4", ".mkv")
SUPPORTED_VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".ts", ".m2ts", ".flv", ".wmv", ".mpg", ".mpeg",
})
CUSTOM_CQ_MIN = 14
CUSTOM_CQ_MAX = 34
CUSTOM_BITRATE_MIN_MBPS = 0.5
CUSTOM_BITRATE_MAX_MBPS = 200.0
MP4_COPY_AUDIO_CODECS = frozenset({"aac", "ac3", "eac3", "dts", "flac", "alac", "mp3", "opus"})
MP4_TEXT_SUBTITLE_CODECS = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"})
BITMAP_SUBTITLE_CODECS = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "pgssub"})
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
M1, M2 = 2610 / 16384, 2523 / 32
C1, C2, C3 = 3424 / 4096, 2413 / 128, 2392 / 128
ALGORITHM_ID = "Fixed logarithmic SDR-to-PQ tone expansion with chroma gain 0.56"
BALANCED_ALGORITHM_ID = "Colorimetric Gamma 2.2 linear BT.709-to-BT.2020 luminance-preserving zero-trough highlight-protected SDR-to-PQ expansion (1000 nits peak)"
NATURAL_ALGORITHM_ID = "Colorimetric BT.1886 linear BT.709-to-BT.2020 luminance-preserving highlight-protected SDR-to-PQ expansion (450 nits peak)"
RTX_HDR_ALGORITHM_ID = "NVIDIA RTX Video HDR (TrueHDR AI Tensor Core SDR-to-PQ tone expansion)"
DV_STRIP_ALGORITHM_ID = "Lossless Dolby Vision RPU/EL strip preserving native 10-bit HDR10 base layer"
DV_REENCODE_ALGORITHM_ID = "Dolby Vision to HDR10 conversion via libplacebo (apply_dolbyvision=true)"
MASTERING_DISPLAY = "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,1)"
# A curve's reference white does not bound the average of a bright frame.
# HEVC uses zero for unknown MaxFALL. No full-video luminance pass is run.
CONTENT_LIGHT = "1000,0"
BALANCED_CONTENT_LIGHT = "1000,0"
BALANCED_GAMMA = 2.2
BALANCED_BASE_NITS = 235.0
BALANCED_KNEE = 0.58
BALANCED_BOOST_NITS = 765.0
BALANCED_POWER = 2.5
BALANCED_PEAK_NITS = 1000.0
NATURAL_CONTENT_LIGHT = "450,0"
NATURAL_GAMMA = 2.4
NATURAL_BASE_NITS = 190.0
NATURAL_KNEE = 0.62
NATURAL_BOOST_NITS = 260.0
NATURAL_PEAK_NITS = 450.0
NATURAL_LUT_SIZE = 49
STYLE_LUT_NAMES = {"balanced": "balanced.cube", "natural": "natural.cube", "vivid": "tone.cube"}
STYLE_SHADER_NAMES = {"balanced": "balanced.hook", "natural": "natural.hook", "vivid": "vivid.hook",
                      "adaptive": "adaptive.hook"}
for _branch in adaptive.BRANCHES:
    STYLE_LUT_NAMES[_branch] = _branch + ".cube"
    STYLE_SHADER_NAMES[_branch] = _branch + ".hook"
ALL_HDR_STYLES = ("balanced", "adaptive", "natural", "vivid", "rtx_hdr")
VULKAN_HDR10_METADATA_BSF = "hevc_metadata=colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9:video_full_range_flag=0"
M_BT709_TO_BT2020 = (
    (0.6274040, 0.3292820, 0.0433136),
    (0.0690970, 0.9195400, 0.0113612),
    (0.0163916, 0.0880132, 0.8955950),
)
Y_BT2020 = (0.2627, 0.6780, 0.0593)
_NATURAL_LUT_CACHE: dict[tuple, str] = {}
_NATURAL_LUT_LOCK = threading.Lock()
_GPU_FILTER_CACHE: dict[str, dict] = {}
_GPU_FILTER_CACHE_LOCK = threading.Lock()
_RTX_HDR_CACHE: dict[str, dict] = {}
_RTX_HDR_CACHE_LOCK = threading.Lock()
PRIMARY_TO_BT2020 = {
    "bt709": M_BT709_TO_BT2020,
    "smpte170m": (
        (0.5952542, 0.3493139, 0.0554319),
        (0.0812437, 0.8915033, 0.0272530),
        (0.0155123, 0.0819116, 0.9025760),
    ),
    "bt470bg": (
        (0.6550368, 0.3021610, 0.0428023),
        (0.0721406, 0.9166311, 0.0112283),
        (0.0171134, 0.0978535, 0.8850332),
    ),
}
HW_MIN_WIDTH = 160
HW_MIN_HEIGHT = 128
HW_MAX_DIM = 8192
HARDWARE_PRIORITY = ("nvenc", "qsv", "amf")
ALL_HARDWARE_ENCODERS = ("nvenc", "qsv", "amf", "vulkan")
ENCODER_SPECS = {
    "cpu": {
        "codec": "libx265",
        "label": "CPU 软件编码 (x265)",
        "short_label": "CPU (x265)",
        "hardware": False,
        "supports_lossless": True,
    },
    "nvenc": {
        "codec": "hevc_nvenc",
        "label": "NVIDIA 显卡加速 (NVENC)",
        "short_label": "NVIDIA NVENC",
        "hardware": True,
        "supports_lossless": True,
    },
    "qsv": {
        "codec": "hevc_qsv",
        "label": "Intel 显卡加速 (QSV)",
        "short_label": "Intel QSV",
        "hardware": True,
        "supports_lossless": False,
    },
    "amf": {
        "codec": "hevc_amf",
        "label": "AMD 显卡加速 (AMF)",
        "short_label": "AMD AMF",
        "hardware": True,
        "supports_lossless": False,
    },
    "vulkan": {
        "codec": "hevc_vulkan",
        "label": "Vulkan 编码（实验）",
        "short_label": "Vulkan HEVC",
        "hardware": True,
        "supports_lossless": False,
    },
}
_ENCODER_CACHE: dict[str, dict[str, dict]] = {}
_ENCODER_CACHE_LOCK = threading.Lock()
_DV_TOOLS_CACHE: dict[str, dict] = {}
_DV_TOOLS_CACHE_LOCK = threading.Lock()
# Stereo spatial expansion uses channel difference, short cross delay,
# modest gain and peak limiting. Output remains a two-channel AAC stream.
SURROUND_FILTER = (
    "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
    "extrastereo=m=1.35:c=0,"
    "stereowiden=delay=12:feedback=0.12:crossfeed=0.08:drymix=0.95,"
    "volume=1.12,alimiter=limit=0.89:level=0:attack=5:release=60:latency=1"
)


class ConversionError(Exception):
    pass


class Cancelled(ConversionError):
    pass


class _SkipLosslessVerify(Exception):
    pass


def parse_timecode_seconds(raw: str | float | int) -> float:
    """Parse seconds or MM:SS / HH:MM:SS(.ms) timecode into non-negative seconds."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if not math.isfinite(val) or val < 0:
            raise ValueError("时间必须为非负数值。")
        return val
    text = str(raw or "").strip()
    if not text:
        raise ValueError("请输入有效时间。")
    if ":" not in text:
        val = _finite_number(text)
        if val is None or val < 0:
            raise ValueError(f"无法解析时间：{text}")
        return val
    parts = text.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"时间格式应为 秒数、MM:SS 或 HH:MM:SS：{text}")
    nums = [_finite_number(p.strip()) for p in parts]
    if any(n is None or n < 0 for n in nums):
        raise ValueError(f"无法解析时间：{text}")
    if len(nums) == 2:
        mins, secs = nums
        if secs >= 60:
            raise ValueError(f"秒数应小于 60：{text}")
        return mins * 60.0 + secs
    hours, mins, secs = nums
    if mins >= 60 or secs >= 60:
        raise ValueError(f"分、秒应小于 60：{text}")
    return hours * 3600.0 + mins * 60.0 + secs


def default_preview_window(total_duration: float, clip_duration: float = 30.0) -> tuple[float, float]:
    """Return a default (start, duration) preview clip centered around the middle of the video."""
    clip = max(1.0, float(clip_duration))
    total = _finite_number(total_duration)
    if total is None or total <= 0:
        return (0.0, round(clip, 1))
    if total <= clip:
        return (0.0, max(1.0, round(total, 1)))
    start = max(0.0, (total - clip) * 0.5)
    return (round(start, 1), round(clip, 1))


def suspend_process(pid: int) -> bool:
    """Suspend a running child process (Windows NtSuspendProcess / POSIX SIGSTOP)."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_SUSPEND_RESUME = 0x0800
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")
        handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(pid))
        if not handle:
            return False
        try:
            return int(ntdll.NtSuspendProcess(handle)) == 0
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), signal.SIGSTOP)
        return True
    except OSError:
        return False


def resume_process(pid: int) -> bool:
    """Resume a previously suspended child process (Windows NtResumeProcess / POSIX SIGCONT)."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_SUSPEND_RESUME = 0x0800
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")
        handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(pid))
        if not handle:
            return False
        try:
            return int(ntdll.NtResumeProcess(handle)) == 0
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), signal.SIGCONT)
        return True
    except OSError:
        return False


def trigger_power_action(action: str) -> None:
    """Execute a post-completion power action ('none', 'shutdown', or 'sleep')."""
    if action == "none":
        return
    if action not in ("shutdown", "sleep"):
        raise ConversionError(f"未知的完成后电源动作：{action}")
    if os.name == "nt":
        if action == "shutdown":
            subprocess.Popen(["shutdown", "/s", "/t", "0"], creationflags=CREATE_NO_WINDOW)
            return
        try:
            powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
            powrprof.SetSuspendState.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte]
            powrprof.SetSuspendState.restype = ctypes.c_ubyte
            ok = powrprof.SetSuspendState(0, 0, 0)
            if ok:
                return
        except OSError:
            pass
        subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"], creationflags=CREATE_NO_WINDOW)
        return
    if action == "shutdown":
        subprocess.Popen(["shutdown", "-h", "now"])
    else:
        subprocess.Popen(["systemctl", "suspend"])


def _finite_number(value) -> float | None:
    """Media/progress fields may contain N/A, empty values, or non-finite text."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _known_duration(*values) -> float:
    for value in values:
        number = _finite_number(value)
        if number is not None and number > 0:
            return number
    return 0.0


def _video_span(video: dict) -> float:
    """Duration of the video track itself, when the header provides it."""
    seconds = _known_duration(video.get("duration"))
    if seconds:
        return seconds
    tags = {key.upper(): val for key, val in video.get("tags", {}).items()}
    stamp = tags.get("DURATION") or tags.get("DURATION-ENG")
    match = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)", str(stamp))
    if not match:
        return 0.0
    seconds = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
    if not any(key.startswith("_STATISTICS_") for key in tags):
        seconds -= _finite_number(video.get("start_time")) or 0.0
    return max(0.0, seconds)


def _video_offset(info: dict, video: dict) -> float:
    start = _finite_number(video.get("start_time"))
    origin = _finite_number(info.get("format", {}).get("start_time")) or 0.0
    return max(0.0, start - origin) if start is not None else 0.0


def _video_timeline_end(info: dict, video: dict) -> float:
    span = _video_span(video)
    if span:
        return _video_offset(info, video) + span
    return _known_duration(info.get("format", {}).get("duration"))


def _positive_ratio(value, default=1.0) -> float:
    try:
        number = float(Fraction(str(value).replace(":", "/")))
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return default
    return number if math.isfinite(number) and number > 0 else default


def progress_seconds(fields: dict, previous=0.0) -> float:
    """Unknown timestamps are normal before FFmpeg writes its first packet."""
    micros = _finite_number(fields.get("out_time_us"))
    seconds = micros / 1_000_000 if micros is not None else None
    if seconds is None:
        clock = str(fields.get("out_time") or "").strip()
        parts = clock.lstrip("+-").split(":")
        if len(parts) == 3:
            hours, minutes, remainder = (_finite_number(x) for x in parts)
            if (hours is not None and hours >= 0 and minutes is not None and 0 <= minutes < 60
                    and remainder is not None and 0 <= remainder < 60):
                seconds = (hours * 3600 + minutes * 60 + remainder) * (-1 if clock.startswith("-") else 1)
    return max(0.0, previous, seconds if seconds is not None else previous)


def format_duration_clock(seconds: float | None) -> str:
    """Format a non-negative duration in seconds as MM:SS or H:MM:SS."""
    number = _finite_number(seconds)
    if number is None or number < 0:
        return "--:--"
    total_secs = max(0, int(round(number)))
    hours, rem = divmod(total_secs, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def parse_speed_factor(speed: str | float | int | None) -> float | None:
    """Parse an FFmpeg speed indicator (e.g. '2.67x') into a positive float."""
    if isinstance(speed, bool) or speed is None:
        return None
    raw = str(speed).strip() if not isinstance(speed, (int, float)) else speed
    if isinstance(raw, str):
        if raw.lower().endswith("x"):
            raw = raw[:-1].strip()
        if not raw:
            return None
    number = _finite_number(raw)
    if number is None or number <= 0:
        return None
    return number


def estimate_eta_seconds(seconds: float, total: float, elapsed: float,
                         speed: str | float | None = None) -> float | None:
    """Estimate remaining transcoding seconds by blending average rate and speed."""
    sec_num = _finite_number(seconds)
    tot_num = _finite_number(total)
    el_num = _finite_number(elapsed)
    if tot_num is None or tot_num <= 0 or sec_num is None or sec_num < 0:
        return None
    remaining = max(0.0, tot_num - sec_num)
    if remaining == 0.0 and sec_num >= tot_num:
        return 0.0
    avg_rate = (sec_num / el_num) if (sec_num > 0.05 and el_num is not None and el_num > 0.25) else None
    inst_rate = parse_speed_factor(speed)
    if avg_rate is not None and inst_rate is not None:
        rate = 0.6 * avg_rate + 0.4 * inst_rate
    elif avg_rate is not None:
        rate = avg_rate
    else:
        rate = inst_rate
    if rate is None or not math.isfinite(rate) or rate <= 1e-6:
        return None
    eta = remaining / rate
    if not math.isfinite(eta):
        return None
    return max(0.0, eta)


def pq_encode(nits: float) -> float:
    x = max(0.0, nits / 10000.0) ** M1
    return ((C1 + C2 * x) / (1 + C3 * x)) ** M2


def pq_decode(code: float) -> float:
    e = max(0.0, min(1.0, code)) ** (1.0 / M2)
    num = max(0.0, e - C1)
    den = C2 - C3 * e
    if den <= 0:
        return 10000.0
    return 10000.0 * ((num / den) ** (1.0 / M1))


def curve(x: float, peak: float = 1000.0) -> float:
    return min(pq_encode(peak), max(0.0, 0.65 * math.log1p(5 * max(x, 0.0)) / math.log(6)))


def chroma_matrix(matrix: str = "bt709") -> list[list[float]]:
    # Convert encoded RGB to the input YUV matrix, scale UV by 0.56,
    # then convert back using the explicit coefficients below.
    if matrix in ("bt470bg", "smpte170m"):
        kr, kb, rv, bu, gu, gv = .299, .114, 1.402, 1.772, .344, .714
    else:
        kr, kb, rv, bu, gu, gv = .2126, .0722, 1.5748, 1.8556, .1873, .4681
    kg = 1 - kr - kb
    y = [kr, kg, kb]
    u = [-kr / (2 * (1 - kb)), -kg / (2 * (1 - kb)), .5]
    v = [.5, -kg / (2 * (1 - kr)), -kb / (2 * (1 - kr))]
    return [[y[i] + .56 * rv * v[i] for i in range(3)],
            [y[i] - .56 * gu * u[i] - .56 * gv * v[i] for i in range(3)],
            [y[i] + .56 * bu * u[i] for i in range(3)]]


def reference_rgb(rgb: tuple[float, float, float], matrix="bt709", peak=1000.0):
    return tuple(curve(sum(a * b for a, b in zip(row, rgb)), peak) for row in chroma_matrix(matrix))


def app_dir() -> Path:
    return Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent


def find_tool(name: str) -> str:
    filename = name + (".exe" if os.name == "nt" else "")
    candidates = [app_dir() / "bin" / filename, app_dir() / filename]
    found = shutil.which(name)
    if found:
        candidates.append(Path(found))
    # Handles a WinGet install even when Explorer's inherited PATH is stale.
    if os.name == "nt" and os.getenv("LOCALAPPDATA"):
        package_root = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WinGet/Packages"
        candidates.extend(package_root.glob(f"Gyan.FFmpeg*/ffmpeg*/bin/{filename}"))
    for p in candidates:
        if p.is_file():
            return str(p.resolve())
    raise ConversionError(f"找不到 {filename}。请安装包含 zscale／libx265 的完整 FFmpeg，或将 ffmpeg.exe 和 ffprobe.exe 放进工具旁的 bin 文件夹。")


def capture(args: list[str], timeout=60, cwd: Path | str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          cwd=cwd, creationflags=CREATE_NO_WINDOW)


def probe(path: Path) -> dict:
    result = capture([find_tool("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)])
    if result.returncode:
        raise ConversionError("无法读取视频：" + result.stderr[-1600:])
    return json.loads(result.stdout)


def video_stream(info: dict) -> dict:
    videos = [s for s in info.get("streams", []) if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic")]
    if not videos:
        raise ConversionError("文件中没有可转换的视频轨道。")
    return videos[0]


def _has_dovi_side_data(side_data_list: list[dict] | None) -> bool:
    for item in side_data_list or ():
        kind = str(item.get("side_data_type") or "").upper()
        if "DOVI" in kind or "DOLBY VISION" in kind:
            return True
    return False


def _probe_first_frame_side_data(path: Path, stream_index: int, *, required: bool = False) -> list[dict]:
    # MP4 edit lists can hide an entire GOP of preroll. One packet is not
    # necessarily one displayable frame. Keep the common case cheap.
    try:
        for count in (1, 128, 1024):
            result = capture([find_tool("ffprobe"), "-v", "error", "-select_streams", str(stream_index),
                              "-read_intervals", f"%+#{count}", "-show_frames", "-of", "json", str(path)], timeout=30)
            if result.returncode:
                break
            frames = json.loads(result.stdout).get("frames", [])
            if frames:
                return frames[0].get("side_data_list", [])
    except (subprocess.TimeoutExpired, OSError, ConversionError, json.JSONDecodeError) as error:
        if required:
            raise ConversionError(f"读取首个可显示视频帧失败：{error}") from error
    if required:
        raise ConversionError("未能解码首个可显示视频帧，无法验证 HDR 元数据。")
    return []


def _int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def detect_dolby_vision(info: dict, path: Path | None = None) -> dict | None:
    """Inspect stream and (when needed) first-frame metadata for Dolby Vision."""
    v = video_stream(info)
    stream_side = v.get("side_data_list") or []
    dovi_rec = next((s for s in stream_side if "DOVI" in str(s.get("side_data_type") or "").upper()), None)
    dual_track_p7 = False
    if dovi_rec is None:
        for s in info.get("streams", []):
            if s.get("codec_type") != "video" or s.get("index") == v.get("index"):
                continue
            if s.get("disposition", {}).get("attached_pic"):
                continue
            other_rec = next((x for x in (s.get("side_data_list") or [])
                              if "DOVI" in str(x.get("side_data_type") or "").upper()), None)
            if other_rec is not None:
                dovi_rec = other_rec
                dual_track_p7 = True
                break

    codec_tag = str(v.get("codec_tag_string") or "").lower()
    trc = v.get("color_transfer")
    pix_fmt = str(v.get("pix_fmt") or "")
    need_frame_probe = (
        path is not None and path.is_file() and (
            dovi_rec is not None
            or codec_tag in ("dvhe", "dvh1")
            or (
                v.get("codec_name") in ("hevc", "av1")
                and pix_fmt in ("yuv420p10le", "p010le", "")
                and trc in ("smpte2084", "arib-std-b67", "unknown", "unspecified", None)
            )
        )
    )
    frame_side = _probe_first_frame_side_data(path, v["index"]) if need_frame_probe else []
    dv_meta = next((s for s in frame_side if "DOLBY VISION METADATA" in str(s.get("side_data_type") or "").upper()), None)
    has_frame_dv = dv_meta is not None or _has_dovi_side_data(frame_side)

    if dovi_rec is None and not has_frame_dv and codec_tag not in ("dvhe", "dvh1"):
        return None

    dv_profile = _int_or_none(dovi_rec.get("dv_profile")) if dovi_rec else None
    bl_compat = _int_or_none(dovi_rec.get("dv_bl_signal_compatibility_id")) if dovi_rec else None
    el_present = bool(dovi_rec and dovi_rec.get("el_present_flag")) or dual_track_p7

    if dv_profile is None and dv_meta is not None:
        vdr_profile = _int_or_none(dv_meta.get("vdr_rpu_profile"))
        disable_residual = _int_or_none(dv_meta.get("disable_residual_flag"))
        sig_cs = _int_or_none(dv_meta.get("signal_color_space"))
        bl_full = _int_or_none(dv_meta.get("bl_video_full_range_flag"))
        sig_eotf = _int_or_none(dv_meta.get("signal_eotf"))
        if sig_cs == 3 or (bl_full == 1 and trc not in ("smpte2084", "arib-std-b67")):
            dv_profile, bl_compat = 5, 0
        elif vdr_profile == 1 or disable_residual == 0:
            dv_profile, bl_compat, el_present = 7, 6, True
        elif trc == "arib-std-b67" or sig_eotf == 18:
            dv_profile, bl_compat = 8, 4
        elif trc == "smpte2084":
            dv_profile, bl_compat = 8, 1
    if dv_profile == 7:
        el_present = True

    has_hdr10_bl = (
        v.get("codec_name") == "hevc"
        and pix_fmt == "yuv420p10le"
        and trc == "smpte2084"
        and v.get("color_primaries") == "bt2020"
        and v.get("color_space") in ("bt2020nc", "unknown", "unspecified", None)
    )
    strip_supported = has_hdr10_bl and ((dv_profile == 8 and bl_compat == 1) or dv_profile == 7)

    if dv_profile == 5:
        profile_code, profile_label = "5", "Profile 5 (IPTPQc2)"
    elif dv_profile == 7:
        profile_code, profile_label = "7", "Profile 7 (双层蓝光 HDR10 基础层)"
    elif dv_profile == 8 and bl_compat == 1:
        profile_code, profile_label = "8.1", "Profile 8.1 (HDR10 兼容层)"
    elif dv_profile == 8 and bl_compat == 4:
        profile_code, profile_label = "8.4", "Profile 8.4 (HLG 杜比视界)"
    elif dv_profile == 8 and bl_compat == 2:
        profile_code, profile_label = "8.2", "Profile 8.2 (SDR 兼容层)"
    elif dv_profile == 8 and bl_compat is not None:
        profile_code, profile_label = f"8.{bl_compat}", f"Profile 8.{bl_compat}"
    elif dv_profile is not None:
        profile_code, profile_label = str(dv_profile), f"Profile {dv_profile}"
    else:
        profile_code, profile_label = "unknown", "未知 Profile"

    all_side = list(stream_side) + list(frame_side)
    source_has_mastering = any("Mastering display" in str(s.get("side_data_type") or "") for s in all_side)
    source_has_content_light = any("Content light" in str(s.get("side_data_type") or "") for s in all_side)
    source_max_pq = _int_or_none(dv_meta.get("source_max_pq")) if dv_meta else None

    return dict(
        dv_profile=dv_profile,
        bl_compat=bl_compat,
        profile_code=profile_code,
        profile_label=profile_label,
        el_present=el_present,
        dual_track=dual_track_p7,
        has_hdr10_bl=has_hdr10_bl,
        strip_supported=strip_supported,
        recommended_mode="strip" if strip_supported else "reencode",
        source_max_pq=source_max_pq,
        source_has_mastering=source_has_mastering,
        source_has_content_light=source_has_content_light,
    )


def _dv_static_metadata(dv_info: dict | None) -> tuple[str, str, int]:
    peak = 1000
    max_pq = dv_info.get("source_max_pq") if dv_info else None
    if isinstance(max_pq, int) and 0 < max_pq <= 4095:
        nits = pq_decode(max_pq / 4095.0)
        if nits <= 1100:
            peak = 1000
        elif nits >= 3500:
            peak = 4000
        else:
            peak = max(1000, min(4000, int(round(nits / 100.0) * 100)))
    mastering = f"G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L({peak * 10000},1)"
    content_light = f"{peak},0"
    return mastering, content_light, peak


def is_hdr_video(info: dict, path: Path | None = None) -> bool:
    v = video_stream(info)
    if v.get("color_transfer") in ("smpte2084", "arib-std-b67") or _has_dovi_side_data(v.get("side_data_list")):
        return True
    if path is not None:
        return detect_dolby_vision(info, path) is not None
    return False


def dv_properties(info: dict, dv: dict, strip: bool) -> dict:
    v = video_stream(info)
    try:
        width, height = int(v["width"]), int(v["height"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ConversionError("视频没有提供有效的画面尺寸，无法开始转换。") from None
    if width <= 0 or height <= 0:
        raise ConversionError("视频的画面尺寸无效，无法开始转换。")
    if not strip and v.get("field_order") not in (None, "unknown", "progressive"):
        raise ConversionError("暂不处理隔行扫描视频。请先去隔行，避免改变运动效果。")
    rotation = next((_finite_number(s.get("rotation")) or 0 for s in v.get("side_data_list", []) if "rotation" in s), 0)
    sar = 1.0 if strip else _positive_ratio(v.get("sample_aspect_ratio"), 1.0)
    if not strip and abs(rotation) % 180 == 90:
        width, height, sar = height, width, 1 / sar
    fps = _positive_ratio(v.get("avg_frame_rate"), _positive_ratio(v.get("r_frame_rate"), 25.0))
    duration = _video_timeline_end(info, v)
    color_range = "full" if v.get("color_range") == "pc" else ("limited" if v.get("color_range") == "tv" else "unknown")
    return dict(
        width=width, height=height, sar=sar, fps=fps or 25, duration=duration,
        matrix=v.get("color_space") or "unknown",
        transfer=v.get("color_transfer") or "unknown",
        primaries=v.get("color_primaries") or "unknown",
        range=color_range, guessed=[], stream_index=v["index"],
        pixel_format=v.get("pix_fmt") or "", codec_name=v.get("codec_name", ""), dv=dv,
    )


def _audio_streams(info: dict) -> list[dict]:
    return [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]


def _subtitle_streams(info: dict) -> list[dict]:
    return [s for s in info.get("streams", []) if s.get("codec_type") == "subtitle"]


def _stream_lang_and_title(stream: dict) -> tuple[str, str]:
    tags = stream.get("tags") or {}
    lower_map = {str(k).lower(): str(v).strip() for k, v in tags.items() if v is not None}
    lang = lower_map.get("language", "")
    if lang.lower() in ("und", "unknown", ""):
        lang = ""
    title = lower_map.get("title", "")
    return lang, title


def _audio_stream_copyable(stream: dict, container: str) -> bool:
    codec = str(stream.get("codec_name") or "").lower()
    sr = _finite_number(stream.get("sample_rate"))
    ch = _finite_number(stream.get("channels"))
    if not codec or sr is None or sr <= 0 or ch is None or ch <= 0:
        return False
    if container == "mkv":
        return True
    return codec in MP4_COPY_AUDIO_CODECS


def _subtitle_codec_mp4_supported(codec_name: str | None) -> bool:
    return str(codec_name or "").lower() in MP4_TEXT_SUBTITLE_CODECS


def _aac_bitrate_for_channels(channels: float | None) -> str:
    if channels is not None and channels >= 6:
        return "640k"
    if channels is not None and channels >= 3:
        return "448k"
    return "320k"


def _format_channel_label(channels: float | None, layout: str | None = None) -> str:
    if channels is not None:
        ch = int(round(channels))
        named = {1: "1.0", 2: "2.0", 3: "2.1", 4: "4.0", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}
        if ch in named:
            return named[ch]
        if ch > 0:
            return f"{ch}声道"
    return str(layout or "").strip() or "未知声道"


def describe_audio_tracks(info: dict) -> list[dict]:
    """Return UI-friendly metadata descriptors for every audio stream in info."""
    tracks = []
    for idx, s in enumerate(_audio_streams(info)):
        codec_lower = str(s.get("codec_name") or "").lower()
        codec_upper = codec_lower.upper() or "UNKNOWN"
        channels = _finite_number(s.get("channels"))
        ch_int = int(round(channels)) if channels is not None and channels > 0 else 0
        ch_label = _format_channel_label(channels, s.get("channel_layout"))
        lang, title = _stream_lang_and_title(s)
        disp = s.get("disposition") or {}
        parts = [f"#{idx + 1}"]
        if lang:
            parts.append(lang.upper())
        parts.append(f"{ch_label} {codec_upper}".strip())
        if title:
            parts.append(title)
        if disp.get("default"):
            parts.append("默认")
        tracks.append(dict(
            stream_index=int(s["index"]),
            track_index=idx,
            codec=codec_upper,
            codec_name=codec_lower,
            channels=ch_int,
            channel_label=ch_label,
            language=lang,
            title=title,
            default=bool(disp.get("default")),
            mp4_copyable=_audio_stream_copyable(s, "mp4"),
            label="  ·  ".join(parts),
        ))
    return tracks


def describe_subtitle_tracks(info: dict) -> list[dict]:
    """Return UI-friendly metadata descriptors for every embedded subtitle stream."""
    tracks = []
    for idx, s in enumerate(_subtitle_streams(info)):
        codec_lower = str(s.get("codec_name") or "").lower()
        codec_upper = codec_lower.upper() or "SUB"
        lang, title = _stream_lang_and_title(s)
        disp = s.get("disposition") or {}
        is_bitmap = codec_lower in BITMAP_SUBTITLE_CODECS
        mp4_ok = _subtitle_codec_mp4_supported(codec_lower)
        codec_display = "PGS (图形字幕)" if codec_lower in ("hdmv_pgs_subtitle", "pgssub") else (
            "VobSub (图形字幕)" if codec_lower == "dvd_subtitle" else codec_upper
        )
        parts = [f"#{idx + 1}"]
        if lang:
            parts.append(lang.upper())
        parts.append(codec_display)
        if title:
            parts.append(title)
        if disp.get("forced"):
            parts.append("强制")
        elif disp.get("default"):
            parts.append("默认")
        tracks.append(dict(
            stream_index=int(s["index"]),
            track_index=idx,
            codec=codec_upper,
            codec_name=codec_lower,
            language=lang,
            title=title,
            default=bool(disp.get("default")),
            forced=bool(disp.get("forced")),
            is_bitmap=is_bitmap,
            mp4_supported=mp4_ok,
            label="  ·  ".join(parts),
        ))
    return tracks


def check_container_compatibility(info: dict, container: str, audio_effect: str = "original",
                                  audio_streams: list[int] | None = None,
                                  subtitle_streams: list[int] | None = None) -> dict:
    """Inspect whether selected audio/subtitle tracks require conversion or skipping in target container."""
    cont = "mkv" if str(container).lower().lstrip(".") == "mkv" else "mp4"
    all_audio = describe_audio_tracks(info)
    all_subs = describe_subtitle_tracks(info)
    if audio_streams is None:
        sel_audio = all_audio[:1] if audio_effect == "surround" else all_audio
    else:
        wanted_a = set(audio_streams)
        sel_audio = [t for t in all_audio if t["stream_index"] in wanted_a]
        if audio_effect == "surround":
            sel_audio = sel_audio[:1]
    if subtitle_streams is None:
        sel_subs = all_subs
    else:
        wanted_s = set(subtitle_streams)
        sel_subs = [t for t in all_subs if t["stream_index"] in wanted_s]

    incompat_audio = []
    incompat_subs = []
    if cont == "mp4":
        if audio_effect == "original":
            incompat_audio = [t for t in sel_audio if not t["mp4_copyable"]]
        incompat_subs = [t for t in sel_subs if not t["mp4_supported"]]

    lines = []
    if incompat_audio:
        lines.append("以下已选音轨无法在 MP4 中无损直拷，将按原声道数转为高码率 AAC：")
        for t in incompat_audio:
            br = _aac_bitrate_for_channels(t["channels"] or None)
            lines.append(f"  • {t['label']} → {t['channel_label']} AAC ({br})")
    if incompat_subs:
        lines.append("以下已选内嵌字幕为图形／非文本格式，MP4 不支持，导出 MP4 时将被跳过：")
        for t in incompat_subs:
            lines.append(f"  • {t['label']}")
    needs_warning = bool(incompat_audio or incompat_subs)
    if needs_warning:
        lines.append("\n改存 MKV 可直接保留原音轨与蓝光字幕。MP4 的 mov_text 字幕将转为 SRT，样式可能变化。")
    return dict(
        container=cont,
        incompatible_audio=incompat_audio,
        incompatible_subtitles=incompat_subs,
        needs_warning=needs_warning,
        warning_message="\n".join(lines),
    )


def summarize_audio(info: dict) -> dict:
    """Summarize audio streams for container selection and UI hints."""
    streams = _audio_streams(info)
    if not streams:
        return dict(
            count=0,
            primary_codec="",
            primary_channels=0,
            primary_label="",
            all_mp4_copyable=True,
            needs_mkv_for_lossless_audio=False,
        )
    primary = streams[0]
    codec = str(primary.get("codec_name") or "").upper()
    channels = _finite_number(primary.get("channels"))
    ch_label = _format_channel_label(channels, primary.get("channel_layout"))
    all_mp4_copyable = all(_audio_stream_copyable(s, "mp4") for s in streams)
    return dict(
        count=len(streams),
        primary_codec=codec,
        primary_channels=int(round(channels)) if channels is not None else 0,
        primary_label=f"{ch_label} {codec}".strip(),
        all_mp4_copyable=all_mp4_copyable,
        needs_mkv_for_lossless_audio=not all_mp4_copyable,
    )


def inspect_input(path: Path, info: dict | None = None) -> dict:
    """Classify an input file as sdr, dv_strip, dv_reencode, or hdr10."""
    info = info if info is not None else probe(path)
    audio_summary = summarize_audio(info)
    audio_tracks = describe_audio_tracks(info)
    subtitle_tracks = describe_subtitle_tracks(info)
    default_container = "mkv" if path.suffix.lower() == ".mkv" else "mp4"
    dv = detect_dolby_vision(info, path)
    if dv is not None:
        strip = dv["strip_supported"]
        return dict(
            kind="dv_strip" if strip else "dv_reencode",
            dv=dv,
            properties=dv_properties(info, dv, strip=strip),
            audio=audio_summary,
            audio_tracks=audio_tracks,
            subtitle_tracks=subtitle_tracks,
            default_container=default_container,
            info=info,
        )
    if is_hdr_video(info):
        return dict(
            kind="hdr10",
            dv=None,
            properties=hdr_copy_properties(info),
            audio=audio_summary,
            audio_tracks=audio_tracks,
            subtitle_tracks=subtitle_tracks,
            default_container=default_container,
            info=info,
        )
    return dict(
        kind="sdr",
        dv=None,
        properties=source_properties(info),
        audio=audio_summary,
        audio_tracks=audio_tracks,
        subtitle_tracks=subtitle_tracks,
        default_container=default_container,
        info=info,
    )


def hdr_copy_properties(info: dict) -> dict:
    v = video_stream(info)
    if not (v.get("codec_name") == "hevc" and v.get("pix_fmt") == "yuv420p10le"
            and v.get("color_transfer") == "smpte2084" and v.get("color_primaries") == "bt2020"
            and v.get("color_space") == "bt2020nc"):
        raise ConversionError("画面直拷目前支持 HEVC 10-bit、PQ／BT.2020 的 HDR 文件，例如本工具先前导出的文件。")
    fps = _positive_ratio(v.get("avg_frame_rate"), _positive_ratio(v.get("r_frame_rate"), 25.0))
    return dict(width=v["width"], height=v["height"], sar=1.0, fps=fps or 25,
                duration=_video_timeline_end(info, v),
                matrix=v["color_space"], transfer=v["color_transfer"], primaries=v["color_primaries"],
                range="full" if v.get("color_range") == "pc" else "limited",
                guessed=[], stream_index=v["index"], pixel_format=v["pix_fmt"])


def source_properties(info: dict) -> dict:
    v = video_stream(info)
    trc = v.get("color_transfer", "unknown")
    if trc in ("smpte2084", "arib-std-b67") or any("DOVI" in s.get("side_data_type", "").upper() for s in v.get("side_data_list", [])):
        raise ConversionError("这个文件已经是 HDR／杜比视界。工具只转换 SDR，避免重复增强。")
    try:
        width, height = int(v["width"]), int(v["height"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ConversionError("视频没有提供有效的画面尺寸，无法开始转换。") from None
    if width <= 0 or height <= 0:
        raise ConversionError("视频的画面尺寸无效，无法开始转换。")
    if v.get("field_order") not in (None, "unknown", "progressive"):
        raise ConversionError("暂不处理隔行扫描视频。请先去隔行，避免改变运动效果。")
    matrix = v.get("color_space", "unknown")
    pix_fmt = v.get("pix_fmt", "")
    rgb = pix_fmt.startswith(("rgb", "bgr", "gbr", "rgba", "bgra", "argb", "abgr", "x2rgb", "x2bgr"))
    guessed = []
    if rgb:
        matrix = "gbr"
    elif matrix not in ("bt709", "bt470bg", "smpte170m"):
        if matrix not in ("unknown", "unspecified", None):
            raise ConversionError(f"暂不支持这个 SDR 色彩矩阵：{matrix}。当前版本支持 BT.709／BT.601。")
        matrix = "bt709" if height > 576 or width > 1024 else ("bt470bg" if height > 480 else "smpte170m")
        guessed.append("原片未标记颜色矩阵，按尺寸推定 " + matrix)
    primaries = v.get("color_primaries", "unknown")
    if primaries not in ("bt709", "bt470bg", "smpte170m", "unknown", "unspecified", None):
        raise ConversionError(f"暂不支持 {primaries} 色域的 SDR。当前转换规则以 BT.709／BT.601 为输入。")
    if primaries in ("unknown", "unspecified", None):
        primaries = "bt709" if matrix in ("gbr", "bt709") else matrix
        guessed.append("原片未标记原色，使用 " + primaries)
    supported_trc = ("bt709", "smpte170m", "bt470bg", "gamma22", "gamma28", "iec61966-2-1", "bt2020-10", "bt2020-12")
    if trc not in supported_trc:
        if trc not in ("unknown", "unspecified", None):
            raise ConversionError(f"暂不支持这个传递函数：{trc}。请使用已调色完成的 SDR 视频。")
        trc = "iec61966-2-1" if rgb else "bt709"
        guessed.append("原片未标记传递函数，使用 " + trc)
    trc = {"gamma22": "bt470m", "gamma28": "bt470bg"}.get(trc, trc)
    range_ = "full" if rgb or v.get("color_range") == "pc" or pix_fmt.startswith("yuvj") else "limited"
    if not rgb and v.get("color_range") not in ("pc", "tv"):
        guessed.append("原片未标记量化范围，按常规视频使用有限范围")
    rotation = next((_finite_number(s.get("rotation")) or 0 for s in v.get("side_data_list", []) if "rotation" in s), 0)
    sar = _positive_ratio(v.get("sample_aspect_ratio"), 1.0)
    if abs(rotation) % 180 == 90:
        width, height, sar = height, width, 1 / sar
    fps = _positive_ratio(v.get("avg_frame_rate"), _positive_ratio(v.get("r_frame_rate"), 25.0))
    duration = _video_timeline_end(info, v)
    return dict(width=width, height=height, sar=sar, fps=fps or 25, duration=duration,
                matrix=matrix, primaries=primaries, transfer=trc, range=range_,
                guessed=guessed, stream_index=v["index"], pixel_format=pix_fmt,
                codec_name=v.get("codec_name", ""), rotation=rotation)


def dimensions(p: dict, resolution="original") -> tuple[int, int]:
    w, h = p["width"] * p["sar"], p["height"]
    if resolution != "original":
        target = int(resolution)
        ratio = target / min(w, h)
        w, h = w * ratio, h * ratio
    return max(2, round(w / 2) * 2), max(2, round(h / 2) * 2)


def resolve_curve_params(style: str, gamma: float | None = None,
                         base_nits: float | None = None,
                         peak_nits: float | None = None) -> dict:
    """Resolve zero-trough monotonic SDR->HDR colorimetric curve parameters with optional user overrides."""
    if style in ("balanced", "adaptive"):
        def_g, def_b, def_p, knee, power, def_cll = (
            BALANCED_GAMMA, BALANCED_BASE_NITS, BALANCED_PEAK_NITS,
            BALANCED_KNEE, BALANCED_POWER, BALANCED_CONTENT_LIGHT,
        )
    elif style == "natural":
        def_g, def_b, def_p, knee, power, def_cll = (
            NATURAL_GAMMA, NATURAL_BASE_NITS, NATURAL_PEAK_NITS,
            NATURAL_KNEE, 2.0, NATURAL_CONTENT_LIGHT,
        )
    else:
        raise ConversionError("未知的 HDR 风格设置。")

    g = def_g if gamma is None else max(2.00, min(2.50, round(float(gamma), 2)))
    b = def_b if base_nits is None else max(140.0, min(300.0, round(float(base_nits), 1)))
    p = def_p if peak_nits is None else max(400.0, min(1500.0, round(float(peak_nits), 1)))
    if p < b + 100.0:
        p = round(b + 100.0, 1)
    customized = (abs(g - def_g) > 1e-6 or abs(b - def_b) > 1e-6 or abs(p - def_p) > 1e-6)
    boost = p - b
    peak_int = int(round(p))
    content_light = f"{peak_int},0" if customized else def_cll
    mastering_display = (
        f"G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L({peak_int * 10000},1)"
        if peak_int > 1000 else MASTERING_DISPLAY
    )
    return dict(
        style=style,
        gamma=g,
        base_nits=b,
        peak_nits=p,
        knee=knee,
        power=power,
        boost_nits=boost,
        customized=customized,
        content_light=content_light,
        mastering_display=mastering_display,
        peak_int=peak_int,
    )


def colorimetric_target_nits(y: float, params: dict) -> float:
    """Strictly monotonic zero-trough SDR->HDR target luminance (nits) for any valid curve params."""
    y = max(0.0, y)
    knee = params["knee"]
    base = params["base_nits"]
    if y <= knee:
        return base * y
    if y <= 1.0:
        t = (y - knee) / (1.0 - knee)
        return base * y + params["boost_nits"] * (t ** params["power"])
    return params["peak_nits"]


def balanced_target_nits(y: float) -> float:
    """Luminance-preserving zero-trough Gamma 2.2 SDR->HDR curve (1000 nits peak)."""
    y = max(0.0, y)
    if y <= BALANCED_KNEE:
        return BALANCED_BASE_NITS * y
    if y <= 1.0:
        t = (y - BALANCED_KNEE) / (1.0 - BALANCED_KNEE)
        return BALANCED_BASE_NITS * y + BALANCED_BOOST_NITS * (t ** BALANCED_POWER)
    return BALANCED_PEAK_NITS


def natural_target_nits(y: float) -> float:
    """Luminance-preserving highlight-protected SDR->HDR target brightness (nits)."""
    y = max(0.0, y)
    if y <= NATURAL_KNEE:
        return NATURAL_BASE_NITS * y
    if y <= 1.0:
        t = (y - NATURAL_KNEE) / (1.0 - NATURAL_KNEE)
        return NATURAL_BASE_NITS * y + NATURAL_BOOST_NITS * (t * t)
    return NATURAL_PEAK_NITS


def _colorimetric_reference_rgb(rgb: tuple[float, float, float], target_fn: Callable[[float], float],
                                peak_cap: float, gamma: float = NATURAL_GAMMA) -> tuple[float, float, float]:
    """Analytical linear BT.709->BT.2020 luminance-preserving PQ transform."""
    r0, g0, b0 = (max(0.0, min(1.0, v)) ** gamma for v in rgb)
    r20 = M_BT709_TO_BT2020[0][0] * r0 + M_BT709_TO_BT2020[0][1] * g0 + M_BT709_TO_BT2020[0][2] * b0
    g20 = M_BT709_TO_BT2020[1][0] * r0 + M_BT709_TO_BT2020[1][1] * g0 + M_BT709_TO_BT2020[1][2] * b0
    b20 = M_BT709_TO_BT2020[2][0] * r0 + M_BT709_TO_BT2020[2][1] * g0 + M_BT709_TO_BT2020[2][2] * b0
    y = Y_BT2020[0] * r20 + Y_BT2020[1] * g20 + Y_BT2020[2] * b20
    if y <= 1e-9:
        return (0.0, 0.0, 0.0)
    gain = target_fn(y) / y
    rn, gn, bn = r20 * gain, g20 * gain, b20 * gain
    peak = max(rn, gn, bn)
    if peak > peak_cap:
        scale = peak_cap / peak
        rn, gn, bn = rn * scale, gn * scale, bn * scale
    return (pq_encode(rn), pq_encode(gn), pq_encode(bn))


def balanced_reference_rgb(rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """Analytical Gamma 2.2 linear BT.709->BT.2020 balanced 1000-nit PQ transform."""
    return _colorimetric_reference_rgb(rgb, balanced_target_nits, BALANCED_PEAK_NITS, gamma=BALANCED_GAMMA)


def natural_reference_rgb(rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """Analytical BT.1886 linear BT.709->BT.2020 luminance-preserving PQ transform."""
    return _colorimetric_reference_rgb(rgb, natural_target_nits, NATURAL_PEAK_NITS, gamma=NATURAL_GAMMA)


def _write_colorimetric_lut(path: Path, style: str, size: int = NATURAL_LUT_SIZE,
                            curve_params: dict | None = None):
    """Write a cached 49^3 tetrahedral 3D LUT for balanced or natural HDR10 (with optional overrides)."""
    params = curve_params if curve_params is not None else resolve_curve_params(style)
    cache_key = (
        style, size, params["gamma"], params["base_nits"],
        params["peak_nits"], params["knee"], params["power"],
    )
    with _NATURAL_LUT_LOCK:
        cached = _NATURAL_LUT_CACHE.get(cache_key)
    if cached is None:
        inv = 1.0 / (size - 1)
        gamma = params["gamma"]
        pow_tbl = [(i * inv) ** gamma for i in range(size)]
        m00, m01, m02 = M_BT709_TO_BT2020[0]
        m10, m11, m12 = M_BT709_TO_BT2020[1]
        m20, m21, m22 = M_BT709_TO_BT2020[2]
        yr, yg, yb = Y_BT2020
        cap = params["peak_nits"]
        knee = params["knee"]
        inv_span = 1.0 / (1.0 - knee)
        base = params["base_nits"]
        boost = params["boost_nits"]
        power = params["power"]
        title = (
            f'TITLE "Colorimetric Gamma {gamma:.2f} SDR-to-PQ '
            f'(base {base:.0f} nits, peak {cap:.0f} nits)"'
        )
        lines = [f"{title}\nLUT_3D_SIZE {size}\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX 1 1 1\n"]
        append = lines.append
        for bi in range(size):
            b0 = pow_tbl[bi]
            b_r, b_g, b_b = m02 * b0, m12 * b0, m22 * b0
            for gi in range(size):
                g0 = pow_tbl[gi]
                gb_r, gb_g, gb_b = m01 * g0 + b_r, m11 * g0 + b_g, m21 * g0 + b_b
                for ri in range(size):
                    r0 = pow_tbl[ri]
                    r20 = m00 * r0 + gb_r
                    g20 = m10 * r0 + gb_g
                    b20 = m20 * r0 + gb_b
                    y = yr * r20 + yg * g20 + yb * b20
                    if y <= 1e-9:
                        append("0.0000000 0.0000000 0.0000000\n")
                        continue
                    if style in adaptive.BRANCHES:
                        tn = adaptive.target_nits(y, ri * inv, gi * inv, bi * inv, params, style)
                    elif y <= knee:
                        tn = base * y
                    elif y <= 1.0:
                        t = (y - knee) * inv_span
                        tn = base * y + boost * (t ** power)
                    else:
                        tn = cap
                    gain = tn / y
                    rn, gn, bn = r20 * gain, g20 * gain, b20 * gain
                    peak = rn if rn >= gn and rn >= bn else (gn if gn >= bn else bn)
                    if peak > cap:
                        s = cap / peak
                        rn *= s
                        gn *= s
                        bn *= s
                    xr = (rn * 0.0001) ** M1
                    pr = ((C1 + C2 * xr) / (1.0 + C3 * xr)) ** M2
                    xg = (gn * 0.0001) ** M1
                    pg = ((C1 + C2 * xg) / (1.0 + C3 * xg)) ** M2
                    xb = (bn * 0.0001) ** M1
                    pb = ((C1 + C2 * xb) / (1.0 + C3 * xb)) ** M2
                    append(f"{pr:.7f} {pg:.7f} {pb:.7f}\n")
        cached = "".join(lines)
        with _NATURAL_LUT_LOCK:
            if len(_NATURAL_LUT_CACHE) >= 12:
                _NATURAL_LUT_CACHE.clear()
            _NATURAL_LUT_CACHE[cache_key] = cached
    path.write_text(cached, encoding="ascii", newline="\n")


def write_balanced_lut(path: Path, size: int = NATURAL_LUT_SIZE, curve_params: dict | None = None):
    """Write a cached 49^3 tetrahedral 3D LUT for balanced 1000-nit cinema HDR10."""
    _write_colorimetric_lut(path, "balanced", size, curve_params=curve_params)


def write_natural_lut(path: Path, size: int = NATURAL_LUT_SIZE, curve_params: dict | None = None):
    """Write a cached 49^3 tetrahedral 3D LUT for natural highlight-protected HDR10."""
    _write_colorimetric_lut(path, "natural", size, curve_params=curve_params)


def write_curve(path: Path, peak=1000.0):
    # Divide the mixed input by four, then index a 65,536-sample LUT representing
    # [0, 4]. This preserves super-whites and avoids a coarse 3D approximation.
    with path.open("w", encoding="ascii", newline="\n") as f:
        f.write('TITLE "Logarithmic SDR-to-PQ curve; nominal 1000-nit ceiling"\nLUT_1D_SIZE 65536\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX 1 1 1\n')
        for i in range(65536):
            value = curve(i * 4 / 65535, peak)
            f.write(f"{value:.10f} {value:.10f} {value:.10f}\n")


def filter_chain(p: dict, width: int, height: int, lut_name="tone.cube", style="vivid",
                 fast_hw: bool = False) -> str:
    # LUT filename is controlled by the application; FFmpeg runs in a private
    # temporary directory. No user filename is interpolated into filter syntax.
    resizing = bool(p.get("width") and p.get("height") and (width != p["width"] or height != p["height"]))
    if style in ("balanced", "natural", *adaptive.BRANCHES):
        if lut_name != STYLE_LUT_NAMES[style]:
            raise ValueError("Unexpected LUT filename")
        if fast_hw:
            in_filter = "bilinear"
            out_filter = "spline36" if resizing else "bilinear"
            dither = "ordered"
            tail = ["format=p010le", "setsar=1"]
        else:
            in_filter = "spline36"
            out_filter = "spline36"
            dither = "error_diffusion"
            tail = ["format=yuv420p10le", "setsar=1"]
        flags = (f"pin={p['primaries']}:tin={p['transfer']}:min={p['matrix']}:rin={p['range']}:"
                 f"p=bt709:t=bt709:m=gbr:r=full:filter={in_filter}")
        return ",".join([
            "zscale=" + flags, "format=gbrpf32le",
            f"lut3d=file={lut_name}:interp=tetrahedral",
            "setparams=range=full:color_primaries=bt2020:color_trc=smpte2084:colorspace=gbr",
            f"zscale=pin=bt2020:tin=smpte2084:min=gbr:rin=full:p=bt2020:t=smpte2084:m=bt2020nc:r=limited:w={width}:h={height}:filter={out_filter}:d={dither}",
            *tail,
        ])
    if style != "vivid":
        raise ConversionError("未知的 HDR 风格设置。")
    if lut_name != "tone.cube":
        raise ValueError("Unexpected LUT filename")
    dither = "ordered" if fast_hw else "error_diffusion"
    tail = ["format=p010le", "setsar=1"] if fast_hw else ["format=yuv420p10le", "setsar=1"]
    flags = (f"pin={p['primaries']}:tin={p['transfer']}:min={p['matrix']}:rin={p['range']}:"
             f"p={p['primaries']}:t={p['transfer']}:m=gbr:r=full:filter=bilinear")
    rows = chroma_matrix("bt709" if p["matrix"] == "gbr" else p["matrix"])
    names = ("rr", "rg", "rb", "gr", "gg", "gb", "br", "bg", "bb")
    mixer = ":".join(f"{name}={value / 4:.12f}" for name, value in zip(names, sum(rows, [])))
    return ",".join([
        "zscale=" + flags, "format=gbrpf32le", "colorchannelmixer=" + mixer,
        "lut1d=file=tone.cube:interp=linear",
        "setparams=range=full:color_primaries=bt2020:color_trc=smpte2084:colorspace=gbr",
        f"zscale=pin=bt2020:tin=smpte2084:min=gbr:rin=full:p=bt2020:t=smpte2084:m=bt2020nc:r=limited:w={width}:h={height}:filter=bilinear:d={dither}",
        *tail,
    ])


def write_colorimetric_shader(path: Path, style: str, primaries: str = "bt709",
                              curve_params: dict | None = None, matrix: str = "bt709"):
    """Write the selected GLSL mapping and any low-resolution guide passes."""
    params = curve_params if curve_params is not None else resolve_curve_params(style)
    m = PRIMARY_TO_BT2020.get(primaries, M_BT709_TO_BT2020)
    yr, yg, yb = Y_BT2020
    span = 1.0 - params["knee"]
    fused = style == "adaptive"
    if fused or style in adaptive.BRANCHES:
        mapping = adaptive.shader_mapping(params, style)
    else:
        mapping = (
            f"    float tn = (y <= {params['knee']:.6f}) ? ({params['base_nits']:.6f} * y) : "
            f"((y >= 1.0) ? {params['peak_nits']:.6f} : "
            f"({params['base_nits']:.6f} * y + {params['boost_nits']:.6f} * pow((y - {params['knee']:.6f}) / {span:.6f}, {params['power']:.6f})));\n"
        )
    guide = adaptive.guide_shader(matrix) if fused else ""
    binding = "//!BIND HDRMIX\n" if fused else ""
    if fused:
        # Share linearization and gamut conversion, then mix in PQ as on the CPU.
        output = (
            "    vec2 gains = min(tn / y, vec2(maxGain));\n"
            "    vec3 pq = mix(encodePQ(b20 * gains.x), encodePQ(b20 * gains.y), HDRMIX_tex(HDRMIX_pos).r);\n"
        )
    else:
        output = "    vec3 pq = encodePQ(b20 * min(tn / y, maxGain));\n"
    shader = (
        f"{guide}"
        "//!HOOK MAIN\n"
        "//!BIND HOOKED\n"
        f"{binding}"
        "vec3 encodePQ(vec3 nits) {\n"
        f"    vec3 x = pow(max(nits, vec3(0.0)) * 0.0001, vec3({M1:.13f}));\n"
        f"    return pow(({C1:.10f} + {C2:.10f} * x) / (1.0 + {C3:.10f} * x), vec3({M2:.10f}));\n"
        "}\n"
        "vec4 hook() {\n"
        "    vec4 c = HOOKED_texOff(0);\n"
        f"    vec3 lin = pow(clamp(c.rgb, 0.0, 1.0), vec3({params['gamma']:.4f}));\n"
        "    vec3 b20 = vec3(\n"
        f"        dot(lin, vec3({m[0][0]:.7f}, {m[0][1]:.7f}, {m[0][2]:.7f})),\n"
        f"        dot(lin, vec3({m[1][0]:.7f}, {m[1][1]:.7f}, {m[1][2]:.7f})),\n"
        f"        dot(lin, vec3({m[2][0]:.7f}, {m[2][1]:.7f}, {m[2][2]:.7f}))\n"
        "    );\n"
        f"    float y = dot(b20, vec3({yr:.4f}, {yg:.4f}, {yb:.4f}));\n"
        "    if (y <= 1e-9) return vec4(0.0, 0.0, 0.0, c.a);\n"
        f"{mapping}"
        f"    float maxGain = {params['peak_nits']:.6f} / max(b20.r, max(b20.g, b20.b));\n"
        f"{output}"
        "    return vec4(pq, c.a);\n"
        "}\n"
    )
    path.write_text(shader, encoding="ascii", newline="\n")


def write_balanced_shader(path: Path, primaries: str = "bt709", curve_params: dict | None = None):
    """Write a self-contained MAIN-stage GLSL shader for balanced 1000-nit cinema HDR10."""
    write_colorimetric_shader(path, "balanced", primaries=primaries, curve_params=curve_params)


def write_natural_shader(path: Path, primaries: str = "bt709", curve_params: dict | None = None):
    """Write a self-contained MAIN-stage GLSL shader for highlight-protected HDR10."""
    write_colorimetric_shader(path, "natural", primaries=primaries, curve_params=curve_params)


def write_vivid_shader(path: Path, matrix: str = "bt709", peak: float = 1000.0):
    """Write an mpv/libplacebo MAIN-stage GLSL shader for legacy high-contrast vivid HDR10."""
    rows = chroma_matrix("bt709" if matrix == "gbr" else matrix)
    ceiling = pq_encode(peak)
    shader = (
        "//!HOOK MAIN\n"
        "//!BIND HOOKED\n"
        "vec4 hook() {\n"
        "    vec4 c = HOOKED_texOff(0);\n"
        "    vec3 m = vec3(\n"
        f"        dot(c.rgb, vec3({rows[0][0]:.10f}, {rows[0][1]:.10f}, {rows[0][2]:.10f})),\n"
        f"        dot(c.rgb, vec3({rows[1][0]:.10f}, {rows[1][1]:.10f}, {rows[1][2]:.10f})),\n"
        f"        dot(c.rgb, vec3({rows[2][0]:.10f}, {rows[2][1]:.10f}, {rows[2][2]:.10f}))\n"
        "    );\n"
        f"    vec3 q = clamp(0.65 * log(1.0 + 5.0 * max(m, vec3(0.0))) / log(6.0), 0.0, {ceiling:.10f});\n"
        "    return vec4(q, c.a);\n"
        "}\n"
    )
    path.write_text(shader, encoding="ascii", newline="\n")


def gpu_sdr_filter_chain(p: dict, width: int, height: int, shader_name: str, style: str,
                         use_hwdec: bool = False, pix_fmt: str = "p010le") -> str:
    """Build a Vulkan/libplacebo GPU SDR->HDR10 filter chain matching CPU formulas."""
    expected = STYLE_SHADER_NAMES.get(style)
    if expected is None:
        raise ConversionError("未知的 HDR 风格设置。")
    if shader_name != expected:
        raise ValueError("Unexpected shader filename")
    resizing = bool(p.get("width") and p.get("height") and (width != p["width"] or height != p["height"]))
    scalers = "" if resizing else "upscaler=bilinear:downscaler=bilinear:"
    # A hardware frame can carry unspecified tags. Apply the same source
    # interpretation as software decoding without downloading its pixels.
    prefix = ([] if use_hwdec and not p.get("guessed") else [
        f"setparams=range={p['range']}:color_primaries={p['primaries']}:color_trc={p['transfer']}:colorspace={p['matrix']}"
    ])
    return ",".join([
        *prefix,
        (f"libplacebo=w={width}:h={height}:format={pix_fmt}:{scalers}"
         "colorspace=bt2020nc:color_primaries=auto:color_trc=auto:range=tv:"
         "disable_linear=true:tonemapping=clip:gamut_mode=clip:peak_detect=false:"
         f"dithering=none:custom_shader_path={shader_name}"),
        "setparams=range=limited:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc",
        "setsar=1",
    ])


def dv_filter_chain(width: int, height: int, pix_fmt: str = "yuv420p10le",
                    fast_lossy: bool = False, resizing: bool = False) -> str:
    """Convert Dolby Vision (e.g. Profile 5 IPTPQc2 / Profile 8.4 HLG) to PQ BT.2020."""
    scalers = "upscaler=bilinear:downscaler=bilinear:" if (fast_lossy and not resizing) else ""
    dither = "none" if fast_lossy else "ordered_fixed"
    return (
        f"libplacebo=w={width}:h={height}:format={pix_fmt}:{scalers}"
        "colorspace=bt2020nc:color_primaries=bt2020:color_trc=smpte2084:range=tv:"
        "apply_dolbyvision=true:peak_detect=false:tonemapping=clip:gamut_mode=clip:"
        f"dithering={dither},setsar=1"
    )


@dataclasses.dataclass
class Options:
    source: str
    output: str
    resolution: str = "original"
    quality: str = "standard"
    start: float = 0.0
    duration: float | None = None
    audio_effect: str = "original"
    copy_hdr_video: bool = False
    encoder: str = "auto"
    dv_mode: str = "auto"
    hdr_style: str = "balanced"
    gpu_filter: str = "auto"
    multipass: bool = False
    background_mode: bool = False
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
    denoise: bool = False
    deband: bool = False
    compare_preview: bool = False


def _sdr_filters(opts: Options, p: dict, width: int, height: int, *, gpu=False, fast=False,
                 hwdec=False, vulkan=False, hardware=False, adaptive_gpu=False) -> str:
    """Build a single-input graph shared by the encoder and lossless verification."""
    side_width = width // 2 if opts.compare_preview else width
    mix = opts.hdr_style == "adaptive" and not (gpu and adaptive_gpu)
    split = mix or opts.compare_preview

    def mapped(style: str) -> str:
        if gpu:
            fmt = "yuv420p10le" if split else ("p010" if vulkan else "p010le")
            return gpu_sdr_filter_chain(p, side_width, height, STYLE_SHADER_NAMES[style], style,
                                        use_hwdec=hwdec, pix_fmt=fmt)
        return filter_chain(p, side_width, height, STYLE_LUT_NAMES[style], style, fast_hw=fast)

    if mix:
        graph = adaptive.mix_filter(mapped(adaptive.DIFFUSE), mapped(adaptive.SPECULAR),
                                    side_width, height, p["range"])
    else:
        graph = mapped(opts.hdr_style)
    clean = []
    if opts.denoise:
        clean.append("hqdn3d=1.2:0.9:1.8:1.35")
    if opts.deband:
        clean.append("deband=1thr=0.008:2thr=0.006:3thr=0.006:range=12:blur=0")
    if clean and p["matrix"] == "gbr":
        # hqdn3d requires YUV. Keep the RGB source's precision and range
        # explicit, then restore the input expected by the LUT.
        clean = ["format=gbrp16le", "zscale=min=gbr:rin=full:m=bt709:r=full",
                 "format=yuv444p16le", *clean, "zscale=min=bt709:rin=full:m=gbr:r=full",
                 "format=gbrp16le"]
    graph = ",".join([*clean, graph])
    if opts.compare_preview:
        graph = adaptive.compare_filter(graph, p, side_width, height)
    if hardware and (split or not gpu):
        if not fast or split:
            graph += ",format=p010le"
        if vulkan:
            graph += ",hwupload"
    return graph


def clear_encoder_cache() -> None:
    """Clear cached runtime encoder capability probe results."""
    with _ENCODER_CACHE_LOCK:
        _ENCODER_CACHE.clear()


def clear_dv_tools_cache() -> None:
    """Clear cached runtime Dolby Vision filter/BSF probe results."""
    with _DV_TOOLS_CACHE_LOCK:
        _DV_TOOLS_CACHE.clear()


def clear_gpu_filter_cache() -> None:
    """Clear cached runtime GPU libplacebo/Vulkan SDR filter probe results."""
    with _GPU_FILTER_CACHE_LOCK:
        _GPU_FILTER_CACHE.clear()


def clear_rtx_hdr_cache() -> None:
    """Clear cached external NVIDIA RTX Video HDR engine probe results."""
    with _RTX_HDR_CACHE_LOCK:
        _RTX_HDR_CACHE.clear()


def rtx_bin_directory() -> Path:
    """Return the preferred local bin directory where external RTX Video HDR binaries can be placed."""
    return app_dir() / "bin"


def detect_rtx_hdr_engine(force: bool = False, detected_encoders: dict | None = None) -> dict:
    """Probe whether optional external NVIDIA RTX Video HDR (RTXVideoProcessor + nvngx_truehdr.dll) is installed."""
    cache_key = str(app_dir())
    with _RTX_HDR_CACHE_LOCK:
        if not force and cache_key in _RTX_HDR_CACHE:
            return dict(_RTX_HDR_CACHE[cache_key])
    root_dir = app_dir()
    exe_candidates = [
        root_dir / "bin" / "RTXVideoProcessor.exe",
        root_dir / "bin" / "rtx" / "RTXVideoProcessor.exe",
        root_dir / "RTXVideoProcessor.exe",
    ]
    exe_path = next((p for p in exe_candidates if p.is_file()), None)
    if exe_path is None:
        which = shutil.which("RTXVideoProcessor") or shutil.which("RTXVideoProcessor.exe")
        if which:
            exe_path = Path(which)

    dll_candidates = []
    if exe_path is not None:
        dll_candidates.append(exe_path.parent / "nvngx_truehdr.dll")
    dll_candidates += [
        root_dir / "bin" / "nvngx_truehdr.dll",
        root_dir / "bin" / "rtx" / "nvngx_truehdr.dll",
        root_dir / "nvngx_truehdr.dll",
    ]
    dll_path = next((p for p in dll_candidates if p.is_file()), None)

    enc_map = detected_encoders if detected_encoders is not None else detect_encoders()
    nvenc_ok = bool(enc_map.get("nvenc", {}).get("available"))
    available = bool(exe_path and dll_path and nvenc_ok)
    if available:
        reason = ""
    elif not nvenc_ok:
        reason = "NVIDIA RTX AI HDR 需要支持 10-bit HEVC 的 NVIDIA RTX 20/30/40/50 系显卡"
    elif exe_path is None:
        reason = f"未检测到外置 RTXVideoProcessor.exe（请将其与 NVIDIA RTX Video SDK 的 nvngx_truehdr.dll 放入 {rtx_bin_directory()}）"
    else:
        reason = f"已找到 RTXVideoProcessor.exe，但缺少 NVIDIA 官方 nvngx_truehdr.dll（请从 RTX Video SDK 复制到 {exe_path.parent}）"

    result = dict(
        available=available,
        exe_path=str(exe_path) if exe_path else "",
        dll_path=str(dll_path) if dll_path else "",
        dll_found=bool(dll_path),
        nvenc_available=nvenc_ok,
        bin_dir=str(rtx_bin_directory()),
        reason=reason,
    )
    with _RTX_HDR_CACHE_LOCK:
        _RTX_HDR_CACHE[cache_key] = dict(result)
    return dict(result)


def natural_sort_key(text: str) -> list:
    """Sort filenames in natural human/episode order (e.g. E2 before E10)."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", str(text))]


def collect_dropped_video_files(paths: list[str | Path]) -> list[Path]:
    """Expand dropped files and folders into a deduplicated, naturally-sorted list of video files."""
    seen: set[str] = set()
    collected: list[Path] = []

    def _add_file(p: Path):
        if p.suffix.lower() not in SUPPORTED_VIDEO_EXTENSIONS:
            return
        norm = os.path.normcase(os.path.abspath(str(p)))
        if norm not in seen:
            seen.add(norm)
            collected.append(p)

    # Sort top-level entries naturally, and expand folders recursively in natural episode order.
    raw_paths = [Path(raw) for raw in paths if raw]
    raw_paths.sort(key=lambda p: natural_sort_key(p.name))
    for item in raw_paths:
        if item.is_file():
            _add_file(item)
        elif item.is_dir():
            sub_files = [f for f in item.rglob("*") if f.is_file() and f.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS]
            sub_files.sort(key=lambda f: (
                len(f.relative_to(item).parts) > 1,
                [natural_sort_key(part) for part in f.relative_to(item).parts],
            ))
            for f in sub_files:
                _add_file(f)
    return collected


def _resolve_rate_control_overrides(opts: Options) -> tuple[int | None, int | None]:
    """Validate optional custom CQ/CRF or target bitrate (Mbps) overrides for lossy quality tiers."""
    if opts.custom_cq is not None and opts.target_bitrate_mbps is not None:
        raise ConversionError("不能同时指定自定义质量值 (--cq) 和目标码率 (--bitrate)，请二选一。")
    if opts.quality not in ("fast", "standard", "fine"):
        return None, None
    if opts.custom_cq is not None:
        if isinstance(opts.custom_cq, bool):
            raise ConversionError("自定义质量值 (--cq) 无效。")
        try:
            cq = int(round(float(opts.custom_cq)))
        except (TypeError, ValueError, OverflowError):
            raise ConversionError("自定义质量值 (--cq) 必须是整数。") from None
        if not (CUSTOM_CQ_MIN <= cq <= CUSTOM_CQ_MAX):
            raise ConversionError(f"自定义质量值 (--cq) 需在 {CUSTOM_CQ_MIN} 至 {CUSTOM_CQ_MAX} 之间（数值越大体积越小）。")
        return cq, None
    if opts.target_bitrate_mbps is not None:
        if isinstance(opts.target_bitrate_mbps, bool):
            raise ConversionError("自定义目标码率 (--bitrate) 无效。")
        mbps = _finite_number(opts.target_bitrate_mbps)
        if mbps is None or not (CUSTOM_BITRATE_MIN_MBPS <= mbps <= CUSTOM_BITRATE_MAX_MBPS):
            raise ConversionError(
                f"自定义目标码率 (--bitrate) 需在 {CUSTOM_BITRATE_MIN_MBPS:g} 至 {CUSTOM_BITRATE_MAX_MBPS:g} Mbps 之间。"
            )
        return None, int(round(mbps * 1_000_000.0))
    return None, None


def build_rtx_hdr_command(opts: Options, exe_path: str, input_path: str,
                          output_video_path: str, target_bps: int | None = None,
                          custom_cq: int | None = None) -> list[str]:
    """Build a DrC0ns0le/RTXVideoProcessor CLI invocation for Tensor Core TrueHDR SDR->HDR10."""
    max_lum = max(400, min(1500, int(round(opts.rtx_max_luminance))))
    mid_gray = max(10, min(50, int(round(opts.rtx_middle_gray))))
    contrast = max(0, min(200, int(round(opts.rtx_contrast))))
    saturation = max(0, min(200, int(round(opts.rtx_saturation))))
    cmd = [
        exe_path,
        input_path,
        output_video_path,
        "--no-vsr",
        "--thdr-max-luminance", str(max_lum),
        "--thdr-middle-gray", str(mid_gray),
        "--thdr-contrast", str(contrast),
        "--thdr-saturation", str(saturation),
    ]
    preset_only = {"fast": "p2", "standard": "p4", "fine": "p6", "source-size": "p6"}
    preset = preset_only.get(opts.quality, "p4")
    if target_bps and target_bps > 0:
        mbps = max(0.5, target_bps / 1_000_000.0)
        cmd += ["--nvenc-preset", preset, "--nvenc-rc", "vbr", "--nvenc-bitrate", f"{mbps:.2f}"]
    else:
        default_qp = {"fast": 28, "standard": 25, "fine": 22}.get(opts.quality, 25)
        qp = str(custom_cq if custom_cq is not None else default_qp)
        cmd += ["--nvenc-preset", preset, "--nvenc-rc", "constqp", "--nvenc-qp", qp]
    return cmd


def _stream_payload_rate(stream: dict, seconds: float) -> float:
    tags = {key.upper(): value for key, value in stream.get("tags", {}).items()}
    rate = _known_duration(stream.get("bit_rate"), tags.get("BPS"), tags.get("BPS-ENG"))
    if rate:
        return rate
    size = _known_duration(tags.get("NUMBER_OF_BYTES"), tags.get("NUMBER_OF_BYTES-ENG"))
    return size * 8 / seconds if seconds else 0


def _sample_audio_rate(source: str, stream_index: int, start: float, duration: float) -> float:
    """Estimate copied audio without scanning an entire feature-length MKV."""
    intervals = ",".join(f"{start + duration * frac:.6f}%+2" for frac in (.1, .5, .9))
    result = capture([find_tool("ffprobe"), "-v", "error", "-select_streams", str(stream_index),
                      "-read_intervals", intervals, "-show_packets", "-show_entries",
                      "packet=size,duration_time", "-of", "json", source])
    packets = json.loads(result.stdout).get("packets", []) if result.returncode == 0 else []
    total_bytes, total_seconds = 0, 0.0
    for packet in packets:
        span = _finite_number(packet.get("duration_time"))
        size = _finite_number(packet.get("size"))
        if span and span > 0 and size and size > 0:
            total_seconds += span
            total_bytes += int(size)
    if not total_seconds:
        raise ConversionError("无法估算保留音轨的码率。请改选标准画质，或取消勾选该音轨。")
    return 8 * total_bytes / total_seconds


def _clip_length(opts: Options, video_end: float) -> float | None:
    if video_end and opts.start >= video_end:
        raise ConversionError("试转起点已超出视频时长，请选择更早的时间。")
    if opts.duration is None or not video_end:
        return opts.duration
    return min(opts.duration, video_end - opts.start)


def _audio_for_window(opts: Options, info: dict, video_end: float) -> list[dict]:
    tracks = _audio_streams(info)
    if opts.audio_streams is not None:
        wanted = set(opts.audio_streams)
        tracks = [s for s in tracks if s["index"] in wanted]
    if opts.audio_effect == "surround":
        if not tracks:
            raise ConversionError("原片没有音轨（或未勾选音轨），无法添加环绕音效。")
        tracks = tracks[:1]
    if not opts.start and opts.duration is None:
        return tracks
    length = _clip_length(opts, video_end)
    end = opts.start + length if length is not None else math.inf
    active = []
    for stream in tracks:
        start = _video_offset(info, stream)
        span = _video_span(stream)
        if start < end and (not span or start + span > opts.start):
            active.append(stream)
    return active


def _append_subtitle_args(args: list[str], subtitles: list[dict], is_mkv: bool,
                          copy_attachments: bool, audio_tracks: list[dict],
                          start: float, clip_length: float | None) -> str:
    if not subtitles:
        args += ["-sn"]
        summary = "none"
    elif is_mkv:
        # Matroska has no mov_text codec ID. Only transcode incompatible text
        # tracks, keeping ASS formatting, bitmap streams and attachments intact.
        to_srt = {i for i, s in enumerate(subtitles) if s.get("codec_name") in ("mov_text", "text")}
        if to_srt:
            for i in range(len(subtitles)):
                args += [f"-c:s:{i}", "srt" if i in to_srt else "copy"]
            summary = "srt" if len(to_srt) == len(subtitles) else "copy+srt"
        else:
            args += ["-c:s", "copy"]
            summary = "copy"
    else:
        args += ["-c:s", "mov_text"]
        summary = "mov_text"
    if copy_attachments:
        args += ["-c:t", "copy"]
    if start:
        for track in audio_tracks:
            if track["mode"] == "copy":
                args += [f"-bsf:a:{track['index']}", "noise=drop='lte(pts+duration,0)'"]
    if subtitles and (start or clip_length is not None):
        # Intersect each text cue with the selected presentation interval.
        end = "PTS+DURATION" if clip_length is None else f"min(PTS+DURATION,{clip_length:.9f}/TB)"
        subtitle_filter = (
            "noise=drop='lte(pts+duration,0)*gt(duration,0)',"
            "setts=pts='max(PTS,0)':dts='max(DTS,0)':"
            f"duration='if(gt(DURATION,0),max(0,{end}-max(PTS,0)),DURATION)'"
        )
        for index, subtitle in enumerate(subtitles):
            if _subtitle_codec_mp4_supported(subtitle.get("codec_name")):
                args += [f"-bsf:s:{index}", subtitle_filter]
    return summary


def _source_size_budget(opts: Options, info: dict, video_seconds: float, audio: list[dict],
                        subs: list[dict], container: str, attachments: bool) -> dict:
    fmt = info.get("format", {})
    full_seconds = _known_duration(fmt.get("duration"), video_seconds)
    if not full_seconds or not video_seconds:
        raise ConversionError("接近原片大小需要已知视频时长，请改选标准或精细画质。")
    source_bytes = int(_known_duration(fmt.get("size")) or Path(opts.source).stat().st_size)
    if source_bytes <= 0:
        raise ConversionError("无法读取原片大小。")
    video_start = _video_offset(info, video_stream(info))
    end = min(opts.start + (opts.duration or math.inf), video_seconds)
    video_span = end - max(video_start, opts.start)
    if video_span <= 0:
        raise ConversionError("所选时段没有可编码的画面。")
    window = min(opts.duration or math.inf, max(0, full_seconds - opts.start))
    if opts.duration is not None:
        window = min(window, end - opts.start)
    target_bytes = round(source_bytes * window / full_seconds)
    audio_bytes = 0.0
    for stream in audio:
        seconds = _video_span(stream) or full_seconds
        offset = _video_offset(info, stream)
        overlap = max(0, min(opts.start + window, offset + seconds) - max(opts.start, offset))
        if not overlap:
            continue
        if opts.audio_effect == "surround":
            rate = 320_000
        elif not _audio_stream_copyable(stream, container):
            rate = 1000 * int(_aac_bitrate_for_channels(_finite_number(stream.get("channels")))[:-1])
        else:
            rate = _stream_payload_rate(stream, seconds)
            if not rate:
                rate = _sample_audio_rate(opts.source, stream["index"], max(opts.start, offset), overlap)
        audio_bytes += rate * overlap / 8
    subtitle_bytes = sum(_stream_payload_rate(s, full_seconds) * window / 8 for s in subs)
    attachment_bytes = sum(int(s.get("extradata_size") or 0) for s in info["streams"]
                           if attachments and s.get("codec_type") == "attachment")
    target_bps = int((target_bytes * .99 - audio_bytes - subtitle_bytes - attachment_bytes) * 8 / video_span)
    if target_bps < 1000:
        raise ConversionError("音轨和封装已占满目标体积，请减少音轨或选择其他画质。")
    return dict(source_bytes=source_bytes, target_bytes=target_bytes, video_bps=min(target_bps, 1_073_741_823),
                estimated_audio_bytes=round(audio_bytes), estimated_subtitle_bytes=round(subtitle_bytes),
                attachment_bytes=attachment_bytes)


def _hardware_encoder_args(encoder_key: str, quality: str, multipass: bool = False,
                           qsv_extbrc: bool = False, target_bps: int | None = None,
                           custom_cq: int | None = None) -> tuple[list[str], dict]:
    if target_bps is not None or quality == "source-size":
        if not target_bps or target_bps <= 0:
            raise ConversionError("缺少视频目标码率。")
        codec = ENCODER_SPECS[encoder_key]["codec"]
        if encoder_key == "vulkan":
            flags = [
                "-c:v", "hevc_vulkan", "-profile:v", "main10", "-async_depth", "4", "-rc_mode", "vbr",
                "-b:v", str(target_bps), "-maxrate:v", str(2 * target_bps), "-bufsize:v", str(2 * target_bps),
            ]
            return flags, dict(codec="hevc_vulkan", preset="vulkan", crf=None, quality_control=f"Vulkan VBR {target_bps} bit/s")
        preset_table = {
            "nvenc": {"fast": "p2", "standard": "p4", "fine": "p7" if multipass else "p6", "source-size": "p6"},
            "qsv": {"fast": "veryfast", "standard": "faster", "fine": "slow", "source-size": "slow"},
            "amf": {"fast": "speed", "standard": "balanced", "fine": "quality", "source-size": "quality"},
        }
        preset = preset_table[encoder_key].get(quality, preset_table[encoder_key]["source-size"])
        flags = ["-c:v", codec, "-profile:v", "main10", "-pix_fmt", "p010le"]
        if encoder_key == "nvenc":
            flags += ["-preset", preset, "-tune", "hq", "-rc", "vbr"]
            if quality in ("fine", "source-size"):
                flags += ["-spatial-aq", "1"]
            if multipass:
                flags += ["-multipass", "qres"]
        elif encoder_key == "qsv":
            flags += ["-preset", preset]
            if qsv_extbrc and quality != "fast":
                flags += ["-extbrc", "1"]
        else:
            flags += ["-bitdepth", "10", "-usage", "transcoding", "-quality", preset,
                      "-rc", "vbr_peak", "-header_insertion_mode", "gop"]
        flags += ["-b:v", str(target_bps), "-maxrate:v", str(2 * target_bps), "-bufsize:v", str(2 * target_bps)]
        return flags, dict(codec=codec, preset=preset, crf=None, quality_control=f"VBR {target_bps} bit/s")
    if encoder_key == "nvenc":
        mp_args = ["-multipass", "qres"] if multipass else []
        mp_suffix = " (multipass)" if multipass else ""
        if quality == "lossless":
            return (
                ["-c:v", "hevc_nvenc", "-profile:v", "main10", "-pix_fmt", "p010le",
                 "-preset", "p4", "-tune", "lossless"],
                dict(codec="hevc_nvenc", preset="p4", crf=None, quality_control="NVENC Lossless"),
            )
        if quality == "fine":
            fine_preset = "p7" if multipass else "p6"
            cq = str(custom_cq if custom_cq is not None else 22)
            fine_qc = f"VBR CQ {cq} (multipass)" if multipass else f"VBR CQ {cq} (1-pass)"
            return (
                ["-c:v", "hevc_nvenc", "-profile:v", "main10", "-pix_fmt", "p010le",
                 "-preset", fine_preset, "-tune", "hq", *mp_args, "-rc", "vbr", "-cq", cq,
                 "-b:v", "0", "-spatial-aq", "1"],
                dict(codec="hevc_nvenc", preset=fine_preset, crf=None, quality_control=fine_qc),
            )
        tier_map = {"fast": ("p2", 28), "standard": ("p4", 25)}
        preset, default_cq = tier_map[quality]
        cq = str(custom_cq if custom_cq is not None else default_cq)
        return (
            ["-c:v", "hevc_nvenc", "-profile:v", "main10", "-pix_fmt", "p010le",
             "-preset", preset, "-tune", "hq", *mp_args, "-rc", "vbr", "-cq", cq, "-b:v", "0"],
            dict(codec="hevc_nvenc", preset=preset, crf=None, quality_control=f"VBR CQ {cq}" + mp_suffix),
        )
    if encoder_key == "qsv":
        if quality == "lossless":
            raise ConversionError("Intel 显卡加速 (QSV) 不支持 10-bit HEVC 无损编码，画面无损档请改用“自动”或“CPU 软件编码”。")
        # Keep QSV fast tier unencumbered by ExtBRC/MBBRC so Intel iGPUs reach peak 4K throughput.
        extbrc_args = ["-extbrc", "1", "-mbbrc", "1", "-adaptive_i", "1", "-adaptive_b", "1"] if qsv_extbrc else []
        extbrc_suffix = " + ExtBRC" if qsv_extbrc else ""
        tier_map = {
            "fast": ("veryfast", 26, False),
            "standard": ("faster", 23, True),
            "fine": ("slow", 20, True),
        }
        preset, default_icq, allow_ext = tier_map[quality]
        icq = str(custom_cq if custom_cq is not None else default_icq)
        extra = extbrc_args if allow_ext else []
        suffix = extbrc_suffix if allow_ext else ""
        return (
            ["-c:v", "hevc_qsv", "-profile:v", "main10", "-pix_fmt", "p010le",
             "-preset", preset, "-global_quality", icq, *extra],
            dict(codec="hevc_qsv", preset=preset, crf=None, quality_control=f"ICQ {icq}" + suffix),
        )
    if encoder_key == "amf":
        if quality == "lossless":
            raise ConversionError("AMD 显卡加速 (AMF) 不支持 10-bit HEVC 无损编码，画面无损档请改用“自动”或“CPU 软件编码”。")
        tier_map = {"fast": ("speed", 28), "standard": ("balanced", 25), "fine": ("quality", 22)}
        preset, default_qp = tier_map[quality]
        qp = str(custom_cq if custom_cq is not None else default_qp)
        return (
            ["-c:v", "hevc_amf", "-profile:v", "main10", "-bitdepth", "10", "-pix_fmt", "p010le",
             "-usage", "transcoding", "-quality", preset, "-rc", "cqp", "-qp_i", qp, "-qp_p", qp,
             "-header_insertion_mode", "gop"],
            dict(codec="hevc_amf", preset=preset, crf=None, quality_control=f"CQP {qp}"),
        )
    if encoder_key == "vulkan":
        if quality == "lossless":
            raise ConversionError("Vulkan 编码不支持 10-bit HEVC 无损模式，画面无损档请改用“自动”或“CPU 软件编码”。")
        default_qp = {"fast": 28, "standard": 25, "fine": 22}[quality]
        qp = str(custom_cq if custom_cq is not None else default_qp)
        return (
            ["-c:v", "hevc_vulkan", "-profile:v", "main10", "-async_depth", "4", "-qp", qp],
            dict(codec="hevc_vulkan", preset="vulkan", crf=None, quality_control=f"Vulkan QP {qp}"),
        )
    raise ConversionError("未知的硬件编码器。")


def _hdr_probe_checks(path: Path) -> tuple[dict[str, bool], dict, dict, list]:
    data = probe(path)
    v = video_stream(data)
    checks = {
        "HEVC": v.get("codec_name") == "hevc",
        "10-bit": v.get("pix_fmt") == "yuv420p10le",
        "PQ": v.get("color_transfer") == "smpte2084",
        "BT2020": v.get("color_primaries") == "bt2020",
        "matrix": v.get("color_space") == "bt2020nc",
        "limited_range": v.get("color_range") == "tv",
        "hvc1_tag": v.get("codec_tag_string") == "hvc1",
    }
    side = _probe_first_frame_side_data(path, v["index"], required=True)
    static = (v.get("side_data_list") or []) + side
    checks["mastering_metadata"] = any("Mastering display" in s.get("side_data_type", "") for s in static)
    checks["content_light_metadata"] = any("Content light" in s.get("side_data_type", "") for s in static)
    checks["no_dovi"] = (
        not _has_dovi_side_data(v.get("side_data_list"))
        and not _has_dovi_side_data(side)
        and (v.get("codec_tag_string") or "").lower() not in ("dvhe", "dvh1")
    )
    return checks, data, v, side


def _compiled_bsfs(ffmpeg_path: str) -> set[str]:
    try:
        result = capture([ffmpeg_path, "-hide_banner", "-bsfs"], timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return set()
    if result.returncode:
        return set()
    bsfs = set()
    for line in result.stdout.splitlines():
        token = line.strip()
        if token and not token.endswith(":"):
            bsfs.add(token)
    return bsfs


def _compiled_filters(ffmpeg_path: str) -> set[str]:
    try:
        result = capture([ffmpeg_path, "-hide_banner", "-filters"], timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return set()
    if result.returncode:
        return set()
    filters = set()
    for line in result.stdout.splitlines():
        match = re.match(r"^\s*[.\w]{2,3}\s+(\S+)\s+", line)
        if match:
            filters.add(match.group(1))
    return filters


def detect_dv_tools(force: bool = False) -> dict:
    """Check FFmpeg Dolby Vision BSF and libplacebo/Vulkan availability."""
    ffmpeg_path = find_tool("ffmpeg")
    with _DV_TOOLS_CACHE_LOCK:
        if not force and ffmpeg_path in _DV_TOOLS_CACHE:
            return dict(_DV_TOOLS_CACHE[ffmpeg_path])
    bsfs = _compiled_bsfs(ffmpeg_path)
    filters = _compiled_filters(ffmpeg_path)
    has_dovi_rpu = "dovi_rpu" in bsfs
    has_dovi_split = "dovi_split" in bsfs
    has_filter_units = "filter_units" in bsfs
    has_libplacebo_compiled = "libplacebo" in filters
    libplacebo_ok = False
    libplacebo_reason = ""
    if not has_libplacebo_compiled:
        libplacebo_reason = "当前 FFmpeg 未编译 libplacebo 滤镜，无法转换杜比视界 Profile 5／8.4，请安装完整 FFmpeg 构建。"
    else:
        try:
            probe_cmd = [
                ffmpeg_path, "-hide_banner", "-nostdin", "-y", "-v", "error", "-f", "lavfi",
                "-i", "color=c=gray:s=64x64:r=25:d=0.04",
                "-vf", dv_filter_chain(64, 64, pix_fmt="yuv420p10le"),
                "-f", "null", "-",
            ]
            r = capture(probe_cmd, timeout=15)
            if r.returncode == 0:
                libplacebo_ok = True
            else:
                libplacebo_reason = "libplacebo／Vulkan 初始化失败（请检查显卡驱动是否支持 Vulkan）：" + (r.stderr.strip()[-200:] or "未知错误")
        except (subprocess.TimeoutExpired, OSError):
            libplacebo_reason = "libplacebo／Vulkan 自检超时或无法启动。"
    strip_reason = "" if has_dovi_rpu else "当前 FFmpeg 缺少 dovi_rpu 比特流滤镜，无法无损剥离杜比视界，请升级完整 FFmpeg。"
    result = dict(
        dovi_rpu=has_dovi_rpu,
        dovi_split=has_dovi_split,
        filter_units=has_filter_units,
        libplacebo=libplacebo_ok,
        strip_available=has_dovi_rpu,
        strip_reason=strip_reason,
        libplacebo_reason=libplacebo_reason,
    )
    with _DV_TOOLS_CACHE_LOCK:
        _DV_TOOLS_CACHE[ffmpeg_path] = dict(result)
    return dict(result)


def _probe_adaptive_shader(ffmpeg: str, folder: Path, source: dict) -> bool:
    """Some drivers accept a multi-pass hook but silently skip its saved textures."""
    hook = STYLE_SHADER_NAMES["adaptive"]
    write_colorimetric_shader(folder / hook, "adaptive")
    graph = gpu_sdr_filter_chain(source, 320, 180, hook, "adaptive", pix_fmt="yuv420p10le")
    # Two identical white pixels with different surroundings must map differently.
    pattern = ("color=black:s=320x180:r=1:d=2,"
               "drawbox=x=154:y=84:w=12:h=12:c=white:t=fill,"
               "drawbox=x=0:y=0:w=iw:h=ih:c=white:t=fill:enable='eq(n,1)'")
    try:
        out = folder / "adaptive.yuv"
        probe_result = capture([
            ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", pattern,
            "-vf", graph + ",crop=2:2:160:90", "-pix_fmt", "yuv420p10le",
            "-f", "rawvideo", str(out),
        ], timeout=15, cwd=folder)
        if probe_result.returncode or out.stat().st_size != 24:
            return False
        data = out.read_bytes()
        spot = int.from_bytes(data[:2], "little")
        field = int.from_bytes(data[12:14], "little")
        return 710 <= spot <= 730 and 610 <= field <= 630
    except (OSError, subprocess.TimeoutExpired):
        return False


def detect_gpu_filter(force: bool = False) -> dict:
    """Probe Vulkan/libplacebo custom GLSL shader and Vulkan hardware decode capabilities."""
    ffmpeg_path = find_tool("ffmpeg")
    with _GPU_FILTER_CACHE_LOCK:
        if not force and ffmpeg_path in _GPU_FILTER_CACHE:
            return dict(_GPU_FILTER_CACHE[ffmpeg_path])
    filters = _compiled_filters(ffmpeg_path)
    shader_ok = False
    adaptive_ok = False
    hwdec_ok = False
    reason = ""
    if "libplacebo" not in filters:
        reason = "当前 FFmpeg 未编译 libplacebo 滤镜，将使用 CPU 浮点滤镜"
    else:
        with tempfile.TemporaryDirectory(prefix="sdr2hdr-gpu-probe-") as tmp:
            tmp_path = Path(tmp)
            write_natural_shader(tmp_path / "natural.hook", "bt709")
            p_probe = dict(primaries="bt709", transfer="bt709", matrix="bt709", range="limited")
            adaptive_ok = _probe_adaptive_shader(ffmpeg_path, tmp_path, p_probe)
            shader_ok = adaptive_ok
            if not shader_ok:
                try:
                    r = capture([
                        ffmpeg_path, "-hide_banner", "-nostdin", "-y", "-v", "error", "-f", "lavfi",
                        "-i", "color=c=gray:s=64x64:r=25:d=0.04",
                        "-vf", gpu_sdr_filter_chain(p_probe, 64, 64, "natural.hook", "natural"),
                        "-f", "null", "-",
                    ], timeout=15, cwd=tmp_path)
                    shader_ok = r.returncode == 0
                    if not shader_ok:
                        reason = "libplacebo GPU 着色器初始化失败，将使用 CPU 浮点滤镜"
                except (subprocess.TimeoutExpired, OSError):
                    reason = "libplacebo GPU 着色器自检超时，将使用 CPU 浮点滤镜"

            if shader_ok:
                compiled_enc = _compiled_video_encoders(ffmpeg_path)
                probe_codec = "libx264" if "libx264" in compiled_enc else ("libx265" if "libx265" in compiled_enc else None)
                if probe_codec:
                    probe_in = tmp_path / "vk_probe.mp4"
                    try:
                        mk = capture([
                            ffmpeg_path, "-hide_banner", "-nostdin", "-y", "-v", "error", "-f", "lavfi",
                            "-i", "color=c=gray:s=128x128:r=25:d=0.08",
                            "-c:v", probe_codec, "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
                            str(probe_in),
                        ], timeout=15, cwd=tmp_path)
                        if mk.returncode == 0:
                            r_vk = capture([
                                ffmpeg_path, "-hide_banner", "-nostdin", "-y", "-v", "error",
                                "-init_hw_device", "vulkan=vk:0", "-hwaccel", "vulkan", "-hwaccel_output_format", "vulkan",
                                "-i", str(probe_in),
                                "-vf", gpu_sdr_filter_chain(p_probe, 128, 128, "natural.hook", "natural", use_hwdec=True, pix_fmt="p010le"),
                                "-f", "null", "-",
                            ], timeout=15, cwd=tmp_path)
                            hwdec_ok = r_vk.returncode == 0
                    except (subprocess.TimeoutExpired, OSError):
                        hwdec_ok = False
    result = dict(
        libplacebo_shader=shader_ok,
        adaptive_shader=adaptive_ok,
        vulkan_hwdec=hwdec_ok,
        reason=reason,
    )
    with _GPU_FILTER_CACHE_LOCK:
        _GPU_FILTER_CACHE[ffmpeg_path] = dict(result)
    return dict(result)


def _compiled_video_encoders(ffmpeg_path: str) -> set[str]:
    try:
        result = capture([ffmpeg_path, "-hide_banner", "-encoders"], timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return set()
    if result.returncode:
        return set()
    encoders = set()
    for line in result.stdout.splitlines():
        match = re.match(r"^\s*V[.\w]{5}\s+(\S+)", line)
        if match:
            encoders.add(match.group(1))
    return encoders


def _probe_hardware_encoder(ffmpeg_path: str, key: str, compiled: set[str]) -> dict:
    spec = ENCODER_SPECS[key]
    entry = {**spec, "key": key, "available": False, "lossless": False, "extbrc": False, "reason": ""}
    if spec["codec"] not in compiled:
        entry["reason"] = "当前 FFmpeg 未编译该硬件编码器"
        return entry
    enc_args, _ = _hardware_encoder_args(key, "standard")
    with tempfile.TemporaryDirectory(prefix=f"sdr2hdr-probe-{key}-") as tmp:
        probe_mp4 = Path(tmp) / "probe.mp4"
        if key == "vulkan":
            base_prefix = [
                ffmpeg_path, "-hide_banner", "-nostdin", "-y", "-v", "error",
                "-init_hw_device", "vulkan=vk:0", "-filter_hw_device", "vk",
                "-f", "lavfi",
                "-mastering_display:v", MASTERING_DISPLAY,
                "-content_light:v", CONTENT_LIGHT,
                "-i", "color=c=gray:s=256x144:r=25:d=0.08",
                "-vf", "format=yuv420p10le,setparams=range=limited:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc,format=p010le,hwupload",
            ]
            hdr_suffix = [
                "-color_primaries", "bt2020", "-color_trc", "smpte2084",
                "-colorspace", "bt2020nc", "-color_range", "tv",
                "-tag:v", "hvc1", "-bsf:v", VULKAN_HDR10_METADATA_BSF,
                "-movflags", "+faststart+write_colr",
            ]
        else:
            base_prefix = [
                ffmpeg_path, "-hide_banner", "-nostdin", "-y", "-v", "error", "-f", "lavfi",
                "-mastering_display:v", MASTERING_DISPLAY,
                "-content_light:v", CONTENT_LIGHT,
                "-i", "color=c=gray:s=256x144:r=25:d=0.08",
                "-vf", "format=yuv420p10le,setparams=range=limited:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc,format=p010le",
            ]
            hdr_suffix = [
                "-color_primaries", "bt2020", "-color_trc", "smpte2084",
                "-colorspace", "bt2020nc", "-color_range", "tv",
                "-tag:v", "hvc1", "-movflags", "+faststart+write_colr",
            ]
        try:
            result = capture([*base_prefix, *enc_args, *hdr_suffix, str(probe_mp4)], timeout=15)
        except (subprocess.TimeoutExpired, OSError):
            entry["reason"] = "硬件编码自检超时或无法启动"
            return entry
        if result.returncode:
            stderr_lower = result.stderr.lower()
            if ("mastering_display" in stderr_lower or "content_light" in stderr_lower) and any(
                token in stderr_lower for token in ("unrecognized", "option not found", "invalid", "not supported")
            ):
                entry["reason"] = "当前 FFmpeg 版本不支持硬件编码写入 HDR10 静态元数据，请升级到较新的完整 FFmpeg"
            elif key == "vulkan":
                entry["reason"] = "当前显卡驱动不支持 Vulkan Video 10-bit HEVC 硬件编码"
            else:
                entry["reason"] = "未检测到可用的该显卡硬件编码器或驱动不支持 10-bit HEVC"
            return entry
        try:
            checks, _, _, _ = _hdr_probe_checks(probe_mp4)
        except (ConversionError, json.JSONDecodeError, OSError, subprocess.TimeoutExpired):
            entry["reason"] = "无法验证硬件编码输出文件"
            return entry
        missing = [name for name, ok in checks.items() if not ok]
        if missing:
            entry["reason"] = "硬件编码自检未通过完整 HDR10 元数据验证：" + "、".join(missing)
            return entry
        entry["available"] = True
        if key == "qsv":
            extbrc_args, _ = _hardware_encoder_args("qsv", "standard", qsv_extbrc=True)
            probe_extbrc = Path(tmp) / "probe_extbrc.mp4"
            try:
                ext_result = capture([*base_prefix, *extbrc_args, *hdr_suffix, str(probe_extbrc)], timeout=15)
                if ext_result.returncode == 0:
                    ext_checks, _, _, _ = _hdr_probe_checks(probe_extbrc)
                    entry["extbrc"] = all(ext_checks.values())
            except (ConversionError, json.JSONDecodeError, OSError, subprocess.TimeoutExpired):
                entry["extbrc"] = False
        if spec["supports_lossless"]:
            ll_args, _ = _hardware_encoder_args(key, "lossless")
            probe_ll = Path(tmp) / "probe_lossless.mp4"
            try:
                ll_result = capture([*base_prefix, *ll_args, *hdr_suffix, str(probe_ll)], timeout=15)
                if ll_result.returncode == 0:
                    ll_checks, _, _, _ = _hdr_probe_checks(probe_ll)
                    entry["lossless"] = all(ll_checks.values())
            except (ConversionError, json.JSONDecodeError, OSError, subprocess.TimeoutExpired):
                entry["lossless"] = False
    return entry


def detect_encoders(force: bool = False) -> dict[str, dict]:
    """Probe CPU and GPU 10-bit HEVC HDR10 encoding capabilities at runtime."""
    ffmpeg_path = find_tool("ffmpeg")
    with _ENCODER_CACHE_LOCK:
        if not force and ffmpeg_path in _ENCODER_CACHE:
            return {k: dict(v) for k, v in _ENCODER_CACHE[ffmpeg_path].items()}
    compiled = _compiled_video_encoders(ffmpeg_path)
    cpu_ok = "libx265" in compiled
    results: dict[str, dict] = {
        "cpu": {
            **ENCODER_SPECS["cpu"],
            "key": "cpu",
            "available": cpu_ok,
            "lossless": cpu_ok,
            "reason": "" if cpu_ok else "当前 FFmpeg 未包含 libx265 编码器",
        }
    }
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ALL_HARDWARE_ENCODERS)) as pool:
        futures = {key: pool.submit(_probe_hardware_encoder, ffmpeg_path, key, compiled)
                   for key in ALL_HARDWARE_ENCODERS}
        for key in ALL_HARDWARE_ENCODERS:
            results[key] = futures[key].result()
    with _ENCODER_CACHE_LOCK:
        _ENCODER_CACHE[ffmpeg_path] = {k: dict(v) for k, v in results.items()}
    return {k: dict(v) for k, v in results.items()}


def resolve_encoder(requested: str, quality: str, width: int, height: int,
                    detected: dict | None = None) -> tuple[str, str]:
    """Resolve the active encoder key and fallback/selection note for a job."""
    if requested not in ("auto", "cpu", *ALL_HARDWARE_ENCODERS):
        raise ConversionError("未知的编码器设置。")
    detected = detected if detected is not None else detect_encoders()
    cpu_info = detected.get("cpu", {})
    hw_dims_ok = HW_MIN_WIDTH <= width <= HW_MAX_DIM and HW_MIN_HEIGHT <= height <= HW_MAX_DIM
    if requested == "cpu":
        if not cpu_info.get("available"):
            raise ConversionError(f"CPU 软件编码不可用：{cpu_info.get('reason') or '缺少 libx265'}")
        return "cpu", ""
    if requested == "auto":
        if not hw_dims_ok:
            if not cpu_info.get("available"):
                raise ConversionError(f"输出尺寸 {width}×{height} 不在显卡硬编支持范围内，且 CPU 编码器不可用。")
            return "cpu", f"输出尺寸 {width}×{height} 不在显卡硬编范围内，已自动使用 CPU (x265)"
        for key in HARDWARE_PRIORITY:
            info = detected.get(key, {})
            if info.get("available") and (quality != "lossless" or info.get("lossless")):
                return key, f"已自动启用 {info['short_label']} 硬件加速"
        if not cpu_info.get("available"):
            raise ConversionError("未检测到可用的显卡硬编或 CPU (x265) 编码器。")
        if quality == "lossless" and any(detected.get(k, {}).get("available") for k in HARDWARE_PRIORITY):
            return "cpu", "当前可用显卡不支持 10-bit HEVC 无损编码，已自动使用 CPU (x265)"
        return "cpu", "未检测到支持 10-bit HDR10 的显卡硬编，已自动使用 CPU (x265)"
    info = detected.get(requested, {})
    label = ENCODER_SPECS[requested]["label"]
    if not info.get("available"):
        raise ConversionError(f"{label} 当前不可用：{info.get('reason') or '未检测到兼容硬件'}。请改用“自动”或“CPU 软件编码”。")
    if not hw_dims_ok:
        raise ConversionError(
            f"输出尺寸 {width}×{height} 不在显卡硬编支持范围（{HW_MIN_WIDTH}×{HW_MIN_HEIGHT} 至 {HW_MAX_DIM}×{HW_MAX_DIM}）内，请改用“自动”或“CPU 软件编码”。"
        )
    if quality == "lossless" and not info.get("lossless"):
        raise ConversionError(f"{label} 不支持 10-bit HEVC 无损编码，画面无损档请改用“自动”或“CPU 软件编码”。")
    return requested, ""


def build_command(opts: Options, info: dict, destination: Path,
                  detected_encoders: dict | None = None,
                  dv_info: dict | None = None,
                  dv_tools: dict | None = None,
                  gpu_filter_caps: dict | None = None) -> tuple[list[str], dict]:
    if opts.audio_effect not in ("original", "surround"):
        raise ConversionError("未知音效设置。")
    if opts.quality not in ("fast", "standard", "fine", "source-size", "lossless"):
        raise ConversionError("未知的画面编码档位。")
    if opts.dv_mode not in ("auto", "strip", "reencode"):
        raise ConversionError("未知的杜比视界处理模式。")
    if opts.hdr_style not in ALL_HDR_STYLES:
        raise ConversionError("未知的 HDR 风格设置。")
    if opts.gpu_filter not in ("auto", "on", "off", "simd"):
        raise ConversionError("未知的 GPU 滤镜加速设置。")

    dv = None
    if opts.copy_hdr_video:
        video_operation = "copy_hdr"
        p = hdr_copy_properties(info)
        if opts.resolution != "original":
            raise ConversionError("给已有 HDR 加音效时，请保持原尺寸，画面将直接复制。")
    else:
        dv = dv_info if dv_info is not None else detect_dolby_vision(info)
        if dv is not None:
            if opts.dv_mode == "strip":
                if not dv["strip_supported"]:
                    raise ConversionError(
                        f"杜比视界 {dv['profile_label']} 不含兼容的 10-bit HDR10 基础层，无法无损直剥，请使用自动模式或重编码模式。"
                    )
                if opts.resolution != "original":
                    raise ConversionError("杜比视界无损直剥不支持调整分辨率，请保持原尺寸或改用重编码模式。")
                video_operation = "dv_strip"
            elif opts.dv_mode == "reencode":
                video_operation = "dv_reencode"
            else:
                video_operation = "dv_strip" if (dv["strip_supported"] and opts.resolution == "original") else "dv_reencode"
            p = dv_properties(info, dv, strip=(video_operation == "dv_strip"))
        else:
            video_operation = "sdr_to_hdr"
            p = source_properties(info)

    if video_operation == "sdr_to_hdr" and opts.hdr_style == "rtx_hdr":
        raise ConversionError("NVIDIA RTX AI HDR 需通过外置引擎管线执行，请通过 convert() 或 CLI/GUI 启动。")

    stream_copy = video_operation in ("copy_hdr", "dv_strip")
    exact_hdr_clip = stream_copy and (opts.start > 0 or opts.duration is not None)
    w, h = (p["width"], p["height"]) if stream_copy else dimensions(p, opts.resolution)
    if exact_hdr_clip:
        # FFmpeg applies the display matrix when decoding the HDR base layer.
        rotation = next((_finite_number(s.get("rotation")) or 0 for s in
                         video_stream(info).get("side_data_list", []) if "rotation" in s), 0)
        if abs(rotation) % 180 == 90:
            w, h = h, w
    if opts.compare_preview:
        if video_operation != "sdr_to_hdr" or not opts.duration or opts.quality == "lossless":
            raise ConversionError("左右对比仅支持指定时长的普通 SDR 有损试转。")
        w, h = max(4, 4 * round(w / 4)), max(2, 2 * round(h / 4))
    if video_operation != "sdr_to_hdr" and (opts.denoise or opts.deband):
        raise ConversionError("轻度降噪和去色带仅支持普通 SDR 输入。")
    lossless_video = exact_hdr_clip or (opts.quality == "lossless" and not stream_copy)
    dv_bsf = None
    curve_params = None
    mastering_str, content_light_str, peak_nits = MASTERING_DISPLAY, CONTENT_LIGHT, 1000
    tools = None
    qsv_extbrc = False
    is_vulkan_enc = False

    require_mastering = require_light = True
    if video_operation == "copy_hdr":
        v = video_stream(info)
        source_side = list(v.get("side_data_list") or [])
        if Path(opts.source).is_file():
            source_side.extend(_probe_first_frame_side_data(Path(opts.source), v["index"], required=True))
        require_mastering = any("Mastering display" in s.get("side_data_type", "") for s in source_side)
        require_light = any("Content light" in s.get("side_data_type", "") for s in source_side)
        encoder_key, encoder_note = "copy", ""
        is_hw = False
        video_codec = "copy"
        encoder_label = "HDR 画面直拷"
        preset, crf = None, None
        quality_control = "stream copy"
    elif video_operation == "dv_strip":
        require_mastering = bool(dv.get("source_has_mastering", False))
        require_light = bool(dv.get("source_has_content_light", False))
        tools = dv_tools if dv_tools is not None else detect_dv_tools()
        if not tools.get("dovi_rpu"):
            raise ConversionError(tools.get("strip_reason") or "当前 FFmpeg 缺少 dovi_rpu 比特流滤镜，无法无损剥离杜比视界。")
        if dv.get("el_present") or dv.get("dv_profile") == 7:
            if tools.get("dovi_split"):
                dv_bsf = "dovi_split=mode=bl,dovi_rpu=strip=1"
            elif tools.get("filter_units"):
                dv_bsf = "filter_units=remove_types=63,dovi_rpu=strip=1"
            else:
                raise ConversionError("当前 FFmpeg 缺少 dovi_split／filter_units 比特流滤镜，无法剥离 Profile 7 增强层。")
        else:
            dv_bsf = "dovi_rpu=strip=1"
        encoder_key, encoder_note = "copy", f"杜比视界 {dv['profile_label']}：无损剥离杜比视界层，保留原生 HDR10 基础层"
        is_hw = False
        video_codec = "copy"
        encoder_label = "无损直剥 (Stream Copy)"
        preset, crf = None, None
        quality_control = "stream copy (dovi strip)"
    else:
        if video_operation == "dv_reencode":
            tools = dv_tools if dv_tools is not None else detect_dv_tools()
            if not tools.get("libplacebo"):
                raise ConversionError(tools.get("libplacebo_reason") or "当前 FFmpeg 或显卡驱动不支持 libplacebo／Vulkan，无法转换杜比视界。")
            mastering_str, content_light_str, peak_nits = _dv_static_metadata(dv)
        elif opts.hdr_style in ("balanced", "natural", "adaptive"):
            curve_params = resolve_curve_params(
                opts.hdr_style, opts.curve_gamma, opts.curve_base_nits, opts.curve_peak_nits
            )
            mastering_str = curve_params["mastering_display"]
            content_light_str = curve_params["content_light"]
            peak_nits = curve_params["peak_int"]
        detected_map = detected_encoders if detected_encoders is not None else detect_encoders()
        encoder_key, encoder_note = resolve_encoder(opts.encoder, opts.quality, w, h, detected=detected_map)
        is_hw = encoder_key in ALL_HARDWARE_ENCODERS
        is_vulkan_enc = encoder_key == "vulkan"
        qsv_extbrc = bool(detected_map.get("qsv", {}).get("extbrc"))
        encoder_label = ENCODER_SPECS[encoder_key]["label"]

    use_gpu_filter = False
    adaptive_gpu = False
    use_fast_hw_filter = False
    use_vulkan_hwdec = False
    if video_operation == "sdr_to_hdr" and is_hw and not lossless_video:
        if opts.gpu_filter in ("auto", "on"):
            eligible_input = (
                p["matrix"] != "gbr"
                and p["transfer"] in ("bt709", "smpte170m", "bt470bg", "bt2020-10", "bt2020-12")
            )
            if eligible_input:
                gpu_caps = gpu_filter_caps if gpu_filter_caps is not None else detect_gpu_filter()
                if gpu_caps.get("libplacebo_shader"):
                    use_gpu_filter = True
                    codec_name = p.get("codec_name", "")
                    pix_fmt = p.get("pixel_format", "")
                    # Non-Vulkan encoders keep H.264 on full-thread CPU decode to avoid Windows Vulkan->CPU readback stalls;
                    # Vulkan zero-copy keeps H.264/HEVC/AV1 entirely in VRAM.
                    hwdec_codecs = ("hevc", "av1", "h264") if is_vulkan_enc else ("hevc", "av1")
                    hwdec_codec_ok = codec_name in hwdec_codecs and pix_fmt in ("yuv420p", "yuv420p10le", "nv12", "p010le")
                    hwdec_color_ok = (
                        p["range"] == "limited"
                        and p["transfer"] in ("bt709", "smpte170m", "bt2020-10", "bt2020-12")
                    )
                    adaptive_gpu = opts.hdr_style == "adaptive" and bool(gpu_caps.get("adaptive_shader"))
                    needs_host = (opts.compare_preview or opts.denoise or opts.deband or p.get("rotation")
                                  or (opts.hdr_style == "adaptive" and not adaptive_gpu))
                    use_vulkan_hwdec = bool(gpu_caps.get("vulkan_hwdec") and hwdec_codec_ok and hwdec_color_ok
                                            and not needs_host)
                    if is_vulkan_enc:
                        pipeline_note = (
                            "Vulkan 全显存零拷贝管线" if use_vulkan_hwdec
                            else "软件解码 + libplacebo GPU 着色器 + Vulkan 编码"
                        )
                    else:
                        pipeline_note = "Vulkan 硬解 + libplacebo GPU 色彩管线" if use_vulkan_hwdec else "libplacebo GPU 色彩管线"
                    if opts.hdr_style == "adaptive" and not adaptive_gpu:
                        pipeline_note += "（多阶段着色器自检未通过，使用兼容模式混合）"
                    encoder_note = f"{encoder_note}（{pipeline_note}）" if encoder_note else f"已启用 {pipeline_note}"
        if opts.gpu_filter == "simd" or (opts.gpu_filter == "auto" and not use_gpu_filter):
            use_fast_hw_filter = True
            pipeline_note = ("CPU 高速滤镜 + 显卡编码" if opts.gpu_filter == "simd"
                             else "显卡滤镜不适用，使用多线程 CPU 滤镜 + 显卡编码")
            encoder_note = f"{encoder_note}（{pipeline_note}）" if encoder_note else f"已启用 {pipeline_note}"
    elif video_operation == "dv_reencode" and not lossless_video and opts.gpu_filter != "off":
        gpu_caps = gpu_filter_caps if gpu_filter_caps is not None else detect_gpu_filter()
        codec_name = p.get("codec_name", "")
        pix_fmt = p.get("pixel_format", "")
        hwdec_codec_ok = codec_name in ("hevc", "av1") and pix_fmt in ("yuv420p10le", "p010le", "yuv420p", "nv12")
        if gpu_caps.get("vulkan_hwdec") and hwdec_codec_ok:
            use_vulkan_hwdec = True
            dv_hw_note = ("Vulkan 全显存杜比视界零拷贝管线" if is_vulkan_enc
                          else "Vulkan 硬解 + libplacebo 杜比视界还原")
            encoder_note = f"{encoder_note}（{dv_hw_note}）" if encoder_note else f"已启用 {dv_hw_note}"

    cpu_count = os.cpu_count() or 4
    filter_threads = min(16, cpu_count) if is_hw else min(8, cpu_count)
    codec_threads = min(16, cpu_count) if is_hw else min(8, cpu_count)
    if opts.background_mode:
        # Optional low-CPU background throttling when the user explicitly requests headroom for other apps.
        background_threads = max(1, min(4, cpu_count // 4))
        filter_threads = codec_threads = background_threads
    args = [find_tool("ffmpeg"), "-hide_banner", "-loglevel", "warning", "-n",
            "-filter_threads", str(filter_threads), "-threads", str(codec_threads)]
    if is_vulkan_enc:
        args += ["-init_hw_device", "vulkan=vk:0", "-filter_hw_device", "vk"]
        if use_vulkan_hwdec:
            args += ["-hwaccel", "vulkan", "-hwaccel_device", "vk", "-hwaccel_output_format", "vulkan"]
    elif use_vulkan_hwdec:
        args += ["-init_hw_device", "vulkan=vk:0", "-hwaccel", "vulkan", "-hwaccel_output_format", "vulkan"]
    if opts.start:
        args += ["-ss", str(opts.start)]
    if is_hw:
        args += [
            f"-mastering_display:{p['stream_index']}", mastering_str,
            f"-content_light:{p['stream_index']}", content_light_str,
        ]
    container = "mkv" if destination.suffix.lower() == ".mkv" else "mp4"
    is_mkv = container == "mkv"
    active_audio = _audio_for_window(opts, info, p["duration"])

    all_subs = _subtitle_streams(info)
    if opts.subtitle_streams is None:
        raw_subs = all_subs
    else:
        wanted_s = set(opts.subtitle_streams)
        raw_subs = [s for s in all_subs if s["index"] in wanted_s]
    if is_mkv:
        selected_subs = raw_subs
        skipped_subs = []
    else:
        selected_subs = [s for s in raw_subs if _subtitle_codec_mp4_supported(s.get("codec_name"))]
        skipped_subs = [s for s in raw_subs if s not in selected_subs]

    copy_attachments = bool(
        is_mkv
        and any(str(s.get("codec_name") or "").lower() in ("ass", "ssa") for s in selected_subs)
        and any(s.get("codec_type") == "attachment" for s in info.get("streams", []))
    )

    custom_cq, custom_bps = (None, None) if stream_copy else _resolve_rate_control_overrides(opts)

    size_budget = None
    if opts.quality == "source-size" and not stream_copy:
        size_budget = _source_size_budget(opts, info, p["duration"], active_audio, selected_subs,
                                          container, copy_attachments)
    effective_target_bps = size_budget["video_bps"] if size_budget else custom_bps

    args += ["-i", opts.source]
    timed_mkv = is_mkv and opts.duration is not None
    clip_length = _clip_length(opts, p["duration"])
    if clip_length is not None:
        args += ["-t", str(clip_length)]
    args += ["-map", f"0:{p['stream_index']}"]
    for s in active_audio:
        args += ["-map", f"0:{s['index']}"]
    for s in selected_subs:
        args += ["-map", f"0:{s['index']}"]
    if copy_attachments:
        args += ["-map", "0:t?"]
    args += ["-map_metadata", "-1", "-map_chapters", "-1"]
    for out_i, s in enumerate(active_audio):
        args += [f"-map_metadata:s:a:{out_i}", f"0:s:{s['index']}"]
    for out_i, s in enumerate(selected_subs):
        args += [f"-map_metadata:s:s:{out_i}", f"0:s:{s['index']}"]

    if exact_hdr_clip:
        # Packet copying starts at a preceding keyframe. Decode only previews
        # and losslessly encode the displayed HDR10 frames without tone mapping.
        encoder_key, video_codec, preset = "cpu", "libx265", "ultrafast"
        encoder_label = "HDR10 精确试转（CPU 无损编码）"
        encoder_note = "为精确截取片段，用 CPU 无损编码 HDR10 画面。完整导出仍直接复制画面。"
        quality_control = "x265 lossless=1"
        dv_bsf = None
        params = (f"lossless=1:repeat-headers=1:pools={codec_threads}:frame-threads=3:"
                  "log-level=warning")
        args += ["-c:v", video_codec, "-preset", preset, "-profile:v", "main10",
                 "-pix_fmt", "yuv420p10le", "-x265-params", params,
                 "-fps_mode:v", "passthrough", "-enc_time_base:v", "filter"]
        if video_operation == "dv_strip":
            args += ["-dolbyvision", "0"]
        if not is_mkv:
            args += ["-tag:v", "hvc1"]
    elif video_operation == "copy_hdr":
        args += ["-c:v", "copy"]
        if not is_mkv:
            args += ["-tag:v", "hvc1"]
    elif video_operation == "dv_strip":
        args += ["-c:v", "copy", "-bsf:v", dv_bsf]
        if not is_mkv:
            args += ["-tag:v", "hvc1"]
    elif is_hw:
        enc_args, enc_meta = _hardware_encoder_args(
            encoder_key,
            opts.quality,
            multipass=bool(opts.multipass),
            qsv_extbrc=qsv_extbrc,
            target_bps=effective_target_bps,
            custom_cq=custom_cq,
        )
        video_codec = enc_meta["codec"]
        preset = enc_meta["preset"]
        crf = enc_meta["crf"]
        quality_control = enc_meta["quality_control"]
        if video_operation == "dv_reencode":
            # Direct p010 / p010le output + fast lossy scaler/dither avoids Vulkan stalls at 4K;
            # lossless mode uses exact yuv420p10le + ordered_fixed for bit-exact SHA-256 verification.
            dv_resizing = bool(w != p["width"] or h != p["height"])
            if is_vulkan_enc:
                vf = dv_filter_chain(w, h, pix_fmt="p010", fast_lossy=True, resizing=dv_resizing)
            else:
                vf = (dv_filter_chain(w, h, pix_fmt="yuv420p10le", fast_lossy=False) + ",format=p010le"
                      if lossless_video else dv_filter_chain(w, h, pix_fmt="p010le", fast_lossy=True, resizing=dv_resizing))
        else:
            vf = _sdr_filters(opts, p, w, h, gpu=use_gpu_filter, fast=use_fast_hw_filter,
                              hwdec=use_vulkan_hwdec, vulkan=is_vulkan_enc, hardware=True,
                              adaptive_gpu=adaptive_gpu)
        args += [
            "-vf", vf,
            *enc_args,
            "-g", str(max(1, round(p["fps"] * 4))), "-fps_mode", "passthrough", "-enc_time_base", "filter",
            "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc", "-color_range", "tv",
        ]
        if not is_mkv:
            args += ["-tag:v", "hvc1"]
        video_bsfs = []
        if video_operation == "dv_reencode" and tools and tools.get("dovi_rpu"):
            video_bsfs.append("dovi_rpu=strip=1")
        if is_vulkan_enc:
            video_bsfs.append(VULKAN_HDR10_METADATA_BSF)
        if video_bsfs:
            args += ["-bsf:v", ",".join(video_bsfs)]
    else:
        preset, default_crf = {"fast": ("ultrafast", 24), "standard": ("fast", 21),
                               "fine": ("medium", 18), "source-size": ("medium", None), "lossless": ("fast", None)}[opts.quality]
        crf = None if (lossless_video or effective_target_bps) else (custom_cq if custom_cq is not None else default_crf)
        video_codec = "libx265"
        quality_control = "x265 lossless=1" if lossless_video else (f"CRF {crf}" if crf is not None else "")
        if video_operation == "dv_reencode":
            vf = dv_filter_chain(w, h, pix_fmt="yuv420p10le")
        else:
            vf = _sdr_filters(opts, p, w, h)
        params = ("colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:range=limited:"
                  "hdr10=1:hdr10-opt=0:repeat-headers=1:"
                  f"master-display={mastering_str}:"
                  f"max-cll={content_light_str}:pools={codec_threads}:frame-threads=3:log-level=warning")
        if lossless_video:
            params += ":lossless=1"
        args += ["-vf", vf, "-c:v", "libx265", "-preset", preset]
        if crf is not None:
            args += ["-crf", str(crf)]
        elif effective_target_bps:
            args += ["-b:v", str(effective_target_bps), "-maxrate:v", str(2 * effective_target_bps),
                     "-bufsize:v", str(2 * effective_target_bps)]
            quality_control = f"ABR {effective_target_bps} bit/s"
        args += [
            "-profile:v", "main10", "-pix_fmt", "yuv420p10le", "-x265-params", params,
            "-g", str(max(1, round(p["fps"] * 4))), "-fps_mode", "passthrough", "-enc_time_base", "filter",
            "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc", "-color_range", "tv",
        ]
        if not is_mkv:
            args += ["-tag:v", "hvc1"]
        if video_operation == "dv_reencode" and tools and tools.get("dovi_rpu"):
            args += ["-bsf:v", "dovi_rpu=strip=1"]

    audio_tracks = []
    if opts.audio_effect == "surround" and active_audio:
        args += ["-af", SURROUND_FILTER, "-c:a", "aac", "-b:a", "320k", "-ar", "48000", "-ac", "2"]
        audio_summary = "aac"
        audio_tracks = [dict(index=0, stream_index=active_audio[0]["index"], mode="aac", channels=2,
                             source_codec=active_audio[0].get("codec_name"))]
    elif not active_audio:
        args += ["-an"]
        audio_summary = "none"
    else:
        copy_flags = [_audio_stream_copyable(s, container) for s in active_audio]
        for idx, (s, can_copy) in enumerate(zip(active_audio, copy_flags)):
            ch = _finite_number(s.get("channels"))
            ch_out = int(round(ch)) if ch is not None and ch > 0 else None
            if can_copy:
                audio_tracks.append(dict(index=idx, stream_index=s["index"], mode="copy", channels=ch_out,
                                         source_codec=s.get("codec_name")))
            else:
                out_ch = min(8, ch_out) if ch_out is not None else None
                audio_tracks.append(dict(index=idx, stream_index=s["index"], mode="aac", channels=out_ch,
                                         source_codec=s.get("codec_name")))
        if all(copy_flags):
            args += ["-c:a", "copy"]
            audio_summary = "copy"
        else:
            for idx, (s, can_copy) in enumerate(zip(active_audio, copy_flags)):
                if can_copy:
                    args += [f"-c:a:{idx}", "copy"]
                else:
                    ch = _finite_number(s.get("channels"))
                    args += [
                        f"-c:a:{idx}", "aac",
                        f"-b:a:{idx}", _aac_bitrate_for_channels(ch),
                        f"-ar:a:{idx}", "48000",
                    ]
                    if ch is not None and ch > 8:
                        args += [f"-ac:a:{idx}", "8"]
            audio_summary = "copy+aac" if any(copy_flags) else "aac"

    sub_summary = _append_subtitle_args(args, selected_subs, is_mkv, copy_attachments,
                                        audio_tracks, opts.start, clip_length)

    if not is_mkv:
        args += ["-movflags", "+faststart+write_colr"]
    args += ["-progress", "pipe:1", "-nostats", str(destination)]
    end = min(p["duration"], opts.start + (opts.duration or float("inf")))
    expected_duration = max(0.0, end - max(opts.start, _video_offset(info, video_stream(info))))
    return args, dict(source=p, width=w, height=h, preset=preset, crf=crf,
                      size_budget=size_budget,
                      custom_cq=custom_cq,
                      target_bitrate_mbps=(round(custom_bps / 1_000_000.0, 2) if custom_bps else None),
                      curve_params=curve_params,
                      background_mode=bool(opts.background_mode),
                      container=container,
                      lossless_video=lossless_video,
                      encoder_requested="copy" if stream_copy else opts.encoder,
                      encoder=encoder_key,
                      video_codec=video_codec,
                      encoder_label=encoder_label,
                      hardware_accelerated=is_hw,
                      gpu_filter=use_gpu_filter,
                      adaptive_gpu=adaptive_gpu,
                      fast_hw_filter=use_fast_hw_filter,
                      vulkan_hwdec=use_vulkan_hwdec,
                      vulkan_zero_copy=bool(is_vulkan_enc and use_vulkan_hwdec),
                      multipass=bool(opts.multipass and encoder_key == "nvenc" and not lossless_video and not stream_copy),
                      qsv_extbrc=bool(encoder_key == "qsv" and qsv_extbrc and opts.quality != "fast"),
                      encoder_note=encoder_note,
                      quality_control=quality_control,
                      audio=audio_summary,
                      audio_tracks=audio_tracks,
                      audio_effect=opts.audio_effect,
                      audio_filter=SURROUND_FILTER if opts.audio_effect == "surround" and active_audio else None,
                      subtitles=sub_summary,
                      selected_audio_indices=[s["index"] for s in active_audio],
                      selected_subtitle_indices=[s["index"] for s in selected_subs],
                      skipped_subtitle_indices=[s["index"] for s in skipped_subs],
                      video_operation=video_operation,
                      hdr_style=opts.hdr_style if video_operation == "sdr_to_hdr" else None,
                      dolby_vision=dv,
                      dv_bsf=dv_bsf,
                      mastering_display=mastering_str,
                      content_light=content_light_str,
                      nominal_peak_nits=peak_nits,
                      exact_hdr_clip=exact_hdr_clip,
                      timed_mkv=timed_mkv,
                      require_limited_range=(p.get("range") == "limited") if stream_copy else True,
                      require_matrix_metadata=(p.get("matrix") == "bt2020nc") if video_operation == "dv_strip" else True,
                      require_mastering_metadata=require_mastering,
                      require_content_light_metadata=require_light,
                      expect_audio=bool(active_audio),
                      expected_audio_count=len(active_audio),
                      expected_subtitle_count=len(selected_subs),
                      expected_video_duration=expected_duration if math.isfinite(expected_duration) else None)


def _video_packet_span(path: Path, video: dict, fps: float) -> float:
    """Measure presentation span without decoding or keeping a full packet list."""
    command = [find_tool("ffprobe"), "-v", "error", "-select_streams", str(video["index"]),
               "-show_entries", "packet=pts_time,duration_time", "-of", "compact=p=0", str(path)]
    first = math.inf
    end = -math.inf
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW) as proc:
        for line in proc.stdout:
            fields = dict(field.split("=", 1) for field in line.strip().split("|") if "=" in field)
            pts = _finite_number(fields.get("pts_time"))
            if pts is not None:
                first = min(first, pts)
                end = max(end, pts + (_known_duration(fields.get("duration_time")) or 1.0 / fps))
        if proc.wait() != 0:
            raise ConversionError("无法读取输出视频轨的时间戳。")
    return max(0.0, end - first)


def validate_export(path: Path, expected: dict) -> dict:
    checks, data, v, side = _hdr_probe_checks(path)
    if expected.get("container") == "mkv" or path.suffix.lower() == ".mkv":
        checks.pop("hvc1_tag", None)
    checks["dimensions"] = (v.get("width"), v.get("height")) == (expected["width"], expected["height"])
    optional_metadata = {}
    if expected.get("video_operation") in ("dv_strip", "copy_hdr"):
        if not expected.get("require_limited_range", True):
            optional_metadata["limited_range"] = checks.pop("limited_range")
            if expected["source"]["range"] == "full":
                checks["full_range"] = v.get("color_range") == "pc"
        if not expected.get("require_matrix_metadata", True):
            optional_metadata["matrix"] = checks.pop("matrix")
        if not expected.get("require_mastering_metadata", True):
            optional_metadata["mastering_metadata"] = checks.pop("mastering_metadata")
        if not expected.get("require_content_light_metadata", True):
            optional_metadata["content_light_metadata"] = checks.pop("content_light_metadata")
    target_duration = expected.get("expected_video_duration")
    actual_duration = None
    if target_duration or expected.get("require_nonzero_duration") or expected.get("timed_mkv"):
        fps = expected["source"]["fps"]
        actual_duration = _video_span(v)
        if expected.get("timed_mkv") or not actual_duration:
            actual_duration = _video_packet_span(path, v, fps)
        checks["duration"] = actual_duration > 0
        if target_duration:
            checks["duration"] &= abs(actual_duration - target_duration) < max(.15, 3 / fps)
    audio = _audio_streams(data)
    subtitles = _subtitle_streams(data)
    audio_count = expected.get("expected_audio_count")
    subtitle_count = expected.get("expected_subtitle_count")
    # A user-stopped fragment can precede the first packet of a selected
    # delayed track. Enforce exact counts for completed jobs and previews.
    partial = expected.get("require_nonzero_duration", False)
    if not partial:
        if audio_count is not None:
            checks["audio_count"] = len(audio) == audio_count
        if expected.get("expect_audio"):
            checks["audio_present"] = bool(audio)
        if subtitle_count is not None:
            checks["subtitle_count"] = len(subtitles) == subtitle_count
    if expected.get("audio_effect") == "surround" and audio:
        a = audio[0]
        checks["stereo_aac_48k"] = a.get("codec_name") == "aac" and a.get("channels") == 2 and a.get("sample_rate") == "48000"
    if not all(checks.values()):
        failures = [k for k, ok in checks.items() if not ok]
        if "duration" in failures and target_duration:
            failures[failures.index("duration")] = f"视频轨时长（预期 {target_duration:.3f} 秒，实际 {actual_duration:.3f} 秒）"
        if "audio_count" in failures:
            failures[failures.index("audio_count")] = f"音轨数量（预期 {audio_count} 条，实际 {len(audio)} 条）"
        if "subtitle_count" in failures:
            failures[failures.index("subtitle_count")] = f"字幕数量（预期 {subtitle_count} 条，实际 {len(subtitles)} 条）"
        raise ConversionError("输出验证未通过：" + "、".join(failures))
    result = dict(checks=checks, stream=v, first_frame_side_data=side, format=data.get("format", {}))
    if actual_duration is not None:
        result["video_duration_seconds"] = actual_duration
    if optional_metadata:
        result["optional_metadata"] = optional_metadata
    return result


def _decoded_frame_hashes(command: list[str], cache: Path, cancel: threading.Event,
                         label: str, keep_partial: threading.Event | None = None,
                         pause: threading.Event | None = None) -> list[tuple[int, str]]:
    """Hash raw 10-bit frames without storing a large uncompressed video."""
    if cancel.is_set():
        raise Cancelled("无损校验已取消，原片保留。")
    if keep_partial is not None and keep_partial.is_set():
        raise _SkipLosslessVerify()
    process = None
    is_paused = False
    records = []
    log_path = cache / f"verify-{label}.log"
    try:
        with log_path.open("wb") as log:
            process = subprocess.Popen(command, cwd=cache, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=log, text=True,
                                       encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW)
            def watch_control():
                nonlocal is_paused
                while process.poll() is None:
                    if cancel.is_set() or (keep_partial is not None and keep_partial.is_set()):
                        if is_paused:
                            resume_process(process.pid)
                            is_paused = False
                        try:
                            process.terminate()
                        except OSError:
                            pass
                        return
                    if pause is not None:
                        if pause.is_set() and not is_paused:
                            if suspend_process(process.pid):
                                is_paused = True
                        elif not pause.is_set() and is_paused:
                            resume_process(process.pid)
                            is_paused = False
                    time.sleep(.1)
            watcher = threading.Thread(target=watch_control, daemon=True)
            watcher.start()
            for line in process.stdout:
                if line.startswith("#") or not line.strip():
                    continue
                fields = [s.strip() for s in line.split(",")]
                if len(fields) != 6 or len(fields[-1]) != 64:
                    raise ConversionError("无损校验收到无法识别的逐帧摘要。")
                records.append((int(fields[-2]), fields[-1]))
            code = process.wait()
            watcher.join(timeout=1)
        if cancel.is_set():
            raise Cancelled("无损校验已取消，原片保留。")
        if keep_partial is not None and keep_partial.is_set():
            raise _SkipLosslessVerify()
        if code:
            raise ConversionError("无法完成无损校验：\n" + log_path.read_text(encoding="utf-8", errors="replace")[-4000:])
        if not records:
            raise ConversionError("无损校验没有读到视频画面。")
        return records
    finally:
        if process and process.poll() is None:
            if is_paused:
                resume_process(process.pid)
                is_paused = False
            process.terminate()
            process.wait(timeout=15)
        if process and process.stdout:
            process.stdout.close()


def verify_lossless(opts: Options, plan: dict, encoded: Path, cache: Path,
                    cancel: threading.Event, callback: Callable[[dict], None],
                    keep_partial: threading.Event | None = None,
                    pause: threading.Event | None = None) -> dict:
    """Compare EVERY decoded frame with the intended encoder input, not SDR."""
    threads = str(min(8, os.cpu_count() or 4))
    reference = [find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error",
                 "-threads", threads, "-filter_threads", threads]
    if opts.start:
        reference += ["-ss", str(opts.start)]
    reference += ["-i", opts.source]
    if opts.duration is not None:
        reference += ["-t", str(_clip_length(opts, plan["source"]["duration"]))]
    if plan.get("exact_hdr_clip"):
        ref_filter = "null"
    elif plan.get("video_operation") == "dv_reencode":
        ref_filter = dv_filter_chain(plan["width"], plan["height"], pix_fmt="yuv420p10le")
    else:
        ref_filter = _sdr_filters(opts, plan["source"], plan["width"], plan["height"])
    reference += ["-map", f"0:{plan['source']['stream_index']}", "-an", "-sn", "-dn", "-vf", ref_filter]
    suffix = ["-c:v", "rawvideo", "-threads:v", "1", "-pix_fmt", "yuv420p10le",
              "-fps_mode", "passthrough", "-f", "framehash", "-hash", "sha256", "pipe:1"]
    reference += suffix
    decoded = [find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-threads", threads,
               "-i", str(encoded), "-map", "0:v:0", "-an", "-sn", "-dn"] + suffix
    callback(dict(stage="verifying", percent=99.1, message="正在逐帧校验无损：计算 HDR 编码前的参考画面（可点击“停止并保留”跳过校验）…"))
    before = _decoded_frame_hashes(reference, cache, cancel, "reference", keep_partial=keep_partial, pause=pause)
    callback(dict(stage="verifying", percent=99.5, message="正在逐帧校验无损：核对解码后的每一帧（可点击“停止并保留”跳过校验）…"))
    after = _decoded_frame_hashes(decoded, cache, cancel, "decoded", keep_partial=keep_partial, pause=pause)
    if len(before) != len(after):
        raise ConversionError(f"无损校验未通过：参考画面 {len(before)} 帧，导出文件 {len(after)} 帧。")
    for index, (original, reconstructed) in enumerate(zip(before, after), 1):
        if original != reconstructed:
            raise ConversionError(f"无损校验未通过：第 {index} 帧与编码前不一致，未发布输出文件。")
    digest = hashlib.sha256("\n".join(f"{size}:{value}" for size, value in before).encode("ascii")).hexdigest()
    return dict(all_frames_equal=True, frames_compared=len(before), pixel_format="yuv420p10le",
                method="SHA-256 per raw decoded frame; byte count and digest both compared",
                combined_frame_digest=digest,
                scope="Exact match to the 10-bit 4:2:0 HDR filter output before encoding. This does not assert a reversible SDR-to-HDR transform or lossless audio.")


def publish_without_overwrite(temp: Path, final: Path):
    try:
        os.link(temp, final)
    except FileExistsError:
        raise ConversionError("输出路径已被其他文件占用，未覆盖任何文件。")
    except OSError:
        created = False
        try:
            with final.open("xb") as target, temp.open("rb") as source:
                created = True
                shutil.copyfileobj(source, target, 4 * 1024 * 1024)
        except FileExistsError:
            raise ConversionError("输出路径已存在，未覆盖任何文件。")
        except BaseException:
            if created:
                final.unlink(missing_ok=True)
            raise
    temp.unlink()


def _next_partial_path(output: Path) -> Path:
    base = output.stem if output.stem.endswith("_已转片段") else output.stem + "_已转片段"
    candidate = output.with_name(base + output.suffix)
    count = 2
    while candidate.exists():
        candidate = output.with_name(f"{base}_{count}{output.suffix}")
        count += 1
    return candidate


def _save_conversion_report(output: Path, result: dict) -> None:
    """Reserve a distinct report for each export, including same-stem MP4/MKV pairs."""
    report = output.with_suffix(".hdr.json")
    number = 1
    while True:
        try:
            handle = report.open("x", encoding="utf-8")
        except FileExistsError:
            number += 1
            report = output.with_name(f"{output.stem}_{number}.hdr.json")
            continue
        except OSError as exc:
            result["report_path"] = None
            result["report_warning"] = f"视频已保存，无法创建转换报告：{exc}"
            return
        try:
            with handle:
                result["report_path"] = str(report)
                json.dump(result, handle, ensure_ascii=False, indent=2)
        except (OSError, ValueError, TypeError) as exc:
            result["report_path"] = None
            result["report_warning"] = f"视频已保存，转换报告写入失败：{exc}"
            try:
                report.unlink(missing_ok=True)
            except OSError:
                pass
        return


def _light_level_description(content_light: str) -> str:
    peak, average = content_light.split(",")
    if average == "0":
        return f"MaxCLL {peak} nits (nominal target), MaxFALL 0 (unknown, no frame-average measurement)"
    return f"MaxCLL {peak} nits, MaxFALL {average} nits (conservative ceiling, no frame-average measurement)"


def _curve_algorithm_description(params: dict) -> str:
    if not params["customized"] and params["style"] == "balanced":
        return BALANCED_ALGORITHM_ID
    if not params["customized"] and params["style"] == "natural":
        return NATURAL_ALGORITHM_ID
    return (f"Colorimetric {params['style']} SDR-to-PQ expansion "
            f"(Gamma {params['gamma']:.2f}, {params['base_nits']:g} nits base, "
            f"{params['peak_nits']:g} nits peak)")


def _check_rtx_video(path: Path) -> None:
    """Inspect the engine output before the HDR10 remux rewrites its VUI."""
    if not path.is_file() or path.stat().st_size == 0:
        raise ConversionError("NVIDIA RTX AI HDR 引擎未生成有效输出视频文件。")
    video = video_stream(probe(path))
    if video.get("codec_name") != "hevc" or video.get("pix_fmt") != "yuv420p10le":
        raise ConversionError("NVIDIA RTX AI HDR 引擎未返回 HEVC 10-bit 4:2:0 视频，请检查引擎的输出设置。")
    # Some versions leave VUI fields unspecified for the remuxer. Explicit
    # contradictions (including SDR passthrough) must never be relabelled PQ.
    expected = {"color_transfer": "smpte2084", "color_primaries": "bt2020",
                "color_space": "bt2020nc", "color_range": "tv"}
    for key, value in expected.items():
        actual = video.get(key)
        if actual not in (None, "unknown", "unspecified", value):
            raise ConversionError(
                f"NVIDIA RTX AI HDR 引擎输出与 HDR10 不符（{key}={actual}），已停止封包。请检查 TrueHDR 是否生效。"
            )


def _convert_rtx_hdr(opts: Options, source: Path, output: Path, info: dict,
                     callback: Callable[[dict], None],
                     cancel: threading.Event,
                     keep_partial: threading.Event,
                     pause: threading.Event) -> dict:
    """Execute optional external NVIDIA RTX Video HDR (TrueHDR AI) pipeline + FFmpeg HDR10 remux."""
    if opts.audio_effect not in ("original", "surround"):
        raise ConversionError("未知音效设置。")
    if opts.quality not in ("fast", "standard", "fine", "source-size", "lossless"):
        raise ConversionError("未知的画面编码档位。")
    if opts.quality == "lossless":
        raise ConversionError("NVIDIA RTX AI HDR 引擎仅支持有损编码档位，请改选“快速试转”“标准画质”“精细画质”或“接近原片大小”。")
    if opts.resolution != "original":
        raise ConversionError("NVIDIA RTX AI HDR 模式请将输出尺寸保持为“保持原尺寸”（外置 TrueHDR 引擎不启用超分缩放）。")

    rtx_info = detect_rtx_hdr_engine()
    if not rtx_info.get("available"):
        raise ConversionError(rtx_info.get("reason") or "未检测到可用的 NVIDIA RTX AI HDR 外置引擎。")

    p = source_properties(info)
    w, h = dimensions(p, "original")
    out_ext = output.suffix.lower()
    container = "mkv" if out_ext == ".mkv" else "mp4"
    is_mkv = container == "mkv"

    active_audio = _audio_for_window(opts, info, p["duration"])

    all_subs = _subtitle_streams(info)
    if opts.subtitle_streams is None:
        raw_subs = all_subs
    else:
        wanted_s = set(opts.subtitle_streams)
        raw_subs = [s for s in all_subs if s["index"] in wanted_s]
    if is_mkv:
        selected_subs = raw_subs
        skipped_subs = []
    else:
        selected_subs = [s for s in raw_subs if _subtitle_codec_mp4_supported(s.get("codec_name"))]
        skipped_subs = [s for s in raw_subs if s not in selected_subs]

    copy_attachments = bool(
        is_mkv
        and any(str(s.get("codec_name") or "").lower() in ("ass", "ssa") for s in selected_subs)
        and any(s.get("codec_type") == "attachment" for s in info.get("streams", []))
    )

    size_budget = None
    if opts.quality == "source-size":
        size_budget = _source_size_budget(opts, info, p["duration"], active_audio, selected_subs,
                                          container, copy_attachments)

    max_lum = max(400, min(1500, int(round(opts.rtx_max_luminance))))
    mid_gray = max(10, min(50, int(round(opts.rtx_middle_gray))))
    contrast = max(0, min(200, int(round(opts.rtx_contrast))))
    saturation = max(0, min(200, int(round(opts.rtx_saturation))))
    # With stream copy there may be no in-band light-level SEI. FFmpeg's MKV
    # muxer/demuxer drops container-only CLL when either field is zero.
    content_light_str = f"{max_lum},{max_lum if is_mkv else 0}"
    mastering_str = (
        f"G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L({max_lum * 10000},1)"
        if max_lum > 1000 else MASTERING_DISPLAY
    )

    timed_mkv = is_mkv and opts.duration is not None
    clip_length = _clip_length(opts, p["duration"])
    end = min(p["duration"], opts.start + (opts.duration or float("inf")))
    expected_duration = max(0.0, end - max(opts.start, _video_offset(info, video_stream(info))))
    total = expected_duration if math.isfinite(expected_duration) else 0.0

    started = time.monotonic()
    state_lock = threading.Lock()
    paused_total = 0.0
    pause_started_at: float | None = None
    is_paused = False

    def active_elapsed() -> float:
        now = time.monotonic()
        with state_lock:
            extra = max(0.0, now - pause_started_at) if pause_started_at is not None else 0.0
            return max(0.0, now - started - paused_total - extra)

    def _run_watched(cmd: list[str], cwd: Path, log_path: Path, stage_msg: str,
                     pct_start: float, pct_end: float, allow_partial_abort: bool = True):
        nonlocal is_paused, pause_started_at, paused_total
        proc = None
        last_pct = pct_start

        def _resume():
            nonlocal is_paused, pause_started_at, paused_total
            with state_lock:
                was = is_paused
            if was and proc:
                resume_process(proc.pid)
                with state_lock:
                    if pause_started_at is not None:
                        paused_total += max(0.0, time.monotonic() - pause_started_at)
                        pause_started_at = None
                    is_paused = False
                return True
            return False

        try:
            proc = subprocess.Popen(
                cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )

            def watch():
                nonlocal is_paused, pause_started_at
                while proc.poll() is None:
                    if cancel.is_set() or (allow_partial_abort and keep_partial.is_set()):
                        _resume()
                        if proc.poll() is None:
                            try:
                                proc.terminate()
                            except OSError:
                                pass
                        return
                    if pause.is_set():
                        with state_lock:
                            already = is_paused
                        if not already and suspend_process(proc.pid):
                            with state_lock:
                                is_paused = True
                                pause_started_at = time.monotonic()
                            callback(dict(stage="paused", percent=last_pct,
                                          elapsed=round(active_elapsed(), 2),
                                          message="已暂停转换，点击“继续”可恢复编码。"))
                    else:
                        if _resume():
                            callback(dict(stage="resumed", percent=last_pct,
                                          elapsed=round(active_elapsed(), 2),
                                          message=stage_msg))
                    time.sleep(.08)

            watcher = threading.Thread(target=watch, daemon=True)
            watcher.start()
            captured = []
            for raw_line in proc.stdout:
                captured.append(raw_line)
                m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", raw_line)
                if m_pct:
                    frac = max(0.0, min(1.0, float(m_pct.group(1)) / 100.0))
                    last_pct = max(last_pct, pct_start + (pct_end - pct_start) * frac)
                    callback(dict(stage="encoding", percent=round(last_pct, 1),
                                  elapsed=round(active_elapsed(), 2),
                                  message=stage_msg))
                elif total > 0 and p["fps"] > 0:
                    m_fr = re.search(r"\bframe\s*[:=]\s*(\d+)", raw_line, re.I)
                    if m_fr:
                        frac = max(0.0, min(1.0, int(m_fr.group(1)) / max(1.0, total * p["fps"])))
                        last_pct = max(last_pct, pct_start + (pct_end - pct_start) * frac)
                        callback(dict(stage="encoding", percent=round(last_pct, 1),
                                      elapsed=round(active_elapsed(), 2),
                                      message=stage_msg))
            code = proc.wait()
            watcher.join(timeout=1)
            with state_lock:
                if pause_started_at is not None:
                    paused_total += max(0.0, time.monotonic() - pause_started_at)
                    pause_started_at = None
                is_paused = False
            log_text = "".join(captured)
            log_path.write_text(log_text, encoding="utf-8", errors="replace")
            if cancel.is_set():
                raise Cancelled("转换已取消，原片保留。")
            if allow_partial_abort and keep_partial.is_set():
                raise Cancelled("NVIDIA RTX AI 外置引擎不支持中途保留片段，已停止转换，原片保留。")
            if code:
                raise ConversionError("NVIDIA RTX AI HDR 处理失败：\n" + log_text[-4000:])
        finally:
            if proc and proc.poll() is None:
                _resume()
                proc.terminate()
                proc.wait(timeout=15)
            if proc and proc.stdout:
                proc.stdout.close()

    rtx_custom_cq, rtx_custom_bps = _resolve_rate_control_overrides(opts)
    rtx_effective_bps = size_budget["video_bps"] if size_budget else rtx_custom_bps
    rtx_params = dict(
        max_luminance=max_lum,
        middle_gray=mid_gray,
        contrast=contrast,
        saturation=saturation,
    )
    rtx_preset = {"fast": "p2", "standard": "p4", "fine": "p6", "source-size": "p6"}.get(opts.quality, "p4")
    if rtx_effective_bps:
        qc_desc = f"RTX TrueHDR NVENC VBR {rtx_effective_bps} bit/s"
    else:
        default_rtx_qp = {"fast": 28, "standard": 25, "fine": 22}.get(opts.quality, 25)
        rtx_qp = rtx_custom_cq if rtx_custom_cq is not None else default_rtx_qp
        qc_desc = f"RTX TrueHDR NVENC ConstQP {rtx_qp}"

    temporary = output.with_name(f".{output.stem}.{uuid.uuid4().hex[:10]}.part{out_ext}")
    with tempfile.TemporaryDirectory(prefix="sdr2hdr-rtx-") as cache:
        cache_path = Path(cache)
        rtx_input = source
        if opts.start > 0 or clip_length is not None:
            rtx_input = cache_path / "rtx_clip_in.mp4"
            trim_cmd = [find_tool("ffmpeg"), "-hide_banner", "-loglevel", "warning", "-y"]
            if opts.start:
                trim_cmd += ["-ss", str(opts.start)]
            trim_cmd += ["-i", str(source)]
            if clip_length is not None:
                trim_cmd += ["-t", str(clip_length)]
            trim_cmd += [
                "-map", f"0:{p['stream_index']}", "-an", "-sn", "-dn",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12",
                "-pix_fmt", "yuv420p", "-fps_mode", "passthrough",
                str(rtx_input),
            ]
            callback(dict(stage="encoding", percent=1, elapsed=round(active_elapsed(), 2),
                          message="正在截取试转片段送入 NVIDIA RTX AI HDR 引擎…"))
            _run_watched(trim_cmd, cache_path, cache_path / "trim.log",
                         "正在截取试转片段送入 NVIDIA RTX AI HDR 引擎…", 1.0, 8.0)

        rtx_raw_out = cache_path / "rtx_truehdr_video.mp4"
        rtx_cmd = build_rtx_hdr_command(
            opts, rtx_info["exe_path"], str(rtx_input), str(rtx_raw_out),
            target_bps=rtx_effective_bps,
            custom_cq=rtx_custom_cq,
        )
        rtx_stage_msg = f"正在使用 NVIDIA RTX AI HDR（TrueHDR · {max_lum} nit）推理并编码…"
        plan = dict(
            source=p, width=w, height=h, preset=rtx_preset, crf=None,
            size_budget=size_budget,
            curve_params=None,
            rtx_params=rtx_params,
            background_mode=bool(opts.background_mode),
            container=container,
            lossless_video=False,
            encoder_requested="rtx_hdr",
            encoder="rtx_hdr",
            video_codec="hevc_nvenc (RTXVideoProcessor)",
            encoder_label="NVIDIA RTX AI HDR (TrueHDR)",
            hardware_accelerated=True,
            gpu_filter=True,
            fast_hw_filter=False,
            vulkan_hwdec=False,
            vulkan_zero_copy=False,
            multipass=False,
            qsv_extbrc=False,
            encoder_note=f"已启用外置 NVIDIA RTX AI HDR 引擎（峰值 {max_lum} nit / 中灰 {mid_gray} / 对比度 {contrast} / 饱和度 {saturation}）",
            quality_control=qc_desc,
            audio="pending",
            audio_tracks=[],
            audio_effect=opts.audio_effect,
            audio_filter=SURROUND_FILTER if opts.audio_effect == "surround" and active_audio else None,
            subtitles="none",
            selected_audio_indices=[s["index"] for s in active_audio],
            selected_subtitle_indices=[s["index"] for s in selected_subs],
            skipped_subtitle_indices=[s["index"] for s in skipped_subs],
            video_operation="sdr_to_hdr",
            hdr_style="rtx_hdr",
            dolby_vision=None,
            dv_bsf=None,
            mastering_display=mastering_str,
            content_light=content_light_str,
            nominal_peak_nits=max_lum,
            timed_mkv=timed_mkv,
            require_limited_range=True,
            require_matrix_metadata=True,
            require_mastering_metadata=True,
            require_content_light_metadata=True,
            expect_audio=bool(active_audio),
            expected_audio_count=len(active_audio),
            expected_subtitle_count=len(selected_subs),
            expected_video_duration=expected_duration if math.isfinite(expected_duration) else None,
        )
        callback(dict(stage="encoding", percent=8 if rtx_input != source else 0, plan=plan, message=rtx_stage_msg))
        _run_watched(rtx_cmd, Path(rtx_info["exe_path"]).parent, cache_path / "rtx.log",
                     rtx_stage_msg, 8.0 if rtx_input != source else 2.0, 90.0)
        _check_rtx_video(rtx_raw_out)

        remux_cmd = [
            find_tool("ffmpeg"), "-hide_banner", "-loglevel", "warning", "-n",
            "-mastering_display:0", mastering_str,
            "-content_light:0", content_light_str,
            "-i", str(rtx_raw_out),
        ]
        if opts.start:
            remux_cmd += ["-ss", str(opts.start)]
        remux_cmd += ["-i", str(source)]
        if clip_length is not None:
            remux_cmd += ["-t", str(clip_length)]
        remux_cmd += ["-map", "0:v:0"]
        for s in active_audio:
            remux_cmd += ["-map", f"1:{s['index']}"]
        for s in selected_subs:
            remux_cmd += ["-map", f"1:{s['index']}"]
        if copy_attachments:
            remux_cmd += ["-map", "1:t?"]
        remux_cmd += ["-map_metadata", "-1", "-map_chapters", "-1"]
        for out_i, s in enumerate(active_audio):
            remux_cmd += [f"-map_metadata:s:a:{out_i}", f"1:s:{s['index']}"]
        for out_i, s in enumerate(selected_subs):
            remux_cmd += [f"-map_metadata:s:s:{out_i}", f"1:s:{s['index']}"]
        remux_cmd += [
            "-c:v", "copy", "-bsf:v", VULKAN_HDR10_METADATA_BSF,
            "-color_primaries", "bt2020", "-color_trc", "smpte2084",
            "-colorspace", "bt2020nc", "-color_range", "tv",
        ]
        if not is_mkv:
            remux_cmd += ["-tag:v", "hvc1"]

        audio_tracks = []
        if opts.audio_effect == "surround" and active_audio:
            remux_cmd += ["-af", SURROUND_FILTER, "-c:a", "aac", "-b:a", "320k", "-ar", "48000", "-ac", "2"]
            audio_summary = "aac"
            audio_tracks = [dict(index=0, stream_index=active_audio[0]["index"], mode="aac", channels=2,
                                 source_codec=active_audio[0].get("codec_name"))]
        elif not active_audio:
            remux_cmd += ["-an"]
            audio_summary = "none"
        else:
            copy_flags = [_audio_stream_copyable(s, container) for s in active_audio]
            for idx, (s, can_copy) in enumerate(zip(active_audio, copy_flags)):
                ch = _finite_number(s.get("channels"))
                ch_out = int(round(ch)) if ch is not None and ch > 0 else None
                if can_copy:
                    audio_tracks.append(dict(index=idx, stream_index=s["index"], mode="copy", channels=ch_out,
                                             source_codec=s.get("codec_name")))
                else:
                    out_ch = min(8, ch_out) if ch_out is not None else None
                    audio_tracks.append(dict(index=idx, stream_index=s["index"], mode="aac", channels=out_ch,
                                             source_codec=s.get("codec_name")))
            if all(copy_flags):
                remux_cmd += ["-c:a", "copy"]
                audio_summary = "copy"
            else:
                for idx, (s, can_copy) in enumerate(zip(active_audio, copy_flags)):
                    if can_copy:
                        remux_cmd += [f"-c:a:{idx}", "copy"]
                    else:
                        ch = _finite_number(s.get("channels"))
                        remux_cmd += [
                            f"-c:a:{idx}", "aac",
                            f"-b:a:{idx}", _aac_bitrate_for_channels(ch),
                            f"-ar:a:{idx}", "48000",
                        ]
                        if ch is not None and ch > 8:
                            remux_cmd += [f"-ac:a:{idx}", "8"]
                audio_summary = "copy+aac" if any(copy_flags) else "aac"

        sub_summary = _append_subtitle_args(remux_cmd, selected_subs, is_mkv, copy_attachments,
                                            audio_tracks, opts.start, clip_length)

        if not is_mkv:
            remux_cmd += ["-movflags", "+faststart+write_colr"]
        remux_cmd += [str(temporary)]

        plan["audio"] = audio_summary
        plan["audio_tracks"] = audio_tracks
        plan["subtitles"] = sub_summary

        try:
            remux_msg = "正在封包 HDR10 静态元数据、音轨与字幕…"
            callback(dict(stage="encoding", percent=92, elapsed=round(active_elapsed(), 2), message=remux_msg))
            _run_watched(remux_cmd, cache_path, cache_path / "remux.log", remux_msg, 92.0, 98.0, allow_partial_abort=False)
            callback(dict(stage="verifying", percent=99, elapsed=round(active_elapsed(), 2),
                          message="正在检查 HDR、色深和编码标记…"))
            validation = validate_export(temporary, plan)
            if cancel.is_set():
                raise Cancelled("转换已取消，原片保留。")
            # An in-band TrueHDR SEI can take precedence over container metadata.
            light_desc = _light_level_description(content_light_str)
            for side in validation["first_frame_side_data"]:
                if side.get("side_data_type") == "Content light level metadata":
                    signalled = f"{side['max_content']},{side['max_average']}"
                    if signalled != content_light_str:
                        light_desc = f"MaxCLL/MaxFALL {signalled.replace(',', '/')} nits signalled by the external engine"
                    break
            publish_without_overwrite(temporary, output)
            validation["format"]["filename"] = str(output)
            result = dict(
                tool_version=VERSION,
                algorithm=RTX_HDR_ALGORITHM_ID,
                source=str(source),
                output=str(output),
                options=dataclasses.asdict(opts),
                plan=plan,
                validation=validation,
                elapsed_seconds=round(active_elapsed(), 2),
                partial=False,
                stopped_early=False,
                skipped_lossless_verify=False,
                encoder="rtx_hdr",
                video_codec=plan["video_codec"],
                hardware_accelerated=True,
                gpu_filter=True,
                vulkan_hwdec=False,
                multipass=False,
                hdr_style="rtx_hdr",
                dolby_vision=None,
                method=f"External NVIDIA RTX Video HDR (TrueHDR AI Tensor Cores: peak {max_lum} nits, middle gray {mid_gray}, contrast {contrast}, saturation {saturation}) + FFmpeg HDR10 remux",
                video_encoding=f"RTXVideoProcessor NVENC ({qc_desc})",
                audio_effect_description=(
                    "Stereo spatial enhancement through channel widening, short cross delay and peak limiting. AAC audio is re-encoded."
                    if opts.audio_effect == "surround" else
                    "All original audio streams retained losslessly via stream copy when supported by the target container, with channel-preserving AAC fallback."
                ),
                nominal_mastering_target=f"BT.2020 / D65 / {max(1000, max_lum)} nits mastering container, RTX TrueHDR target {max_lum} nits",
                declared_light_bounds=light_desc,
                fidelity_limit="AI inverse tone mapping is performed by NVIDIA's external RTX Video HDR (TrueHDR) Tensor Core engine. Output reflects NVIDIA's proprietary neural model and user-configured TrueHDR parameters.",
            )
            if plan.get("size_budget"):
                actual = output.stat().st_size
                target = plan["size_budget"]["target_bytes"]
                result["size_result"] = dict(actual_bytes=actual, target_bytes=target, ratio=actual / target)
            _save_conversion_report(output, result)
            callback(dict(stage="done", percent=100, partial=False, skipped_lossless_verify=False,
                          elapsed=result["elapsed_seconds"],
                          message="NVIDIA RTX AI HDR 视频已导出并通过文件检查。",
                          result=result))
            return result
        finally:
            if temporary.exists():
                temporary.unlink()


def convert(opts: Options, callback: Callable[[dict], None] | None = None,
            cancel: threading.Event | None = None,
            keep_partial: threading.Event | None = None,
            pause: threading.Event | None = None) -> dict:
    callback = callback or (lambda _: None)
    cancel = cancel or threading.Event()
    keep_partial = keep_partial or threading.Event()
    pause = pause or threading.Event()
    source = Path(opts.source).expanduser().resolve()
    output = Path(opts.output).expanduser().resolve()
    if not source.is_file():
        raise ConversionError("找不到输入视频。")
    if output == source or output.exists():
        raise ConversionError("输出文件已存在或与原片相同，请换一个文件名。原片不会被覆盖。")
    out_ext = output.suffix.lower()
    if out_ext not in SUPPORTED_OUTPUT_CONTAINERS:
        raise ConversionError("输出文件请使用 .mp4 或 .mkv 后缀。")
    if (not math.isfinite(opts.start) or opts.start < 0
            or opts.duration is not None and (not math.isfinite(opts.duration) or opts.duration <= 0)):
        raise ConversionError("试转起点和时长设置无效。")
    opts = dataclasses.replace(opts, source=str(source), output=str(output))
    info = probe(source)
    output.parent.mkdir(parents=True, exist_ok=True)
    dv_info = None if opts.copy_hdr_video else detect_dolby_vision(info, source)
    if not opts.copy_hdr_video and dv_info is None and opts.hdr_style == "rtx_hdr":
        if opts.denoise or opts.deband or opts.compare_preview:
            raise ConversionError("降噪、去色带和左右对比仅适用于内置 SDR 风格。")
        return _convert_rtx_hdr(opts, source, output, info, callback, cancel, keep_partial, pause)

    process = None
    temporary = output.with_name(f".{output.stem}.{uuid.uuid4().hex[:10]}.part{out_ext}")
    started = time.monotonic()
    state_lock = threading.Lock()
    paused_total = 0.0
    pause_started_at: float | None = None
    is_paused = False

    def active_elapsed() -> float:
        now = time.monotonic()
        with state_lock:
            extra = max(0.0, now - pause_started_at) if pause_started_at is not None else 0.0
            return max(0.0, now - started - paused_total - extra)

    tail = ""
    with tempfile.TemporaryDirectory(prefix="sdr2hdr-") as cache:
        cache_path = Path(cache)
        log_path = cache_path / "ffmpeg.log"
        command, plan = build_command(opts, info, temporary, dv_info=dv_info)
        if plan["video_operation"] == "sdr_to_hdr":
            style_key = plan.get("hdr_style")
            curve_params = plan.get("curve_params")
            if plan["adaptive_gpu"]:
                write_colorimetric_shader(cache_path / STYLE_SHADER_NAMES["adaptive"], "adaptive",
                                          plan["source"]["primaries"], curve_params, plan["source"]["matrix"])
            elif style_key == "adaptive":
                for branch in adaptive.BRANCHES:
                    if plan["gpu_filter"]:
                        write_colorimetric_shader(cache_path / STYLE_SHADER_NAMES[branch], branch,
                                                  plan["source"]["primaries"], curve_params)
                    else:
                        _write_colorimetric_lut(cache_path / STYLE_LUT_NAMES[branch], branch,
                                                curve_params=curve_params)
            elif plan.get("gpu_filter"):
                if style_key == "balanced":
                    write_balanced_shader(cache_path / STYLE_SHADER_NAMES["balanced"],
                                          plan["source"]["primaries"], curve_params=curve_params)
                elif style_key == "natural":
                    write_natural_shader(cache_path / STYLE_SHADER_NAMES["natural"],
                                         plan["source"]["primaries"], curve_params=curve_params)
                else:
                    write_vivid_shader(cache_path / STYLE_SHADER_NAMES["vivid"], plan["source"]["matrix"])
            elif style_key == "balanced":
                write_balanced_lut(cache_path / STYLE_LUT_NAMES["balanced"], curve_params=curve_params)
            elif style_key == "natural":
                write_natural_lut(cache_path / STYLE_LUT_NAMES["natural"], curve_params=curve_params)
            else:
                write_curve(cache_path / STYLE_LUT_NAMES["vivid"])
        total = min(opts.duration or float("inf"), max(0, plan["source"]["duration"] - opts.start))
        if not math.isfinite(total):
            total = 0
        op = plan["video_operation"]
        if plan.get("exact_hdr_clip"):
            encoding_message = "正在精确截取 HDR10 片段，使用 CPU 无损编码画面…"
        elif op == "copy_hdr":
            encoding_message = "正在添加音效，HDR 画面直接保留…"
        elif op == "dv_strip":
            encoding_message = (
                "正在无损剥离杜比视界并处理环绕音效…" if opts.audio_effect == "surround"
                else "正在无损剥离杜比视界并导出 HDR10…"
            )
        elif op == "dv_reencode":
            encoding_message = (
                f"正在使用 libplacebo + {plan['encoder_label']} 转换杜比视界并处理音效…" if opts.audio_effect == "surround"
                else f"正在使用 libplacebo + {plan['encoder_label']} 将杜比视界转换为 HDR10…"
            )
        else:
            accel_prefix = "GPU 色彩管线 + " if plan.get("gpu_filter") else ""
            encoding_message = (
                f"正在使用 {accel_prefix}{plan['encoder_label']} 转换画面并处理音效…" if opts.audio_effect == "surround"
                else f"正在使用 {accel_prefix}{plan['encoder_label']} 转换画面并编码 HDR…"
            )
        callback(dict(stage="encoding", percent=0, plan=plan, message=encoding_message))
        try:
            keep_partial_triggered = False
            with log_path.open("wb") as log:
                process = subprocess.Popen(command, cwd=cache, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=log, text=True, encoding="utf-8", errors="replace",
                                           creationflags=CREATE_NO_WINDOW)
                progress = {}
                last_percent = 0
                last_seconds = 0.0

                def _resume_if_paused():
                    nonlocal is_paused, pause_started_at, paused_total
                    with state_lock:
                        was_paused = is_paused
                    if was_paused:
                        resume_process(process.pid)
                        with state_lock:
                            if pause_started_at is not None:
                                paused_total += max(0.0, time.monotonic() - pause_started_at)
                                pause_started_at = None
                            is_paused = False
                        return True
                    return False

                def stop_when_cancelled():
                    nonlocal keep_partial_triggered, is_paused, pause_started_at
                    while process.poll() is None:
                        if cancel.is_set():
                            _resume_if_paused()
                            if process.poll() is None:
                                try:
                                    process.terminate()
                                except OSError:
                                    pass
                            return
                        if keep_partial.is_set() and not keep_partial_triggered:
                            _resume_if_paused()
                            keep_partial_triggered = True
                            callback(dict(stage="stopping", percent=last_percent,
                                          elapsed=round(active_elapsed(), 2),
                                          message="正在正常封包并保存已转换的视频片段（请勿强行关闭）…"))
                            try:
                                if process.stdin:
                                    process.stdin.write("q\n")
                                    process.stdin.flush()
                                    process.stdin.close()
                            except (OSError, ValueError):
                                pass
                        elif not keep_partial_triggered:
                            if pause.is_set():
                                with state_lock:
                                    already = is_paused
                                if not already and suspend_process(process.pid):
                                    with state_lock:
                                        is_paused = True
                                        pause_started_at = time.monotonic()
                                    callback(dict(stage="paused", percent=last_percent,
                                                  elapsed=round(active_elapsed(), 2),
                                                  message="已暂停转换，点击“继续”可恢复编码。"))
                            else:
                                if _resume_if_paused():
                                    callback(dict(stage="resumed", percent=last_percent,
                                                  elapsed=round(active_elapsed(), 2),
                                                  message=encoding_message))
                        time.sleep(.08)
                watcher = threading.Thread(target=stop_when_cancelled, daemon=True)
                watcher.start()
                for line in process.stdout:
                    key, sep, value = line.strip().partition("=")
                    if sep:
                        progress[key] = value
                    if key == "progress":
                        seconds = progress_seconds(progress, last_seconds)
                        last_seconds = seconds
                        last_percent = max(last_percent, min(99.0, seconds / total * 100.0) if total else 0.0)
                        speed = progress.get("speed", "")
                        if speed.strip().lower() in ("n/a", "nan", "inf", "-inf"):
                            speed = ""
                        frame = progress.get("frame", "")
                        if _finite_number(frame) is None:
                            frame = ""
                        elapsed = active_elapsed()
                        eta_seconds = estimate_eta_seconds(seconds, total, elapsed, speed)
                        if not keep_partial_triggered:
                            callback(dict(stage="encoding", percent=last_percent,
                                          seconds=seconds, total=total, speed=speed,
                                          elapsed=round(elapsed, 2),
                                          eta_seconds=round(eta_seconds, 2) if eta_seconds is not None else None,
                                          frame=frame, message=encoding_message))
                returncode = process.wait()
                watcher.join(timeout=1)
                with state_lock:
                    if pause_started_at is not None:
                        paused_total += max(0.0, time.monotonic() - pause_started_at)
                        pause_started_at = None
                    is_paused = False
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-20000:]
            if cancel.is_set():
                raise Cancelled("转换已取消，原片保留。")
            is_partial = False
            skipped_lossless_verify = False
            final_output = output
            if keep_partial_triggered:
                if not temporary.is_file() or temporary.stat().st_size == 0:
                    raise Cancelled("已停止转换，当前尚无可保存的完整视频片段，原片保留。")
                callback(dict(stage="verifying", percent=99,
                              elapsed=round(active_elapsed(), 2),
                              message="正在检查已转片段的 HDR、色深和编码标记…"))
                partial_plan = {**plan, "expected_video_duration": None, "require_nonzero_duration": True}
                try:
                    validation = validate_export(temporary, partial_plan)
                except ConversionError:
                    raise Cancelled("已停止转换，当前尚无可保存的完整视频片段，原片保留。") from None
                is_partial = True
                final_output = _next_partial_path(output)
            else:
                if returncode:
                    raise ConversionError("转换失败：\n" + tail[-5000:])
                callback(dict(stage="verifying", percent=99,
                              elapsed=round(active_elapsed(), 2),
                              message="正在检查 HDR、色深和编码标记…"))
                validation = validate_export(temporary, plan)
                if plan["lossless_video"]:
                    try:
                        validation["lossless_pixels"] = verify_lossless(
                            opts, plan, temporary, cache_path, cancel, callback,
                            keep_partial=keep_partial, pause=pause,
                        )
                    except _SkipLosslessVerify:
                        skipped_lossless_verify = True
                        validation["lossless_pixels"] = dict(
                            all_frames_equal=None,
                            skipped_by_user=True,
                            note="用户在无损逐帧校验阶段点击了“停止并保留”，已跳过耗时校验并保留完整编码的无损视频文件。",
                        )
            if cancel.is_set():
                raise Cancelled("转换已取消，原片保留。")
            publish_without_overwrite(temporary, final_output)
            validation["format"]["filename"] = str(final_output)
            if plan.get("exact_hdr_clip"):
                algorithm_desc = "Frame-accurate HDR10 base layer preview"
                method_desc = "Decoded HDR10 base layer, lossless HEVC preview"
                video_enc_desc = "libx265 lossless=1"
                mastering_desc = light_desc = "preserved from input HDR stream if present"
                fidelity_desc = "Selected HDR10 frames encoded losslessly, excluding Dolby Vision enhancement data."
            elif op == "copy_hdr":
                algorithm_desc = "preserved HDR video stream"
                method_desc = "HDR video stream copy"
                video_enc_desc = "preserved HDR stream"
                mastering_desc = "preserved from input HDR stream"
                light_desc = "preserved from input HDR stream"
                fidelity_desc = "Original HDR10 video packets are copied without re-encoding. Online platform transcoding is outside this tool."
            elif op == "dv_strip":
                algorithm_desc = DV_STRIP_ALGORITHM_ID
                method_desc = f"Dolby Vision lossless stream-copy strip ({plan['dv_bsf']})"
                video_enc_desc = "preserved HDR10 base layer (stream copy)"
                mastering_desc = "preserved from input HDR10 base layer if present"
                light_desc = "preserved from input HDR10 base layer if present"
                fidelity_desc = "Dolby Vision RPU (and Profile 7 enhancement layer when present) is removed without re-encoding the 10-bit HDR10 base layer. Profile 7 FEL luminance deltas are not baked in."
            elif op == "dv_reencode":
                peak_nits = plan.get("nominal_peak_nits", 1000)
                dec_prefix = "Vulkan hwdec + " if plan.get("vulkan_hwdec") else ""
                algorithm_desc = DV_REENCODE_ALGORITHM_ID
                method_desc = f"{dec_prefix}libplacebo Dolby Vision reshaping/color conversion + 10-bit HEVC ({plan['video_codec']})"
                video_enc_desc = f"{plan['video_codec']} true lossless" if plan["lossless_video"] else f"{plan['video_codec']} ({plan['quality_control']})"
                mastering_desc = f"BT.2020 / D65 / {peak_nits} nits synthetic HDR10 target derived from source metadata"
                light_desc = _light_level_description(plan["content_light"])
                fidelity_desc = "Dolby Vision metadata is applied and converted into static 10-bit PQ/BT.2020 HDR10 via libplacebo. Online platform transcoding is outside this tool."
            elif plan.get("hdr_style") == "adaptive":
                cp = plan["curve_params"]
                algorithm_desc = (f"Adaptive HDR, gamma {cp['gamma']:.2f}, base {cp['base_nits']:g} nits, "
                                  f"peak {cp['peak_nits']:g} nits")
                if plan["adaptive_gpu"]:
                    mapping = "libplacebo GPU luminance guide and fused PQ mapping"
                elif plan["gpu_filter"]:
                    mapping = "dual GLSL filters and host merge"
                else:
                    mapping = "49^3 tetrahedral LUT"
                method_desc = f"{mapping}, local and frame luma guided PQ mix with warm-color protection"
                video_enc_desc = f"{plan['video_codec']} ({plan['quality_control']})"
                mastering_desc = f"BT.2020 / D65 / {max(1000, cp['peak_int'])} nits mastering container"
                light_desc = _light_level_description(plan["content_light"])
                fidelity_desc = "Scene-relative estimate. Warm colors are detected heuristically. Clipped detail cannot be recovered."
            elif plan.get("hdr_style") == "balanced":
                cp = plan.get("curve_params") or resolve_curve_params("balanced")
                g_val, p_val = cp["gamma"], cp["peak_int"]
                algorithm_desc = _curve_algorithm_description(cp)
                if plan.get("gpu_filter"):
                    dec_prefix = "Vulkan hwdec + " if plan.get("vulkan_hwdec") else ""
                    method_desc = f"{dec_prefix}libplacebo GPU GLSL MAIN shader (Gamma {g_val:.2f} BT.709->BT.2020 zero-trough balanced {p_val} nits -> PQ) + 10-bit HEVC ({plan['video_codec']})"
                elif plan.get("fast_hw_filter"):
                    method_desc = f"Multi-threaded SIMD zscale (ordered dither, direct p010le) + Gamma {g_val:.2f} balanced 49^3 tetrahedral 3D LUT + 10-bit HEVC ({plan['video_codec']})"
                else:
                    method_desc = f"Gamma {g_val:.2f} linear BT.709->BT.2020 zero-trough balanced luminance-preserving 49^3 tetrahedral 3D LUT + spline36 + 10-bit HEVC ({plan['video_codec']})"
                video_enc_desc = f"{plan['video_codec']} true lossless" if plan["lossless_video"] else f"{plan['video_codec']} ({plan['quality_control']})"
                mastering_desc = f"BT.2020 / D65 / {max(1000, p_val)} nits mastering container; curve peak aligned to {p_val} nits"
                light_desc = _light_level_description(plan["content_light"])
                fidelity_desc = "Colorimetric BT.709-to-BT.2020 zero-trough mapping keeps pure blacks at 0 nits while preserving legible shadow detail, natural skin tones, crisp cloud/snow highlight gradation, and full specular punch. Lost SDR detail cannot be synthesized. Online platform transcoding is outside this tool."
            elif plan.get("hdr_style") == "natural":
                cp = plan.get("curve_params") or resolve_curve_params("natural")
                g_val, p_val = cp["gamma"], cp["peak_int"]
                algorithm_desc = _curve_algorithm_description(cp)
                if plan.get("gpu_filter"):
                    dec_prefix = "Vulkan hwdec + " if plan.get("vulkan_hwdec") else ""
                    method_desc = f"{dec_prefix}libplacebo GPU GLSL MAIN shader (Gamma {g_val:.2f} BT.709->BT.2020 luminance-preserving {p_val} nits -> PQ) + 10-bit HEVC ({plan['video_codec']})"
                elif plan.get("fast_hw_filter"):
                    method_desc = f"Multi-threaded SIMD zscale (ordered dither, direct p010le) + Gamma {g_val:.2f} natural 49^3 tetrahedral 3D LUT + 10-bit HEVC ({plan['video_codec']})"
                else:
                    method_desc = f"Gamma {g_val:.2f} linear BT.709->BT.2020 luminance-preserving 49^3 tetrahedral 3D LUT + spline36 + 10-bit HEVC ({plan['video_codec']})"
                video_enc_desc = f"{plan['video_codec']} true lossless" if plan["lossless_video"] else f"{plan['video_codec']} ({plan['quality_control']})"
                mastering_desc = f"BT.2020 / D65 / {max(1000, p_val)} nits mastering container; curve peak capped at {p_val} nits"
                light_desc = _light_level_description(plan["content_light"])
                fidelity_desc = "Colorimetric BT.709-to-BT.2020 mapping preserves chromaticity and diffuse skin tones while smoothly lifting specular highlights above knee. Lost SDR detail cannot be synthesized. Online platform transcoding is outside this tool."
            else:
                algorithm_desc = ALGORITHM_ID
                if plan.get("gpu_filter"):
                    dec_prefix = "Vulkan hwdec + " if plan.get("vulkan_hwdec") else ""
                    method_desc = f"{dec_prefix}libplacebo GPU GLSL MAIN shader (UV x0.56 + log curve) + 10-bit HEVC ({plan['video_codec']})"
                elif plan.get("fast_hw_filter"):
                    method_desc = f"Multi-threaded SIMD zscale (ordered dither, direct p010le) + float RGB matrix (UV x0.56) + 65536-point log curve + 10-bit HEVC ({plan['video_codec']})"
                else:
                    method_desc = f"float RGB matrix (UV x0.56 equivalent) + 65536-point log curve + 10-bit HEVC ({plan['video_codec']})"
                video_enc_desc = f"{plan['video_codec']} true lossless" if plan["lossless_video"] else f"{plan['video_codec']} ({plan['quality_control']})"
                mastering_desc = "BT.2020 / D65 / 1000 nits; synthetic encoding target, not a measured display"
                light_desc = _light_level_description(plan["content_light"])
                fidelity_desc = "Fixed tone and color adjustment changes the SDR presentation intentionally. Resampling and 10-bit quantization are part of the conversion. Extreme over-range samples are capped at 1000 nits. Online platform transcoding is outside this tool."
            result = dict(tool_version=VERSION, algorithm=algorithm_desc, source=str(source), output=str(final_output),
                          options=dataclasses.asdict(opts), plan=plan, validation=validation,
                          elapsed_seconds=round(active_elapsed(), 2),
                          partial=is_partial,
                          stopped_early=is_partial,
                          skipped_lossless_verify=skipped_lossless_verify,
                          encoder=plan["encoder"],
                          video_codec=plan["video_codec"],
                          hardware_accelerated=plan["hardware_accelerated"],
                          gpu_filter=plan.get("gpu_filter", False),
                          vulkan_hwdec=plan.get("vulkan_hwdec", False),
                          multipass=plan.get("multipass", False),
                          hdr_style=plan.get("hdr_style"),
                          dolby_vision=plan.get("dolby_vision"),
                          method=method_desc,
                          video_encoding=video_enc_desc,
                          audio_effect_description=(
                              "Stereo spatial enhancement through channel widening, short cross delay and peak limiting. AAC audio is re-encoded."
                              if opts.audio_effect == "surround" else
                              "All original audio streams retained losslessly via stream copy when supported by the target container, with channel-preserving AAC fallback."
                          ),
                          nominal_mastering_target=mastering_desc,
                          declared_light_bounds=light_desc,
                          fidelity_limit=fidelity_desc)
            if plan.get("size_budget") and not is_partial:
                actual = final_output.stat().st_size
                target = plan["size_budget"]["target_bytes"]
                result["size_result"] = dict(actual_bytes=actual, target_bytes=target, ratio=actual / target)
            _save_conversion_report(final_output, result)
            if is_partial:
                done_msg = "已停止并保留已转换的 HDR 视频片段（已通过文件检查）。"
            elif skipped_lossless_verify:
                done_msg = "已跳过无损逐帧校验并保留完整无损 HDR 视频（基础 HDR10 检查均通过）。"
            else:
                done_msg = "HDR 视频已导出并通过文件检查。"
            callback(dict(stage="done", percent=100, partial=is_partial,
                          skipped_lossless_verify=skipped_lossless_verify,
                          elapsed=result["elapsed_seconds"],
                          message=done_msg, result=result))
            return result
        finally:
            if process and process.poll() is None:
                with state_lock:
                    was_paused = is_paused
                if was_paused:
                    resume_process(process.pid)
                process.terminate()
                process.wait(timeout=15)
            if process and process.stdin:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            if process and process.stdout:
                process.stdout.close()
            if temporary.exists():
                temporary.unlink()


def _parse_track_selector(raw: str | None) -> list[int] | None:
    if raw is None:
        return None
    text = raw.strip().lower()
    if text in ("all", ""):
        return None
    if text == "none":
        return []
    indices = []
    for token in text.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            idx = int(token)
        except ValueError:
            raise ConversionError(f"无效的轨道流编号：{token}（请使用 all、none 或逗号分隔的流编号，如 1,2）。") from None
        if idx < 0:
            raise ConversionError(f"无效的轨道流编号：{token}。")
        if idx not in indices:
            indices.append(idx)
    return indices


def cli():
    import argparse
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="离线 SDR／杜比视界转 HDR10 与双声道空间增强")
    parser.add_argument("source", nargs="?")
    parser.add_argument("output", nargs="?")
    parser.add_argument("--resolution", choices=["original", "1440", "2160"], default="original")
    parser.add_argument("--quality", choices=["fast", "standard", "fine", "source-size", "lossless"], default="standard")
    parser.add_argument("--style", dest="hdr_style", choices=list(ALL_HDR_STYLES), default="balanced",
                        help="SDR 转 HDR 风格：balanced 影院均衡，adaptive 自适应高光，natural 柔和暗室，vivid 高对比，rtx_hdr 外置引擎")
    parser.add_argument("--denoise", action="store_true", help="SDR 映射前轻度时空降噪")
    parser.add_argument("--deband", action="store_true", help="SDR 映射前轻度去色带")
    parser.add_argument("--compare-preview", action="store_true", help="配合 --duration 输出左侧 SDR 参考、右侧 HDR 的 HDR10 对比片段")
    parser.add_argument("--gpu-filter", choices=["auto", "on", "off", "simd"], default="auto",
                        help="SDR 显卡有损编码：auto 优先全速 Vulkan/libplacebo 色彩管线，simd 使用多线程 CPU 滤镜，on 强制请求 Vulkan 滤镜，off 使用参考 CPU 滤镜")
    parser.add_argument("--multipass", action="store_true",
                        help="为 NVIDIA NVENC 有损档启用双遍分析（画质略优但耗时增加）")
    parser.add_argument("--background", dest="background_mode", action="store_true",
                        help="后台低占用模式：限制解码与滤镜线程数（≤4 线程），为前台应用留出 CPU 空间")
    parser.add_argument("--cq", dest="custom_cq", type=int, default=None,
                        help=f"自定义质量值（{CUSTOM_CQ_MIN}–{CUSTOM_CQ_MAX}，覆盖 CQ/ICQ/CQP/CRF，数值越大体积越小；不可与 --bitrate 同用）")
    parser.add_argument("--bitrate", dest="target_bitrate_mbps", type=float, default=None,
                        help=f"自定义目标视频码率（单位 Mbps，{CUSTOM_BITRATE_MIN_MBPS:g}–{CUSTOM_BITRATE_MAX_MBPS:g}，如 7.5；不可与 --cq 同用）")
    parser.add_argument("--gamma", dest="curve_gamma", type=float, default=None,
                        help="微调暗部通透度 Gamma（2.00–2.50，适用于 balanced / adaptive / natural）")
    parser.add_argument("--base-nits", dest="curve_base_nits", type=float, default=None,
                        help="微调基准亮度（140–300 nit，适用于 balanced / adaptive / natural）")
    parser.add_argument("--peak-nits", dest="curve_peak_nits", type=float, default=None,
                        help="微调峰值高光亮度（400–1500 nit，适用于 balanced / adaptive / natural）")
    parser.add_argument("--rtx-max-luminance", type=int, default=1000,
                        help="NVIDIA RTX AI HDR 峰值亮度（400–1500 nit，默认 1000）")
    parser.add_argument("--rtx-middle-gray", type=int, default=25,
                        help="NVIDIA RTX AI HDR 中灰参考（10–50，默认 25）")
    parser.add_argument("--rtx-contrast", type=int, default=125,
                        help="NVIDIA RTX AI HDR 对比度（0–200，默认 125）")
    parser.add_argument("--rtx-saturation", type=int, default=100,
                        help="NVIDIA RTX AI HDR 饱和度（0–200，默认 100）")
    parser.add_argument("--encoder", choices=["auto", "cpu", "nvenc", "qsv", "amf", "vulkan"], default="auto")
    parser.add_argument("--dv-mode", choices=["auto", "strip", "reencode"], default="auto",
                        help="杜比视界模式：auto 自动选择（8.1/7 无损直剥，5/8.4 重编码），或手动指定 strip/reencode")
    parser.add_argument("--list-encoders", action="store_true", help="检测并列出当前环境可用的编码器")
    parser.add_argument("--list-dv-tools", action="store_true", help="检测并列出杜比视界转换所需 FFmpeg 组件状态")
    parser.add_argument("--list-gpu-filter", action="store_true", help="检测并列出 Vulkan/libplacebo GPU 色彩管线状态")
    parser.add_argument("--list-rtx-hdr", action="store_true", help="检测并列出外置 NVIDIA RTX AI HDR 引擎状态")
    parser.add_argument("--start", type=float, default=0)
    parser.add_argument("--duration", type=float)
    parser.add_argument("--audio-effect", choices=["original", "surround"], default="original")
    parser.add_argument("--audio-tracks", default="all", help="保留的音轨流编号：all（全部）、none（丢弃全部），或逗号分隔流编号如 1,2")
    parser.add_argument("--subtitle-tracks", default="all", help="保留的内嵌字幕流编号：all（全部兼容字幕）、none（不保留），或逗号分隔流编号如 3,4")
    parser.add_argument("--copy-hdr-video", action="store_true", help="仅给已有 HEVC HDR 加音效，不重复处理画面")
    args = parser.parse_args()
    try:
        if args.list_encoders:
            print(json.dumps(detect_encoders(), ensure_ascii=False, indent=2), flush=True)
            return
        if args.list_dv_tools:
            print(json.dumps(detect_dv_tools(), ensure_ascii=False, indent=2), flush=True)
            return
        if args.list_gpu_filter:
            print(json.dumps(detect_gpu_filter(), ensure_ascii=False, indent=2), flush=True)
            return
        if args.list_rtx_hdr:
            print(json.dumps(detect_rtx_hdr_engine(), ensure_ascii=False, indent=2), flush=True)
            return
        if not args.source or not args.output:
            parser.error("请提供输入视频和输出路径（或使用 --list-encoders / --list-dv-tools / --list-gpu-filter / --list-rtx-hdr 查看环境状态）。")
        option_fields = {f.name for f in dataclasses.fields(Options)}
        kwargs = {k: v for k, v in vars(args).items() if k in option_fields}
        kwargs["audio_streams"] = _parse_track_selector(args.audio_tracks)
        kwargs["subtitle_streams"] = _parse_track_selector(args.subtitle_tracks)
        opts = Options(**kwargs)
        convert(opts, lambda p: print(json.dumps(p, ensure_ascii=False), flush=True))
    except ConversionError as e:
        print(str(e), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
