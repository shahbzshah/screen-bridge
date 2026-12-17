#!/usr/bin/env python3
"""Screen Bridge agent: eyes (screenshots) and hands (mouse/keyboard) for Ziggy.

Stdlib + Pillow only. HTTP on 127.0.0.1, behind Tailscale Serve.
"""
from __future__ import annotations

import base64
import ctypes
import hmac
import io
import json
import os
import queue
import sys
import threading
import time
from collections import deque
from ctypes import wintypes as wt
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import ImageGrab

VERSION = "2.0.0"
APP_DIR_NAME = "ScreenBridge"
MUTEX_NAME = "Local\\ScreenBridgeAgent"
INPUT_RATE_PER_S = 10
SHOT_RATE_PER_S = 6
PROMPT_TIMEOUT_S = 30
SETTLE_S = 0.15
MAX_TEXT_LEN = 2000
LOG_RETENTION_DAYS = 14

DEFAULT_CONFIG = {
    "ziggy_token": "",
    "owner_token": "",
    "host": "127.0.0.1",
    "port": 8765,
    "control_minutes": 15,
    "cooldown_s": 60,
    "prompt_timeout_s": PROMPT_TIMEOUT_S,
    "allow_local_test_control": False,
    "pill_hidden": False,
}

# --------------------------------------------------------------------------
# Win32 bindings
# --------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    shcore = ctypes.WinDLL("shcore")
except OSError:  # pragma: no cover
    shcore = None

ULONG_PTR = ctypes.c_size_t
DWORD = wt.DWORD

user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.GetCursorPos.restype = wt.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(DWORD)]
user32.GetWindowThreadProcessId.restype = DWORD
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsWindowVisible.restype = wt.BOOL
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL
user32.IsIconic.argtypes = [wt.HWND]
user32.IsIconic.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.ShowWindow.restype = wt.BOOL
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.restype = wt.BOOL
user32.BringWindowToTop.argtypes = [wt.HWND]
user32.BringWindowToTop.restype = wt.BOOL
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetWindowRect.restype = wt.BOOL
user32.AttachThreadInput.argtypes = [DWORD, DWORD, wt.BOOL]
user32.AttachThreadInput.restype = wt.BOOL
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = DWORD
user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
user32.MapVirtualKeyW.restype = ctypes.c_uint
user32.VkKeyScanW.argtypes = [wt.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.SendInput.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
user32.SendInput.restype = ctypes.c_uint
user32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
user32.OpenInputDesktop.restype = wt.HANDLE
user32.CloseDesktop.argtypes = [wt.HANDLE]
user32.CloseDesktop.restype = wt.BOOL
user32.GetThreadDesktop.argtypes = [DWORD]
user32.GetThreadDesktop.restype = wt.HANDLE
user32.GetUserObjectInformationW.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, DWORD,
                                             ctypes.POINTER(DWORD)]
user32.GetUserObjectInformationW.restype = wt.BOOL
kernel32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
kernel32.CreateMutexW.restype = wt.HANDLE

WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
user32.EnumWindows.restype = wt.BOOL

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", DWORD),
        ("dwFlags", DWORD), ("time", DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", DWORD),
        ("time", DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", DWORD), ("u", _INPUTUNION)]


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def enable_dpi_awareness() -> None:
    """Per-monitor DPI awareness so coordinates are physical pixels."""
    try:
        if shcore is not None:
            shcore.SetProcessDpiAwareness(2)
            return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def screen_size() -> tuple[int, int]:
    return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))


def norm_to_px(x: int, y: int, w: int, h: int) -> tuple[int, int]:
    return round(x / 1000 * (w - 1)), round(y / 1000 * (h - 1))


def px_to_norm(px: int, py: int, w: int, h: int) -> tuple[int, int]:
    return round(px * 1000 / (w - 1)), round(py * 1000 / (h - 1))


def get_cursor() -> tuple[int, int]:
    pt = wt.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        raise OSError("GetCursorPos failed")
    return int(pt.x), int(pt.y)


def cursor_obj() -> dict:
    w, h = screen_size()
    px, py = get_cursor()
    nx, ny = px_to_norm(px, py, w, h)
    return {"x": nx, "y": ny, "px_x": px, "px_y": py}


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str = "", **extra):
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail
        self.extra = extra


# --------------------------------------------------------------------------
# Input injection
# --------------------------------------------------------------------------
VK_NAMES = {
    "enter": 0x0D, "esc": 0x1B, "tab": 0x09, "space": 0x20,
    "backspace": 0x08, "delete": 0x2E,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B,
    "insert": 0x2D, "capslock": 0x14, "printscreen": 0x2C, "pause": 0x13,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}
VK_ALIASES = {
    "return": "enter", "escape": "esc", "del": "delete", "ins": "insert",
    "pgup": "pageup", "pgdn": "pagedown", "control": "ctrl",
    "windows": "win", "meta": "win", "cmd": "win", "super": "win",
    "lctrl": "ctrl", "rctrl": "ctrl", "lalt": "alt", "ralt": "alt",
    "lshift": "shift", "rshift": "shift",
}
EXTENDED_KEYS = {
    "delete", "left", "up", "right", "down", "home", "end", "pageup",
    "pagedown", "insert", "win", "printscreen",
}


def resolve_key(name: str) -> tuple[int, bool]:
    """Return (virtual key code, is_extended) for a key name."""
    if not isinstance(name, str) or not name:
        raise ApiError(400, "unknown_key", "key name must be a non-empty string")
    raw = name.strip()
    key = VK_ALIASES.get(raw.lower(), raw.lower())
    if key in VK_NAMES:
        return VK_NAMES[key], key in EXTENDED_KEYS
    if len(raw) == 1:
        scan = user32.VkKeyScanW(raw)
        if scan != -1:
            return scan & 0xFF, False
    raise ApiError(400, "unknown_key", f"unknown key: {raw[:32]}")


def _send_input(inp: INPUT) -> None:
    sent = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
    if sent != 1:
        err = ctypes.get_last_error()
        raise OSError(f"SendInput failed (error {err})")


def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> None:
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.u.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    _send_input(inp)


def _abs_move(px: int, py: int) -> None:
    w, h = screen_size()
    ax = round(px * 65535 / max(w - 1, 1))
    ay = round(py * 65535 / max(h - 1, 1))
    _mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, ax, ay)


def _move_to(px: int, py: int) -> tuple[int, int]:
    """Move the cursor with SendInput absolute (never SetCursorPos) and verify."""
    _abs_move(px, py)
    cx, cy = get_cursor()
    if abs(cx - px) > 1 or abs(cy - py) > 1:
        # one retry, then fail honestly: callers must not click at a stale spot
        time.sleep(0.03)
        _abs_move(px, py)
        time.sleep(0.02)
        cx, cy = get_cursor()
        if abs(cx - px) > 1 or abs(cy - py) > 1:
            raise OSError(
                f"cursor move did not land: wanted ({px},{py}), cursor at ({cx},{cy})")
    return cx, cy


def _desktop_name(handle) -> str:
    buf = ctypes.create_unicode_buffer(256)
    needed = DWORD()
    if not user32.GetUserObjectInformationW(handle, 2, buf, ctypes.sizeof(buf),
                                            ctypes.byref(needed)):
        return ""
    return buf.value


