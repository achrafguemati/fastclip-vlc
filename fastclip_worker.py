#!/usr/bin/env python3
"""FastClip helper for VLC 3 on Windows.

Runs hidden beside VLC, listens for B/N hotkeys while VLC is active, and
saves numbered clips with ffmpeg.  It talks to VLC through VLC's local RC
interface enabled by the installed vlcrc changes.
"""

from __future__ import annotations

import argparse
import configparser
import ctypes
import hashlib
import logging
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "FastClip"
VERSION = "2.9.0"
DEFAULT_PORT = 42121
RC_HOST = "127.0.0.1"

CREATE_NO_WINDOW = 0x08000000
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
PM_REMOVE = 0x0001

HOTKEY_A = 1          # B
HOTKEY_SAVE = 2       # N
HOTKEY_CANCEL = 3     # V
HOTKEY_PREVIEW = 4    # M
HOTKEY_PICKER = 5     # C
HOTKEY_LOOP_DETECTED = 6  # L (only while playback is inside a saved clip)
HOTKEY_FRAME_PREV = 7     # A: previous frame (in the picker A is still play all)
HOTKEY_LEFT = 20      # picker only
HOTKEY_RIGHT = 21     # picker only
HOTKEY_ENTER = 22     # picker only
HOTKEY_FULL = 23      # picker only
HOTKEY_ALL = 24       # picker only
HOTKEY_CLOSE = 25     # picker only
# Bar-only actions (never registered as keyboard hotkeys):
HOTKEY_START_PLUS = 32   # loop start +1s
HOTKEY_START_MINUS = 33  # loop start -1s
HOTKEY_END_PLUS = 34     # loop end +1s
HOTKEY_END_MINUS = 35    # loop end -1s
STEP_START = 30          # bar marker: horizontal +/- pair for the loop start
STEP_END = 31            # bar marker: horizontal +/- pair for the loop end
# Mouse-only transport row (second row under the main bar):
HOTKEY_SEEK_M10 = 40
HOTKEY_SEEK_M5 = 41
HOTKEY_SEEK_M3 = 42
HOTKEY_SEEK_M1 = 43
HOTKEY_PLAY_PAUSE = 44
HOTKEY_SEEK_P1 = 45
HOTKEY_SEEK_P3 = 46
HOTKEY_SEEK_P5 = 47
HOTKEY_SEEK_P10 = 48
HOTKEY_SPEED_SLOWER = 49
HOTKEY_SPEED_FASTER = 50
HOTKEY_SPEED_NORMAL = 51
HOTKEY_LOOP_M10 = 52       # loop buttons stacked under the negative seek buttons
HOTKEY_LOOP_M5 = 53
HOTKEY_LOOP_M3 = 54
HOTKEY_LOOP_M1 = 55
SEEK_ACTION_DELTAS = {
    HOTKEY_SEEK_M10: -10.0, HOTKEY_SEEK_M5: -5.0, HOTKEY_SEEK_M3: -3.0,
    HOTKEY_SEEK_M1: -1.0, HOTKEY_SEEK_P1: 1.0, HOTKEY_SEEK_P3: 3.0,
    HOTKEY_SEEK_P5: 5.0, HOTKEY_SEEK_P10: 10.0,
}
LOOP_ACTION_SECONDS = {
    HOTKEY_LOOP_M10: 10.0, HOTKEY_LOOP_M5: 5.0,
    HOTKEY_LOOP_M3: 3.0, HOTKEY_LOOP_M1: 1.0,
}
TRANSPORT_IDLE_SECONDS = 2.0
SPEED_STEP = 0.5
SPEED_MIN = 0.5
SPEED_MAX = 4.0
_UNSET = object()
VK_B = 0x42
VK_N = 0x4E
VK_V = 0x56
VK_M = 0x4D
VK_C = 0x43
VK_LEFT = 0x25
VK_RIGHT = 0x27
VK_RETURN = 0x0D
VK_F = 0x46
VK_A = 0x41
VK_ESCAPE = 0x1B
VK_L = 0x4C

HOTKEYS = {
    HOTKEY_A: (0, VK_B),
    HOTKEY_SAVE: (0, VK_N),
    HOTKEY_CANCEL: (0, VK_V),
    HOTKEY_PREVIEW: (0, VK_M),
    HOTKEY_PICKER: (0, VK_C),
    HOTKEY_FRAME_PREV: (0, VK_A),
}
# These keys keep their normal VLC meaning until the clip picker is open.
PICKER_HOTKEYS = {
    HOTKEY_LEFT: (0, VK_LEFT),
    HOTKEY_RIGHT: (0, VK_RIGHT),
    HOTKEY_ENTER: (0, VK_RETURN),
    HOTKEY_FULL: (0, VK_F),
    HOTKEY_ALL: (0, VK_A),
    HOTKEY_CLOSE: (0, VK_ESCAPE),
}
# L keeps its normal VLC meaning until playback enters a saved clip.
DETECT_HOTKEYS = {
    HOTKEY_LOOP_DETECTED: (0, VK_L),
}
HOTKEY_NAMES = {
    HOTKEY_A: "B", HOTKEY_SAVE: "N", HOTKEY_CANCEL: "V", HOTKEY_PREVIEW: "M",
    HOTKEY_PICKER: "C", HOTKEY_LEFT: "Left", HOTKEY_RIGHT: "Right",
    HOTKEY_ENTER: "Enter", HOTKEY_FULL: "F", HOTKEY_ALL: "A", HOTKEY_CLOSE: "Esc",
    HOTKEY_LOOP_DETECTED: "L", HOTKEY_FRAME_PREV: "A",
}

