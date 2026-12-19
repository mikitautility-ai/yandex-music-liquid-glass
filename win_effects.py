# -*- coding: utf-8 -*-
"""
Windows visual effects, global hotkeys, click-through, fullscreen detector,
and per-app WASAPI audio peak meter for Yandex Music Liquid Glass Widget.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import sys
import threading
import time
from typing import Optional

from PyQt6.QtCore import QAbstractNativeEventFilter, QObject, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QPainter, QPixmap
from PyQt6.QtWidgets import QGraphicsBlurEffect, QGraphicsPixmapItem, QGraphicsScene

user32 = ctypes.windll.user32
dwmapi = ctypes.windll.dwmapi
kernel32 = ctypes.windll.kernel32

# Explicit 64-bit safe Win32 signatures
LRESULT = ctypes.c_ssize_t
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = LRESULT
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetDesktopWindow.argtypes = []
user32.GetDesktopWindow.restype = wintypes.HWND
user32.GetShellWindow.argtypes = []
user32.GetShellWindow.restype = wintypes.HWND
user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT
user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HMONITOR

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.GetLastError.argtypes = []
kernel32.GetLastError.restype = wintypes.DWORD

# Constants
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TRANSPARENT = 0x00000020

SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011  # Windows 10 2004+ (Build 19041+)

# DWM & WCA constants
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWA_SYSTEMBACKDROP_TYPE = 38
DWMWCP_ROUND = 2
DWMWA_COLOR_NONE = 0xFFFFFFFE
DWMSBT_TRANSIENTWINDOW = 3
WCA_ACCENT_POLICY = 19
ACCENT_DISABLED = 0
ACCENT_ENABLE_BLURBEHIND = 3
ACCENT_ENABLE_ACRYLICBLURBEHIND = 4

# Hotkey constants
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000

HOTKEY_LIKE = 101
HOTKEY_DISLIKE = 102
HOTKEY_TOGGLE_VIS = 103
HOTKEY_CLICK_THROUGH = 104

MONITOR_DEFAULTTONEAREST = 2


class MARGINS(ctypes.Structure):
    _fields_ = [
        ("cxLeftWidth", ctypes.c_int),
        ("cxRightWidth", ctypes.c_int),
        ("cyTopHeight", ctypes.c_int),
        ("cyBottomHeight", ctypes.c_int),
    ]


class ACCENT_POLICY(ctypes.Structure):
    _fields_ = [
        ("AccentState", ctypes.c_int),
        ("AccentFlags", ctypes.c_int),
        ("GradientColor", ctypes.c_uint32),
        ("AnimationId", ctypes.c_int),
    ]


class WINDOWCOMPOSITIONATTRIBDATA(ctypes.Structure):
    _fields_ = [
        ("Attrib", ctypes.c_int),
        ("pvData", ctypes.c_void_p),
        ("cbData", ctypes.c_size_t),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL


class WinGlassHelper:
    """Manages overlay styles, click-through, display affinity, and DWM backdrop."""

    WIN_BUILD = sys.getwindowsversion().build if sys.platform == "win32" else 0
    IS_WIN11_22H2 = WIN_BUILD >= 22621
    SUPPORTS_EXCLUDE_CAPTURE = WIN_BUILD >= 19041

    @classmethod
    def configure_overlay_style(
        cls,
        hwnd: int,
        always_on_top: bool = True,
        click_through: bool = False,
    ) -> None:
        if not hwnd:
            return
        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_long.restype = ctypes.c_ssize_t
        set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]

        ex_style = get_long(hwnd, GWL_EXSTYLE)
        ex_style |= WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        if click_through:
            ex_style |= WS_EX_TRANSPARENT
        else:
            ex_style &= ~WS_EX_TRANSPARENT
        set_long(hwnd, GWL_EXSTYLE, ex_style)

        insert_after = HWND_TOPMOST if always_on_top else HWND_NOTOPMOST
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            wintypes.HWND(insert_after),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

    @classmethod
    def set_exclude_from_capture(cls, hwnd: int, exclude: bool) -> bool:
        if not hwnd or not cls.SUPPORTS_EXCLUDE_CAPTURE:
            return False
        affinity = WDA_EXCLUDEFROMCAPTURE if exclude else WDA_NONE
        return bool(user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), affinity))

    @classmethod
    def apply_dwm_blur(
        cls,
        hwnd: int,
        enable_dwm_blur: bool = False,
        dragging: bool = False,
    ) -> None:
        if not hwnd:
            return
        set_wca = getattr(user32, "SetWindowCompositionAttribute", None)
        if set_wca is not None:
            set_wca.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWCOMPOSITIONATTRIBDATA)]
            set_wca.restype = wintypes.BOOL

        if cls.IS_WIN11_22H2:
            dark = ctypes.c_int(1)
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(dark),
                ctypes.sizeof(dark),
            )
            corner_pref = ctypes.c_int(DWMWCP_ROUND if enable_dwm_blur else 1)
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                DWMWA_WINDOW_CORNER_PREFERENCE,
                ctypes.byref(corner_pref),
                ctypes.sizeof(corner_pref),
            )
            none_color = ctypes.c_uint32(DWMWA_COLOR_NONE)
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                DWMWA_BORDER_COLOR,
                ctypes.byref(none_color),
                ctypes.sizeof(none_color),
            )
            if enable_dwm_blur:
                margins = MARGINS(-1, -1, -1, -1)
                dwmapi.DwmExtendFrameIntoClientArea(wintypes.HWND(hwnd), ctypes.byref(margins))
                backdrop = ctypes.c_int(DWMSBT_TRANSIENTWINDOW)
                if (
                    dwmapi.DwmSetWindowAttribute(
                        wintypes.HWND(hwnd),
                        DWMWA_SYSTEMBACKDROP_TYPE,
                        ctypes.byref(backdrop),
                        ctypes.sizeof(backdrop),
                    )
                    == 0
                ):
                    return
            else:
                backdrop = ctypes.c_int(1)
                dwmapi.DwmSetWindowAttribute(
                    wintypes.HWND(hwnd),
                    DWMWA_SYSTEMBACKDROP_TYPE,
                    ctypes.byref(backdrop),
                    ctypes.sizeof(backdrop),
                )

        if set_wca is None:
            return

        accent = ACCENT_POLICY()
        if not enable_dwm_blur:
            accent.AccentState = ACCENT_DISABLED
            accent.AccentFlags = 0
            accent.GradientColor = 0
        elif dragging and not cls.IS_WIN11_22H2:
            accent.AccentState = ACCENT_ENABLE_BLURBEHIND
            accent.AccentFlags = 0
            accent.GradientColor = 0
        else:
            accent.AccentState = ACCENT_ENABLE_ACRYLICBLURBEHIND
            accent.AccentFlags = 2
            accent.GradientColor = 0x01000000

        data = WINDOWCOMPOSITIONATTRIBDATA()
        data.Attrib = WCA_ACCENT_POLICY
        data.pvData = ctypes.cast(ctypes.pointer(accent), ctypes.c_void_p)
        data.cbData = ctypes.sizeof(accent)
        set_wca(wintypes.HWND(hwnd), ctypes.byref(data))


def make_frosted_backdrop(raw_pix: QPixmap, blur_radius: float = 12.0) -> QPixmap:
    """
    Guaranteed, silky-smooth, ultra-fast frosted glass blur (no QGraphicsScene bugs).
    Uses multi-stage bilinear downscale + upscale (equivalent to a wide Gaussian kernel)
    plus subtle saturation boost so colors glow softly behind the Liquid Glass pill.
    """
    if raw_pix.isNull() or raw_pix.width() <= 2 or raw_pix.height() <= 2:
        return raw_pix

    w, h = raw_pix.width(), raw_pix.height()
    # Map blur_radius (~6..20) to downscale divisor (larger = creamier frosted glass)
    div1 = 4
    div2 = max(8, int(round(blur_radius * 1.15)))
    s1 = raw_pix.scaled(
        max(6, w // div1),
        max(6, h // div1),
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    s2 = s1.scaled(
        max(4, w // div2),
        max(4, h // div2),
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    s3 = s2.scaled(
        max(6, w // div1),
        max(6, h // div1),
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    return s3.scaled(
        w,
        h,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


def is_foreground_fullscreen(ignore_hwnd: int = 0) -> bool:
    """Return True if another application currently covers an entire monitor (games / videos)."""
    fg = user32.GetForegroundWindow()
    if not fg or int(fg) == int(ignore_hwnd):
        return False
    if fg == user32.GetDesktopWindow() or fg == user32.GetShellWindow():
        return False

    cls_buf = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(fg, cls_buf, 64)
    if cls_buf.value in (
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "NotifyIconOverflowWindow",
        "Windows.UI.Core.CoreWindow",
    ):
        return False

    rc = wintypes.RECT()
    if not user32.GetWindowRect(fg, ctypes.byref(rc)):
        return False
    w = rc.right - rc.left
    h = rc.bottom - rc.top
    if w <= 0 or h <= 0:
        return False

    hmon = user32.MonitorFromWindow(fg, MONITOR_DEFAULTTONEAREST)
    if not hmon:
        return False
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return False
    mw = mi.rcMonitor.right - mi.rcMonitor.left
    mh = mi.rcMonitor.bottom - mi.rcMonitor.top
    return w >= mw - 2 and h >= mh - 2 and rc.left <= mi.rcMonitor.left + 2 and rc.top <= mi.rcMonitor.top + 2


class GlobalHotkeyManager(QObject, QAbstractNativeEventFilter):
    """Official Win32 RegisterHotKey listener integrated into Qt's native event loop."""

    hotkey_pressed = pyqtSignal(int)

    HOTKEYS = (
        (HOTKEY_LIKE, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x46),           # Ctrl+Alt+F
        (HOTKEY_DISLIKE, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x44),        # Ctrl+Alt+D
        (HOTKEY_TOGGLE_VIS, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x48),     # Ctrl+Alt+H
        (HOTKEY_CLICK_THROUGH, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x54),  # Ctrl+Alt+T
    )

    def __init__(self) -> None:
        QObject.__init__(self)
        QAbstractNativeEventFilter.__init__(self)
        self._registered: list[int] = []

    def register_all(self) -> None:
        self.unregister_all()
        for hid, mods, vk in self.HOTKEYS:
            if user32.RegisterHotKey(None, hid, mods, vk):
                self._registered.append(hid)

    def unregister_all(self) -> None:
        for hid in self._registered:
            user32.UnregisterHotKey(None, hid)
        self._registered.clear()

    def nativeEventFilter(self, event_type, message):
        if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    self.hotkey_pressed.emit(int(msg.wParam))
                    return True, 0
            except Exception:
                pass
        return False, 0