def input_desktop_status() -> tuple[bool, str]:
    """True when this thread shares the currently active input desktop.

    False while the lock screen / UAC secure desktop (Winlogon) is in front:
    SendInput would return success yet deliver nothing, so we refuse instead.
    """
    h = user32.OpenInputDesktop(0, False, 0x0001 | 0x0100)  # READOBJECTS | SWITCHDESKTOP
    if not h:
        err = ctypes.get_last_error()
        return False, f"cannot open the active input desktop (error {err})"
    try:
        input_name = _desktop_name(h)
        thread_desk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        thread_name = _desktop_name(thread_desk) if thread_desk else ""
        if not input_name or not thread_name or input_name.lower() != thread_name.lower():
            return False, (f"input desktop is '{input_name or 'unknown'}', "
                           f"agent is on '{thread_name or 'unknown'}'")
        return True, input_name
    finally:
        user32.CloseDesktop(h)


def _key_input(vk: int, up: bool = False, extended: bool = False) -> None:
    flags = 0
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    if up:
        flags |= KEYEVENTF_KEYUP
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki = KEYBDINPUT(vk, user32.MapVirtualKeyW(vk, 0), flags, 0, 0)
    _send_input(inp)


def _unicode_char(ch: str) -> None:
    units = ch.encode("utf-16-le")
    for i in range(0, len(units), 2):
        code = units[i] | (units[i + 1] << 8)
        for up in (False, True):
            flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0)
            inp = INPUT()
            inp.type = INPUT_KEYBOARD
            inp.u.ki = KEYBDINPUT(0, code, flags, 0, 0)
            _send_input(inp)


def type_text(text: str) -> None:
    for ch in text:
        if ch == "\r":
            continue
        if ch == "\n":
            _key_input(0x0D, False)
            _key_input(0x0D, True)
        else:
            _unicode_char(ch)


def press_hotkey(keys: list[str]) -> None:
    resolved = [resolve_key(k) for k in keys]
    for vk, ext in resolved:
        _key_input(vk, False, ext)
        time.sleep(0.015)
    time.sleep(0.02)
    for vk, ext in reversed(resolved):
        _key_input(vk, True, ext)
        time.sleep(0.015)


def tap_key(name: str) -> None:
    vk, ext = resolve_key(name)
    _key_input(vk, False, ext)
    time.sleep(0.03)
    _key_input(vk, True, ext)


# --------------------------------------------------------------------------
# Windows / active window
# --------------------------------------------------------------------------
def list_windows() -> list[dict]:
    out: list[dict] = []

    def cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value
            if not title.strip():
                return True
            pid = DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            r = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            out.append({
                "hwnd": int(hwnd), "title": title, "pid": int(pid.value),
                "rect": [int(r.left), int(r.top), int(r.right), int(r.bottom)],
                "minimized": bool(user32.IsIconic(hwnd)),
            })
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def _window_info(hwnd) -> dict:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    pid = DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return {"hwnd": int(hwnd), "title": buf.value, "pid": int(pid.value)}


def active_window() -> dict:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return {"hwnd": 0, "title": "", "pid": 0}
    try:
        return _window_info(hwnd)
    except Exception:
        return {"hwnd": 0, "title": "", "pid": 0}


def focus_window(hwnd: int) -> dict:
    if not user32.IsWindow(hwnd):
        raise ApiError(404, "not_found", "window does not exist")
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    cur_tid = kernel32.GetCurrentThreadId()
    fg = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
    attached = []
    for tid in {fg_tid, tgt_tid}:
        if tid and tid != cur_tid:
            if user32.AttachThreadInput(cur_tid, tid, True):
                attached.append(tid)
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        for tid in attached:
            user32.AttachThreadInput(cur_tid, tid, False)
    time.sleep(0.08)
    fg2 = user32.GetForegroundWindow()
    info = _window_info(hwnd)
    if fg2 == hwnd:
        return {"ok": True, "focused": True, "hwnd": info["hwnd"], "title": info["title"],
                "pid": info["pid"]}
    raise ApiError(409, "focus_refused",
                   "Windows refused to bring the window to the foreground",
                   hwnd=info["hwnd"], focused=False,
                   foreground_hwnd=int(fg2 or 0))


# --------------------------------------------------------------------------
# Logging / rate limiting
# --------------------------------------------------------------------------
class ActionLog:
    def __init__(self, directory: str | Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.rotate()

    def rotate(self) -> None:
        cutoff = datetime.now().date() - timedelta(days=LOG_RETENTION_DAYS)
        for f in self.dir.glob("actions-*.jsonl"):
            try:
                d = datetime.strptime(f.stem[len("actions-"):], "%Y-%m-%d").date()
            except ValueError:
                continue
            try:
                if d < cutoff:
                    f.unlink()
            except OSError:
                pass

    def write(self, entry: dict) -> None:
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        path = self.dir / f"actions-{datetime.now().strftime('%Y-%m-%d')}.jsonl"
        with self.lock:
            try:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass


class AgentLog:
    """Plain operational log (start/stop/errors). Never contains secrets."""

    def __init__(self, directory: str | Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def write(self, msg: str) -> None:
        try:
            with open(self.dir / "agent.log", "a", encoding="utf-8") as fh:
                fh.write(f"{iso_now()} {msg}\n")
        except OSError:
            pass


class RateLimiter:
    def __init__(self, limit: int, window: float = 1.0):
        self.limit = limit
        self.window = window
        self.hits: deque[float] = deque()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        with self.lock:
            while self.hits and now - self.hits[0] >= self.window:
                self.hits.popleft()
            if len(self.hits) >= self.limit:
                return False
            self.hits.append(now)
            return True


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def default_config_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / APP_DIR_NAME


def config_file_path() -> Path:
    env = os.environ.get("SCREEN_BRIDGE_CONFIG")
    return Path(env) if env else default_config_dir() / "config.json"


def load_config(path: Path | None = None) -> dict:
    p = path or config_file_path()
    if not p.exists():
        raise RuntimeError(f"config not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(data)
    for name in ("ziggy_token", "owner_token"):
        if not isinstance(cfg.get(name), str) or len(cfg[name]) < 16:
            raise RuntimeError(f"config: {name} missing or too short")
    if cfg["ziggy_token"] == cfg["owner_token"]:
        raise RuntimeError("config: ziggy_token and owner_token must differ")
    cfg["host"] = "127.0.0.1"
    cfg["port"] = int(cfg.get("port", 8765))
    cfg["control_minutes"] = float(cfg.get("control_minutes", 15))
    cfg["cooldown_s"] = float(cfg.get("cooldown_s", 60))
    cfg["prompt_timeout_s"] = float(cfg.get("prompt_timeout_s", PROMPT_TIMEOUT_S))
    if cfg["prompt_timeout_s"] <= 0 or cfg["prompt_timeout_s"] > 120:
        raise RuntimeError("config: prompt_timeout_s must be in (0, 120]")
    cfg["allow_local_test_control"] = bool(cfg.get("allow_local_test_control", False))
    cfg["pill_hidden"] = bool(cfg.get("pill_hidden", False))
    cfg["logs_dir"] = os.environ.get("SCREEN_BRIDGE_LOG_DIR") or str(p.parent / "logs")
    cfg["config_path"] = str(p)
    return cfg


# --------------------------------------------------------------------------
# Agent state
# --------------------------------------------------------------------------
class Agent:
    def __init__(self, cfg: dict, action_log: ActionLog, ui_queue: "queue.Queue"):
        self.cfg = cfg
        self.action_log = action_log
        self.ui_queue = ui_queue
        self.lock = threading.RLock()
        self.mode = "view"
        self.control_expires_at = 0.0
        self.control_source: str | None = None
        self.cooldown_until = 0.0
        self.prompt_pending = False
        self.input_lock = threading.Lock()  # one injection sequence at a time
        self.started_at = time.time()
        self.input_limiter = RateLimiter(INPUT_RATE_PER_S)
        self.shot_limiter = RateLimiter(SHOT_RATE_PER_S)
        self._cap_cv = threading.Condition()
        self._capturing = False
        self._last_img = None
        self._last_ts = 0.0

    # -- mode ---------------------------------------------------------------
    def _expire_locked(self, now: float) -> None:
        if self.mode == "control" and now >= self.control_expires_at:
            self.mode = "view"
            self.control_expires_at = 0.0
            self.control_source = None

    def mode_info(self) -> dict:
        now = time.time()
        with self.lock:
            self._expire_locked(now)
            return {
                "mode": self.mode,
                "control_source": self.control_source,
                "control_expires_in": round(max(0.0, self.control_expires_at - now), 1)
                if self.mode == "control" else None,
                "cooldown_remaining_s": round(max(0.0, self.cooldown_until - now), 1),
            }

    def require_control(self) -> dict:
        info = self.mode_info()
        if info["mode"] != "control" or time.time() < self.cooldown_until:
            detail = "control is not enabled"
            if info["cooldown_remaining_s"] > 0:
                detail = "cooldown active"
            raise ApiError(403, "view_only", detail,
                           cooldown_remaining_s=info["cooldown_remaining_s"])
        ok, detail = input_desktop_status()
        if not ok:
            raise ApiError(503, "secure_desktop",
                           f"input not delivered: {detail} (lock screen or UAC prompt?)")
        return info

    def enable_control(self, minutes: float, source: str) -> dict:
        now = time.time()
        with self.lock:
            self._expire_locked(now)
            if now < self.cooldown_until:
                raise ApiError(403, "cooldown", "control is on cooldown after stop",
                               cooldown_remaining_s=round(self.cooldown_until - now, 1))
            self.mode = "control"
            self.control_expires_at = now + minutes * 60.0
            self.control_source = source
            self.prompt_pending = False
        return self.mode_info()

    def disable_control(self) -> dict:
        with self.lock:
            self.mode = "view"
            self.control_expires_at = 0.0
            self.control_source = None
        return self.mode_info()

    def stop_control(self, source: str) -> dict:
        now = time.time()
        with self.lock:
            was_control = self.mode == "control"
            self.mode = "view"
            self.control_expires_at = 0.0
            self.control_source = None
            if was_control:
                self.cooldown_until = now + float(self.cfg["cooldown_s"])
        return self.mode_info()

    def request_control(self, reason: str) -> dict:
        with self.lock:
            now = time.time()
            self._expire_locked(now)
            if self.mode == "control":
                raise ApiError(409, "already_control", "control is already enabled")
            if now < self.cooldown_until:
                raise ApiError(403, "cooldown", "control is on cooldown after stop",
                               cooldown_remaining_s=round(self.cooldown_until - now, 1))
            if not self.prompt_pending:
                self.prompt_pending = True
                self.ui_queue.put({"type": "prompt", "reason": reason})
        return {"ok": True, "status": "prompted"}

    def prompt_done(self) -> None:
        with self.lock:
            self.prompt_pending = False

    # -- status pill visibility --------------------------------------------
    def _persist_config_value(self, key: str, value) -> None:
        p = Path(self.cfg.get("config_path") or "")
        if not str(p) or not p.exists():
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return
        data[key] = value
        try:
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, p)
        except Exception:
            pass

    def set_pill_hidden(self, hidden: bool) -> bool:
        hidden = bool(hidden)
        with self.lock:
            self.cfg["pill_hidden"] = hidden
        self._persist_config_value("pill_hidden", hidden)
        self.ui_queue.put({"type": "pill", "hidden": hidden})
        return hidden

    def toggle_pill_hidden(self) -> bool:
        return self.set_pill_hidden(not bool(self.cfg.get("pill_hidden", False)))

    # -- capture ------------------------------------------------------------
    def get_frame(self, quality: int) -> tuple[bytes, tuple[int, int], float]:
        owner = False
        img = None
        ts = 0.0
        with self._cap_cv:
            if self._capturing:
                self._cap_cv.wait_for(lambda: not self._capturing, timeout=3.0)
                if self._last_img is None:
                    raise ApiError(503, "capture_unavailable", "no frame available")
                img, ts = self._last_img, self._last_ts
            else:
                self._capturing = True
                owner = True
        if owner:
            try:
                img = ImageGrab.grab()
                ts = time.time()
                if img is None:
                    raise RuntimeError("ImageGrab returned None")
                if img.mode != "RGB":
                    img = img.convert("RGB")
                with self._cap_cv:
                    self._last_img = img
                    self._last_ts = ts
            finally:
                with self._cap_cv:
                    self._capturing = False
                    self._cap_cv.notify_all()
        if all(hi == 0 for _lo, hi in img.getextrema()):
            raise ApiError(503, "secure_desktop",
                           "capture returned an all-black frame (secure desktop or lock screen?)")
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue(), (img.width, img.height), ts


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------
class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, addr, handler, agent: Agent):
        self.agent = agent
        super().__init__(addr, handler)


def _parse_int(value, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "bad_request", f"{name} must be an integer")
    if value < lo or value > hi:
        raise ApiError(400, "out_of_range", f"{name} must be between {lo} and {hi}")
    return value


def _parse_number(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError(400, "bad_request", f"{name} must be a number")
    return float(value)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"ScreenBridge/{VERSION}"
    sys_version = ""

    # -- plumbing -----------------------------------------------------------
    def log_message(self, fmt, *args):  # never print tokens/URLs to stderr
        return

    @property
    def agent(self) -> Agent:
        return self.server.agent  # type: ignore[attr-defined]

    def _send_json(self, status: int, obj: dict, extra_headers: dict | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, str(v))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _send_bytes(self, status: int, body: bytes, content_type: str,
                    headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad_request", "invalid Content-Length")
        if length < 0 or length > 1_000_000:
            raise ApiError(413, "too_large", "request body too large")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "bad_json", "body must be valid JSON")
        if not isinstance(body, dict):
            raise ApiError(400, "bad_json", "body must be a JSON object")
        return body

    def _authenticate(self) -> str:
        header = self.headers.get("Authorization") or ""
        parts = header.split(None, 1)
        token = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
        if not token:
            raise ApiError(401, "unauthorized", "missing bearer token")
        cfg = self.agent.cfg
        if hmac.compare_digest(token.encode("utf-8"), cfg["owner_token"].encode("utf-8")):
            return "owner"
        if hmac.compare_digest(token.encode("utf-8"), cfg["ziggy_token"].encode("utf-8")):
            return "ziggy"
        raise ApiError(401, "unauthorized", "invalid token")

    def _audit(self, action: str, data: dict | None = None, result: str = "ok", **extra) -> None:
        entry = {
            "ts": iso_now(),
            "endpoint": urlparse(self.path).path,
            "method": self.command,
            "role": getattr(self, "role", None),
            "mode": self.agent.mode_info()["mode"],
            "action": action,
            "data": data or {},
            "result": result,
        }
        entry.update(extra)
        self.agent.action_log.write(entry)

    def _require_owner(self) -> None:
        if self.role != "owner":
            raise ApiError(403, "owner_only", "this endpoint requires the owner token")

    # -- dispatch -----------------------------------------------------------
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        self.role = None
        path = urlparse(self.path).path
        try:
            self.role = self._authenticate()
        except ApiError as e:
            self.role = None
            self._send_json(e.status, {"ok": False, "error": e.code, "detail": e.detail},
                            {"WWW-Authenticate": "Bearer"} if e.status == 401 else None)
            return
        routes = {
            "GET": {
                "/v1/health": self.handle_health,
                "/v1/state": self.handle_state,
                "/v1/screenshot": self.handle_screenshot,
                "/v1/windows": self.handle_windows,
            },
            "POST": {
                "/v1/mouse": self.handle_mouse,
                "/v1/keyboard": self.handle_keyboard,
                "/v1/windows/focus": self.handle_focus,
                "/v1/control/request": self.handle_control_request,
                "/v1/control/enable": self.handle_control_enable,
                "/v1/control/disable": self.handle_control_disable,
                "/v1/control/local-test": self.handle_control_local_test,
                "/v1/pill": self.handle_pill,
            },
        }
        all_paths = set(routes["GET"]) | set(routes["POST"])
        if path not in all_paths:
            self._send_json(404, {"ok": False, "error": "not_found", "detail": "unknown endpoint"})
            return
        handler = routes[method].get(path)
        if handler is None:
            self._send_json(405, {"ok": False, "error": "method_not_allowed",
                                  "detail": f"{path} does not accept {method}"})
            return
        try:
            handler()
        except ApiError as e:
            payload = {"ok": False, "error": e.code, "detail": e.detail}
            payload.update(e.extra)
            if path in ("/v1/mouse", "/v1/keyboard", "/v1/windows/focus"):
                self._audit("error", result=e.code)
            else:
                self._audit(e.code, data={"detail": e.detail}, result="error")
            self._send_json(e.status, payload)
        except Exception as e:  # noqa: BLE001
            self._audit("internal_error", data={"error": type(e).__name__}, result="error")
            self._send_json(500, {"ok": False, "error": "internal_error",
                                  "detail": "unexpected agent error"})

    # -- GET ----------------------------------------------------------------
    def handle_health(self):
        info = self.agent.mode_info()
        self._audit("health")
        self._send_json(200, {
            "ok": True, "version": VERSION, "mode": info["mode"],
            "uptime_s": round(time.time() - self.agent.started_at, 1),
        })

    def handle_state(self):
        info = self.agent.mode_info()
        w, h = screen_size()
        cur = cursor_obj()
        act = active_window()
        self._audit("state")
        self._send_json(200, {
            "ok": True, "version": VERSION,
            "mode": info["mode"],
            "control_source": info["control_source"],
            "control_expires_in": info["control_expires_in"],
            "cooldown_remaining_s": info["cooldown_remaining_s"],
            "pill_hidden": bool(self.agent.cfg.get("pill_hidden", False)),
            "screen": {"width": w, "height": h},
            "cursor": cur,
            "active_window": act,
            "uptime_s": round(time.time() - self.agent.started_at, 1),
        })

    def handle_screenshot(self):
        if not self.agent.shot_limiter.allow():
            self._audit("screenshot", result="rate_limited")
            self._send_json(429, {"ok": False, "error": "rate_limited",
                                  "detail": f"max {SHOT_RATE_PER_S} screenshots/second"},
                            {"Retry-After": "1"})
            return
        qs = parse_qs(urlparse(self.path).query)
        try:
            quality = int((qs.get("quality") or ["70"])[0])
        except ValueError:
            raise ApiError(400, "bad_quality", "quality must be an integer 40-90")
        if quality < 40 or quality > 90:
            raise ApiError(400, "bad_quality", "quality must be between 40 and 90")
        fmt = (qs.get("format") or ["jpeg"])[0]
        if fmt not in ("jpeg", "json"):
            raise ApiError(400, "bad_format", "format must be jpeg or json")
        jpeg, (w, h), ts = self.agent.get_frame(quality)
        cur_px = get_cursor()
        info = self.agent.mode_info()
        stamp = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        self._audit("screenshot", data={"quality": quality, "format": fmt,
                                        "jpeg_bytes": len(jpeg)}, result="ok")
        if fmt == "json":
            payload = {
                "ok": True, "version": VERSION,
                "mode": info["mode"],
                "control_source": info["control_source"],
                "control_expires_in": info["control_expires_in"],
                "screen": {"width": w, "height": h},
                "cursor": cursor_obj(),
                "active_window": active_window(),
                "timestamp": stamp,
                "quality": quality,
                "jpeg_bytes": len(jpeg),
                "jpeg_base64": base64.b64encode(jpeg).decode("ascii"),
            }
            self._send_json(200, payload)
            return
        self._send_bytes(200, jpeg, "image/jpeg", {
            "X-Screen-Width": w,
            "X-Screen-Height": h,
            "X-Cursor-X": cur_px[0],
            "X-Cursor-Y": cur_px[1],
            "X-Mode": info["mode"],
            "X-Timestamp": stamp,
        })

    def handle_windows(self):
        self._audit("windows")
        self._send_json(200, {"ok": True, "windows": list_windows()})

    # -- mouse --------------------------------------------------------------
    def _xy(self, body: dict, w: int, h: int) -> tuple[int, int, int, int]:
        if "x" not in body or "y" not in body:
            raise ApiError(400, "bad_request", "x and y are required")
        nx = _parse_int(body["x"], "x", 0, 1000)
        ny = _parse_int(body["y"], "y", 0, 1000)
        px, py = norm_to_px(nx, ny, w, h)
        return nx, ny, px, py

    def handle_mouse(self):
        if not self.agent.input_limiter.allow():
            self._audit("mouse", result="rate_limited")
            self._send_json(429, {"ok": False, "error": "rate_limited",
                                  "detail": f"max {INPUT_RATE_PER_S} input requests/second"},
                            {"Retry-After": "1"})
            return
        body = self._read_json()
        action = body.get("action")
        if not isinstance(action, str) or action not in (
                "move", "click", "double_click", "right_click", "drag", "scroll"):
            raise ApiError(400, "unknown_action",
                           "action must be move|click|double_click|right_click|drag|scroll")
        info = self.agent.require_control()
        w, h = screen_size()
        btn = body.get("button", "left")
        if btn not in ("left", "right", "middle"):
            raise ApiError(400, "bad_request", "button must be left, right or middle")
        data: dict = {"action": action}
        log_extra: dict = {}
        # validate everything before injecting anything
        target = None
        if action in ("move", "click", "double_click", "right_click", "drag"):
            nx, ny, px, py = self._xy(body, w, h)
            target = (nx, ny, px, py)
            data.update({"x": nx, "y": ny, "px_x": px, "px_y": py})
        if action == "drag":
            if "to_x" not in body or "to_y" not in body:
                raise ApiError(400, "bad_request", "to_x and to_y are required for drag")
            tnx = _parse_int(body["to_x"], "to_x", 0, 1000)
            tny = _parse_int(body["to_y"], "to_y", 0, 1000)
            tpx, tpy = norm_to_px(tnx, tny, w, h)
            data.update({"to_x": tnx, "to_y": tny, "to_px_x": tpx, "to_px_y": tpy})
        elif action == "scroll":
            if "scroll_dy" not in body:
                raise ApiError(400, "bad_request", "scroll_dy is required for scroll")
            dy = body["scroll_dy"]
            if isinstance(dy, bool) or not isinstance(dy, int):
                raise ApiError(400, "bad_request", "scroll_dy must be an integer")
            if dy == 0 or abs(dy) > 100:
                raise ApiError(400, "out_of_range", "scroll_dy must be a non-zero integer in -100..100")
            data["scroll_dy"] = dy
            if "x" in body or "y" in body:
                nx, ny, px, py = self._xy(body, w, h)
                target = (nx, ny, px, py)
                data.update({"x": nx, "y": ny, "px_x": px, "px_y": py})
        elif action in ("click", "double_click"):
            data["button"] = btn
        self._audit(action, data, result="pending", phase="begin")
        try:
            with self.agent.input_lock:
                if action == "move":
                    _move_to(target[2], target[3])
                elif action == "click":
                    _move_to(target[2], target[3])
                    time.sleep(0.03)
                    down, up = {"left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
                                "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
                                "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)}[btn]
                    _mouse_input(down)
                    time.sleep(0.025)
                    _mouse_input(up)
                elif action == "right_click":
                    _move_to(target[2], target[3])
                    time.sleep(0.03)
                    _mouse_input(MOUSEEVENTF_RIGHTDOWN)
                    time.sleep(0.025)
                    _mouse_input(MOUSEEVENTF_RIGHTUP)
                elif action == "double_click":
                    _move_to(target[2], target[3])
                    time.sleep(0.03)
                    for _ in range(2):
                        _mouse_input(MOUSEEVENTF_LEFTDOWN)
                        time.sleep(0.025)
                        _mouse_input(MOUSEEVENTF_LEFTUP)
                        time.sleep(0.06)
                elif action == "drag":
                    steps = 20
                    sx, sy, ex, ey = target[2], target[3], tpx, tpy
                    _move_to(sx, sy)
                    time.sleep(0.03)
                    _mouse_input(MOUSEEVENTF_LEFTDOWN)
                    time.sleep(0.03)
                    for i in range(1, steps + 1):
                        ix = round(sx + (ex - sx) * i / steps)
                        iy = round(sy + (ey - sy) * i / steps)
                        _abs_move(ix, iy)
                        time.sleep(0.01)
                    _move_to(ex, ey)
                    time.sleep(0.03)
                    _mouse_input(MOUSEEVENTF_LEFTUP)
                elif action == "scroll":
                    if target is not None:
                        _move_to(target[2], target[3])
                        time.sleep(0.02)
                    dy = data["scroll_dy"]
                    step = 120 if dy > 0 else -120
                    for _ in range(abs(dy)):
                        _mouse_input(MOUSEEVENTF_WHEEL, data=step)
                        time.sleep(0.01)
                time.sleep(SETTLE_S)
        except Exception as e:  # noqa: BLE001
            self._audit(action, data, result="error", phase="result",
                        error=type(e).__name__, mode=info["mode"])
            raise ApiError(500, "input_failed", str(e))
        cur = cursor_obj()
        self._audit(action, data, result="ok", phase="result", mode=info["mode"])
        resp = {"ok": True, "action": action, "cursor": cur}
        if target is not None:
            resp.update({"x": target[0], "y": target[1],
                         "px_x": target[2], "px_y": target[3]})
        self._send_json(200, resp)

    # -- keyboard -----------------------------------------------------------
    def handle_keyboard(self):
        if not self.agent.input_limiter.allow():
            self._audit("keyboard", result="rate_limited")
            self._send_json(429, {"ok": False, "error": "rate_limited",
                                  "detail": f"max {INPUT_RATE_PER_S} input requests/second"},
                            {"Retry-After": "1"})
            return
        body = self._read_json()
        action = body.get("action")
        if not isinstance(action, str) or action not in ("type", "hotkey", "key"):
            raise ApiError(400, "unknown_action", "action must be type|hotkey|key")
        info = self.agent.require_control()
        data: dict = {"action": action}
        text = ""
        keys: list[str] = []
        key = ""
        if action == "type":
            text = body.get("text")
            if not isinstance(text, str):
                raise ApiError(400, "bad_request", "text must be a string")
            if len(text) == 0:
                raise ApiError(400, "bad_request", "text must not be empty")
            if len(text) > MAX_TEXT_LEN:
                raise ApiError(400, "text_too_long", f"text exceeds {MAX_TEXT_LEN} characters")
            data["text_len"] = len(text)
        elif action == "key":
            key = body.get("key")
            resolve_key(key)  # validates
            data["key"] = key.strip().lower()
        elif action == "hotkey":
            raw_keys = body.get("keys")
            if not isinstance(raw_keys, list) or not (1 <= len(raw_keys) <= 8):
                raise ApiError(400, "bad_request", "keys must be a list of 1-8 key names")
            for k in raw_keys:
                resolve_key(k)
            keys = [k.strip().lower() for k in raw_keys]
            data["keys"] = keys
        self._audit(action, data, result="pending", phase="begin")
        try:
            with self.agent.input_lock:
                if action == "type":
                    type_text(text)
                elif action == "key":
                    tap_key(key)
                else:
                    press_hotkey(keys)
                time.sleep(SETTLE_S)
        except Exception as e:  # noqa: BLE001
            self._audit(action, data, result="error", phase="result",
                        error=type(e).__name__, mode=info["mode"])
            raise ApiError(500, "input_failed", str(e))
        self._audit(action, data, result="ok", phase="result", mode=info["mode"])
        resp = {"ok": True, "action": action, "cursor": cursor_obj()}
        if action == "type":
            resp["text_len"] = len(text)
        elif action == "key":
            resp["key"] = data["key"]
        else:
            resp["keys"] = keys
        self._send_json(200, resp)

    # -- window focus -------------------------------------------------------
    def handle_focus(self):
        if not self.agent.input_limiter.allow():
            self._audit("focus", result="rate_limited")
            self._send_json(429, {"ok": False, "error": "rate_limited",
                                  "detail": f"max {INPUT_RATE_PER_S} input requests/second"},
                            {"Retry-After": "1"})
            return
        body = self._read_json()
        info = self.agent.require_control()
        if "hwnd" in body:
            hwnd = _parse_int(body["hwnd"], "hwnd", 1, 2**63 - 1)
        elif isinstance(body.get("title_contains"), str) and body["title_contains"].strip():
            needle = body["title_contains"].strip().lower()
            matches = [w for w in list_windows() if needle in w["title"].lower()]
            if not matches:
                raise ApiError(404, "not_found", "no visible window title matches")
            hwnd = matches[0]["hwnd"]
        else:
            raise ApiError(400, "bad_request", "provide hwnd or title_contains")
        self._audit("focus", {"title_contains": body.get("title_contains")}, result="pending",
                    phase="begin")
        try:
            result = focus_window(hwnd)
        except ApiError as e:
            self._audit("focus", {"hwnd": hwnd}, result=e.code, phase="result", mode=info["mode"])
            raise
        self._audit("focus", {"hwnd": hwnd}, result="ok", phase="result", mode=info["mode"])
        self._send_json(200, result)

    # -- control gate -------------------------------------------------------
    def handle_control_request(self):
        body = self._read_json()
        reason = body.get("reason", "")
        if not isinstance(reason, str):
            raise ApiError(400, "bad_request", "reason must be a string")
        # strip control chars, keep it short for the prompt
        reason = "".join(ch for ch in reason if ch.isprintable()).strip()[:200]
        result = self.agent.request_control(reason)
        self._audit("control_request", {"reason_len": len(reason)})
        self._send_json(202, result)

    def handle_control_enable(self):
        self._require_owner()
        body = self._read_json()
        minutes = body.get("minutes", self.agent.cfg["control_minutes"])
        minutes = _parse_number(minutes, "minutes")
        if minutes < 5 or minutes > 60:
            raise ApiError(400, "bad_request", "minutes must be between 5 and 60")
        info = self.agent.enable_control(minutes, "owner")
        self._audit("control_enable", {"minutes": minutes, "source": "owner"})
        self._send_json(200, {"ok": True, "version": VERSION, **info})

    def handle_control_disable(self):
        self._require_owner()
        info = self.agent.disable_control()
        self._audit("control_disable", {})
        self._send_json(200, {"ok": True, "version": VERSION, **info})

    def handle_pill(self):
        self._require_owner()
        body = self._read_json()
        hidden = body.get("hidden")
        if not isinstance(hidden, bool):
            raise ApiError(400, "bad_request", "hidden must be true or false")
        self.agent.set_pill_hidden(hidden)
        self._audit("pill", {"hidden": hidden})
        self._send_json(200, {"ok": True, "version": VERSION, "pill_hidden": hidden,
                              **self.agent.mode_info()})

    def handle_control_local_test(self):
        if not self.agent.cfg.get("allow_local_test_control"):
            raise ApiError(403, "local_test_disabled", "allow_local_test_control is false")
        if any(k.lower().startswith("tailscale-") for k in self.headers.keys()):
            raise ApiError(403, "local_only", "proxied requests cannot use local test control")
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            raise ApiError(403, "local_only", "local test control only works from loopback")
        body = self._read_json()
        seconds = _parse_number(body.get("seconds"), "seconds")
        if seconds <= 0 or seconds > 3600:
            raise ApiError(400, "bad_request", "seconds must be in (0, 3600]")
        info = self.agent.enable_control(seconds / 60.0, "local")
        self._audit("control_local_test", {"seconds": seconds})
        self._send_json(200, {"ok": True, "version": VERSION, **info})


# --------------------------------------------------------------------------
# Hotkey watcher (Ctrl+Alt+S)
# --------------------------------------------------------------------------
user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
user32.RegisterHotKey.restype = wt.BOOL
user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wt.BOOL
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PeekMessageW.restype = wt.BOOL


def _hotkey_stop(agent: Agent) -> None:
    if agent.mode_info()["mode"] == "control":
        agent.stop_control("hotkey")
        agent.action_log.write({
            "ts": iso_now(), "endpoint": "hotkey", "method": "LOCAL",
            "role": "local", "mode": "view", "action": "stop_hotkey",
            "data": {"keys": ["ctrl", "alt", "s"]}, "result": "ok",
        })


def _hotkey_toggle_pill(agent: Agent) -> None:
    hidden = agent.toggle_pill_hidden()
    agent.action_log.write({
        "ts": iso_now(), "endpoint": "hotkey", "method": "LOCAL",
        "role": "local", "mode": agent.mode_info()["mode"], "action": "toggle_pill",
        "data": {"keys": ["ctrl", "alt", "h"], "hidden": hidden}, "result": "ok",
    })


def watch_hotkey(agent: Agent, stop_event: threading.Event) -> None:
    """Ctrl+Alt+S stops control; Ctrl+Alt+H hides/shows the status indicator."""
    VK_CONTROL, VK_MENU, VK_S, VK_H = 0x11, 0x12, 0x53, 0x48
    MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x0001, 0x0002, 0x4000
    STOP_ID, TOGGLE_ID = 0xB1D6, 0xB1D7
    reg_stop = bool(user32.RegisterHotKey(
        None, STOP_ID, MOD_ALT | MOD_CONTROL | MOD_NOREPEAT, VK_S))
    reg_toggle = bool(user32.RegisterHotKey(
        None, TOGGLE_ID, MOD_ALT | MOD_CONTROL | MOD_NOREPEAT, VK_H))
    if reg_stop and reg_toggle:
        msg = wt.MSG()
        while not stop_event.is_set():
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                if msg.message == 0x0312:  # WM_HOTKEY
                    hid = int(msg.wParam)
                    if hid == STOP_ID:
                        _hotkey_stop(agent)
                    elif hid == TOGGLE_ID:
                        _hotkey_toggle_pill(agent)
            stop_event.wait(0.05)
        user32.UnregisterHotKey(None, STOP_ID)
        user32.UnregisterHotKey(None, TOGGLE_ID)
        return
    if reg_stop:
        user32.UnregisterHotKey(None, STOP_ID)
    if reg_toggle:
        user32.UnregisterHotKey(None, TOGGLE_ID)
    # fallback: polling the async key state
    armed_s = True
    armed_h = True
    while not stop_event.is_set():
        ctrl = bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
        alt = bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000)
        s = bool(user32.GetAsyncKeyState(VK_S) & 0x8000)
        h = bool(user32.GetAsyncKeyState(VK_H) & 0x8000)
        if ctrl and alt and s:
            if armed_s:
                armed_s = False
                _hotkey_stop(agent)
        else:
            armed_s = True
        if ctrl and alt and h:
            if armed_h:
                armed_h = False
                _hotkey_toggle_pill(agent)
        else:
            armed_h = True
        stop_event.wait(0.05)


# --------------------------------------------------------------------------
# Status pill + dialogs (tkinter, main thread)
# --------------------------------------------------------------------------
def run_ui(agent: Agent, ui_queue: "queue.Queue", stop_event: threading.Event) -> None:
    import tkinter as tk

    BG = "#14181B"
    BORDER = "#2B343B"
    FG = "#E6EDF2"
    MUTED = "#9AA7B2"
    VIEW_DOT = "#3DDC97"
    CONTROL_BG = "#A4262C"
    CONTROL_BORDER = "#F2B8B5"

    root = tk.Tk()
    root.title("Screen Bridge")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=BORDER)

    pill = tk.Frame(root, bg=BG, padx=13, pady=7)
    pill.pack(padx=1, pady=1)
    dot = tk.Canvas(pill, width=10, height=10, bg=BG, highlightthickness=0, bd=0)
    dot.grid(row=0, column=0, padx=(0, 8))
    dot_id = dot.create_oval(1, 1, 9, 9, fill=VIEW_DOT, outline="")
    label = tk.Label(pill, text="VIEW ONLY", bg=BG, fg=FG, font=("Segoe UI", 10, "bold"))
    label.grid(row=0, column=1)

    state = {"mode": None, "control_bg": BG, "dialog": None, "prompt": None,
             "confirm_close": None, "pos": None, "drag": None,
             "hidden": bool(agent.cfg.get("pill_hidden", False))}

    def ui_audit(action: str, data: dict | None = None, result: str = "ok") -> None:
        agent.action_log.write({
            "ts": iso_now(), "endpoint": "ui", "method": "LOCAL", "role": "local",
            "mode": agent.mode_info()["mode"], "action": action,
            "data": data or {}, "result": result,
        })

    def apply_colors(bg: str, border: str, fg: str, dot_fill: str) -> None:
        root.configure(bg=border)
        pill.configure(bg=bg)
        dot.configure(bg=bg)
        label.configure(bg=bg, fg=fg)
        dot.itemconfigure(dot_id, fill=dot_fill)

    def place_pill() -> None:
        root.update_idletasks()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = root.winfo_reqwidth(), root.winfo_reqheight()
        if state["pos"] is None:
            x = max(0, sw - w - 14)
            y = max(0, sh - h - 56)
        else:
            px, py = state["pos"]
            x = max(0, min(sw - w, px))
            y = max(0, min(sh - h, py))
            state["pos"] = (x, y)
        root.geometry(f"+{x}+{y}")

    def on_pill_press(event) -> None:
        state["drag"] = {"sx": event.x_root, "sy": event.y_root,
                         "wx": root.winfo_x(), "wy": root.winfo_y(), "moved": False}

    def on_pill_motion(event) -> None:
        d = state.get("drag")
        if not d:
            return
        dx = event.x_root - d["sx"]
        dy = event.y_root - d["sy"]
        if not d["moved"] and abs(dx) + abs(dy) < 5:
            return
        d["moved"] = True
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = root.winfo_width(), root.winfo_height()
        nx = max(0, min(sw - w, d["wx"] + dx))
        ny = max(0, min(sh - h, d["wy"] + dy))
        state["pos"] = (nx, ny)
        root.geometry(f"+{nx}+{ny}")

    def on_pill_release(event) -> None:
        d = state.pop("drag", None)
        if d is None:
            return
        if d["moved"]:
            pos = state["pos"] or (0, 0)
            ui_audit("pill_moved", {
                "x": pos[0], "y": pos[1], "from": [d["wx"], d["wy"]],
                "press": [d["sx"], d["sy"]],
                "release": [int(event.x_root), int(event.y_root)],
            })
        else:
            on_pill_click()

    def apply_pill_visibility(hidden: bool) -> None:
        hidden = bool(hidden)
        state["hidden"] = hidden
        if hidden:
            close_dialog()
            root.withdraw()
        else:
            root.deiconify()
            root.lift()
            root.attributes("-topmost", True)
            place_pill()

    def refresh_pill() -> None:
        info = agent.mode_info()
        mode = info["mode"]
        if mode != state["mode"]:
            state["mode"] = mode
            if mode == "control":
                # CONTROL indicator is a compact red dot only; the label is hidden
                # (click the dot or press Ctrl+Alt+S to stop).
                label.grid_remove()
                pill.configure(padx=6, pady=6)
                apply_colors(CONTROL_BG, CONTROL_BORDER, "#FFFFFF", "#FFFFFF")
            else:
                pill.configure(padx=13, pady=7)
                label.configure(text="VIEW ONLY")
                label.grid()
                apply_colors(BG, BORDER, FG, VIEW_DOT)
            place_pill()

    def close_dialog() -> None:
        d = state["dialog"]
        state["dialog"] = None
        if d is not None:
            try:
                d.grab_release()
                d.destroy()
            except tk.TclError:
                pass

    def make_dialog(title: str, body: str, buttons: list[tuple[str, object, bool]],
                    on_close=None) -> tk.Toplevel:
        d = tk.Toplevel(root)
        d.overrideredirect(True)
        d.attributes("-topmost", True)
        d.configure(bg=BORDER)
        inner = tk.Frame(d, bg=BG, padx=22, pady=18)
        inner.pack(padx=1, pady=1)
        tk.Label(inner, text=title, bg=BG, fg=FG, font=("Segoe UI", 12, "bold"),
                 anchor="w", justify="left").pack(fill="x")
        tk.Label(inner, text=body, bg=BG, fg=MUTED, font=("Segoe UI", 10),
                 anchor="w", justify="left", wraplength=380).pack(fill="x", pady=(8, 16))
        row = tk.Frame(inner, bg=BG)
        row.pack(fill="x")

        def wrapped(fn):
            def call():
                try:
                    fn()
                finally:
                    close_dialog()
            return call

        for text_label, cb, primary in buttons:
            b = tk.Button(row, text=text_label, command=wrapped(cb), relief="flat", bd=0,
                          font=("Segoe UI", 10, "bold" if primary else "normal"),
                          bg="#2F6F5E" if primary else "#232B31",
                          fg="#FFFFFF" if primary else FG,
                          activebackground="#3A8673" if primary else "#2E3941",
                          activeforeground="#FFFFFF", padx=14, pady=7, cursor="hand2",
                          highlightthickness=0, takefocus=0)
            b.pack(side="right", padx=(8, 0))
        d.update_idletasks()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = d.winfo_reqwidth(), d.winfo_reqheight()
        d.geometry(f"+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2)}")
        d.bind("<Escape>", lambda _e: (on_close() if on_close else close_dialog()))
        d.protocol("WM_DELETE_WINDOW", lambda: (on_close() if on_close else close_dialog()))
        state["dialog"] = d
        d.lift()
        d.grab_set()
        try:
            d.focus_force()
        except tk.TclError:
            pass
        return d

    def on_pill_click(_event=None) -> None:
        if state["dialog"] is not None or state["prompt"] is not None:
            return
        def do_local_enable() -> None:
            try:
                agent.enable_control(agent.cfg["control_minutes"], "local")
                ui_audit("local_enable", {"source": "local", "minutes": agent.cfg["control_minutes"]})
            except ApiError as e:
                ui_audit("local_enable", {"source": "local"}, result=e.code)

        def do_local_stop() -> None:
            agent.stop_control("local")
            ui_audit("local_stop", {"source": "local"})

        info = agent.mode_info()
        if info["mode"] == "control":
            make_dialog(
                "Stop control now?",
                "Input control will end immediately and stay blocked for "
                f"{int(agent.cfg['cooldown_s'])} seconds.",
                [("Stop control", do_local_stop, True),
                 ("Cancel", lambda: None, False)],
            )
        elif info["cooldown_remaining_s"] > 0:
            make_dialog(
                "Cooldown active",
                f"Control was just stopped. It can be enabled again in "
                f"{int(info['cooldown_remaining_s']) + 1} s.",
                [("OK", lambda: None, True)],
            )
        else:
            mins = agent.cfg["control_minutes"]
            make_dialog(
                "Enable control?",
                f"Ziggy will be able to move the mouse and type on this PC for "
                f"{mins:g} minutes. Ctrl+Alt+S stops it instantly.",
                [("Enable control", do_local_enable, True),
                 ("Cancel", lambda: None, False)],
            )

    for widget in (pill, dot, label):
        widget.bind("<ButtonPress-1>", on_pill_press)
        widget.bind("<B1-Motion>", on_pill_motion)
        widget.bind("<ButtonRelease-1>", on_pill_release)
        widget.configure(cursor="fleur")

    prompt_after = {"id": None}

    def close_prompt(allow: bool, auto: bool = False) -> None:
        p = state["prompt"]
        if p is None:
            return
        state["prompt"] = None
        agent.prompt_done()
        if prompt_after["id"] is not None:
            try:
                root.after_cancel(prompt_after["id"])
            except tk.TclError:
                pass
            prompt_after["id"] = None
        try:
            p.grab_release()
            p.destroy()
        except tk.TclError:
            pass
        if allow:
            try:
                agent.enable_control(agent.cfg["control_minutes"], "request")
                ui_audit("allow_request", {"source": "request"}, result="ok")
            except ApiError as e:
                ui_audit("allow_request", {"source": "request"}, result=e.code)
        else:
            ui_audit("deny_request", {"auto": bool(auto)}, result="ok")

    def show_prompt(reason: str) -> None:
        if state["prompt"] is not None:
            try:
                state["prompt"].lift()
            except tk.TclError:
                pass
            return
        if state["dialog"] is not None:
            close_dialog()
        ui_audit("prompt_shown", {"reason_len": len(reason)})
        timeout_s = float(agent.cfg.get("prompt_timeout_s", PROMPT_TIMEOUT_S))
        deadline = time.monotonic() + timeout_s
        d = tk.Toplevel(root)
        d.overrideredirect(True)
        d.attributes("-topmost", True)
        d.configure(bg="#F2B8B5")
        inner = tk.Frame(d, bg=BG, padx=22, pady=18)
        inner.pack(padx=1, pady=1)
        tk.Label(inner, text="Ziggy requests control", bg=BG, fg=FG,
                 font=("Segoe UI", 12, "bold"), anchor="w").pack(fill="x")
        body_text = reason if reason else "(no reason given)"
        tk.Label(inner, text=body_text, bg=BG, fg=FG, font=("Segoe UI", 10),
                 anchor="w", justify="left", wraplength=380).pack(fill="x", pady=(8, 4))
        countdown = tk.Label(inner, text=f"Auto-deny in {timeout_s:g} s", bg=BG,
                             fg=MUTED, font=("Segoe UI", 9), anchor="w")
        countdown.pack(fill="x", pady=(0, 14))
        row = tk.Frame(inner, bg=BG)
        row.pack(fill="x")
        tk.Button(row, text="Deny", command=lambda: close_prompt(False), relief="flat", bd=0,
                  font=("Segoe UI", 10), bg="#232B31", fg=FG, activebackground="#2E3941",
                  activeforeground=FG, padx=16, pady=7, cursor="hand2",
                  highlightthickness=0, takefocus=0).pack(side="right", padx=(8, 0))
        mins = int(agent.cfg["control_minutes"]) if agent.cfg["control_minutes"] == int(agent.cfg["control_minutes"]) else agent.cfg["control_minutes"]
        tk.Button(row, text=f"Allow {mins} min", command=lambda: close_prompt(True),
                  relief="flat", bd=0, font=("Segoe UI", 10, "bold"), bg="#A4262C",
                  fg="#FFFFFF", activebackground="#C13A3F", activeforeground="#FFFFFF",
                  padx=16, pady=7, cursor="hand2", highlightthickness=0,
                  takefocus=0).pack(side="right")
        d.update_idletasks()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = d.winfo_reqwidth(), d.winfo_reqheight()
        d.geometry(f"+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2)}")
        d.bind("<Escape>", lambda _e: close_prompt(False))
        state["prompt"] = d
        d.lift()
        try:
            d.grab_set()
            d.focus_force()
        except tk.TclError:
            pass

        def tick_countdown() -> None:
            if state["prompt"] is not d:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                close_prompt(False, auto=True)
                return
            try:
                countdown.configure(text=f"Auto-deny in {int(remaining) + 1} s")
                prompt_after["id"] = root.after(250, tick_countdown)
            except tk.TclError:
                pass

        prompt_after["id"] = root.after(250, tick_countdown)

    def tick() -> None:
        if stop_event.is_set():
            try:
                root.destroy()
            except tk.TclError:
                pass
            return
        while True:
            try:
                msg = ui_queue.get_nowait()
            except queue.Empty:
                break
            if msg.get("type") == "prompt":
                show_prompt(msg.get("reason", ""))
            elif msg.get("type") == "pill":
                apply_pill_visibility(msg.get("hidden", False))
        refresh_pill()
        root.after(100, tick)

    place_pill()
    refresh_pill()
    if state["hidden"]:
        root.withdraw()
    root.after(100, tick)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def acquire_single_instance():
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return None
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


def main() -> int:
    enable_dpi_awareness()
    try:
        cfg = load_config()
    except Exception as e:  # noqa: BLE001
        print(f"screen_bridge: {e}", file=sys.stderr)
        return 2
    os.makedirs(cfg["logs_dir"], exist_ok=True)
    alog = AgentLog(cfg["logs_dir"])
    mutex = acquire_single_instance()
    if mutex is None:
        alog.write("start skipped: already running")
        return 3
    action_log = ActionLog(cfg["logs_dir"])
    ui_queue: "queue.Queue" = queue.Queue()
    agent = Agent(cfg, action_log, ui_queue)
    stop_event = threading.Event()
    threading.Thread(target=watch_hotkey, args=(agent, stop_event), daemon=True,
                     name="hotkey-watcher").start()
    try:
        server = BridgeServer((cfg["host"], cfg["port"]), Handler, agent)
    except OSError as e:
        alog.write(f"bind failed on {cfg['host']}:{cfg['port']}: {e}")
        print(f"screen_bridge: bind failed: {e}", file=sys.stderr)
        return 4
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                     daemon=True, name="http").start()
    alog.write(f"started pid={os.getpid()} on {cfg['host']}:{cfg['port']} mode=view")
    try:
        run_ui(agent, ui_queue, stop_event)
    except Exception as e:  # noqa: BLE001
        alog.write(f"ui failed: {type(e).__name__}: {e}")
        return 5
    finally:
        stop_event.set()
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        alog.write("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