logger = logging.getLogger("fastclip")


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def fmt_time(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def tidy_seconds(value: float) -> int | float:
    """Round seconds to 0.01s; keep whole values as ints for clean state/TSV."""
    value = round(float(value), 2)
    if abs(value - round(value)) < 1e-9:
        return int(round(value))
    return value


def fmt_seconds(value: float) -> str:
    """Text form of a tidy timestamp: 10 or 10.37 (never 10.0)."""
    value = tidy_seconds(value)
    return str(value) if isinstance(value, int) else f"{value:.2f}"


def fmt_time_cs(seconds: float) -> str:
    """Format seconds as MM:SS.cc (or HH:MM:SS.cc) for loop edge editing."""
    total_cs = int(round(max(0.0, float(seconds)) * 100.0))
    total, cs = divmod(total_cs, 100)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{cs:02d}"
    return f"{minutes:02d}:{secs:02d}.{cs:02d}"


def default_data_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / APP_NAME
    return Path.home() / "AppData" / "Local" / APP_NAME


def sanitise_value(value) -> str:
    text = "" if value is None else str(value)
    return text.replace("\r", " ").replace("\n", " ").strip()


def write_text_atomic(path: Path, text: str) -> None:
    """Write a small file, tolerating brief Windows sharing violations."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    last_error = None
    for _ in range(8):
        try:
            tmp.write_text(text, encoding="utf-8", newline="\n")
            os.replace(tmp, path)
            return
        except OSError as exc:  # another process may be reading the file
            last_error = exc
            time.sleep(0.025)
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass
    if last_error:
        logger.debug("state write failed: %s", last_error)


def uri_to_path(uri: str) -> str | None:
    """Convert a VLC file:/// URI into a local Windows path."""
    if not uri:
        return None
    uri = uri.strip()
    if not uri.lower().startswith("file:"):
        return None
    try:
        parsed = urllib.parse.urlparse(uri)
    except ValueError:
        return None
    path = urllib.parse.unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        path = "//" + parsed.netloc + path
    if re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    path = path.replace("/", "\\")
    if path.startswith("\\\\"):
        return path
    if re.match(r"^[A-Za-z]:", path):
        return path
    return None


def parse_simple_kv(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in (text or "").splitlines():
        if "=" in raw:
            key, value = raw.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def read_video_hint_info(data_dir: Path, max_age: float = 300.0) -> tuple[str, int] | None:
    """Return (video path, updated timestamp) from the panel's video hint file.

    VLC's old RC interface does not replay the current URI to a client that
    connects after playback already started, so the panel drops a short-lived
    hint file next to the helper state.
    """
    try:
        text = (data_dir / "video_hint.ini").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    values = parse_simple_kv(text)
    try:
        updated = int(float(values.get("updated", "0") or 0))
    except ValueError:
        return None
    if updated <= 0 or abs(time.time() - updated) > max_age:
        return None
    path = uri_to_path(values.get("uri", ""))
    if not path:
        return None
    return path, updated


def read_video_hint(data_dir: Path, max_age: float = 300.0) -> str | None:
    """Read the current video path that the VLC panel wrote when it opened."""
    info = read_video_hint_info(data_dir, max_age)
    return info[0] if info else None


def read_activate_hint_info(data_dir: Path, max_age: float = 300.0) -> tuple[str, int, str] | None:
    """Read the panel's start signal: clicking View > FastClip for a video.

    Opening the FastClip extension panel writes activate.ini for the video
    playing right now. A newly opened video stays silent (no bar, no hotkeys)
    until such a click happens for it.
    """
    try:
        text = (data_dir / "activate.ini").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    values = parse_simple_kv(text)
    try:
        updated = int(float(values.get("updated", "0") or 0))
    except ValueError:
        return None
    if updated <= 0 or abs(time.time() - updated) > max_age:
        return None
    path = uri_to_path(values.get("uri", ""))
    if not path:
        return None
    return path, updated, values.get("nonce", "")


def parse_frame_rate(text: str) -> float | None:
    """Parse an ffprobe frame rate such as 30/1 or 24000/1001."""
    text = (text or "").strip()
    if not text:
        return None
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            n, d = float(num), float(den)
        except ValueError:
            return None
        if d == 0:
            return None
        value = n / d
    else:
        try:
            value = float(text)
        except ValueError:
            return None
    return value if value > 0 else None


def ffprobe_for(ffmpeg: str) -> str:
    """ffprobe beside the configured ffmpeg, else ffprobe on PATH."""
    if ffmpeg and (os.sep in ffmpeg or "/" in ffmpeg):
        candidate = Path(ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if candidate.is_file():
            return str(candidate)
    return "ffprobe"


def probe_video_fps(path: str, ffmpeg: str = "ffmpeg") -> float | None:
    """Ask ffprobe for the video's frame rate; None when unavailable."""
    try:
        proc = subprocess.run(
            [ffprobe_for(ffmpeg), "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate,r_frame_rate",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        rate = parse_frame_rate(line)
        if rate and 1.0 <= rate <= 240.0:
            return rate
    return None


def probe_video_duration(path: str, ffmpeg: str = "ffmpeg") -> float | None:
    """Ask ffprobe for the container duration in seconds; None when unavailable."""
    try:
        proc = subprocess.run(
            [ffprobe_for(ffmpeg), "-v", "error",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        try:
            value = float(line.strip())
        except ValueError:
            continue
        if math.isfinite(value) and value > 0:
            return value
    return None


def fmt_frame_time(ms: float) -> str:
    ms = max(0.0, float(ms))
    total = int(ms // 1000)
    centis = int((ms - total * 1000) // 10)
    return f"{fmt_time(total)}.{centis:02d}"


def next_clip_number(clips_dir: Path, stem: str) -> int:
    """Return 1 + the highest existing '<stem> - clip N' number."""
    if not clips_dir.is_dir():
        return 1
    pattern = re.compile(re.escape(stem) + r" - clip (\d+)\.[^.]+$", re.IGNORECASE)
    highest = 0
    try:
        with os.scandir(clips_dir) as entries:
            for entry in entries:
                if not entry.is_file():
                    continue
                match = pattern.match(entry.name)
                if match:
                    highest = max(highest, int(match.group(1)))
    except OSError:
        logger.exception("cannot scan clips folder %s", clips_dir)
    return highest + 1


def clip_paths(video_path: str, folder_name: str = "Clips") -> tuple[Path, str, str, str]:
    """Return (clips_dir, stem, extension, clips_dir_absolute_string)."""
    source = Path(video_path)
    stem = source.stem or source.name
    ext = source.suffix or ".mp4"
    clips_dir = source.parent / folder_name
    return clips_dir, stem, ext, str(clips_dir)


def numbered_clip_path(clips_dir: Path, stem: str, ext: str, number: int) -> Path:
    return clips_dir / f"{stem} - clip {number}{ext}"


def load_settings(data_dir: Path) -> dict:
    values = {
        "port": DEFAULT_PORT,
        "ffmpeg": "ffmpeg",
        "output_folder": "Clips",
        "hud": "1",
    }
    cfg = configparser.ConfigParser(interpolation=None)
    path = data_dir / "settings.ini"
    try:
        if path.is_file():
            cfg.read(path, encoding="utf-8-sig")
            if cfg.has_section("fastclip"):
                section = cfg["fastclip"]
                for key in list(values):
                    if key in section and section[key].strip() != "":
                        values[key] = section[key].strip()
    except Exception:
        logger.exception("cannot read settings.ini; using defaults")
    try:
        values["port"] = int(values["port"])
    except (TypeError, ValueError):
        values["port"] = DEFAULT_PORT
    return values


# ---------------------------------------------------------------------------
# Windows APIs (foreground check + global hotkeys)
# ---------------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ALREADY_EXISTS = 183

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE

user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.PeekMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT
]
user32.PeekMessageW.restype = wintypes.BOOL

try:
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
except AttributeError:
    pass


def foreground_window_info() -> tuple[int, int, str]:
    """Return (hwnd, pid, lower-case image basename) of the foreground window."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return 0, 0, ""
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return int(hwnd), 0, ""
    return int(hwnd), int(pid.value), process_image_name(int(pid.value)).lower()


def process_image_name(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buffer))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return os.path.basename(buffer.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)


def same_path(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


class MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("dwState", wintypes.DWORD),
        ("dwLocalAddr", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("dwRemoteAddr", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


AF_INET = 2
TCP_TABLE_OWNER_PID_LISTENER = 3
iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
iphlpapi.GetExtendedTcpTable.argtypes = [
    ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
    wintypes.ULONG, ctypes.c_int, wintypes.ULONG,
]
iphlpapi.GetExtendedTcpTable.restype = wintypes.DWORD


def tcp_listening_ports() -> dict[int, list[int]]:
    """Map owning PID -> listening TCP ports (IPv4)."""
    size = wintypes.DWORD(0)
    iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET,
                                 TCP_TABLE_OWNER_PID_LISTENER, 0)
    if size.value <= 0:
        return {}
    buf = ctypes.create_string_buffer(size.value)
    ret = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET,
                                       TCP_TABLE_OWNER_PID_LISTENER, 0)
    if ret != 0:
        return {}
    raw = buf.raw
    if len(raw) < 4:
        return {}
    count = wintypes.DWORD.from_buffer_copy(raw[:4]).value
    row_size = ctypes.sizeof(MIB_TCPROW_OWNER_PID)
    result: dict[int, list[int]] = {}
    for index in range(count):
        offset = 4 + index * row_size
        if offset + row_size > len(raw):
            break
        row = MIB_TCPROW_OWNER_PID.from_buffer_copy(raw[offset:offset + row_size])
        port = socket.ntohs(row.dwLocalPort & 0xFFFF)
        if port:
            result.setdefault(int(row.dwOwningPid), []).append(port)
    return result


_VLC_INTERFACE_CACHE: dict[int, tuple[tuple[int, ...], dict[str, int]]] = {}


def probe_vlc_port(port: int, timeout: float = 0.2) -> str | None:
    """Tell whether a VLC listening port is the oldrc ('rc') or Lua CLI ('cli')."""
    try:
        sock = socket.create_connection((RC_HOST, int(port)), timeout=timeout)
    except OSError:
        return None
    try:
        sock.settimeout(timeout)
        try:
            data = sock.recv(512)
        except socket.timeout:
            return "rc"
        except OSError:
            return None
        if b"VLC media player" in data or b"Command Line Interface" in data:
            return "cli"
        return "rc"
    finally:
        try:
            sock.close()
        except OSError:
            pass


def discover_vlc_interfaces() -> dict[int, dict[str, int]]:
    """Return {vlc.exe pid: {'rc': port, 'cli': port}} for running VLC windows."""
    try:
        listeners = tcp_listening_ports()
    except Exception:
        logger.debug("TCP listener discovery failed", exc_info=True)
        return {}
    result: dict[int, dict[str, int]] = {}
    live_pids: set[int] = set()
    for pid, ports in listeners.items():
        if pid <= 4 or not ports:
            continue
        try:
            if process_image_name(pid).lower() != "vlc.exe":
                continue
        except Exception:
            continue
        live_pids.add(pid)
        port_key = tuple(sorted(int(p) for p in ports))
        cached = _VLC_INTERFACE_CACHE.get(pid)
        if cached is not None and cached[0] == port_key:
            interfaces = dict(cached[1])
        else:
            interfaces = {}
            for port in port_key:
                kind = probe_vlc_port(port)
                if kind and kind not in interfaces:
                    interfaces[kind] = port
            _VLC_INTERFACE_CACHE[pid] = (port_key, dict(interfaces))
        if interfaces:
            result[pid] = interfaces
    for pid in list(_VLC_INTERFACE_CACHE):
        if pid not in live_pids:
            _VLC_INTERFACE_CACHE.pop(pid, None)
    return result


def discover_vlc_ports() -> dict[int, int]:
    """Return {vlc.exe pid: oldrc listening port} for every controllable VLC."""
    return {pid: ifaces["rc"] for pid, ifaces in discover_vlc_interfaces().items()
            if "rc" in ifaces}


def discover_vlc_cli_ports() -> dict[int, int]:
    """Return {vlc.exe pid: Lua CLI listening port} for VLC windows with luacli."""
    return {pid: ifaces["cli"] for pid, ifaces in discover_vlc_interfaces().items()
            if "cli" in ifaces}


class HotkeyListener(threading.Thread):
    """Own thread: registers global hotkeys only while VLC is active."""

    def __init__(self, events: "queue.Queue[int]", self_pid: int | None = None,
                 picker_state=None, active_state=None, detect_state=None):
        super().__init__(name="fastclip-hotkeys", daemon=True)
        self.events = events
        self.self_pid = self_pid if self_pid is not None else os.getpid()
        self.picker_state = picker_state
        self.active_state = active_state
        self.detect_state = detect_state
        self._stop_event = threading.Event()
        self._registered = False
        self._registered_ids: set[int] = set()
        self.registration_error: str | None = None
        self.last_active = False

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self.join(timeout=1.5)
        except RuntimeError:
            pass

    def _is_active(self) -> bool:
        _hwnd, pid, name = foreground_window_info()
        if pid == self.self_pid and name.lower().startswith("python"):
            return True  # our own HUD/dialog is in front; VLC is still the working player
        return name.lower() == "vlc.exe"

    def _desired_hotkeys(self) -> dict[int, tuple[int, int]]:
        if self.active_state is not None:
            try:
                if not self.active_state():
                    return {}
            except Exception:
                logger.debug("active_state callback failed", exc_info=True)
        desired = dict(HOTKEYS)
        if self.picker_state is not None:
            try:
                if self.picker_state():
                    # In the picker A means "play all", not previous frame.
                    desired.pop(HOTKEY_FRAME_PREV, None)
                    desired.update(PICKER_HOTKEYS)
            except Exception:
                logger.debug("picker_state callback failed", exc_info=True)
        if self.detect_state is not None:
            try:
                if self.detect_state():
                    desired.update(DETECT_HOTKEYS)
            except Exception:
                logger.debug("detect_state callback failed", exc_info=True)
        return desired

    def _set_registered(self, desired: dict[int, tuple[int, int]]) -> None:
        current = set(self._registered_ids)
        wanted = set(desired)
        removed = current - wanted
        added = wanted - current
        if not removed and not added:
            return
        for ident in removed:
            user32.UnregisterHotKey(None, ident)
        failed = []
        for ident in sorted(added):
            mods, vk = desired[ident]
            if not user32.RegisterHotKey(None, ident, mods | MOD_NOREPEAT, vk):
                failed.append(ident)
        self._registered_ids = (current & wanted) | (added - set(failed))
        self._registered = bool(self._registered_ids)
        if added:
            logger.info("hotkeys registered (failed=%s)",
                        [HOTKEY_NAMES.get(i, str(i)) for i in failed])
            if failed:
                self.registration_error = "Could not register hotkey(s): " + ", ".join(
                    HOTKEY_NAMES.get(i, str(i)) for i in failed
                )
                logger.warning(self.registration_error)
            elif not removed:
                self.registration_error = None
        if removed:
            names = ", ".join(HOTKEY_NAMES.get(i, str(i)) for i in sorted(removed))
            if not wanted:
                logger.info("hotkeys unregistered (%s)", self._inactive_reason())
            else:
                logger.info("hotkeys released: %s", names)

    def _inactive_reason(self) -> str:
        if self.active_state is not None:
            try:
                if not self.active_state():
                    return "FastClip not started - click View > FastClip"
            except Exception:
                pass
        return "VLC not foreground"

    def _unregister(self) -> None:
        if self._registered_ids or self._registered:
            for ident in list(self._registered_ids):
                user32.UnregisterHotKey(None, ident)
            self._registered_ids.clear()
            self._registered = False
            logger.info("hotkeys unregistered (VLC not foreground)")

    def run(self) -> None:
        msg = wintypes.MSG()
        while not self._stop_event.is_set():
            try:
                active = self._is_active()
                if active != self.last_active:
                    self.last_active = active
                    _hwnd, _pid, _name = foreground_window_info()
                    logger.info("foreground active=%s (%s)", active, _name)
                if active:
                    self._set_registered(self._desired_hotkeys())
                else:
                    self._unregister()
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    if msg.message == WM_HOTKEY:
                        self.events.put(int(msg.wParam))
                time.sleep(0.025)
            except Exception:
                logger.exception("hotkey listener error")
                time.sleep(0.25)
        self._unregister()


# ---------------------------------------------------------------------------
# VLC RC interface client
# ---------------------------------------------------------------------------

class RcError(Exception):
    pass


class CliClient:
    """Short-lived client for VLC 3's Lua CLI, used for exact playback rates."""

    def __init__(self, host: str = RC_HOST, port: int = 0, timeout: float = 0.8):
        self.host = host
        self.port = int(port or 0)
        self.timeout = timeout

    def _read_prompt(self, sock: socket.socket) -> bytes | None:
        data = b""
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            sock.settimeout(max(0.02, remaining))
            try:
                chunk = sock.recv(1024)
            except (socket.timeout, OSError):
                return None
            if not chunk:
                return None
            data += chunk
            if data.rstrip().endswith(b">"):
                return data
        return None

    def set_rate(self, rate: float) -> bool:
        """Set an absolute playback rate; return True when VLC accepted it."""
        try:
            value = float(rate)
        except (TypeError, ValueError):
            return False
        if value <= 0 or not self.port:
            return False
        try:
            with socket.create_connection((self.host, self.port),
                                          timeout=self.timeout) as sock:
                banner = self._read_prompt(sock)
                if not banner or b"VLC media player" not in banner:
                    return False
                sock.sendall(f"rate {value:.3f}\n".encode("ascii"))
                response = self._read_prompt(sock)
                if response is None:
                    return False
                lowered = response.lower()
                if b"error" in lowered or b"unknown command" in lowered:
                    return False
                return True
        except OSError:
            return False


class RcClient:
    """Line-oriented client for VLC 3's oldrc module over localhost TCP."""

    def __init__(self, host: str = RC_HOST, port: int = DEFAULT_PORT, timeout: float = 0.6):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self._buf = b""
        self.last_uri: str | None = None
        self.on_new_input = None
        self.paused: bool = False
        self.rate: float = 1.0

    def connect(self, attempts: int = 1, delay: float = 0.3) -> bool:
        for attempt in range(attempts):
            try:
                sock = socket.create_connection((self.host, self.port), timeout=max(self.timeout, 1.0))
                sock.settimeout(0.05)
                self.sock = sock
                self._buf = b""
                self.last_uri = None
                self.paused = False
                self.rate = 1.0
                return True
            except OSError:
                if attempt + 1 < attempts:
                    time.sleep(delay)
        return False

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _feed(self, data: bytes) -> list[str]:
        self._buf += data
        lines = []
        while b"\n" in self._buf:
            raw, self._buf = self._buf.split(b"\n", 1)
            line = raw.decode("utf-8", "replace").replace("\r", "").strip()
            if not line:
                continue
            lines.append(line)
            self._observe(line)
        return lines

    def _observe(self, line: str) -> None:
        if "pause state:" in line:
            self.paused = True
        elif "play state:" in line:
            self.paused = False
        rate_match = re.search(r"new rate:\s*(-?\d+(?:\.\d+)?)", line)
        if rate_match:
            try:
                rate_value = float(rate_match.group(1))
                if rate_value > 0:
                    self.rate = rate_value
            except ValueError:
                pass
        match = re.search(r"new input:\s*(.*?)\s*\)\s*$", line)
        if not match:
            return
        uri = match.group(1).strip()
        if not uri:
            return
        changed = uri != self.last_uri
        self.last_uri = uri
        if changed:
            self.rate = 1.0
        if changed and self.on_new_input:
            path = uri_to_path(uri)
            if path:
                try:
                    self.on_new_input(path)
                except Exception:
                    logger.exception("new input callback failed")

    def _read(self, wait: float) -> list[str]:
        if not self.sock:
            raise RcError("not connected")
        deadline = time.monotonic() + max(0.0, wait)
        collected: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            # wait=0 must still probe the socket once: that is how the helper
            # notices VLC's asynchronous "new input" lines between commands.
            self.sock.settimeout(min(max(remaining, 0.0), 0.2))
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                if collected or remaining <= 0:
                    break
                continue
            except BlockingIOError:
                break
            except OSError as exc:
                raise RcError(str(exc)) from exc
            if not data:
                raise RcError("VLC closed the remote-control connection")
            collected.extend(self._feed(data))
            if remaining <= 0:
                continue  # non-blocking: keep draining while data is ready
            if collected and remaining <= 0.05:
                break
        return collected

    def pump(self, wait: float = 0.0) -> list[str]:
        try:
            return self._read(wait)
        except RcError:
            raise
        except OSError as exc:
            raise RcError(str(exc)) from exc

    def _command(self, cmd: str, match, timeout: float | None = None) -> tuple[str | None, list[str]]:
        if not self.sock:
            raise RcError("not connected")
        try:
            self.sock.sendall((cmd + "\n").encode("utf-8"))
        except OSError as exc:
            raise RcError(str(exc)) from exc
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        lines: list[str] = []
        while time.monotonic() < deadline:
            try:
                lines.extend(self._read(0.08))
            except RcError:
                raise
            for line in lines:
                result = match(line)
                if result is not None:
                    return result, lines
            if any("returned" in line for line in lines) and match is None:
                return None, lines
        return None, lines

    def get_time(self) -> int:
        result, _ = self._command("get_time", lambda l: l.strip() if re.fullmatch(r"-?\d+", l.strip()) else None)
        if result is None:
            raise RcError("VLC did not report the playback position")
        return int(result)

    def get_length(self) -> int:
        result, _ = self._command("get_length", lambda l: l.strip() if re.fullmatch(r"-?\d+", l.strip()) else None)
        if result is None:
            raise RcError("VLC did not report the video length")
        return int(result)

    def get_title(self) -> str:
        def match(line: str):
            if line.startswith("status change:"):
                return None
            if line.startswith("get_title:") or line.startswith("|") or line.startswith("+"):
                return None
            return line.strip() or None
        result, _ = self._command("get_title", match)
        return result or ""

    def seek(self, seconds: float) -> None:
        value = f"{float(seconds):.3f}".rstrip("0").rstrip(".")
        self._command("seek " + value, lambda l: l if l.startswith("seek:") else None, timeout=0.8)

    def seek_percent(self, percent: float) -> None:
        """Seek to a position given as a percentage of the video length."""
        value = max(0.0, min(100.0, float(percent)))
        self._command("seek " + f"{value:.6f}" + "%",
                      lambda l: l if l.startswith("seek:") else None, timeout=0.8)

    def _rate_command(self, action: str) -> bool:
        """Send oldrc faster/slower/normal and report whether VLC accepted it."""
        def match(line: str):
            if "returned" in line or "Press pause" in line:
                return line
            return None

        result, _ = self._command(action, match, timeout=0.5)
        if not result or "Press pause" in result:
            return False
        found = re.search(r"returned\s+(\d+)", result)
        if not found or found.group(1) != "0":
            return False
        try:
            self.pump(0.05)  # pick up the asynchronous "new rate" status line
        except RcError:
            pass
        return True

    def faster(self) -> bool:
        return self._rate_command("faster")

    def slower(self) -> bool:
        return self._rate_command("slower")

    def normal_speed(self) -> bool:
        return self._rate_command("normal")

    def stats_frames(self) -> int | None:
        """Number of frames displayed so far, from VLC's stats command."""
        lines: list[str] = []

        def match(line: str):
            lines.append(line)
            return line if "end of statistical info" in line else None

        self._command("stats", match, timeout=0.8)
        for line in lines:
            found = re.search(r"frames displayed\s*:\s*(\d+)", line)
            if found:
                return int(found.group(1))
        return None

    def start_lua_cli(self) -> bool:
        """Ask a running VLC's oldrc to load its Lua CLI interface at runtime."""
        result, _ = self._command(
            "intf luacli",
            lambda l: l.strip() if l.strip().startswith("intf:") else None,
            timeout=0.8,
        )
        return bool(result and "returned 0" in result)

    def _toggle_pause(self, want_paused: bool, timeout: float = 0.45) -> bool:
        """Toggle pause and wait for VLC to report the requested state."""
        if self.paused == want_paused:
            return True
        pause_match = lambda l: l if l.startswith("pause:") else None
        self._command("pause", pause_match, timeout=0.8)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                self.pump(0.04)
            except RcError:
                break
            if self.paused == want_paused:
                return True
            self.status()
            if self.paused == want_paused:
                return True
        return self.paused == want_paused

    def pause_if_playing(self) -> bool:
        """Pause VLC if it is playing; return True when it was paused by us."""
        if self.is_paused():
            return False
        self._toggle_pause(True)
        return True

    def pause_now(self) -> None:
        """Pause VLC right after a resume."""
        self._toggle_pause(True)

    def status(self) -> str:
        text, _ = self._command("status", lambda l: l if l.startswith("status:") else None, timeout=0.8)
        return text or ""

    def is_paused(self) -> bool:
        """Ask VLC for its state; cached flag is updated from status lines."""
        self.status()
        return self.paused

    def resume_if_paused(self) -> bool:
        """Unpause VLC if needed; return True when playback was resumed."""
        if not self.is_paused():
            return False
        self._toggle_pause(False)
        return True


# ---------------------------------------------------------------------------
# Toast HUD (tkinter, optional)
# ---------------------------------------------------------------------------

HUD_GWL_EXSTYLE = -20
HUD_GWL_STYLE = -16
HUD_WS_EX_NOACTIVATE = 0x08000000
HUD_WS_EX_TOOLWINDOW = 0x00000080
HUD_WS_EX_TRANSPARENT = 0x00000020
HUD_WS_POPUP = 0x80000000
HUD_WS_VISIBLE = 0x10000000
GA_ROOT = 2
HUD_SEP = "  |  "


def split_hud_text(text: str) -> tuple[str, str]:
    """Split a bar line into its highlighted status and the muted key hints."""
    if HUD_SEP in text:
        status, rest = text.split(HUD_SEP, 1)
        return status, HUD_SEP + rest
    return text, ""


# Key chips shown on the bar: label -> hotkey id used by dispatch_hotkey().
BAR_KEY_IDS = {
    "B": HOTKEY_A, "N": HOTKEY_SAVE, "V": HOTKEY_CANCEL, "M": HOTKEY_PREVIEW,
    "C": HOTKEY_PICKER, "F": HOTKEY_FULL, "A": HOTKEY_ALL,
    "Esc": HOTKEY_CLOSE, "Enter": HOTKEY_ENTER, "L": HOTKEY_LOOP_DETECTED,
}


# Loop-edge buttons on the bar: marker token -> widget type; each widget is a
# horizontal + / - pair that fires the matching bar-only action ids.
STEP_MARKERS = {"[±S]": STEP_START, "[±E]": STEP_END}
STEPPER_ACTIONS = {
    STEP_START: (HOTKEY_START_PLUS, HOTKEY_START_MINUS),
    STEP_END: (HOTKEY_END_PLUS, HOTKEY_END_MINUS),
}
_STEP_SPLIT_RE = re.compile(r"(\[±[SE]\])")


def hud_segments(text: str) -> tuple[str, list[tuple[str, int | None]]]:
    """Split a bar line into its status and clickable key chips.

    Returns (status, items). Each item is (label_text, hotkey_id or None):
    a hint segment that starts with a FastClip key becomes a clickable chip
    followed by the rest of the hint as plain text; all other text stays plain.
    """
    text = text or ""
    if HUD_SEP not in text:
        return text, []
    parts = text.split(HUD_SEP)
    items: list[tuple[str, int | None]] = []
    for seg in parts[1:]:
        items.append((HUD_SEP, None))
        seg = seg.strip()
        if not seg:
            continue
        if seg.startswith("Left/Right"):
            items.append(("Left", HOTKEY_LEFT))
            items.append((" ", None))
            items.append(("Right", HOTKEY_RIGHT))
            rest = seg[len("Left/Right"):]
            if rest:
                items.append((rest, None))
            continue
        match = re.match(r"^([A-Za-z]+)(\s+.*)?$", seg)
        if match and match.group(1) in BAR_KEY_IDS:
            items.append((match.group(1), BAR_KEY_IDS[match.group(1)]))
            if match.group(2):
                items.append((match.group(2), None))
        else:
            items.append((seg, None))
    return parts[0], items


class Hud:
    """Slim always-on overlay bar pinned near the top of the active VLC window.

    The bar shows a pinned, context-sensitive line (current state plus only the
    keys that make sense right now). Every key on the bar is a clickable chip,
    so the same actions work with the mouse alone. Short toast messages
    temporarily replace it and then the bar comes back. It hides itself while
    VLC is not the foreground window and never takes keyboard focus away from
    VLC.
    """

    def __init__(self, enabled: bool = True):
        self.enabled = False
        self.on_action = None
        self._pinned_text = ""
        self._pinned_color = "#4ade80"
        self._toast_until: float | None = None
        self._showing = False
        self._rendered_text = ""
        self._rendered_color = ""
        self._rendered_rect: tuple[int, int, int, int] | None = None
        self._cached_rect: tuple[int, int, int, int] | None = None
        self._last_rect_check = 0.0
        self._tk = None
        self._root = None
        self._overlay = None
        self._frame = None
        self._accent = None
        self._status_label = None
        self._hint_label = None
        self._transport_overlay = None
        self._transport_frame = None
        self._transport = None
        self._transport_buttons: dict[int, object] = {}
        self._transport_loop_buttons: dict[float, object] = {}
        self._transport_paused = False
        self._transport_rate = 1.0
        self._transport_loop_seconds: float | None = None
        self._transport_loop_hint: float | None = None
        self._transport_state = None
        self._transport_showing = False
        self._transport_last_pointer: tuple[int, int] | None = None
        self._transport_idle_until = 0.0
        if not enabled:
            return
        try:
            import tkinter as tk
            self._tk = tk
            root = tk.Tk()
            root.withdraw()
            root.title("FastClip")
            overlay = tk.Toplevel(root)
            overlay.withdraw()
            overlay.overrideredirect(True)
            overlay.attributes("-topmost", True)
            try:
                overlay.attributes("-alpha", 0.88)
            except tk.TclError:
                pass
            frame = tk.Frame(overlay, bg="#0b0f17", padx=11, pady=4,
                             highlightthickness=1, highlightbackground="#334155")
            frame.pack(fill="both", expand=True)
            accent = tk.Frame(frame, bg="#4ade80", width=3)
            accent.pack(side="left", fill="y", padx=(0, 9))
            body = tk.Frame(frame, bg="#0b0f17")
            body.pack(side="left", fill="both", expand=True)
            row = tk.Frame(body, bg="#0b0f17")
            row.pack(side="top", anchor="center")
            overlay.update_idletasks()
            self._root = root
            self._overlay = overlay
            self._frame = frame
            self._accent = accent
            self._body = body
            self._row = row
            self._status_label = None
            self._hint_label = None
            # The transport controls live in their own separate, hidden bar
            # that pops up while the mouse moves and hides when it rests.
            transport_overlay = tk.Toplevel(root)
            transport_overlay.withdraw()
            transport_overlay.overrideredirect(True)
            transport_overlay.attributes("-topmost", True)
            try:
                transport_overlay.attributes("-alpha", 0.88)
            except tk.TclError:
                pass
            transport_frame = tk.Frame(transport_overlay, bg="#0b0f17",
                                       padx=11, pady=4,
                                       highlightthickness=1,
                                       highlightbackground="#334155")
            transport_frame.pack(fill="both", expand=True)
            transport_row = tk.Frame(transport_frame, bg="#0b0f17")
            transport_row.pack(side="top", anchor="center")
            self._transport_overlay = transport_overlay
            self._transport_frame = transport_frame
            self._transport = transport_row
            self._build_transport()
            transport_overlay.update_idletasks()
            self._transport_hwnd = int(transport_overlay.winfo_id())
            overlay.update_idletasks()
            self._overlay_hwnd = int(overlay.winfo_id())
            self._apply_noactivate()
            self.enabled = True
        except Exception:
            logger.exception("HUD unavailable")
            self.enabled = False

    def _apply_noactivate(self, overlay=None) -> None:
        if not self.enabled:
            return
        target = overlay if overlay is not None else self._overlay
        if target is None:
            return
        try:
            hwnd = user32.GetAncestor(target.winfo_id(), GA_ROOT) or target.winfo_id()
            if target is self._overlay:
                self._overlay_hwnd = int(hwnd)
            ex_style = user32.GetWindowLongPtrW(hwnd, HUD_GWL_EXSTYLE)
            # Keep VLC focused (NOACTIVATE) but accept mouse clicks on the
            # key chips (no WS_EX_TRANSPARENT).
            user32.SetWindowLongPtrW(
                hwnd, HUD_GWL_EXSTYLE,
                (ex_style | HUD_WS_EX_NOACTIVATE | HUD_WS_EX_TOOLWINDOW)
                & ~HUD_WS_EX_TRANSPARENT,
            )
        except Exception:
            logger.debug("could not set HUD window style", exc_info=True)

    def _target_rect(self) -> tuple[int, int, int, int] | None:
        """Largest visible window of the VLC process that currently has focus."""
        try:
            _hwnd, pid, name = foreground_window_info()
            if name.lower() == "vlc.exe" and pid:
                rects = pid_window_rects(pid)
                if rects:
                    return max(rects, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))
        except Exception:
            logger.debug("could not find the VLC window", exc_info=True)
        return None

    def _reposition(self, vlc_rect: tuple[int, int, int, int] | None = None) -> None:
        self._overlay.update_idletasks()
        self._frame.update_idletasks()
        width = max(160, self._frame.winfo_reqwidth() + 2)
        height = max(28, self._frame.winfo_reqheight() + 2)
        sw = self._root.winfo_screenwidth()
        sh = self._root.winfo_screenheight()
        if vlc_rect:
            left, top, right, bottom = vlc_rect
            win_w, win_h = right - left, bottom - top
            x = left + max(0, (win_w - width) // 2)
            fullscreen = win_w >= sw - 4 and win_h >= sh - 4
            y = top + (8 if fullscreen else 28)
        else:
            x = max(0, (sw - width) // 2)
            y = 8
        x = max(0, min(x, sw - width))
        y = max(0, min(y, sh - height))
        self._overlay.geometry(f"{width}x{height}+{x}+{y}")

    def _fire(self, ident: int) -> None:
        """Run a bar key chip click (queued as the same action as that key)."""
        delta = SEEK_ACTION_DELTAS.get(ident)
        if delta is not None and delta < 0:
            # Clicking a minus seek reveals only its own loop button underneath.
            self._transport_loop_hint = abs(float(delta))
            self._apply_transport_loop_buttons()
        callback = self.on_action
        if callback is None:
            return
        try:
            callback(ident)
        except Exception:
            logger.debug("HUD action failed", exc_info=True)

    def _add_stepper(self, marker: int) -> None:
        """Add one horizontal + / - pair for a loop edge to the bar row."""
        tk = self._tk
        plus_id, minus_id = STEPPER_ACTIONS[marker]
        box = tk.Frame(self._row, bg="#0b0f17")
        box.pack(side="left", padx=5)
        # Both pairs read [-] [+]: minus first, plus second.
        for symbol, action in (("-", minus_id), ("+", plus_id)):
            btn = tk.Label(box, text=symbol, fg="#f8fafc", bg="#334155",
                           font=("Segoe UI", 9, "bold"), anchor="center",
                           padx=5, pady=0, cursor="hand2")
            btn.pack(side="left", padx=(0, 1))
            btn.bind("<Button-1>", lambda _event, key=action: self._fire(key))
        return box

    def _build_transport(self) -> None:
        """Build the separate mouse-only transport bar."""
        tk = self._tk
        row = self._transport
        buttons = self._transport_buttons

        def make_button(parent, ident: int, text: str,
                        font=("Segoe UI", 9, "bold"), fg="#f8fafc",
                        bg="#334155", padx=5, pady=1):
            btn = tk.Label(parent, text=text, fg=fg, bg=bg, font=font,
                           anchor="center", padx=padx, pady=pady,
                           cursor="hand2")
            btn.bind("<Button-1>", lambda _event, key=ident: self._fire(key))
            buttons[ident] = btn
            return btn

        def add_button(ident: int, text: str, font=("Segoe UI", 9, "bold"),
                       padx=(0, 2)):
            btn = make_button(row, ident, text, font=font)
            btn.pack(side="left", padx=padx)
            return btn

        for seek_ident, seek_text, loop_ident in (
            (HOTKEY_SEEK_M10, "-10s", HOTKEY_LOOP_M10),
            (HOTKEY_SEEK_M5, "-5s", HOTKEY_LOOP_M5),
            (HOTKEY_SEEK_M3, "-3s", HOTKEY_LOOP_M3),
            (HOTKEY_SEEK_M1, "-1s", HOTKEY_LOOP_M1),
        ):
            stack = tk.Frame(row, bg="#0b0f17")
            stack.pack(side="left", padx=(0, 2))
            seek_btn = make_button(stack, seek_ident, seek_text)
            seek_btn.pack(side="top", fill="x")
            loop_btn = make_button(stack, loop_ident, "loop",
                                   font=("Segoe UI", 8, "bold"),
                                   fg="#cbd5e1", bg="#1e293b", padx=5, pady=0)
            # Loop buttons stay hidden until their minus seek is clicked.
            self._transport_loop_buttons[LOOP_ACTION_SECONDS[loop_ident]] = loop_btn
        self._transport_play = add_button(HOTKEY_PLAY_PAUSE, "Pause",
                                          padx=(8, 2))
        for idx, (ident, text) in enumerate((
            (HOTKEY_SEEK_P1, "+1s"), (HOTKEY_SEEK_P3, "+3s"),
            (HOTKEY_SEEK_P5, "+5s"), (HOTKEY_SEEK_P10, "+10s"),
        )):
            add_button(ident, text, padx=(8, 2) if idx == 0 else (0, 2))
        sep = tk.Label(row, text="|", fg="#475569", bg="#0b0f17",
                       font=("Segoe UI", 9))
        sep.pack(side="left", padx=5)
        add_button(HOTKEY_SPEED_SLOWER, "Slower")
        self._rate_label = tk.Label(row, text="1.00x", fg="#e2e8f0",
                                    bg="#0b0f17", font=("Segoe UI", 9, "bold"),
                                    padx=2)
        self._rate_label.pack(side="left")
        add_button(HOTKEY_SPEED_FASTER, "Faster")
        add_button(HOTKEY_SPEED_NORMAL, "1x")

    def _window_bounds(self, win) -> tuple[int, int, int, int]:
        win.update_idletasks()
        left = int(win.winfo_rootx())
        top = int(win.winfo_rooty())
        return (left, top, left + int(win.winfo_width()),
                top + int(win.winfo_height()))

    @staticmethod
    def _point_in_bounds(pointer: tuple[int, int],
                         bounds: tuple[int, int, int, int]) -> bool:
        px, py = pointer
        left, top, right, bottom = bounds
        return left <= px < right and top <= py < bottom

    def _position_transport(self) -> None:
        """Center the separate transport bar just below the clip bar."""
        overlay = getattr(self, "_transport_overlay", None)
        frame = getattr(self, "_transport_frame", None)
        if overlay is None or frame is None:
            return
        self._transport_overlay.update_idletasks()
        self._transport_frame.update_idletasks()
        width = max(120, self._transport_frame.winfo_reqwidth() + 2)
        height = max(28, self._transport_frame.winfo_reqheight() + 2)
        left, top, right, bottom = self._window_bounds(self._overlay)
        sw = self._root.winfo_screenwidth()
        sh = self._root.winfo_screenheight()
        x = left + max(0, ((right - left) - width) // 2)
        y = bottom + 6
        x = max(0, min(x, sw - width))
        y = max(0, min(y, sh - height))
        self._transport_overlay.geometry(f"{width}x{height}+{x}+{y}")
        self._transport_overlay.update_idletasks()

    def _show_transport(self) -> None:
        if getattr(self, "_transport_overlay", None) is None:
            return
        self._position_transport()
        self._transport_overlay.deiconify()
        self._apply_noactivate(self._transport_overlay)
        try:
            self._transport_overlay.lift()
            self._transport_overlay.attributes("-topmost", True)
        except Exception:
            logger.debug("transport lift failed", exc_info=True)
        self._transport_showing = True

    def _hide_transport(self) -> None:
        if getattr(self, "_transport_overlay", None) is None:
            return
        self._transport_idle_until = 0.0
        if self._transport_showing:
            try:
                self._transport_overlay.withdraw()
            except Exception:
                logger.debug("transport withdraw failed", exc_info=True)
        self._transport_showing = False

    def _apply_transport_loop_buttons(self) -> None:
        """Show the loop button only under the selected minus seek button."""
        if not getattr(self, "_transport_loop_buttons", None):
            return
        hint = self._transport_loop_hint
        active = self._transport_loop_seconds
        try:
            for seconds, btn in self._transport_loop_buttons.items():
                selected = hint is not None and abs(seconds - float(hint)) < 1e-6
                if selected:
                    is_active = (active is not None
                                 and abs(float(active) - seconds) < 1e-6)
                    btn.config(text=f"loop {seconds:g}s",
                               bg="#a855f7" if is_active else "#1e293b",
                               fg="#ffffff" if is_active else "#cbd5e1")
                    if btn.winfo_manager() != "pack":
                        btn.pack(side="top", fill="x", pady=(1, 0))
                elif btn.winfo_manager() == "pack":
                    btn.pack_forget()
            if self._transport_showing:
                self._position_transport()
        except Exception:
            logger.debug("transport loop buttons failed", exc_info=True)

    def _update_transport_activity(self, pointer: tuple[int, int] | None = None,
                                   now: float | None = None,
                                   idle_seconds: float = TRANSPORT_IDLE_SECONDS) -> None:
        """Show the transport bar on mouse movement; hide it after a short rest."""
        if getattr(self, "_transport_overlay", None) is None:
            return
        if now is None:
            now = time.monotonic()
        if not self.enabled or not self._showing or not self.is_sticky():
            self._hide_transport()
            return
        if pointer is None:
            try:
                pointer = self._root.winfo_pointerxy()
            except Exception:
                self._hide_transport()
                return
        try:
            px, py = int(pointer[0]), int(pointer[1])
        except (TypeError, ValueError, IndexError):
            self._hide_transport()
            return
        # While the pointer hovers on the transport bar, keep it visible even
        # when the mouse is completely still.
        if self._transport_showing:
            try:
                hovering = self._point_in_bounds(
                    (px, py), self._window_bounds(self._transport_overlay))
            except Exception:
                hovering = False
            if hovering:
                self._transport_idle_until = now + idle_seconds
                self._transport_last_pointer = (px, py)
                return
        previous = self._transport_last_pointer
        self._transport_last_pointer = (px, py)
        moved = (previous is not None
                 and abs(px - previous[0]) + abs(py - previous[1]) >= 2)
        if moved:
            try:
                region = (self._cached_rect if self._cached_rect is not None
                          else self._window_bounds(self._overlay))
                inside = self._point_in_bounds((px, py), region)
                if not inside and self._transport_showing:
                    inside = self._point_in_bounds(
                        (px, py), self._window_bounds(self._transport_overlay))
            except Exception:
                inside = False
            if inside:
                self._transport_idle_until = now + idle_seconds
                if not self._transport_showing:
                    self._show_transport()
            elif self._transport_showing:
                # Moving out does not hide the bar at once: it hides only
                # after the pointer has left it and rests for the idle delay.
                self._transport_idle_until = now + idle_seconds
        if (self._transport_showing and self._transport_idle_until
                and now >= self._transport_idle_until):
            self._hide_transport()

    def _paint(self, text: str, color: str,
               rect: tuple[int, int, int, int] | None) -> None:
        status, items = hud_segments(text)
        tk = self._tk
        for child in self._row.winfo_children():
            child.destroy()
        self._status_label = None
        for chunk in _STEP_SPLIT_RE.split(status):
            if not chunk:
                continue
            marker = STEP_MARKERS.get(chunk)
            if marker is not None:
                self._add_stepper(marker)
                continue
            lbl = tk.Label(self._row, text=chunk, fg=color, bg="#0b0f17",
                           font=("Segoe UI", 10, "bold"), anchor="w")
            lbl.pack(side="left")
            if self._status_label is None:
                self._status_label = lbl
        self._hint_label = None
        for label_text, ident in items:
            if ident is None:
                lbl = tk.Label(self._row, text=label_text, fg="#cbd5e1", bg="#0b0f17",
                               font=("Segoe UI", 10), anchor="w")
            else:
                lbl = tk.Label(self._row, text=label_text, fg="#f8fafc", bg="#334155",
                               font=("Segoe UI", 9, "bold"), anchor="center",
                               padx=6, pady=1, cursor="hand2")
                lbl.bind("<Button-1>", lambda _event, key=ident: self._fire(key))
                if self._hint_label is None:
                    self._hint_label = lbl
            lbl.pack(side="left")
        self._accent.config(bg=color)
        self._reposition(rect)
        if self._transport_showing:
            self._position_transport()
        self._overlay.deiconify()
        self._apply_noactivate()
        self._overlay.lift()
        self._overlay.attributes("-topmost", True)
        self._root.update()
        self._showing = True
        self._rendered_text = text
        self._rendered_color = color
        self._rendered_rect = rect

    def _withdraw(self) -> None:
        self._hide_transport()
        if self._showing:
            try:
                self._overlay.withdraw()
                self._root.update_idletasks()
            except Exception:
                logger.debug("HUD withdraw failed", exc_info=True)
        self._showing = False
        self._rendered_text = ""
        self._rendered_color = ""
        self._rendered_rect = None

    def show(self, text: str, color: str = "#4ade80", sticky: bool = False,
             duration: float = 2.8) -> None:
        if not self.enabled:
            return
        try:
            now = time.monotonic()
            rect = self._target_rect()
            self._cached_rect = rect
            self._last_rect_check = now
            if sticky:
                self._pinned_text = text
                self._pinned_color = color
                self._toast_until = None
                if rect is not None:
                    self._paint(text, color, rect)
                else:
                    self._withdraw()
            else:
                self._hide_transport()
                self._toast_until = now + duration
                self._paint(text, color, rect)
        except Exception:
            logger.exception("HUD show failed")

    def set_bar(self, text: str, color: str = "#4ade80") -> None:
        """Set the persistent bar shown whenever no toast is on screen."""
        if not self.enabled:
            return
        text = text or ""
        color = color or "#4ade80"
        if text != self._pinned_text or color != self._pinned_color:
            self._pinned_text = text
            self._pinned_color = color

    def set_transport(self, paused: bool | None = None, rate: float | None = None,
                      loop_seconds: float | None | object = _UNSET) -> None:
        """Update the transport play label, speed and active loop button."""
        if not self.enabled or not getattr(self, "_transport_buttons", None):
            return
        if paused is not None:
            self._transport_paused = bool(paused)
        if rate is not None:
            try:
                rate_value = float(rate)
            except (TypeError, ValueError):
                rate_value = 1.0
            self._transport_rate = max(0.01, rate_value)
        if loop_seconds is not _UNSET:
            if loop_seconds is None:
                self._transport_loop_seconds = None
            else:
                try:
                    value = float(loop_seconds)
                except (TypeError, ValueError):
                    value = 0.0
                self._transport_loop_seconds = value if value > 0 else None
        active = self._transport_loop_seconds
        if active is not None and self._transport_loop_hint is None:
            self._transport_loop_hint = float(active)
        hint = self._transport_loop_hint
        state = (self._transport_paused, round(self._transport_rate, 3),
                 None if active is None else round(float(active), 3),
                 None if hint is None else round(float(hint), 3))
        if state == self._transport_state:
            return
        self._transport_state = state
        try:
            self._transport_play.config(text="Play" if self._transport_paused else "Pause")
            self._rate_label.config(text=f"{self._transport_rate:.2f}x")
            self._apply_transport_loop_buttons()
        except Exception:
            logger.debug("transport update failed", exc_info=True)

    def cancel_toast(self) -> None:
        """Drop a transient message so the pinned bar shows again on next tick."""
        self._toast_until = None

    def hide(self) -> None:
        if not self.enabled:
            return
        self._toast_until = None
        self._pinned_text = ""
        self._withdraw()

    def is_sticky(self) -> bool:
        if not self.enabled or not self._showing:
            return False
        if self._toast_until is not None and time.monotonic() < self._toast_until:
            return False
        return bool(self._pinned_text)

    def tick(self) -> None:
        if not self.enabled:
            return
        try:
            self._root.update()
            now = time.monotonic()
            if now - self._last_rect_check >= 0.2:
                self._last_rect_check = now
                self._cached_rect = self._target_rect()
            rect = self._cached_rect
            toast = self._toast_until is not None and now < self._toast_until
            if toast:
                self._hide_transport()
                if rect is not None and self._showing and self._rendered_rect != rect:
                    self._reposition(rect)
                    self._rendered_rect = rect
                return
            self._toast_until = None
            if rect is not None and self._pinned_text:
                if (not self._showing
                        or self._rendered_text != self._pinned_text
                        or self._rendered_color != self._pinned_color):
                    self._paint(self._pinned_text, self._pinned_color, rect)
                elif self._rendered_rect != rect:
                    self._reposition(rect)
                    if self._transport_showing:
                        self._position_transport()
                    self._rendered_rect = rect
                self._update_transport_activity(now=now)
            elif self._showing:
                self._withdraw()
        except Exception:
            logger.debug("HUD tick failed", exc_info=True)

    def close(self) -> None:
        if not self.enabled:
            return
        try:
            self._root.destroy()
        except Exception:
            pass
        self.enabled = False


user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
]
user32.SetWindowPos.restype = wintypes.BOOL
EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL


def pid_window_rects(pid: int) -> list[tuple[int, int, int, int]]:
    """Visible top-level windows of a process as (left, top, right, bottom)."""
    if not pid:
        return []
    rects: list[tuple[int, int, int, int]] = []

    def _callback(hwnd, _lparam):
        wpid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value == pid and user32.IsWindowVisible(hwnd):
            rect = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                if rect.right - rect.left > 80 and rect.bottom - rect.top > 80:
                    rects.append((rect.left, rect.top, rect.right, rect.bottom))
        return True

    user32.EnumWindows(EnumWindowsProc(_callback), 0)
    return rects


# ---------------------------------------------------------------------------
# Worker core
# ---------------------------------------------------------------------------

@dataclass
class ClipJob:
    number: int
    start: int | float
    end: int | float
    output: Path
    proc: subprocess.Popen
    log_path: Path
    cmd: list[str]
    video: str = ""


@dataclass
class ClipEntry:
    number: int
    start: int | float
    end: int | float
    file: str


def clips_file_path(data_dir: Path, video_path: str) -> Path:
    key = hashlib.sha1(video_path.lower().encode("utf-8")).hexdigest()[:12]
    return data_dir / f"clips-{key}.tsv"


def load_clips(path: Path | None) -> list[ClipEntry]:
    entries: list[ClipEntry] = []
    if not path:
        return entries
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        try:
            number = int(parts[0])
            start, end = float(parts[1]), float(parts[2])
            if not (math.isfinite(start) and math.isfinite(end)):
                continue
        except ValueError:
            continue
        start, end = tidy_seconds(start), tidy_seconds(end)
        if number > 0 and end > start >= 0:
            entries.append(ClipEntry(number=number, start=start, end=end, file=parts[3].strip()))
    entries.sort(key=lambda c: c.number)
    return entries


def save_clips(path: Path | None, entries: list[ClipEntry]) -> None:
    if not path:
        return
    lines = [
        f"{entry.number}\t{fmt_seconds(entry.start)}\t{fmt_seconds(entry.end)}\t"
        f"{sanitise_value(entry.file)}"
        for entry in sorted(entries, key=lambda c: c.number)
    ]
    write_text_atomic(path, "\n".join(lines) + ("\n" if lines else ""))


class FastClipWorker:
    def __init__(self, data_dir: Path, settings: dict, rc: RcClient,
                 hud: Hud, on_state=None, on_finished=None,
                 active_pid: int = 0, discover_fn=None, discover_cli_fn=None):
        self.data_dir = data_dir
        self.settings = settings
        self.rc = rc
        self.hud = hud
        self.on_state = on_state
        self.on_finished = on_finished
        self.active_pid: int | None = active_pid
        self._clients: dict[int, RcClient] = {}
        self._client_paths: dict[int, str] = {}
        self._activated: set[tuple[int, str]] = set()
        self.discover_fn = discover_fn
        self.discover_cli_fn = discover_cli_fn
        self._cli_ports: dict[int, int] = {}
        self._multi_instance = discover_fn is not None
        self._last_instance_scan = 0.0
        self._register_client(active_pid, rc)

        self.video_path: str | None = None
        self.video_activated: bool = False
        self._started_at: float = time.time()
        self._last_activate_seen: tuple[str, str] | None = None
        self._video_changed_at: float = 0.0
        self.a: int | None = None
        self.last_range: tuple[int, int] | None = None
        self.last_saved: bool = False
        self.last_clip_number: int | None = None
        self.last_file: str | None = None
        self.last_action: str = "Waiting for a video"
        self.message: str = ""
        self.status: str = "running"
        self.preview_active: bool = False
        self.preview_guard_until: float = 0.0
        self.quick_loop_range: tuple[float, float] | None = None
        self.quick_loop_seconds: float | None = None
        self.quick_loop_guard_until: float = 0.0
        self.picker_open: bool = False
        self.picker_index: int = 0
        self.clip_play_mode: str = ""          # "", "full", "all"
        self.clip_play_entries: list[ClipEntry] = []
        self.clip_play_index: int = 0
        self.clip_play_guard_until: float = 0.0
        self.clip_play_time: int | None = None
        self.detected_clip: ClipEntry | None = None
        self._frame_fps_path: str | None = None
        self._frame_fps: float | None = None
        self._duration_path: str | None = None
        self._duration_s: float | None = None
        self._frame_pos_ms: float | None = None
        self._frame_offset: float | None = None
        self._frame_last_frames: int | None = None
        self.jobs: list[ClipJob] = []
        self.clips: list[ClipEntry] = []
        self.clips_path: Path | None = None
        self._last_heartbeat = 0.0
        self._last_preview_poll = 0.0
        self._last_quick_poll = 0.0
        self._last_play_poll = 0.0
        self._last_detect_poll = 0.0
        self._last_hint_check = 0.0
        self._last_activate_check = 0.0
        self._last_input_poll = 0.0
        self._last_request_check = 0.0
        self._request_file = data_dir / "request.ini"
        self._last_request_nonce = ""
        try:
            self._request_file.unlink()
        except OSError:
            pass

    # -- multiple VLC windows -------------------------------------------
    def _register_client(self, pid: int, rc: RcClient) -> None:
        self._clients[pid] = rc
        rc.on_new_input = lambda path, pid=pid: self._on_client_input(pid, path)

    def _on_client_input(self, pid: int, path: str) -> None:
        self._client_paths[pid] = path
        if pid != self.active_pid:
            return
        self._activated = {pair for pair in self._activated if pair[0] != pid}
        self.on_new_input(path)

    def drop_client(self, pid: int) -> None:
        client = self._clients.pop(pid, None)
        self._client_paths.pop(pid, None)
        self._cli_ports.pop(pid, None)
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        if pid == self.active_pid:
            self.active_pid = None
            self.rc = None
            self.quick_loop_range = None
            self.quick_loop_seconds = None
            self.quick_loop_guard_until = 0.0

    def _reset_frame_state(self) -> None:
        self._frame_pos_ms = None
        self._frame_offset = None
        self._frame_last_frames = None
        self._frame_fps_path = None
        self._frame_fps = None
        self._duration_path = None
        self._duration_s = None

    def _forget_frame_position(self) -> None:
        self._frame_pos_ms = None
        self._frame_last_frames = None

    def _clear_quick_loop(self) -> bool:
        """Stop the repeating transport loop without touching playback."""
        had_loop = self.quick_loop_range is not None
        self.quick_loop_range = None
        self.quick_loop_seconds = None
        self.quick_loop_guard_until = 0.0
        self._last_quick_poll = 0.0
        return had_loop

    def _clear_video(self) -> None:
        self.video_path = None
        self.video_activated = False
        self._reset_frame_state()
        self.a = None
        self.last_range = None
        self.last_saved = False
        self.last_clip_number = None
        self.last_file = None
        self.preview_active = False
        self.preview_guard_until = 0.0
        self.quick_loop_range = None
        self.quick_loop_seconds = None
        self.quick_loop_guard_until = 0.0
        self._last_quick_poll = 0.0
        self.picker_open = False
        self.clip_play_mode = ""
        self.clip_play_entries = []
        self.clip_play_index = 0
        self.clip_play_guard_until = 0.0
        self.clip_play_time = None
        self.detected_clip = None
        self.clips = []
        self.clips_path = None
        self.last_action = "Waiting for a video"
        self.message = "Ready"
        hide_hud = getattr(self.hud, "hide", None)
        if hide_hud is not None:
            hide_hud()
        self.save_state()

    def switch_vlc(self, pid: int, path: str | None = None) -> bool:
        """Make one VLC window the target of FastClip commands."""
        if pid not in self._clients:
            return False
        if pid == self.active_pid and path is None:
            return False
        if pid != self.active_pid:
            # Stop playback state on the old window without sending commands
            # to the new one.
            self.preview_active = False
            self.preview_guard_until = 0.0
            self.quick_loop_range = None
            self.quick_loop_seconds = None
            self.quick_loop_guard_until = 0.0
            self._last_quick_poll = 0.0
            self._stop_clip_play(quiet=True)
            self.picker_open = False
            self.detected_clip = None
            self._last_detect_poll = 0.0
            self._forget_frame_position()
            self.active_pid = pid
            self.rc = self._clients[pid]
        if path is None:
            path = self._client_paths.get(pid)
        if not path:
            path = uri_to_path(getattr(self.rc, "last_uri", "") or "")
        if path:
            self._client_paths[pid] = path
            if path != self.video_path:
                self.on_new_input(path)
                self.video_activated = (pid, path) in self._activated
                if self.video_activated:
                    self.last_action = "FastClip active: " + os.path.basename(path)
                    self.message = "Ready"
                self.save_state()
            else:
                active = (pid, path) in self._activated
                if active != self.video_activated:
                    self.video_activated = active
                    self.save_state()
        elif self.video_path:
            self._clear_video()
        self._refresh_bar()
        return True

    def sync_vlc_instances(self) -> None:
        """Discover every VLC window's own RC port and follow the focused one."""
        if not self.discover_fn:
            return
        try:
            ports = dict(self.discover_fn() or {})
        except Exception:
            logger.debug("VLC instance discovery failed", exc_info=True)
            return
        if self.discover_cli_fn is not None:
            try:
                self._cli_ports = {int(pid): int(port) for pid, port in
                                   dict(self.discover_cli_fn() or {}).items()}
            except Exception:
                logger.debug("VLC CLI discovery failed", exc_info=True)
        if 0 in self._clients and any(pid != 0 for pid in ports):
            self.drop_client(0)
        for pid in list(self._clients):
            if pid not in ports:
                logger.info("VLC instance closed: pid=%s", pid)
                self.drop_client(pid)
        for pid, port in ports.items():
            if pid in self._clients:
                continue
            client = RcClient(RC_HOST, int(port), timeout=0.4)
            if not client.connect(attempts=1):
                continue
            self._register_client(pid, client)
            try:
                client.status()
            except RcError:
                logger.debug("initial status failed for pid=%s", pid, exc_info=True)
            path = uri_to_path(client.last_uri or "")
            if path:
                self._client_paths[pid] = path
            logger.info("VLC instance pid=%s rc=%s video=%s", pid, port, path or "")
        if not self._clients:
            return
        try:
            _hwnd, fg_pid, fg_name = foreground_window_info()
        except Exception:
            fg_pid, fg_name = 0, ""
        if fg_name.lower() == "vlc.exe" and fg_pid in self._clients:
            desired = fg_pid
        elif self.active_pid in self._clients:
            desired = self.active_pid
        else:
            desired = sorted(self._clients)[0]
        if desired != self.active_pid or self.rc is None:
            self.switch_vlc(desired)

    def hotkeys_enabled(self) -> bool:
        """Hotkeys only work when the focused VLC window is our active one."""
        if not self.video_activated:
            return False
        if self.discover_fn is None:
            return True
        if self.active_pid is None:
            return False
        if self.active_pid == 0:
            return True
        try:
            _hwnd, fg_pid, fg_name = foreground_window_info()
        except Exception:
            return True
        return fg_name.lower() == "vlc.exe" and fg_pid == self.active_pid

    def pump_clients(self) -> bool:
        """Drain every VLC RC connection; return False when none is left."""
        for pid, client in list(self._clients.items()):
            try:
                client.pump(0.0)
            except RcError as exc:
                logger.info("RC connection closed (pid=%s): %s", pid, exc)
                self.drop_client(pid)
        if self.active_pid is None and self._clients:
            self.switch_vlc(sorted(self._clients)[0])
        return bool(self._clients)

    # -- state ----------------------------------------------------------
    def _range_saving(self, rng: tuple[int, int] | None) -> ClipJob | None:
        if not rng:
            return None
        for job in self.jobs:
            if (job.start, job.end) == rng and job.video == self.video_path:
                return job
        return None

    def _phase(self) -> str:
        if self.preview_active:
            return "looping"
        if self.clip_play_mode == "all":
            return "playing_all"
        if self.clip_play_mode == "full":
            return "playing_full"
        if self.picker_open:
            return "picking"
        if self.a is not None:
            return "start"
        if self.last_range:
            return "saved" if self.last_saved else "marked"
        return "idle"

    def snapshot(self) -> dict:
        output_dir = ""
        if self.video_path:
            output_dir = clip_paths(self.video_path, self.settings.get("output_folder", "Clips"))[3]
        saving_job = self._range_saving(self.last_range)
        picker_entry = self._picker_entry() if self.picker_open else None
        return {
            "status": self.status,
            "pid": os.getpid(),
            "video": self.video_path or "",
            "activated": "1" if self.video_activated else "0",
            "phase": self._phase(),
            "a": "" if self.a is None else self.a,
            "a_text": "" if self.a is None else fmt_time(self.a),
            "last_start": "" if not self.last_range else self.last_range[0],
            "last_end": "" if not self.last_range else self.last_range[1],
            "last_clip": "" if (self.last_clip_number is None or not self.last_saved) else self.last_clip_number,
            "last_saved": "1" if self.last_saved else "0",
            "last_file": self.last_file or "",
            "saving": str(saving_job.number) if saving_job else "",
            "output_dir": output_dir,
            "clips_file": str(self.clips_path) if self.clips_path else "",
            "last_action": self.last_action,
            "last_result": self.message,
            "preview": "1" if self.preview_active else "0",
            "loop": "1" if self.quick_loop_range else "0",
            "loop_seconds": ("" if self.quick_loop_seconds is None
                             else f"{self.quick_loop_seconds:g}"),
            "picker": "1" if self.picker_open else "0",
            "picker_clip": "" if picker_entry is None else picker_entry.number,
            "detected_clip": "" if self.detected_clip is None else self.detected_clip.number,
            "detected_start": "" if self.detected_clip is None else self.detected_clip.start,
            "detected_end": "" if self.detected_clip is None else self.detected_clip.end,
            "play_mode": self.clip_play_mode,
            "play_clip": (self.clip_play_entries[self.clip_play_index].number
                          if self.clip_play_mode and self.clip_play_entries else ""),
            "play_total": len(self.clip_play_entries) if self.clip_play_mode else "",
            "play_pos": self.clip_play_index + 1 if self.clip_play_mode else "",
            "message": self.message,
            "updated": int(time.time()),
            "version": VERSION,
        }

    def save_state(self) -> None:
        if self.on_state is not None:
            self.on_state(self.snapshot())
            return
        lines = [f"{key}={sanitise_value(value)}" for key, value in self.snapshot().items()]
        write_text_atomic(self.data_dir / "state.ini", "\n".join(lines) + "\n")

    # -- feedback -------------------------------------------------------
    def toast(self, text: str, color: str = "#4ade80", sticky: bool = False,
              duration: float = 2.8) -> None:
        self.hud.show(text, color=color, sticky=sticky, duration=duration)

    def fail(self, text: str) -> None:
        self.last_action = text
        self.message = text
        self.toast("! " + text, color="#f87171")
        self.save_state()

    def _loop_hud(self) -> tuple[str, str]:
        rng = self.last_range or (0, 0)
        start, end = rng
        job = self._range_saving(rng)
        if job:
            return (f"Saving clip {job.number}  |  loop {fmt_time(start)} - {fmt_time(end)}  |  V stop",
                    "#60a5fa")
        if self.last_saved:
            return (f"Loop clip {self.last_clip_number} SAVED  |  {fmt_time(start)} - {fmt_time(end)}  |  N next  |  V stop  |  B new",
                    "#4ade80")
        return (f"Loop  [±S] {fmt_time(start)} - {fmt_time(end)} [±E]"
                f"{HUD_SEP}N save{HUD_SEP}V cancel{HUD_SEP}B new start",
                "#c084fc")

    def _show_loop_hud(self) -> None:
        if not self.preview_active or not self.last_range:
            return
        text, color = self._loop_hud()
        self.toast(text, color=color, sticky=True)

    # -- saved-clip picker and full playback ---------------------------
    def _close_picker(self, quiet: bool = True) -> bool:
        if not self.picker_open:
            return False
        self.picker_open = False
        self.detected_clip = None
        if not quiet:
            self.last_action = "Clip picker closed"
            self.message = "Ready"
            self.toast("Clip picker closed", color="#fbbf24")
            self.save_state()
        return True

    def _stop_clip_play(self, quiet: bool = True) -> bool:
        if not self.clip_play_mode:
            return False
        mode = self.clip_play_mode
        self.clip_play_mode = ""
        self.clip_play_entries = []
        self.clip_play_index = 0
        self.clip_play_guard_until = 0.0
        self.clip_play_time = None
        self.detected_clip = None
        self.message = "Ready"
        if not quiet:
            self.last_action = "Clip playback stopped"
            self.toast("Clip playback stopped  |  playback continues", color="#fbbf24")
            logger.info("clip playback stopped (%s)", mode)
            self.save_state()
        return True

    def _picker_entry(self) -> ClipEntry | None:
        if not self.clips:
            return None
        if self.picker_index < 0:
            self.picker_index = 0
        elif self.picker_index >= len(self.clips):
            self.picker_index = len(self.clips) - 1
        return self.clips[self.picker_index]

    def _picker_hud(self) -> tuple[str, str]:
        entry = self._picker_entry()
        if not entry:
            return ("No saved clips", "#f87171")
        return (
            f"Pick clip {self.picker_index + 1}/{len(self.clips)}  |  "
            f"#{entry.number}  {fmt_time(entry.start)} - {fmt_time(entry.end)}  |  "
            "Left/Right  |  C loop  |  F full  |  A all  |  V close",
            "#60a5fa",
        )

    def _show_picker_hud(self) -> None:
        if not self.picker_open:
            return
        text, color = self._picker_hud()
        self.toast(text, color=color, sticky=True)

    def _clip_play_hud(self) -> tuple[str, str]:
        if not self.clip_play_entries:
            return ("", "#38bdf8")
        entry = self.clip_play_entries[self.clip_play_index]
        remaining = None
        if self.clip_play_time is not None:
            remaining = max(0, entry.end - self.clip_play_time)
        if self.clip_play_mode == "all":
            timer = f"next in {remaining}s  |  " if remaining is not None else ""
            return (
                f"Playing all clips {self.clip_play_index + 1}/{len(self.clip_play_entries)}  |  "
                f"clip #{entry.number}  {fmt_time(entry.start)} - {fmt_time(entry.end)}  |  "
                f"{timer}N next  |  V stop",
                "#38bdf8",
            )
        timer = f"ends in {remaining}s  |  " if remaining is not None else ""
        return (
            f"Playing clip #{entry.number} FULL  |  "
            f"{fmt_time(entry.start)} - {fmt_time(entry.end)}  |  "
            f"{timer}N next  |  V stop",
            "#38bdf8",
        )

    def _show_clip_play_hud(self) -> None:
        if not self.clip_play_mode:
            return
        text, color = self._clip_play_hud()
        self.toast(text, color=color, sticky=True)

    def _bar_hud(self) -> tuple[str, str]:
        """Always-on bar: current state plus only the keys that work right now."""
        if not self.video_path or not self.video_activated:
            return ("", "#4ade80")
        if self.discover_fn is not None:
            try:
                _hwnd, fg_pid, fg_name = foreground_window_info()
                if fg_name.lower() == "vlc.exe" and fg_pid not in self._clients:
                    return ("", "#4ade80")
            except Exception:
                pass
        if self.preview_active and self.last_range:
            return self._loop_hud()
        if self.clip_play_mode and self.clip_play_entries:
            return self._clip_play_hud()
        if self.picker_open:
            return self._picker_hud()
        if self.a is not None:
            return (f"Start A {fmt_time(self.a)}  |  B again = end + loop  |  V cancel",
                    "#fbbf24")
        if self.detected_clip is not None and not self._range_saving(self.last_range):
            entry = self.detected_clip
            count = len(self.clips)
            word = "clip" if count == 1 else "clips"
            return (f"Clip #{entry.number} here  {fmt_time(entry.start)} - {fmt_time(entry.end)}  |  "
                    f"B start / end  |  L loop  |  C {word} ({count})", "#fbbf24")
        if self.last_range:
            start, end = self.last_range
            job = self._range_saving(self.last_range)
            if job:
                return (f"Saving clip {job.number}  |  loop {fmt_time(start)} - {fmt_time(end)}  |  V stop",
                        "#60a5fa")
            if self.last_saved and self.last_clip_number is not None:
                count = len(self.clips)
                word = "clip" if count == 1 else "clips"
                return (f"Clip {self.last_clip_number} saved  {fmt_time(start)} - {fmt_time(end)}  |  "
                        f"M replay  |  C {word} ({count})  |  B new",
                        "#4ade80")
            return (f"Marked  {fmt_time(start)} - {fmt_time(end)}  |  M replay loop  |  N save  |  V discard",
                    "#c084fc")
        count = len(self.clips)
        clips_hint = f"C clips ({count})" if count else "C clips"
        return (f"Ready  |  B start / end = loop  |  {clips_hint}", "#4ade80")

    def _refresh_bar(self) -> None:
        text, color = self._bar_hud()
        setter = getattr(self.hud, "set_bar", None)
        if setter is not None:
            setter(text, color)
        transport = getattr(self.hud, "set_transport", None)
        if transport is not None:
            rc = self.rc
            paused = bool(getattr(rc, "paused", False)) if rc is not None else False
            rate = float(getattr(rc, "rate", 1.0) or 1.0) if rc is not None else 1.0
            transport(paused=paused, rate=rate,
                      loop_seconds=(self.quick_loop_seconds
                                    if self.quick_loop_range is not None else None))

    # -- automatic clip detection while playing --------------------------
    def _clip_at_time(self, seconds: int | None) -> ClipEntry | None:
        if seconds is None:
            return None
        for entry in self.clips:
            if entry.start <= seconds < entry.end:
                return entry
        return None

    def _set_detected_clip(self, entry: ClipEntry | None) -> None:
        old = self.detected_clip
        if entry is None and old is None:
            return
        if (entry is not None and old is not None and entry.number == old.number
                and entry.start == old.start and entry.end == old.end):
            return
        self.detected_clip = entry
        if entry is not None:
            logger.info("clip detected: #%s at %s-%s", entry.number, entry.start, entry.end)
        else:
            logger.info("clip detection cleared")
        self._refresh_bar()

    def check_clip_detection(self) -> None:
        """Show the clip number when playback enters a saved clip, then reset.

        Runs several times a second while VLC plays normally. When the current
        time is inside a saved clip the bar shows that clip and an L loop
        option; when playback moves out of the clip the bar returns to its
        normal state.
        """
        if (not self.video_activated or not self.clips or self.rc is None
                or self.preview_active or self.clip_play_mode or self.picker_open
                or self.quick_loop_range is not None
                or self.a is not None or self._range_saving(self.last_range)):
            self._set_detected_clip(None)
            return
        try:
            current = self.rc.get_time()
        except RcError:
            current = None
        self._set_detected_clip(self._clip_at_time(current))

    def handle_loop_detected(self) -> None:
        """L: loop the saved clip playback just entered (shown on the bar)."""
        entry = self.detected_clip
        if entry is None:
            return
        if not self._require_video():
            return
        self._loop_saved_entry(entry, source="detected")

    def _loop_saved_entry(self, entry: ClipEntry, source: str = "picker") -> None:
        """Loop one saved clip at once (picker C / detected L / next clip)."""
        self._close_picker(quiet=True)
        self.a = None
        self.stop_preview(quiet=True)
        self._stop_clip_play(quiet=True)
        self.detected_clip = None
        self.last_range = (entry.start, entry.end)
        self.last_saved = True
        self.last_clip_number = entry.number
        self.last_file = entry.file
        self.last_action = (f"Looping clip {entry.number}: "
                            f"{fmt_time(entry.start)} - {fmt_time(entry.end)}")
        self.message = "preview loop"
        if self._start_loop(entry.start, entry.end):
            self._show_loop_hud()
            logger.info("%s loop clip %s: %s-%s", source, entry.number, entry.start, entry.end)
        self.save_state()

    def handle_picker_next(self) -> None:
        """C: open the clip picker; press C again to loop the highlighted clip."""
        if not self._require_video():
            return
        if self.picker_open:
            self.handle_picker_play("loop")
            return
        if not self.clips:
            self.fail("No saved clips yet - press B twice, then N to save a clip.")
            return
        if self.preview_active:
            self.stop_preview(quiet=True)
        self._clear_quick_loop()
        self.a = None
        if self.last_range and not self.last_saved:
            self._discard_unsaved()
        self._stop_clip_play(quiet=True)
        self.clips.sort(key=lambda c: c.number)
        start_index = len(self.clips) - 1  # newest saved clip
        if self.last_saved and self.last_clip_number is not None:
            for idx, clip in enumerate(self.clips):
                if clip.number == self.last_clip_number:
                    start_index = idx
                    break
        self.picker_index = start_index
        self.picker_open = True
        entry = self.clips[self.picker_index]
        self.last_action = f"Clip picker open: clip {entry.number}"
        self.message = "picking"
        self._show_picker_hud()
        logger.info("picker open: clip %s (%s/%s)", entry.number,
                    self.picker_index + 1, len(self.clips))
        self.save_state()

    def handle_picker_move(self, delta: int) -> None:
        """Left/Right: move the picker selection (wraps around)."""
        if not self.picker_open:
            return
        if not self.clips:
            self._close_picker(quiet=True)
            self.save_state()
            return
        self.picker_index = (self.picker_index + delta) % len(self.clips)
        entry = self.clips[self.picker_index]
        self.last_action = (f"Picker: clip {entry.number} "
                            f"({self.picker_index + 1}/{len(self.clips)})")
        self.message = "picking"
        self._show_picker_hud()
        self.save_state()

    def handle_picker_close(self) -> None:
        """Esc: close the picker without changing playback."""
        if not self.picker_open:
            return
        self._close_picker(quiet=True)
        self.last_action = "Clip picker closed"
        self.message = "Ready"
        self.toast("Clip picker closed", color="#fbbf24")
        logger.info("picker closed")
        self.save_state()

    def handle_picker_play(self, mode: str) -> None:
        """C (or Enter) = loop pick, F = play pick full once, A = play all clips full."""
        if not self.picker_open:
            return
        if not self._require_video():
            return
        self.clips.sort(key=lambda c: c.number)
        entry = self._picker_entry()
        if not entry:
            self._close_picker(quiet=True)
            self.fail("No saved clips yet - press B twice, then N to save a clip.")
            return
        self._close_picker(quiet=True)
        if mode == "loop":
            self._loop_saved_entry(entry, source="picker")
            return
        if mode not in ("full", "all"):
            self.save_state()
            return
        entries = [entry] if mode == "full" else list(self.clips)
        self.a = None
        self.stop_preview(quiet=True)
        self._clear_quick_loop()
        if self.last_range and not self.last_saved:
            self._discard_unsaved()
        self.clip_play_mode = mode
        self.clip_play_entries = entries
        self.clip_play_index = 0
        first = entries[0]
        self.last_range = (first.start, first.end)
        self.last_saved = True
        self.last_clip_number = first.number
        self.last_file = first.file
        if self._resume_if_paused() is None:
            self._stop_clip_play(quiet=True)
            self.save_state()
            return
        try:
            self.rc.seek(first.start)
        except RcError as exc:
            self._stop_clip_play(quiet=True)
            self.fail("Could not seek VLC: " + str(exc))
            return
        duration = max(1, first.end - first.start)
        self.clip_play_guard_until = time.monotonic() + min(0.9, max(0.2, duration * 0.3))
        self.clip_play_time = first.start
        self._last_play_poll = 0.0
        if mode == "all":
            self.message = "playing all"
            self.last_action = (f"Playing all clips 1/{len(entries)}: "
                                f"clip {first.number} full")
        else:
            self.message = "playing full"
            self.last_action = f"Playing clip {first.number} full"
        self._show_clip_play_hud()
        logger.info("picker play %s: %s clip(s), first #%s at %s",
                    mode, len(entries), first.number, first.start)
        self.save_state()

    def _advance_clip_play(self, current: int) -> None:
        """Called when the current full-play clip has reached its end."""
        mode = self.clip_play_mode
        if not mode or not self.clip_play_entries:
            return
        entry = self.clip_play_entries[self.clip_play_index]
        if mode == "all" and self.clip_play_index + 1 < len(self.clip_play_entries):
            self.clip_play_index += 1
            nxt = self.clip_play_entries[self.clip_play_index]
            self.last_range = (nxt.start, nxt.end)
            self.last_saved = True
            self.last_clip_number = nxt.number
            self.last_file = nxt.file
            try:
                self.rc.seek(nxt.start)
            except RcError as exc:
                self._stop_clip_play(quiet=True)
                self.fail("Could not seek VLC: " + str(exc))
                return
            duration = max(1, nxt.end - nxt.start)
            self.clip_play_guard_until = time.monotonic() + min(0.9, max(0.2, duration * 0.3))
            self.clip_play_time = nxt.start
            self._last_play_poll = 0.0
            self.last_action = (f"Playing all clips {self.clip_play_index + 1}/"
                                f"{len(self.clip_play_entries)}: clip {nxt.number} full")
            logger.info("clip play advance: %s reached %s, jumping to clip %s at %s",
                        current, entry.end, nxt.number, nxt.start)
            self._show_clip_play_hud()
            self.save_state()
            return
        count = len(self.clip_play_entries)
        self._stop_clip_play(quiet=True)
        if mode == "all":
            word = "clip" if count == 1 else "clips"
            self.last_action = f"Played all {count} {word} fully"
            text = f"Played all {count} {word} fully  |  playback continues"
        else:
            self.last_action = f"Played clip #{entry.number} full"
            text = f"Played clip #{entry.number} full  |  playback continues"
        self.message = "ok"
        self.toast(text, color="#4ade80")
        logger.info(self.last_action)
        self.save_state()

    # -- video / point logic -------------------------------------------
    def on_new_input(self, path: str) -> None:
        if path == self.video_path:
            return
        self.video_path = path
        self._reset_frame_state()
        if self.active_pid is not None:
            self._client_paths[self.active_pid] = path
        self.video_activated = False
        self._video_changed_at = time.time()
        self.a = None
        self.last_range = None
        self.last_saved = False
        self.last_clip_number = None
        self.last_file = None
        self.preview_active = False
        self.preview_guard_until = 0.0
        self.quick_loop_range = None
        self.quick_loop_seconds = None
        self.quick_loop_guard_until = 0.0
        self._last_quick_poll = 0.0
        self.picker_open = False
        self.clip_play_mode = ""
        self.clip_play_entries = []
        self.clip_play_index = 0
        self.clip_play_guard_until = 0.0
        self.clip_play_time = None
        self.detected_clip = None
        self._last_detect_poll = 0.0
        self.clips_path = clips_file_path(self.data_dir, path)
        self.clips = load_clips(self.clips_path)
        if self.clips and self.active_pid is not None:
            # A video that already has saved clips starts automatically: show
            # its bar and enable its keys without clicking View > FastClip.
            self._activated.add((self.active_pid, path))
            self.video_activated = True
            self.last_action = "FastClip active: " + os.path.basename(path)
        else:
            self.last_action = "Video: " + os.path.basename(path)
        self.message = "Ready"
        hide_hud = getattr(self.hud, "hide", None)
        if hide_hud is not None:
            hide_hud()
        else:
            cancel_toast = getattr(self.hud, "cancel_toast", None)
            if cancel_toast is not None:
                cancel_toast()
        logger.info("video: %s (%d saved clip(s) listed)", path, len(self.clips))
        self.save_state()

    def apply_video_hint(self) -> None:
        """Use the panel's current-video hint when RC has not reported one yet.

        A hint written *after* the last known video change also switches the
        video: opening View > FastClip on another video is a strong signal that
        the old video's clips must not stay on screen.
        """
        info = read_video_hint_info(self.data_dir)
        if not info:
            return
        if self._multi_instance and self.video_path:
            return
        path, updated = info
        if self.video_path:
            if path == self.video_path:
                return
            if updated <= self._video_changed_at:
                return
        logger.info("video from panel hint: %s", path)
        self.on_new_input(path)

    def _resolve_activation_pid(self, path: str) -> int | None:
        """Which VLC window did the panel click come from?"""
        try:
            _hwnd, fg_pid, fg_name = foreground_window_info()
        except Exception:
            fg_pid, fg_name = 0, ""
        fg_is_vlc = fg_name.lower() == "vlc.exe" and fg_pid in self._clients
        if fg_is_vlc:
            known = self._client_paths.get(fg_pid)
            if not known or same_path(known, path):
                return fg_pid
        for pid, known in self._client_paths.items():
            if pid in self._clients and same_path(known, path):
                return pid
        if fg_is_vlc:
            return fg_pid
        if self.active_pid in self._clients:
            return self.active_pid
        return next(iter(self._clients), None)

    def apply_activation_hint(self) -> None:
        """Start FastClip for the video the panel was clicked on.

        A newly opened video keeps the bar hidden and its keys off until
        View > FastClip is clicked for it (the panel writes activate.ini).
        """
        info = read_activate_hint_info(self.data_dir)
        if not info:
            return
        path, updated, nonce = info
        marker = (path, nonce or str(updated))
        if marker == self._last_activate_seen:
            return
        self._last_activate_seen = marker
        if updated < self._started_at - 5:
            # Left over from an earlier helper run: never activate by itself.
            return
        pid = self._resolve_activation_pid(path)
        if pid is not None and pid in self._clients:
            self.switch_vlc(pid, path)
        elif path != self.video_path:
            logger.info("video from panel activation: %s", path)
            self.on_new_input(path)
        if pid is not None:
            self._activated.add((pid, path))
        self.video_activated = True
        self.last_action = "FastClip active: " + os.path.basename(path)
        self.message = "Ready"
        logger.info("panel activation: pid=%s %s", pid, path)
        self.save_state()

    def _require_video(self) -> bool:
        if not self.video_path:
            self.apply_video_hint()
        if not self.video_path:
            self.fail("No local video is playing in VLC.")
            return False
        return True

    def _now(self) -> int | None:
        try:
            return self.rc.get_time()
        except RcError as exc:
            self.fail("Lost connection to VLC: " + str(exc))
            return None

    def _discard_unsaved(self) -> None:
        if self.last_range and not self.last_saved:
            self.last_range = None
            self.last_clip_number = None
            self.last_file = None

    def _resume_if_paused(self) -> bool | None:
        """Ensure playback is moving; True if VLC was paused and got resumed."""
        try:
            resumed = self.rc.resume_if_paused()
        except RcError as exc:
            self.fail("Lost connection to VLC: " + str(exc))
            return None
        if resumed:
            logger.info("playback was paused - resumed")
            self._forget_frame_position()
        return resumed

    def _start_loop(self, start: int, end: int) -> bool:
        self._clear_quick_loop()
        resumed = self._resume_if_paused()
        if resumed is None:
            return False
        self.preview_active = True
        self.preview_guard_until = time.monotonic() + 1.0
        try:
            self.rc.seek(start)
        except RcError as exc:
            self.preview_active = False
            self.fail("Could not seek VLC: " + str(exc))
            return False
        self.message = "preview loop"
        logger.info("preview loop on: %s-%s (resumed=%s)", start, end, resumed)
        return True

    # -- frame stepping (A = previous frame; E stays VLC's own next frame) --
    def _frame_ms(self) -> float:
        path = self.video_path or ""
        if path and self._frame_fps_path == path and self._frame_fps:
            return 1000.0 / self._frame_fps
        fps = probe_video_fps(path, self.settings.get("ffmpeg", "ffmpeg")) if path else None
        if not fps:
            fps = 25.0
        self._frame_fps_path = path
        self._frame_fps = fps
        return 1000.0 / fps

    def _pause_for_frame_step(self) -> bool:
        """Pause playback if needed; return True when VLC is paused."""
        try:
            was_paused = self.rc.is_paused()
            if not was_paused:
                self.rc.pause_if_playing()
                self._forget_frame_position()
            return bool(self.rc.is_paused())
        except RcError as exc:
            self.fail("Lost connection to VLC: " + str(exc))
            return False

    def _read_frame_stats(self) -> int | None:
        stats_fn = getattr(self.rc, "stats_frames", None)
        if stats_fn is None:
            return None
        try:
            return stats_fn()
        except RcError:
            return None

    def _frame_position_ms(self) -> float | None:
        """Best estimate of the paused frame's timestamp in milliseconds."""
        try:
            now_s = self.rc.get_time()
        except RcError as exc:
            self.fail("Lost connection to VLC: " + str(exc))
            return None
        frame_ms = self._frame_ms()
        frames = self._read_frame_stats()
        if frames is not None:
            if self._frame_pos_ms is not None and self._frame_last_frames == frames:
                return self._frame_pos_ms
            offset = self._frame_offset if self._frame_offset is not None else 0.0
            estimate = (frames - 1.0 - offset) * frame_ms
            low = now_s * 1000.0 - 150.0
            high = (now_s + 1.0) * 1000.0 + 350.0
            if low <= estimate <= high:
                self._frame_offset = offset
                self._frame_pos_ms = max(0.0, estimate)
                self._frame_last_frames = frames
                return self._frame_pos_ms
            # After a manual VLC seek the frame count no longer matches the
            # reported second: resync to a mid-frame estimate of that second.
            base = now_s * 1000.0 + frame_ms * 0.5
            self._frame_offset = frames - 1.0 - base / frame_ms
            self._frame_pos_ms = base
            self._frame_last_frames = frames
            return base
        if self._frame_pos_ms is not None:
            return self._frame_pos_ms
        self._frame_pos_ms = now_s * 1000.0 + frame_ms * 0.5
        return self._frame_pos_ms

    def _calibrate_frame_after_seek(self, target_ms: float, frames: int | None) -> None:
        frame_ms = self._frame_ms()
        self._frame_pos_ms = target_ms
        self._frame_last_frames = frames
        if frames is not None:
            self._frame_offset = frames - 1.0 - target_ms / frame_ms
        else:
            self._frame_offset = None

    def _seek_paused_to_ms(self, target_ms: float) -> bool:
        """Seek while paused: oldrc blocks seek when paused, so resume, seek, pause."""
        length = self._video_duration_s()
        if not length or length <= 0:
            self.fail("VLC did not report the video length.")
            return False
        percent = round(max(0.0, min(100.0, (target_ms / (length * 1000.0)) * 100.0)), 6)
        frames_before = self._read_frame_stats()
        try:
            self.rc.resume_if_paused()
            self.rc.seek_percent(percent)
            self.rc.pause_now()
        except RcError as exc:
            self.fail("Could not seek VLC: " + str(exc))
            return False
        # Wait for VLC to finish the seek and show the frame at the target.
        target_s = target_ms / 1000.0
        deadline = time.monotonic() + 0.55
        frames_after = frames_before
        while time.monotonic() < deadline:
            try:
                current = self.rc.get_time()
            except RcError:
                current = None
            time_ok = current is not None and abs(current - target_s) <= 1.05
            frames_after = self._read_frame_stats()
            frames_ok = (frames_before is None or frames_after is None
                         or frames_after != frames_before)
            if time_ok and frames_ok:
                break
            time.sleep(0.025)
        if frames_after == frames_before:
            time.sleep(0.05)
            frames_after = self._read_frame_stats()
        self._calibrate_frame_after_seek(target_ms, frames_after)
        return True

    def _frame_step_ready(self) -> bool:
        if not self._require_video() or self.picker_open:
            return False
        if self.clip_play_mode:
            self._stop_clip_play(quiet=True)
        if self.preview_active:
            self.stop_preview(quiet=True)
        self._clear_quick_loop()
        return self._pause_for_frame_step()

    def handle_frame_prev(self) -> None:
        """A: pause if needed and step one frame backward (no bar changes)."""
        if not self._frame_step_ready():
            return
        frame_ms = self._frame_ms()
        pos = self._frame_position_ms()
        if pos is None:
            return
        target = max(0.0, pos - frame_ms)
        if pos <= frame_ms * 0.5:
            self.last_action = "Previous frame at 00:00.00"
            self.message = "paused"
            self.save_state()
            return
        if not self._seek_paused_to_ms(target):
            return
        self.last_action = f"Previous frame at {fmt_frame_time(target)}"
        self.message = "paused"
        logger.info("frame prev: %s", self.last_action)
        self.save_state()

    def _video_duration_s(self) -> float | None:
        """Exact container duration when ffprobe knows it, else VLC's seconds."""
        path = self.video_path or ""
        if path and self._duration_path == path:
            return self._duration_s
        duration = None
        if path:
            duration = probe_video_duration(path, self.settings.get("ffmpeg", "ffmpeg"))
        if not duration and self.rc is not None:
            try:
                length = self.rc.get_length()
            except RcError:
                length = 0
            if length and length > 0:
                duration = float(length)
        self._duration_path = path
        self._duration_s = duration
        return duration

    def _loop_wrap_threshold(self) -> float:
        """Second at which to wrap: whole-second end as-is, fractional to nearest."""
        end = float(self.last_range[1])
        if end == int(end):
            return end
        return float(math.floor(end + 0.5))

    def _seek_loop_start(self) -> None:
        """Seek playback back to the loop start, exact for fractional edges."""
        start = self.last_range[0]
        duration = self._video_duration_s()
        if duration and abs(float(start) - round(float(start))) > 1e-9:
            self.rc.seek_percent(round(float(start) / float(duration) * 100.0, 6))
        else:
            self.rc.seek(start)

    def _seek_absolute(self, target_s: float) -> None:
        """Seek to an absolute time in seconds using VLC's percent seek."""
        duration = self._video_duration_s()
        if duration and duration > 0:
            percent = max(0.0, min(100.0, float(target_s) / float(duration) * 100.0))
            self.rc.seek_percent(round(percent, 6))
        else:
            self.rc.seek(target_s)

    def handle_relative_seek(self, delta: float) -> None:
        """Transport -/+ buttons: jump by delta seconds, staying paused if paused."""
        if not self._require_video():
            return
        self._clear_quick_loop()
        try:
            current = self.rc.get_time()
            paused = self.rc.is_paused()
        except RcError as exc:
            self.fail("Lost connection to VLC: " + str(exc))
            return
        duration = self._video_duration_s()
        target = float(current) + float(delta)
        if duration and duration > 0:
            target = min(target, max(0.0, float(duration) - 0.25))
        target = max(0.0, target)
        if paused:
            if not self._seek_paused_to_ms(target * 1000.0):
                return
        else:
            try:
                self._seek_absolute(target)
            except RcError as exc:
                self.fail("Could not seek VLC: " + str(exc))
                return
            self._forget_frame_position()
        self.last_action = f"Seek {delta:+g}s: {fmt_time(int(target))}"
        self.message = "paused" if paused else "playing"
        logger.info("transport seek %+g: %s", delta, target)
        self.save_state()

    def handle_play_pause(self) -> None:
        """Transport play/pause button; any active loop stays armed."""
        if not self._require_video():
            return
        try:
            if self.rc.is_paused():
                self.rc.resume_if_paused()
                self.last_action = "Play"
                self.message = "playing"
            else:
                self.rc.pause_if_playing()
                self.last_action = "Pause"
                self.message = "paused"
        except RcError as exc:
            self.fail("Lost connection to VLC: " + str(exc))
            return
        logger.info("transport: %s", self.last_action)
        self.save_state()

    def _ensure_cli_port(self) -> int | None:
        """Return the active VLC's CLI port, loading luacli at runtime if needed."""
        pid = self.active_pid
        if pid is None:
            return None
        port = self._cli_ports.get(pid)
        if port:
            return int(port)
        rc = self.rc
        if rc is None:
            return None
        try:
            started = rc.start_lua_cli()
        except RcError as exc:
            logger.info("transport speed: could not start VLC CLI: %s", exc)
            return None
        if not started:
            logger.info("transport speed: VLC refused runtime CLI start for pid=%s", pid)
            return None
        discover = self.discover_cli_fn or discover_vlc_cli_ports
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            try:
                mapping = dict(discover() or {})
            except Exception:
                mapping = {}
            for key, value in mapping.items():
                try:
                    self._cli_ports[int(key)] = int(value)
                except (TypeError, ValueError):
                    pass
            port = self._cli_ports.get(pid)
            if port:
                logger.info("VLC Lua CLI started at runtime: pid=%s cli=%s", pid, port)
                return int(port)
            time.sleep(0.1)
        logger.info("transport speed: runtime VLC CLI port not found for pid=%s", pid)
        return None

    def _set_cli_rate(self, rate: float) -> bool:
        """Send an absolute rate to the focused VLC's Lua CLI port."""
        port = self._cli_ports.get(self.active_pid)
        if not port:
            return False
        return CliClient(RC_HOST, int(port), timeout=0.8).set_rate(rate)

    def handle_speed(self, action: str) -> None:
        """Transport Slower/Faster/1x buttons: exact 0.5x steps via VLC CLI."""
        if not self._require_video():
            return
        try:
            current = float(getattr(self.rc, "rate", 1.0) or 1.0)
        except (TypeError, ValueError):
            current = 1.0
        base = round(current / SPEED_STEP) * SPEED_STEP
        base = max(SPEED_MIN, min(SPEED_MAX, round(base, 2)))
        if action == "faster":
            target = min(SPEED_MAX, round(base + SPEED_STEP, 2))
        elif action == "slower":
            target = max(SPEED_MIN, round(base - SPEED_STEP, 2))
        elif action == "normal":
            target = 1.0
        else:
            return
        if not self._ensure_cli_port():
            self.last_action = "Speed control unavailable"
            self.message = "VLC speed control unavailable"
            logger.info("transport speed %s: no VLC CLI available for pid=%s",
                        action, self.active_pid)
            self.save_state()
            return
        if not self._set_cli_rate(target):
            self.last_action = "Speed was not changed"
            self.message = "speed unchanged"
            logger.info("transport speed %s -> %.2fx refused by VLC CLI",
                        action, target)
            self.save_state()
            return
        self.rc.rate = target
        self.last_action = f"Speed {target:.2f}x"
        self.message = "ok"
        logger.info("transport speed %s -> %.2fx", action, target)
        self.save_state()

    def handle_loop_span(self, seconds: float) -> None:
        """On-demand loop button under the last clicked minus seek: toggle last-N loop."""
        span = float(seconds)
        label = f"{span:g}s loop"
        if self.quick_loop_range is not None and self.quick_loop_seconds == span:
            self._clear_quick_loop()
            self.last_action = f"{label} off"
            self.message = "Ready"
            logger.info("%s off", label)
            self.save_state()
            return
        if not self._require_video():
            return
        try:
            current = self.rc.get_time()
        except RcError as exc:
            self.fail("Lost connection to VLC: " + str(exc))
            return
        if current <= 0:
            self.last_action = f"{label}: play a moment first"
            self.message = "Ready"
            logger.info("%s ignored at position %s", label, current)
            self.save_state()
            return
        end = float(current)
        start = max(0.0, end - span)
        self._close_picker(quiet=True)
        self.stop_preview(quiet=True)
        self._stop_clip_play(quiet=True)
        self._clear_quick_loop()
        resumed = self._resume_if_paused()
        if resumed is None:
            return
        self.quick_loop_range = (start, end)
        self.quick_loop_seconds = span
        self.quick_loop_guard_until = time.monotonic() + 0.6
        self._last_quick_poll = 0.0
        try:
            self._seek_absolute(start)
        except RcError as exc:
            self._clear_quick_loop()
            self.fail("Could not seek VLC: " + str(exc))
            return
        self.last_action = f"{label} {fmt_time(int(start))} - {fmt_time(int(end))}"
        self.message = label
        logger.info("%s on: %s-%s (resumed=%s)", label, start, end, resumed)
        self.save_state()

    def _flash_loop_limit(self) -> None:
        """Brief red pulse on the loop bar when an edge cannot move further."""
        text, _color = self._loop_hud()
        self.toast(text, color="#f87171", duration=0.35)

    def handle_nudge_edge(self, edge: str, delta: float) -> None:
        """Bar +/- click: move one loop edge by delta and jump VLC there paused."""
        if not self._require_video():
            return
        if not self.preview_active or not self.last_range or self.last_saved:
            return
        if self._range_saving(self.last_range) is not None:
            return
        start, end = self.last_range
        new_start, new_end = float(start), float(end)
        duration = self._video_duration_s()
        if edge == "start":
            new_start = round(float(start) + float(delta), 2)
            if new_start < 0 or new_start >= end:
                self._flash_loop_limit()
                return
        elif edge == "end":
            new_end = round(float(end) + float(delta), 2)
            if new_end <= start or (duration is not None and new_end > duration + 1e-6):
                self._flash_loop_limit()
                return
        else:
            return
        target = new_start if edge == "start" else new_end
        if not self._seek_paused_to_ms(target * 1000.0):
            return
        self.last_range = (tidy_seconds(new_start), tidy_seconds(new_end))
        self.preview_guard_until = time.monotonic() + 0.5
        self.message = "paused"
        self.last_action = (f"Loop {fmt_time(self.last_range[0])} - "
                            f"{fmt_time(self.last_range[1])}")
        logger.info("nudge %s %+0.2f: %s - %s (jump to %s)",
                    edge, delta, self.last_range[0], self.last_range[1], target)
        self._show_loop_hud()
        self.save_state()

    def handle_mark(self) -> None:
        """B: first press marks start, second press marks end and loops A-B."""
        if not self._require_video():
            return
        self._close_picker(quiet=True)
        self._stop_clip_play(quiet=True)
        self._clear_quick_loop()
        resumed = self._resume_if_paused()
        if resumed is None:
            return
        now = self._now()
        if now is None:
            return
        if self.a is None:
            if self.preview_active:
                self.stop_preview(quiet=True)
            if self.last_range and not self.last_saved:
                self._discard_unsaved()
            if self.detected_clip is not None:
                self._set_detected_clip(None)
            self.a = now
            if resumed:
                self.last_action = f"Mark start A = {fmt_time(now)} (was paused - resumed playback)"
                text = (f"A = {fmt_time(now)}  |  video was paused - playing now  |  "
                        "press B at the clip end to loop it")
            else:
                self.last_action = f"Mark start A = {fmt_time(now)}"
                text = f"A = {fmt_time(now)}  |  press B at the clip end to loop it"
            self.message = "Ready for end"
            self.toast(text, color="#4ade80")
            logger.info(self.last_action)
            self.save_state()
            return
        # A quick second B can arrive within the same RC second; give playback
        # a moment to move past A instead of failing straight away.
        if now <= self.a:
            deadline = time.monotonic() + 1.35
            while now <= self.a and time.monotonic() < deadline:
                time.sleep(0.12)
                nxt = self._now()
                if nxt is None:
                    return
                now = nxt
        if now <= self.a:
            self.fail(f"Playback is still at {fmt_time(self.a)} - press Space to play, then B at the clip end.")
            return
        start, end = self.a, now
        self.a = None
        self.last_range = (start, end)
        self.last_saved = False
        self.last_clip_number = None
        self.last_file = None
        self.last_action = f"Marked clip {fmt_time(start)} - {fmt_time(end)} (not saved)"
        if self._start_loop(start, end):
            self._show_loop_hud()
        logger.info("marked loop %s-%s", start, end)
        self.save_state()

    def _next_saved_entry(self, current_number: int | None) -> ClipEntry | None:
        """The saved clip after current_number (wraps around to the first)."""
        if not self.clips:
            return None
        ordered = sorted(self.clips, key=lambda c: c.number)
        for idx, clip in enumerate(ordered):
            if clip.number == current_number:
                return ordered[(idx + 1) % len(ordered)]
        return ordered[0]

    def handle_n_key(self) -> None:
        """N: context key - next clip while playing/choosing, otherwise save."""
        if self.picker_open:
            self.handle_picker_move(1)
            return
        if self.preview_active and self.last_saved:
            self.handle_next_clip()
            return
        if self.clip_play_mode and self.clip_play_entries:
            self.handle_next_clip()
            return
        self.handle_save_clip()

    def handle_next_clip(self) -> None:
        """N while a clip is playing: go to the next saved clip at once (wraps)."""
        if not self._require_video():
            return
        self._close_picker(quiet=True)
        # Looping a saved clip -> loop the next saved clip immediately.
        if self.preview_active and self.last_saved:
            entry = self._next_saved_entry(self.last_clip_number)
            if not entry:
                self.fail("No saved clips yet - press B twice, then N to save a clip.")
                return
            before = self.last_clip_number
            if entry.number == before:
                self.toast(f"Only one saved clip  |  clip {entry.number}  |  loop restarts",
                           color="#fbbf24")
            self.last_range = (entry.start, entry.end)
            self.last_clip_number = entry.number
            self.last_file = entry.file
            self.last_saved = True
            if self._start_loop(entry.start, entry.end):
                self.last_action = (f"Next clip: looping {entry.number}  |  "
                                    f"{fmt_time(entry.start)} - {fmt_time(entry.end)}")
                self._show_loop_hud()
                logger.info("next clip while looping: %s -> %s (%s-%s)",
                            before, entry.number, entry.start, entry.end)
                self.save_state()
            return
        # Full / all playback -> skip the rest of the timer and play the next clip.
        if self.clip_play_mode and self.clip_play_entries:
            ordered = sorted(self.clips, key=lambda c: c.number) or list(self.clip_play_entries)
            current = self.last_clip_number
            idx = next((i for i, c in enumerate(ordered) if c.number == current), -1)
            nxt = ordered[(idx + 1) % len(ordered)]
            self.clip_play_mode = "all"
            self.clip_play_entries = ordered
            self.clip_play_index = (idx + 1) % len(ordered)
            self.last_range = (nxt.start, nxt.end)
            self.last_saved = True
            self.last_clip_number = nxt.number
            self.last_file = nxt.file
            if self._resume_if_paused() is None:
                return
            try:
                self.rc.seek(nxt.start)
            except RcError as exc:
                self._stop_clip_play(quiet=True)
                self.fail("Could not seek VLC: " + str(exc))
                return
            duration = max(1, nxt.end - nxt.start)
            self.clip_play_guard_until = time.monotonic() + min(0.9, max(0.2, duration * 0.3))
            self.clip_play_time = nxt.start
            self._last_play_poll = 0.0
            self.last_action = (f"Next clip: playing all clips {self.clip_play_index + 1}/"
                                f"{len(ordered)}: clip {nxt.number} full")
            logger.info("next clip during full play: -> clip %s at %s", nxt.number, nxt.start)
            self._show_clip_play_hud()
            self.save_state()
            return
        self.fail("N plays the next clip while a clip is playing. Press C to choose a clip.")

    def handle_save_clip(self) -> None:
        """N: save the marked/looped clip as the next numbered file."""
        if not self._require_video():
            return
        self._close_picker(quiet=True)
        if self.a is not None:
            self.fail("Press B at the clip end first, then N to save.")
            return
        if not self.last_range:
            self.fail("Press B twice to mark a clip first.")
            return
        start, end = self.last_range
        if self.last_saved:
            self.last_action = f"Clip {self.last_clip_number} is already saved"
            self.toast(f"Clip {self.last_clip_number} is already saved  |  press B for a new clip",
                       color="#fbbf24")
            self.save_state()
            return
        if self._range_saving(self.last_range):
            self.toast("This clip is already saving...", color="#fbbf24")
            return
        ffmpeg = self.settings.get("ffmpeg", "ffmpeg")
        ffmpeg_exe = shutil.which(ffmpeg) or (ffmpeg if Path(ffmpeg).is_file() else None)
        if not ffmpeg_exe:
            self.fail("ffmpeg was not found. Install it or set ffmpeg= in settings.ini.")
            return
        clips_dir, stem, ext, _display = clip_paths(
            self.video_path, self.settings.get("output_folder", "Clips"))
        try:
            clips_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.fail(f"Cannot create clips folder: {exc}")
            return
        number = next_clip_number(clips_dir, stem)
        reserved = [job.number for job in self.jobs if job.output.parent == clips_dir]
        if reserved:
            number = max(number, max(reserved) + 1)
        output = numbered_clip_path(clips_dir, stem, ext, number)
        cmd = [
            ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
            "-i", self.video_path,
            "-ss", str(start), "-to", str(end),
            "-c", "copy", str(output),
        ]
        log_path = self.data_dir / f"job-{number}.log"
        try:
            log_handle = open(log_path, "wb")
        except OSError:
            log_handle = subprocess.DEVNULL  # type: ignore[assignment]
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log_handle,
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            if log_handle is not subprocess.DEVNULL:
                log_handle.close()
            self.fail(f"Could not start ffmpeg: {exc}")
            return
        finally:
            if log_handle is not subprocess.DEVNULL:
                try:
                    log_handle.close()
                except OSError:
                    pass
        job = ClipJob(number=number, start=start, end=end, output=output, proc=proc,
                      log_path=log_path, cmd=cmd, video=self.video_path)
        self.jobs.append(job)
        self.last_action = f"Saving clip {number}: {fmt_time(start)} - {fmt_time(end)}"
        self.message = "saving"
        if self.preview_active:
            self._show_loop_hud()
        else:
            self.toast(
                f"Saving clip {number}  |  {fmt_time(start)} - {fmt_time(end)}",
                color="#60a5fa",
            )
        logger.info("launch clip %s: %s -> %s", number, start, end)
        self.save_state()

    def handle_cancel(self) -> None:
        """V: stop the loop; discard an unsaved mark, or clear a pending start."""
        if not self._require_video():
            return
        if self.picker_open:
            self.handle_picker_close()
            return
        if self.clip_play_mode:
            self._stop_clip_play(quiet=False)
            logger.info(self.last_action)
            return
        if self.quick_loop_range is not None:
            span = self.quick_loop_seconds
            self._clear_quick_loop()
            text = (f"{span:g}s loop stopped" if span is not None
                    else "Loop stopped")
            self.last_action = text
            self.message = "Ready"
            self.toast(text, color="#fbbf24")
            logger.info("%s (V)", text)
            self.save_state()
            return
        had_loop = self.preview_active
        if self.preview_active:
            self.stop_preview(quiet=True)
        if self.a is not None:
            self.a = None
            self.last_action = "Start cleared"
            self.message = "Ready"
            self.toast("Start cleared  |  press B at the clip start", color="#fbbf24")
        elif had_loop:
            if self.last_range and not self.last_saved:
                self._discard_unsaved()
                self.last_action = "Loop stopped - clip not saved"
                self.message = "Ready"
                self.toast("Loop stopped - clip discarded (not saved)", color="#fbbf24")
            else:
                self.last_action = "Loop stopped"
                self.message = "Ready"
                text = (f"Loop stopped  |  clip {self.last_clip_number} is saved  |  M replays"
                        if self.last_saved else "Loop stopped")
                self.toast(text, color="#fbbf24")
        elif self.last_range and not self.last_saved:
            self._discard_unsaved()
            self.last_action = "Unsaved clip discarded"
            self.message = "Ready"
            self.toast("Unsaved clip discarded", color="#fbbf24")
        else:
            self.last_action = "Nothing to cancel"
            self.message = "Ready"
            self.toast("Nothing to cancel", color="#fbbf24")
        logger.info(self.last_action)
        self.save_state()

    def handle_toggle_preview(self) -> None:
        """M: replay/toggle the last marked or saved clip loop."""
        self._close_picker(quiet=True)
        self._stop_clip_play(quiet=True)
        if self.preview_active:
            self.stop_preview()
            return
        if self.a is not None:
            self.fail("Press B at the clip end to loop your new clip, or V to cancel the start.")
            return
        if not self.last_range:
            self.fail("Press B twice to mark a clip first.")
            return
        start, end = self.last_range
        if self._start_loop(start, end):
            self.last_action = f"Replaying clip {self.last_clip_number or 'marked'}: {fmt_time(start)} - {fmt_time(end)}"
            self._show_loop_hud()
            logger.info("replay on: %s-%s", start, end)
        self.save_state()

    def stop_preview(self, quiet: bool = False) -> None:
        if not self.preview_active:
            return
        self.preview_active = False
        self.preview_guard_until = 0.0
        self.detected_clip = None
        if not quiet:
            if self.last_range:
                if self.last_saved:
                    text = (f"Loop stopped  |  clip {self.last_clip_number} saved  |  "
                            "M replays  |  B new clip")
                else:
                    text = "Loop stopped  |  marked clip not saved  |  N save  |  M replay  |  V discard"
            else:
                text = "Loop stopped"
            self.last_action = "Loop stopped"
            self.message = "Ready"
            self.toast(text, color="#fbbf24")
            logger.info("preview loop off")
            self.save_state()

    def dispatch_hotkey(self, ident: int) -> bool:
        """Handle one hotkey press; ignored until the panel started the video."""
        if not self.video_activated:
            return False
        if ident == HOTKEY_A:
            self.handle_mark()
        elif ident == HOTKEY_SAVE:
            self.handle_n_key()
        elif ident == HOTKEY_CANCEL:
            self.handle_cancel()
        elif ident == HOTKEY_PREVIEW:
            self.handle_toggle_preview()
        elif ident == HOTKEY_PICKER:
            self.handle_picker_next()
        elif ident == HOTKEY_LEFT:
            self.handle_picker_move(-1)
        elif ident == HOTKEY_RIGHT:
            self.handle_picker_move(1)
        elif ident == HOTKEY_ENTER:
            self.handle_picker_play("loop")
        elif ident == HOTKEY_FULL:
            self.handle_picker_play("full")
        elif ident == HOTKEY_ALL:
            self.handle_picker_play("all")
        elif ident == HOTKEY_CLOSE:
            self.handle_picker_close()
        elif ident == HOTKEY_LOOP_DETECTED:
            if self.detected_clip is None:
                return False
            self.handle_loop_detected()
        elif ident == HOTKEY_FRAME_PREV:
            self.handle_frame_prev()
        elif ident in SEEK_ACTION_DELTAS:
            self.handle_relative_seek(SEEK_ACTION_DELTAS[ident])
        elif ident in LOOP_ACTION_SECONDS:
            self.handle_loop_span(LOOP_ACTION_SECONDS[ident])
        elif ident == HOTKEY_PLAY_PAUSE:
            self.handle_play_pause()
        elif ident == HOTKEY_SPEED_SLOWER:
            self.handle_speed("slower")
        elif ident == HOTKEY_SPEED_FASTER:
            self.handle_speed("faster")
        elif ident == HOTKEY_SPEED_NORMAL:
            self.handle_speed("normal")
        elif ident in (HOTKEY_START_PLUS, HOTKEY_START_MINUS,
                       HOTKEY_END_PLUS, HOTKEY_END_MINUS):
            edge = "start" if ident in (HOTKEY_START_PLUS, HOTKEY_START_MINUS) else "end"
            delta = 1.0 if ident in (HOTKEY_START_PLUS, HOTKEY_END_PLUS) else -1.0
            self.handle_nudge_edge(edge, delta)
        else:
            return False
        return True

    # -- panel requests --------------------------------------------------
    def poll_request(self) -> None:
        try:
            text = self._request_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        values = parse_simple_kv(text)
        nonce = values.get("nonce", "")
        if not nonce or nonce == self._last_request_nonce:
            return
        self._last_request_nonce = nonce
        action = values.get("action", "")
        try:
            number = int(values.get("number", ""))
        except ValueError:
            return
        if action in ("loop", "jump"):
            self.handle_panel_request(action, number)

    def handle_panel_request(self, action: str, number: int) -> None:
        if not self._require_video():
            return
        if self.active_pid is not None and self.video_path:
            self._activated.add((self.active_pid, self.video_path))
        self.video_activated = True
        self._close_picker(quiet=True)
        self._stop_clip_play(quiet=True)
        entry = next((clip for clip in self.clips if clip.number == number), None)
        if not entry:
            self.fail(f"Clip {number} is not in this video's saved list.")
            return
        if action == "loop":
            self.a = None
            self.stop_preview(quiet=True)
            self.last_range = (entry.start, entry.end)
            self.last_saved = True
            self.last_clip_number = entry.number
            self.last_file = entry.file
            self.last_action = f"Replaying clip {number}: {fmt_time(entry.start)} - {fmt_time(entry.end)}"
            if self._start_loop(entry.start, entry.end):
                self._show_loop_hud()
                logger.info("panel loop clip %s: %s-%s", number, entry.start, entry.end)
            self.save_state()
            return
        if action == "jump":
            self.stop_preview(quiet=True)
            self._clear_quick_loop()
            self.a = None
            if self.last_range and not self.last_saved:
                self._discard_unsaved()
            if self._resume_if_paused() is None:
                return
            try:
                self.rc.seek(entry.start)
            except RcError as exc:
                self.fail("Could not seek VLC: " + str(exc))
                return
            self.last_action = f"Jumped to clip {number} start: {fmt_time(entry.start)}"
            self.message = "Ready"
            self.toast(f"Jumped to clip {number} start ({fmt_time(entry.start)})", color="#4ade80")
            logger.info("panel jump clip %s -> %s", number, entry.start)
            self.save_state()

    # -- periodic work --------------------------------------------------
    def check_jobs(self) -> None:
        if not self.jobs:
            return
        pending = self.jobs
        self.jobs = []
        for job in pending:
            code = job.proc.poll()
            if code is None:
                self.jobs.append(job)
                continue
            same_video = self.video_path == job.video
            if code == 0 and job.output.is_file():
                entry = ClipEntry(number=job.number, start=job.start, end=job.end, file=str(job.output))
                # Record the clip in its own video's history even if the user
                # already switched to another video while ffmpeg was running.
                job_clips_path = self.clips_path if same_video else clips_file_path(self.data_dir, job.video)
                if job.video and job_clips_path:
                    existing = self.clips if same_video else load_clips(job_clips_path)
                    existing = [clip for clip in existing if clip.number != job.number]
                    existing.append(entry)
                    existing.sort(key=lambda c: c.number)
                    save_clips(job_clips_path, existing)
                    if same_video:
                        self.clips = existing
                        if self.picker_open and self._picker_entry() is not None:
                            self.last_action = (f"Saved clip {job.number}  |  picker: clip "
                                                f"{self._picker_entry().number}")
                            self._show_picker_hud()
                if same_video:
                    self.last_action = f"Saved clip {job.number}: {job.output.name}"
                    self.message = "ok"
                    if self.last_range == (job.start, job.end):
                        self.last_saved = True
                        self.last_clip_number = job.number
                        self.last_file = str(job.output)
                        if self.preview_active:
                            self._show_loop_hud()
                        else:
                            self.toast(
                                f"Saved clip {job.number}  |  {fmt_time(job.start)} - {fmt_time(job.end)}  |  {job.output.parent}",
                                color="#4ade80",
                            )
                    else:
                        self.toast(
                            f"Saved clip {job.number}  |  {fmt_time(job.start)} - {fmt_time(job.end)}  |  {job.output.parent}",
                            color="#4ade80",
                        )
                    self.save_state()
                logger.info("clip %s saved: %s", job.number, job.output)
            else:
                detail = ""
                try:
                    detail = job.log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
                except Exception:
                    pass
                if same_video:
                    self.last_action = f"Clip {job.number} failed"
                    self.message = detail[:240] or f"ffmpeg exited with code {code}"
                    self.toast(f"Clip {job.number} failed - see fastclip.log", color="#f87171")
                    self.save_state()
                logger.error("clip %s failed (code %s): %s", job.number, code, detail[:240])

    def tick(self) -> None:
        now = time.monotonic()
        self.check_jobs()
        if self.discover_fn is not None and now - self._last_instance_scan >= 0.2:
            self._last_instance_scan = now
            self.sync_vlc_instances()
        if self.rc is None:
            self.hud.tick()
            return
        if now - self._last_activate_check >= 0.1:
            self._last_activate_check = now
            self.apply_activation_hint()
        if now - self._last_request_check >= 0.2:
            self._last_request_check = now
            self.poll_request()
        if self.preview_active and self.last_range:
            if now >= self.preview_guard_until and now - self._last_preview_poll >= 0.12:
                self._last_preview_poll = now
                try:
                    current = self.rc.get_time()
                except RcError:
                    current = None
                wrap_at = self._loop_wrap_threshold()
                paused = False
                if current is not None and current >= wrap_at:
                    try:
                        paused = self.rc.is_paused()
                    except RcError:
                        paused = False
                # While paused on an edge (e.g. after a +/- nudge) do not wrap;
                # pressing Space resumes playback and the loop wraps again.
                if current is not None and current >= wrap_at and not paused:
                    try:
                        logger.info("preview wrap: %s reached %s, seeking back to %s",
                                    current, wrap_at, self.last_range[0])
                        self._seek_loop_start()
                        self.preview_guard_until = time.monotonic() + 0.9
                    except RcError as exc:
                        self.preview_active = False
                        self.fail("Preview loop lost VLC: " + str(exc))
        if self.quick_loop_range is not None:
            start, end = self.quick_loop_range
            if now >= self.quick_loop_guard_until and now - self._last_quick_poll >= 0.10:
                self._last_quick_poll = now
                try:
                    current = self.rc.get_time()
                except RcError:
                    current = None
                paused = False
                if current is not None and current >= end:
                    try:
                        paused = self.rc.is_paused()
                    except RcError:
                        paused = False
                if current is not None and current >= end and not paused:
                    try:
                        logger.info("transport loop wrap: %s reached %s, seeking back to %s",
                                    current, end, start)
                        self._seek_absolute(start)
                        self.quick_loop_guard_until = time.monotonic() + 0.6
                    except RcError as exc:
                        self._clear_quick_loop()
                        self.fail("Loop lost VLC: " + str(exc))
        if self.clip_play_mode and self.clip_play_entries:
            if now >= self.clip_play_guard_until and now - self._last_play_poll >= 0.12:
                self._last_play_poll = now
                try:
                    current = self.rc.get_time()
                except RcError:
                    current = None
                if current is not None:
                    entry = self.clip_play_entries[self.clip_play_index]
                    self.clip_play_time = current
                    if current >= entry.end:
                        self._advance_clip_play(current)
        if now - self._last_input_poll >= 1.0:
            self._last_input_poll = now
            # VLC echoes the current `new input:` line for `status`. Polling it
            # once a second guarantees a new video is noticed even if the
            # asynchronous event was missed while the helper was idle.
            status = getattr(self.rc, "status", None)
            if status is not None:
                try:
                    status()
                except RcError:
                    pass
        if now - self._last_detect_poll >= 0.15:
            self._last_detect_poll = now
            self.check_clip_detection()
        if now - self._last_hint_check >= 0.5:
            self._last_hint_check = now
            self.apply_video_hint()
        if now - self._last_heartbeat >= 2.0:
            self._last_heartbeat = now
            self.save_state()
        self._refresh_bar()
        self.hud.tick()

# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def acquire_mutex(data_dir: Path):
    name = "Local\\FastClipWorker_" + hashlib.sha1(str(data_dir).lower().encode("utf-8")).hexdigest()[:16]
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return None
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return "exists"
    return handle


def setup_logging(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "fastclip.log"
    try:
        if log_path.is_file() and log_path.stat().st_size > 2_000_000:
            log_path.unlink()
    except OSError:
        pass
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers[:] = [handler]
    logger.info("---- FastClip %s starting ----", VERSION)


def write_quit_state(data_dir: Path, status: str, message: str) -> None:
    now = int(time.time())
    snapshot = {
        "status": status, "pid": os.getpid(), "last_action": message, "message": message,
        "last_result": message, "updated": now, "version": VERSION,
        "video": "", "activated": "0", "phase": "idle", "a": "", "a_text": "", "last_start": "", "last_end": "",
        "last_clip": "", "last_saved": "0", "last_file": "", "saving": "", "output_dir": "",
        "clips_file": "", "preview": "0", "loop": "0", "loop_seconds": "", "picker": "0", "picker_clip": "",
        "play_mode": "", "play_clip": "", "play_total": "", "play_pos": "",
    }
    lines = [f"{key}={sanitise_value(value)}" for key, value in snapshot.items()]
    write_text_atomic(data_dir / "state.ini", "\n".join(lines) + "\n")


def connect_initial_vlc(settings: dict) -> tuple[int | None, RcClient | None]:
    """Find a VLC window with its own RC port and connect to it."""
    attempts = 20
    for attempt in range(attempts):
        try:
            ports = discover_vlc_ports()
        except Exception:
            ports = {}
        if ports:
            try:
                _hwnd, fg_pid, fg_name = foreground_window_info()
            except Exception:
                fg_pid, fg_name = 0, ""
            pid = fg_pid if fg_name.lower() == "vlc.exe" and fg_pid in ports else sorted(ports)[0]
            rc = RcClient(RC_HOST, int(ports[pid]))
            if rc.connect(attempts=1):
                return pid, rc
        elif attempt >= 2:
            # Fallback for VLCs started with the old fixed rc-host setting.
            rc = RcClient(RC_HOST, int(settings["port"]))
            if rc.connect(attempts=1):
                return 0, rc
        time.sleep(0.25)
    return None, None


def run_worker(data_dir: Path, settings: dict, no_hud: bool = False) -> int:
    setup_logging(data_dir)
    stop_flag = data_dir / "stop.flag"
    try:
        stop_flag.unlink(missing_ok=True)
    except OSError:
        pass

    initial_pid, rc = connect_initial_vlc(settings)
    if rc is None:
        msg = f"VLC remote control is not reachable on {RC_HOST}:{settings['port']}. Restart VLC."
        logger.error(msg)
        write_quit_state(data_dir, "error", msg)
        return 2

    try:
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except Exception:
        pass
    hud_enabled = not no_hud and str(settings.get("hud", "1")) not in ("0", "false", "no")
    hud = Hud(enabled=hud_enabled)

    def finish(status: str, message: str) -> None:
        for job in worker.jobs:
            if job.proc.poll() is None:
                try:
                    job.proc.terminate()
                except Exception:
                    pass
        worker.jobs.clear()
        hotkeys.stop()
        for client in list(getattr(worker, "_clients", {}).values()):
            try:
                client.close()
            except Exception:
                pass
        hud.close()
        logger.info("helper exiting: %s", message)
        write_quit_state(data_dir, status, message)

    worker = FastClipWorker(data_dir, settings, rc, hud, on_finished=finish,
                            active_pid=initial_pid if initial_pid is not None else 0,
                            discover_fn=discover_vlc_ports,
                            discover_cli_fn=discover_vlc_cli_ports)
    # Probe VLC once so a video already playing is picked up immediately.
    # VLC's `status` command echoes the current `new input: file:///...` line.
    try:
        rc.status()
        rc.get_time()
        if not rc.last_uri:
            rc.get_title()
    except RcError:
        logger.debug("initial probe did not return a position", exc_info=True)
    initial_path = uri_to_path(rc.last_uri or "")
    if initial_path and worker.active_pid is not None:
        worker._client_paths[worker.active_pid] = initial_path

    events: "queue.Queue[int]" = queue.Queue()
    # Mouse clicks on the bar's key chips feed the same queue as hotkeys.
    hud.on_action = events.put
    hotkeys = HotkeyListener(events, picker_state=lambda: worker.picker_open,
                             active_state=lambda: worker.hotkeys_enabled(),
                             detect_state=lambda: worker.detected_clip is not None)
    hotkeys.start()
    worker.status = "running"
    worker.last_action = "Keyboard clipping ready"
    worker.message = "Ready"
    worker.apply_video_hint()
    worker.apply_activation_hint()
    worker.save_state()

    if hotkeys.registration_error:
        logger.warning("hotkey problem: %s", hotkeys.registration_error)

    last_rc_ok = time.monotonic()
    try:
        while True:
            if stop_flag.exists():
                finish("stopped", "Stopped from the VLC panel")
                return 0
            # Hotkey presses
            while True:
                try:
                    ident = events.get_nowait()
                except queue.Empty:
                    break
                worker.dispatch_hotkey(ident)
            # Drain status changes from every VLC window we control.
            if not worker.pump_clients():
                finish("stopped", "VLC closed")
                return 0
            worker.tick()
            time.sleep(0.025)
    except KeyboardInterrupt:
        finish("stopped", "Interrupted")
        return 0
    except Exception:
        logger.exception("worker crashed")
        finish("error", "Helper stopped unexpectedly - see fastclip.log")
        return 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="FastClip helper for VLC")
    parser.add_argument("--data-dir", default="", help="override data directory (for tests)")
    parser.add_argument("--port", type=int, default=0, help="override VLC RC port")
    parser.add_argument("--no-hud", action="store_true")
    parser.add_argument("--no-mutex", action="store_true")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else default_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = load_settings(data_dir)
    if args.port:
        settings["port"] = args.port
    if args.no_hud:
        settings["hud"] = "0"
    if not args.no_mutex:
        mutex = acquire_mutex(data_dir)
        if mutex == "exists":
            return 0
        if not mutex:
            return 1
    return run_worker(data_dir, settings)


if __name__ == "__main__":
    sys.exit(main())