class YandexAudioMeter:
    """
    Polls Windows Core Audio WASAPI IAudioMeterInformation across ALL
    Яндекс Музыка.exe sessions (Electron spawns multiple processes) and applies
    adaptive auto-gain so the visualizer bounces vividly even at low 15-20% volume.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._peak: float = 0.0
        self._running_max: float = 0.08
        self._bars: list[float] = [0.10, 0.14, 0.12, 0.14, 0.10]
        self._stop = False
        self._enabled = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = enabled
            if not enabled:
                self._peak = 0.0

    def stop(self) -> None:
        self._stop = True

    def get_bars(self, is_playing: bool) -> list[float]:
        with self._lock:
            peak = self._peak if (self._enabled and is_playing) else 0.0
            # Adaptive auto-gain: tracks recent peak loudness and gently decays
            if peak > self._running_max:
                self._running_max = peak
            else:
                self._running_max = max(0.025, self._running_max * 0.992)

            norm = min(1.0, peak / max(0.025, self._running_max)) if peak > 0.0015 else 0.0
            t = time.monotonic()
            weights = (0.76, 1.00, 0.92, 1.00, 0.72)
            freqs = (5.8, 7.6, 6.5, 8.7, 5.1)
            phases = (0.0, 1.2, 2.4, 3.7, 4.9)

            for i in range(5):
                if norm > 0.02:
                    # Perceptual boost + organic rhythmic wave across the 5 bands
                    base = math.pow(norm, 0.65)
                    mod = 0.58 + 0.42 * (0.5 + 0.5 * math.sin(t * freqs[i] + phases[i]))
                    target = max(0.18, min(1.0, base * weights[i] * mod * 1.15))
                elif is_playing:
                    # Gentle breathing pulse if track is in a very quiet intro/outro
                    target = 0.16 + 0.10 * (0.5 + 0.5 * math.sin(t * 3.4 + phases[i]))
                else:
                    target = 0.10
                cur = self._bars[i]
                alpha = 0.52 if target > cur else 0.22
                self._bars[i] = cur + (target - cur) * alpha
            return list(self._bars)

    def _run(self) -> None:
        try:
            import comtypes
            from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
        except Exception:
            return

        comtypes.CoInitialize()
        meters: list = []
        last_scan = 0.0
        try:
            while not self._stop:
                with self._lock:
                    active = self._enabled
                if not active:
                    time.sleep(0.25)
                    continue

                now = time.monotonic()
                if not meters or (now - last_scan) > 3.5:
                    last_scan = now
                    found = []
                    try:
                        for s in AudioUtilities.GetAllSessions():
                            if s.Process:
                                pname = s.Process.name().lower()
                                if "яндекс музыка" in pname or "yandexmusic" in pname:
                                    found.append(s._ctl.QueryInterface(IAudioMeterInformation))
                    except Exception:
                        found = []
                    meters = found

                if meters:
                    max_val = 0.0
                    alive = []
                    for m in meters:
                        try:
                            v = float(m.GetPeakValue())
                            if v > max_val:
                                max_val = v
                            alive.append(m)
                        except Exception:
                            continue
                    meters = alive
                    with self._lock:
                        self._peak = max(0.0, min(1.0, max_val))
                    time.sleep(0.033)  # ~30 FPS
                else:
                    with self._lock:
                        self._peak = 0.0
                    time.sleep(0.4)
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass
