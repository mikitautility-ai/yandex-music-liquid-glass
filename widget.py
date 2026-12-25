# -*- coding: utf-8 -*-
"""
Yandex Music Liquid Glass Widget (v4) for Windows 10 & Windows 11.

All 5 enhancements integrated cleanly:
1. True rounded frosted glass blur on Windows 10 & 11 (WDA_EXCLUDEFROMCAPTURE +
   fast C++ QGraphicsBlurEffect strictly clipped to rounded corners — zero sharp corners!).
2. Synchronized LRC Lyrics bar controlled via right-click menu toggle.
3. Compact "Dynamic Island" pill mode (smooth expand on hover) + Smart Auto-Hide
   (when paused > 90s or another app is fullscreen).
4. Click-Through mode (WS_EX_TRANSPARENT) + Global Win32 Hotkeys:
   Ctrl+Alt+F (Like), Ctrl+Alt+D (Dislike), Ctrl+Alt+H (Show/Hide), Ctrl+Alt+T (Click-through).
5. Dislike button (KeyD + API), Quick Add to Playlist submenu, and live 5-bar
   WASAPI audio visualizer reacting strictly to Яндекс Музыка.exe.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import glob
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Optional
import webbrowser

from PyQt6.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
    pyqtProperty,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QIcon,
    QImage,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QWheelEvent,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as MediaManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
)
from winrt.windows.storage.streams import Buffer, DataReader, InputStreamOptions

from win_effects import (
    HOTKEY_CLICK_THROUGH,
    HOTKEY_DISLIKE,
    HOTKEY_LIKE,
    HOTKEY_TOGGLE_VIS,
    GlobalHotkeyManager,
    WinGlassHelper,
    YandexAudioMeter,
    is_foreground_fullscreen,
    kernel32,
    user32,
)
from ym_api import (
    YM_OAUTH_URL,
    YandexMusicApiClient,
    extract_token_from_input,
)


APP_NAME = "YandexMusicLiquidGlass"
APP_DISPLAY_NAME = "Яндекс Музыка — Liquid Glass"
RUN_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REGISTRY_VALUE = "YandexMusicLiquidGlassWidget"

YANDEX_MUSIC_APP_IDS = (
    "ru.yandex.desktop.music",
    "яндекс музыка",
    "yandexmusic",
    "yandex.music",
)

DEFAULT_YM_EXE = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "YandexMusic" / "Яндекс Музыка.exe"


def is_yandex_music_app_id(app_id: Optional[str]) -> bool:
    """Return True strictly for Yandex Music desktop/UWP sessions, never browsers."""
    if not app_id:
        return False
    normalized = app_id.strip().lower()
    browser_markers = (
        "chrome",
        "msedge",
        "firefox",
        "opera",
        "brave",
        "vivaldi",
        "browser.exe",
    )
    if any(b in normalized for b in browser_markers):
        return False
    return any(ym_id in normalized for ym_id in YANDEX_MUSIC_APP_IDS)


def format_mmss(sec: float) -> str:
    total = max(0, int(sec))
    mins, rem = divmod(total, 60)
    if mins >= 60:
        hrs, mins = divmod(mins, 60)
        return f"{hrs}:{mins:02d}:{rem:02d}"
    return f"{mins}:{rem:02d}"


# =============================================================================
# Settings & Windows Autostart Persistence
# =============================================================================


class SettingsStore:
    def __init__(self) -> None:
        appdata = Path(os.environ.get("APPDATA", Path.home()))
        self.dir = appdata / "YandexMusicWidget"
        self.path = self.dir / "settings.json"
        self.data: dict = {
            "x": None,
            "y": None,
            "always_on_top": True,
            "locked": False,
            "transparency_pct": 74,
            "show_lyrics": False,       # Synced LRC lyrics strip (toggled via right-click menu)
            "compact_island": False,    # True when collapsed to compact pill (toggled by button or menu)
            "compact_auto_hover": False,  # Optional: auto-collapse/expand on mouse hover (OFF by default)
            "smart_autohide": False,    # Auto-hide on long pause or fullscreen games/video
            "click_through": False,     # WS_EX_TRANSPARENT mode
            "global_hotkeys": True,     # Ctrl+Alt+F/D/H/T
            "audio_visualizer": True,   # Live 5-bar WASAPI equalizer
            "ym_token": "",
            "liked_tracks": {},
        }
        self.load()

    def load(self) -> None:
        try:
            if self.path.exists():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
        except Exception:
            pass

    def save(self) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            liked = self.data.get("liked_tracks", {})
            if isinstance(liked, dict) and len(liked) > 500:
                keys = list(liked.keys())[-500:]
                self.data["liked_tracks"] = {k: liked[k] for k in keys}
            self.path.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def is_track_liked(self, track_key: str) -> bool:
        if not track_key:
            return False
        return bool(self.data.get("liked_tracks", {}).get(track_key, False))

    def set_track_liked(self, track_key: str, liked: bool) -> None:
        if not track_key:
            return
        liked_map = self.data.setdefault("liked_tracks", {})
        if liked:
            liked_map[track_key] = True
        else:
            liked_map.pop(track_key, None)
        self.save()


def get_autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else Path(sys.executable)
    script = Path(__file__).resolve()
    return f'"{runner}" "{script}"'


def is_autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REGISTRY_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REGISTRY_VALUE)
            return bool(val)
    except OSError:
        return False


def set_autostart_enabled(enabled: bool) -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REGISTRY_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, RUN_REGISTRY_VALUE, 0, winreg.REG_SZ, get_autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, RUN_REGISTRY_VALUE)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


# =============================================================================
# Yandex Music Window Locator, Background Shortcuts & Local Volume Reader
# =============================================================================

WM_ACTIVATE = 0x0006
WA_INACTIVE = 0
WA_ACTIVE = 1
WM_SETFOCUS = 0x0007
WM_KILLFOCUS = 0x0008
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
SW_RESTORE = 9
SW_SHOW = 5
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def find_yandex_music_hwnd() -> int:
    candidates: list[tuple[int, int]] = []

    def callback(hwnd: int, _lparam: int) -> bool:
        cls_buf = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(wintypes.HWND(hwnd), cls_buf, 64)
        if cls_buf.value != "Chrome_WidgetWin_1":
            return True

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if not pid.value:
            return True

        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not hproc:
            return True
        try:
            exe_buf = ctypes.create_unicode_buffer(512)
            size = wintypes.DWORD(512)
            if kernel32.QueryFullProcessImageNameW(hproc, 0, exe_buf, ctypes.byref(size)):
                exe_lower = exe_buf.value.lower()
                if "яндекс музыка.exe" in exe_lower or "yandexmusic.exe" in exe_lower:
                    title_len = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
                    title_buf = ctypes.create_unicode_buffer(title_len + 2)
                    if title_len > 0:
                        user32.GetWindowTextW(wintypes.HWND(hwnd), title_buf, title_len + 1)
                    prio = 2 if title_buf.value else 1
                    candidates.append((prio, int(hwnd)))
        finally:
            kernel32.CloseHandle(hproc)
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    if not candidates:
        return 0
    candidates.sort(reverse=True)
    return candidates[0][1]


def send_yandex_music_shortcut(
    vk_code: int, *, extended: bool = False, repeat: int = 1
) -> bool:
    hwnd = find_yandex_music_hwnd()
    if not hwnd or repeat <= 0:
        return False

    scan = user32.MapVirtualKeyW(vk_code, 0) & 0xFF
    ext_bit = (1 << 24) if extended else 0
    lparam_down = 1 | (scan << 16) | ext_bit
    lparam_up = 1 | (scan << 16) | ext_bit | (1 << 30) | (1 << 31)

    fg_before = user32.GetForegroundWindow()

    user32.SendMessageW(wintypes.HWND(hwnd), WM_ACTIVATE, WA_ACTIVE, 0)
    user32.SendMessageW(wintypes.HWND(hwnd), WM_SETFOCUS, 0, 0)
    for _ in range(min(repeat, 25)):
        user32.SendMessageW(wintypes.HWND(hwnd), WM_KEYDOWN, vk_code, lparam_down)
        time.sleep(0.012)
        user32.SendMessageW(wintypes.HWND(hwnd), WM_KEYUP, vk_code, lparam_up)
        if repeat > 1:
            time.sleep(0.012)

    if fg_before != hwnd:
        user32.SendMessageW(wintypes.HWND(hwnd), WM_KILLFOCUS, 0, 0)
        user32.SendMessageW(wintypes.HWND(hwnd), WM_ACTIVATE, WA_INACTIVE, 0)
    return True


def read_yandex_music_volume() -> Optional[float]:
    ldb_dir = Path(os.environ.get("APPDATA", "")) / "YandexMusic" / "Local Storage" / "leveldb"
    if not ldb_dir.exists():
        return None
    files = []
    for pattern in ("*.log", "*.ldb"):
        for fp in glob.glob(str(ldb_dir / pattern)):
            try:
                st = os.stat(fp)
                if st.st_size < 1_000_000:
                    files.append((st.st_mtime, fp))
            except OSError:
                continue
    files.sort(reverse=True)
    vol_re = re.compile(rb'ymPlayerVolume.{0,8}\{"value":([0-9.eE+-]+)')
    for _, fp in files:
        try:
            raw = Path(fp).read_bytes()
            matches = vol_re.findall(raw)
            if matches:
                return max(0.0, min(1.0, float(matches[-1].decode("ascii"))))
        except Exception:
            continue
    return None


def activate_or_launch_yandex_music() -> None:
    hwnd = find_yandex_music_hwnd()
    if hwnd:
        if user32.IsIconic(wintypes.HWND(hwnd)):
            user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)
        else:
            user32.ShowWindow(wintypes.HWND(hwnd), SW_SHOW)
        user32.SetForegroundWindow(wintypes.HWND(hwnd))
        return

    if DEFAULT_YM_EXE.exists():
        subprocess.Popen([str(DEFAULT_YM_EXE)], close_fds=True)
    else:
        os.startfile("yandexmusic://")


# =============================================================================
# Async WinRT SMTC Media Session Worker (Filtered to Yandex Music Only)
# =============================================================================


@dataclass
class TrackSnapshot:
    connected: bool = False
    ym_process_running: bool = False
    app_id: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    is_playing: bool = False
    seek_enabled: bool = False
    position_sec: float = 0.0
    duration_sec: float = 0.0
    timeline_anchor_mono: float = 0.0
    ym_volume: Optional[float] = None
    cover_bytes: bytes = b""

    @property
    def track_key(self) -> str:
        if not self.title and not self.artist:
            return ""
        return f"{self.artist.strip()} — {self.title.strip()}"


class MediaBridge(QObject):
    snapshot_updated = pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._cmd_queue: Optional[asyncio.Queue[str]] = None
        self._stop_flag = False
        self._last_cover_key = ""
        self._last_cover_bytes = b""
        self._thread = threading.Thread(target=self._run_thread, daemon=True)
        self._thread.start()

    def send_command(self, cmd: str) -> None:
        if self._loop and self._cmd_queue:
            self._loop.call_soon_threadsafe(self._cmd_queue.put_nowait, cmd)

    def stop(self) -> None:
        self._stop_flag = True
        self.send_command("quit")

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._cmd_queue = asyncio.Queue()
        try:
            loop.run_until_complete(self._async_main())
        except Exception:
            pass
        finally:
            loop.close()

    async def _find_ym_session(self, manager: MediaManager):
        try:
            sessions = manager.get_sessions()
        except Exception:
            return None
        matched = []
        for s in sessions:
            try:
                if is_yandex_music_app_id(s.source_app_user_model_id):
                    matched.append(s)
            except Exception:
                continue
        if not matched:
            return None
        for s in matched:
            try:
                info = s.get_playback_info()
                if info and info.playback_status == PlaybackStatus.PLAYING:
                    return s
            except Exception:
                pass
        return matched[0]

    async def _read_thumbnail_bytes(self, thumb_ref) -> bytes:
        if thumb_ref is None:
            return b""
        try:
            stream = await thumb_ref.open_read_async()
            size = int(stream.size)
            if size <= 0 or size > 10 * 1024 * 1024:
                return b""
            buf = Buffer(size)
            await stream.read_async(buf, size, InputStreamOptions.NONE)
            reader = DataReader.from_buffer(buf)
            out = bytearray(size)
            reader.read_bytes(out)
            return bytes(out)
        except Exception:
            return b""

    async def _read_snapshot(self, manager: MediaManager) -> TrackSnapshot:
        session = await self._find_ym_session(manager)
        ym_running = find_yandex_music_hwnd() != 0
        if session is None:
            return TrackSnapshot(connected=False, ym_process_running=ym_running)

        app_id = title = artist = album = ""
        is_playing = seek_enabled = False
        pos_sec = dur_sec = 0.0
        cover = b""

        try:
            app_id = session.source_app_user_model_id or ""
        except Exception:
            pass

        try:
            info = session.get_playback_info()
            if info is not None:
                is_playing = info.playback_status == PlaybackStatus.PLAYING
                if info.controls is not None:
                    seek_enabled = bool(info.controls.is_playback_position_enabled)
        except Exception:
            pass

        try:
            props = await session.try_get_media_properties_async()
            if props is not None:
                title = (props.title or "").strip()
                artist = (props.artist or "").strip()
                album = (props.album_title or "").strip()
                ckey = f"{artist}|{title}|{album}"
                if ckey and ckey == self._last_cover_key and self._last_cover_bytes:
                    cover = self._last_cover_bytes
                elif props.thumbnail is not None:
                    cover = await self._read_thumbnail_bytes(props.thumbnail)
                    if cover:
                        self._last_cover_key = ckey
                        self._last_cover_bytes = cover
                else:
                    self._last_cover_key = ckey
                    self._last_cover_bytes = b""
        except Exception:
            pass

        try:
            tl = session.get_timeline_properties()
            if tl is not None:
                pos_sec = max(0.0, tl.position.total_seconds())
                dur_sec = max(0.0, tl.end_time.total_seconds())
                if is_playing and tl.last_updated_time is not None:
                    elapsed = (datetime.now(timezone.utc) - tl.last_updated_time).total_seconds()
                    if 0.0 <= elapsed < 7200.0:
                        pos_sec = min(dur_sec, pos_sec + elapsed) if dur_sec > 0 else pos_sec + elapsed
        except Exception:
            pass

        return TrackSnapshot(
            connected=True,
            ym_process_running=ym_running,
            app_id=app_id,
            title=title,
            artist=artist,
            album=album,
            is_playing=is_playing,
            seek_enabled=seek_enabled,
            position_sec=pos_sec,
            duration_sec=dur_sec,
            timeline_anchor_mono=time.monotonic(),
            ym_volume=read_yandex_music_volume(),
            cover_bytes=cover,
        )

    async def _handle_command(self, manager: MediaManager, cmd: str) -> None:
        if cmd == "like":
            threading.Thread(target=send_yandex_music_shortcut, args=(0x46,), daemon=True).start()
            return
        if cmd == "dislike":
            threading.Thread(target=send_yandex_music_shortcut, args=(0x44,), daemon=True).start()
            return
        if cmd == "mute":
            threading.Thread(target=send_yandex_music_shortcut, args=(0x4D,), daemon=True).start()
            return
        if cmd.startswith("vol_steps:"):
            steps = int(cmd.split(":", 1)[1])
            if steps != 0:
                vk = 0x26 if steps > 0 else 0x28
                threading.Thread(
                    target=send_yandex_music_shortcut,
                    args=(vk,),
                    kwargs={"extended": True, "repeat": abs(steps)},
                    daemon=True,
                ).start()
            return

        session = await self._find_ym_session(manager)
        if cmd.startswith("seek:"):
            target_sec = max(0.0, float(cmd.split(":", 1)[1]))
            if session is not None:
                try:
                    await session.try_change_playback_position_async(int(round(target_sec * 10_000_000)))
                except Exception:
                    pass
            return

        if cmd == "play_pause":
            if session is not None:
                try:
                    await session.try_toggle_play_pause_async()
                    return
                except Exception:
                    pass
            if find_yandex_music_hwnd():
                send_yandex_music_shortcut(0x4B)
            else:
                activate_or_launch_yandex_music()
        elif cmd == "next":
            if session is not None:
                try:
                    await session.try_skip_next_async()
                    return
                except Exception:
                    pass
            send_yandex_music_shortcut(0x4E)
        elif cmd == "prev":
            if session is not None:
                try:
                    await session.try_skip_previous_async()
                    return
                except Exception:
                    pass
            send_yandex_music_shortcut(0x50)

    async def _async_main(self) -> None:
        assert self._cmd_queue is not None
        manager: Optional[MediaManager] = None
        while not self._stop_flag:
            if manager is None:
                try:
                    manager = await MediaManager.request_async()
                except Exception:
                    await asyncio.sleep(1.5)
                    continue
            try:
                snap = await self._read_snapshot(manager)
                self.snapshot_updated.emit(snap)
            except Exception:
                pass
            try:
                cmd = await asyncio.wait_for(self._cmd_queue.get(), timeout=0.75)
                if cmd == "quit":
                    break
                await self._handle_command(manager, cmd)
                await asyncio.sleep(0.12)
                snap = await self._read_snapshot(manager)
                self.snapshot_updated.emit(snap)
            except asyncio.TimeoutError:
                continue
            except Exception:
                await asyncio.sleep(0.5)


# =============================================================================
# Visual Helpers & Token Dialog
# =============================================================================


def extract_accent_color(img: QImage) -> QColor:
    if img.isNull():
        return QColor(255, 204, 0)
    small = img.scaled(12, 12, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.FastTransformation)
    r_sum = g_sum = b_sum = w_sum = 0.0
    for y in range(small.height()):
        for x in range(small.width()):
            c = small.pixelColor(x, y)
            w = 0.25 + c.hsvSaturationF() * 1.8 * (0.4 + 0.6 * c.valueF())
            r_sum += c.red() * w
            g_sum += c.green() * w
            b_sum += c.blue() * w
            w_sum += w
    if w_sum <= 0:
        return QColor(255, 204, 0)
    col = QColor(int(r_sum / w_sum), int(g_sum / w_sum), int(b_sum / w_sum))
    h, s, v, _ = col.getHsv()
    col.setHsv(h, min(255, int(s * 1.25)), max(150, min(255, v)))
    return col


def build_tray_icon() -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    grad = QLinearGradient(6, 6, 58, 58)
    grad.setColorAt(0.0, QColor(255, 218, 68))
    grad.setColorAt(0.55, QColor(255, 92, 77))
    grad.setColorAt(1.0, QColor(235, 45, 110))
    p.setPen(QPen(QColor(255, 255, 255, 190), 2.2))
    p.setBrush(grad)
    p.drawRoundedRect(QRectF(5, 5, 54, 54), 16, 16)
    tri = QPainterPath()
    tri.moveTo(25, 19)
    tri.lineTo(46, 32)
    tri.lineTo(25, 45)
    tri.closeSubpath()
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 255, 255, 245))
    p.drawPath(tri)
    p.end()
    return QIcon(pix)


class LikesSyncDialog(QDialog):
    def __init__(self, current_token: str, status_text: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Яндекс Музыка API — Лайки, Тексты, Плейлисты")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setFixedWidth(455)
        self.setStyleSheet(
            """
            QDialog { background-color: #1A1B22; color: #F2F2F7; font-family: 'Segoe UI'; }
            QLabel { color: #D8D8E4; font-size: 12px; }
            QLineEdit {
                background-color: #262732; color: #FFFFFF;
                border: 1px solid #3D3F50; border-radius: 7px; padding: 7px 10px; font-size: 12px;
            }
            QLineEdit:focus { border: 1px solid #FFD54F; }
            QPushButton {
                background-color: #2D2F3D; color: #FFFFFF;
                border: 1px solid #45475A; border-radius: 7px; padding: 7px 14px; font-size: 12px;
            }
            QPushButton:hover { background-color: #3A3D4F; }
            QPushButton#primary {
                background-color: #FF4D6D; border: 1px solid #FF758F; font-weight: 600;
            }
            QPushButton#primary:hover { background-color: #FF3358; }
            """
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        info = QLabel(
            "Подключите OAuth-токен один раз — виджет сохранит его локально и сможет:\n"
            "• точно показывать уже лайкнутые треки (♥) и ставить/снимать лайки и дизлайки;\n"
            "• подгружать синхронные тексты песен (LRC);\n"
            "• добавлять треки в ваши плейлисты прямо из меню ПКМ.\n\n"
            "1. Нажмите «Открыть страницу токена» и подтвердите вход.\n"
            "2. Скопируйте ссылку из адресной строки (с access_token=...) и вставьте ниже."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        status_lbl = QLabel(f"Текущий статус: {status_text}")
        status_lbl.setStyleSheet("color: #FFD54F; font-size: 11px;")
        layout.addWidget(status_lbl)

        self.token_edit = QLineEdit(self)
        self.token_edit.setPlaceholderText("Вставьте токен или ссылку с access_token=...")
        self.token_edit.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        self.token_edit.setText(current_token)
        layout.addWidget(self.token_edit)

        btn_row = QHBoxLayout()
        btn_open = QPushButton("Открыть страницу токена", self)
        btn_open.clicked.connect(lambda: webbrowser.open(YM_OAUTH_URL))
        btn_row.addWidget(btn_open)
        btn_row.addStretch(1)

        btn_clear = QPushButton("Отключить", self)
        btn_clear.clicked.connect(self._clear_and_accept)
        btn_row.addWidget(btn_clear)

        btn_save = QPushButton("Сохранить", self)
        btn_save.setObjectName("primary")
        btn_save.clicked.connect(self.accept)
        btn_row.addWidget(btn_save)
        layout.addLayout(btn_row)

    def _clear_and_accept(self) -> None:
        self.token_edit.clear()
        self.accept()

    def get_token(self) -> str:
        return extract_token_from_input(self.token_edit.text())


# =============================================================================
# Main Liquid Glass Overlay Window (v4)
# =============================================================================


class LiquidGlassWidget(QWidget):
    FULL_WIDTH = 448
    FULL_HEIGHT = 104
    LYRICS_EXTRA_H = 30
    COMPACT_WIDTH = 302
    COMPACT_HEIGHT = 54
    RADIUS = 22

    def __init__(self, hotkey_mgr: GlobalHotkeyManager) -> None:
        super().__init__(None)
        self.settings = SettingsStore()
        self.hotkey_mgr = hotkey_mgr
        self.hotkey_mgr.hotkey_pressed.connect(self._on_global_hotkey)

        self.bridge = MediaBridge()
        self.bridge.snapshot_updated.connect(self._on_snapshot)

        self.api = YandexMusicApiClient()
        self.api.synced.connect(self._on_api_synced)
        self.api.likes_updated.connect(self._on_likes_updated)
        self.api.lyrics_ready.connect(self._on_lyrics_ready)
        self.api.toast_message.connect(self._show_toast)

        self.audio_meter = YandexAudioMeter()
        self.audio_meter.set_enabled(bool(self.settings.data.get("audio_visualizer", True)))

        self.snapshot = TrackSnapshot()
        self.cover_pixmap: Optional[QPixmap] = None
        self.cover_small_pixmap: Optional[QPixmap] = None
        self.ambient_color = QColor(255, 196, 45)
        self.is_liked = False
        self._like_local_lock_until = 0.0

        # Lyrics & Toast state
        self._lyrics_track_key = ""
        self._lyrics_lines: list[tuple[float, str]] = []
        self._toast_text = ""
        self._toast_until = 0.0

        # Compact pill & Smart Auto-Hide state
        self._is_compact_view = False
        self._anchor_right = False
        self._user_hidden = False
        self._auto_hidden = False
        self._paused_since: Optional[float] = None
        self._collapse_timer = QTimer(self)
        self._collapse_timer.setSingleShot(True)
        self._collapse_timer.setInterval(380)
        self._collapse_timer.timeout.connect(self._maybe_collapse_to_pill)

        # Volume & seek interactive state
        init_vol = read_yandex_music_volume()
        self.ym_volume: float = init_vol if init_vol is not None else 0.50
        self.ym_muted: bool = False
        self._seeking = False
        self._seek_preview_sec = 0.0
        self._vol_dragging = False
        self._vol_drag_start_val = self.ym_volume
        self._vol_local_lock_until = 0.0
        self._seek_hovered = False
        self._vol_hovered = False

        # Hover & animation state
        self._hovered_btn: Optional[str] = None
        self._pressed_btn: Optional[str] = None
        self._widget_hovered = False
        self._dragging = False
        self._drag_offset = QPoint()
        self._heart_pulse = 0.0
        self._marquee_offset = 0.0
        self._marquee_pause_ticks = 35

        # Hit rectangles
        self._btn_rects: dict[str, QRectF] = {}
        self._compact_toggle_rect = QRectF(self.COMPACT_WIDTH - 32, 16, 22, 22)
        self._cover_rect = QRectF(14, 13, 50, 50)
        self._seek_bar_rect = QRectF()
        self._seek_hit_rect = QRectF()
        self._vol_bar_rect = QRectF()
        self._vol_hit_rect = QRectF()
        self._vol_area_rect = QRectF()
        self._recompute_layout()

        # Window flags
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        if self.settings.data.get("always_on_top", True):
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setFixedSize(self.FULL_WIDTH, self.FULL_HEIGHT)
        self.setWindowTitle(APP_DISPLAY_NAME)
        self.setWindowIcon(build_tray_icon())

        self._restore_position()

        # Heart bounce animation
        self._pulse_anim = QPropertyAnimation(self, b"heartPulse", self)
        self._pulse_anim.setDuration(420)
        self._pulse_anim.setEasingCurve(QEasingCurve.Type.OutBack)

        # 30 FPS UI animation timer (marquee, live timeline, audio visualizer)
        self._ui_timer = QTimer(self)
        self._ui_timer.setInterval(33)
        self._ui_timer.timeout.connect(self._on_ui_tick)
        self._ui_timer.start()

        # Smart Auto-Hide & Fullscreen check (every 1s)
        self._autohide_timer = QTimer(self)
        self._autohide_timer.setInterval(1000)
        self._autohide_timer.timeout.connect(self._check_smart_autohide)
        self._autohide_timer.start()

        # Debounced settings save
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(250)
        self._save_timer.timeout.connect(self.settings.save)

        # Lightweight incremental likes poll (every 4s) for App -> Widget sync
        self._likes_poll_timer = QTimer(self)
        self._likes_poll_timer.setInterval(4_000)
        self._likes_poll_timer.timeout.connect(self._poll_api_likes)
        self._likes_poll_timer.start()

        # Periodic full API likes/playlists resync (every 10 min)
        self._api_sync_timer = QTimer(self)
        self._api_sync_timer.setInterval(600_000)
        self._api_sync_timer.timeout.connect(self._refresh_api)
        self._api_sync_timer.start()

        saved_token = str(self.settings.data.get("ym_token", "") or "").strip()
        if saved_token:
            self.api.set_token_and_sync(saved_token)

        if self.settings.data.get("global_hotkeys", True):
            self.hotkey_mgr.register_all()

        # System Tray
        self._tray = QSystemTrayIcon(build_tray_icon(), self)
        self._tray.setToolTip(APP_DISPLAY_NAME)
        self._tray.setContextMenu(self._build_context_menu())
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

        if self.settings.data.get("compact_island", False):
            self._is_compact_view = True
            self._sync_window_size()

    @pyqtProperty(float)
    def heartPulse(self) -> float:
        return self._heart_pulse

    @heartPulse.setter
    def heartPulse(self, value: float) -> None:
        self._heart_pulse = value
        self.update()

    def _recompute_layout(self) -> None:
        cy = 38.0
        w = self.FULL_WIDTH
        # 5 top-right controls + minimal collapse/expand toggle button on right edge
        self._btn_rects = {
            "prev": QRectF(w - 208, cy - 15, 30, 30),
            "play": QRectF(w - 174, cy - 18, 36, 36),
            "next": QRectF(w - 134, cy - 15, 30, 30),
            "like": QRectF(w - 100, cy - 15, 30, 30),
            "dislike": QRectF(w - 66, cy - 15, 30, 30),
            "toggle_size": QRectF(w - 27, cy - 11, 22, 22),
            "mute": QRectF(314, 72, 22, 22),
        }
        self._compact_toggle_rect = QRectF(self.COMPACT_WIDTH - 32, 16, 22, 22)
        self._seek_bar_rect = QRectF(48, 81, 218, 4)
        self._seek_hit_rect = QRectF(44, 72, 226, 22)
        self._vol_bar_rect = QRectF(340, 81, 90, 4)
        self._vol_hit_rect = QRectF(336, 72, 98, 22)
        self._vol_area_rect = QRectF(310, 68, 130, 30)

    def _target_full_height(self) -> int:
        has_lyrics = (
            bool(self.settings.data.get("show_lyrics", False))
            and bool(self._lyrics_lines)
            and self.snapshot.connected
        )
        return self.FULL_HEIGHT + (self.LYRICS_EXTRA_H if has_lyrics else 0)

    def _has_active_lyrics_strip(self) -> bool:
        if self._is_compact_view:
            return False
        return (
            bool(self.settings.data.get("show_lyrics", False))
            and bool(self._lyrics_lines)
            and self.snapshot.connected
        )

    def _set_geometry_atomic(self, x: int, y: int, w: int, h: int) -> None:
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        self.setGeometry(x, y, w, h)
        self.setFixedSize(w, h)

    def _set_compact_mode(self, compact: bool) -> None:
        self._collapse_timer.stop()
        if self._is_compact_view == compact:
            return
        self._is_compact_view = compact
        self._hovered_btn = None
        self._pressed_btn = None
        self._sync_window_size()

    def _sync_window_size(self) -> None:
        if self._is_compact_view:
            tw, th = self.COMPACT_WIDTH, self.COMPACT_HEIGHT
        else:
            tw = self.FULL_WIDTH
            th = self._target_full_height()

        if self.width() == tw and self.height() == th:
            self.update()
            return

        old_w = self.width()
        geo = self._current_screen_geo()
        self._anchor_right = (self.x() + old_w / 2.0) > geo.center().x()
        new_x = self.x() + (old_w - tw) if self._anchor_right else self.x()
        new_x = max(geo.left(), min(new_x, geo.right() - tw + 1))
        new_y = max(geo.top(), min(self.y(), geo.bottom() - th + 1))

        self._set_geometry_atomic(new_x, new_y, tw, th)
        self.update()

    def _current_screen_geo(self) -> QRect:
        pt = QPoint(self.x() + self.width() // 2, self.y() + self.height() // 2)
        for s in QApplication.screens():
            if s.availableGeometry().contains(pt):
                return s.availableGeometry()
        scr = QApplication.primaryScreen()
        return scr.availableGeometry() if scr else QRect(0, 0, 1920, 1080)

    def _restore_position(self) -> None:
        scr = QApplication.primaryScreen()
        avail = scr.availableGeometry() if scr else QRect(0, 0, 1920, 1080)
        sx = self.settings.data.get("x")
        sy = self.settings.data.get("y")
        if isinstance(sx, int) and isinstance(sy, int):
            pt = QPoint(sx + self.width() // 2, sy + self.height() // 2)
            for s in QApplication.screens():
                geo = s.availableGeometry()
                if geo.contains(pt):
                    cx = max(geo.left(), min(sx, geo.right() - self.width() + 1))
                    cy = max(geo.top(), min(sy, geo.bottom() - self.height() + 1))
                    self.move(cx, cy)
                    return
        self.move(avail.right() - self.width() - 24, avail.top() + 24)

    def _transparency_pct(self) -> int:
        try:
            return max(10, min(95, int(self.settings.data.get("transparency_pct", 74))))
        except (TypeError, ValueError):
            return 74

    def _apply_window_styles(self) -> None:
        hwnd = int(self.winId())
        WinGlassHelper.configure_overlay_style(
            hwnd,
            always_on_top=bool(self.settings.data.get("always_on_top", True)),
            click_through=bool(self.settings.data.get("click_through", False)),
        )
        # Pure translucent per-pixel alpha (zero DWM rectangular corners, zero ghosting)
        WinGlassHelper.apply_dwm_blur(hwnd, enable_dwm_blur=False, dragging=False)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._apply_window_styles)

    # -------------------------------------------------------------------------
    # Media, Lyrics, Toast & Smart Auto-Hide Updates
    # -------------------------------------------------------------------------

    def _show_toast(self, text: str, duration_sec: float = 2.4) -> None:
        self._toast_text = text
        self._toast_until = time.monotonic() + duration_sec
        self.update()

    def _resolve_is_liked(self, snap: TrackSnapshot) -> bool:
        api_state = self.api.is_track_liked(snap.artist, snap.title)
        if api_state is not None:
            return api_state
        return self.settings.is_track_liked(snap.track_key)

    def _on_api_synced(self, _status: str) -> None:
        if self.snapshot.connected and time.monotonic() >= self._like_local_lock_until:
            self.is_liked = self._resolve_is_liked(self.snapshot)
            if self.settings.data.get("show_lyrics", False):
                self.api.request_lyrics_async(
                    self.snapshot.track_key, self.snapshot.artist, self.snapshot.title
                )
        self._tray.setContextMenu(self._build_context_menu())
        self.update()

    def _on_likes_updated(self) -> None:
        if self.snapshot.connected and time.monotonic() >= self._like_local_lock_until:
            new_liked = self._resolve_is_liked(self.snapshot)
            if new_liked != self.is_liked:
                self.is_liked = new_liked
                self.update()

    def _poll_api_likes(self) -> None:
        if (
            self.api.is_connected
            and self.snapshot.connected
            and time.monotonic() >= self._like_local_lock_until
        ):
            self.api.poll_likes_async()

    def _on_lyrics_ready(self, track_key: str, lines: list) -> None:
        if track_key != self.snapshot.track_key:
            return
        self._lyrics_track_key = track_key
        self._lyrics_lines = list(lines or [])
        self._sync_window_size()
        self.update()

    def _current_lyric_line(self) -> str:
        if not self._lyrics_lines:
            return ""
        pos = self._live_position_sec() + 0.15
        active = ""
        for sec, txt in self._lyrics_lines:
            if sec <= pos:
                active = txt
            else:
                break
        return active or (self._lyrics_lines[0][1] if self._lyrics_lines else "")

    def _refresh_api(self) -> None:
        token = str(self.settings.data.get("ym_token", "") or "").strip()
        if token:
            self.api.set_token_and_sync(token)

    def _live_position_sec(self) -> float:
        if self._seeking:
            return self._seek_preview_sec
        dur = self.snapshot.duration_sec
        pos = self.snapshot.position_sec
        if self.snapshot.is_playing and self.snapshot.timeline_anchor_mono > 0:
            pos += max(0.0, time.monotonic() - self.snapshot.timeline_anchor_mono)
        return max(0.0, min(dur, pos)) if dur > 0 else max(0.0, pos)

    def _on_snapshot(self, snap: TrackSnapshot) -> None:
        prev_key = self.snapshot.track_key
        prev_cover = self.snapshot.cover_bytes
        self.snapshot = snap

        if snap.is_playing:
            self._paused_since = None
        elif self._paused_since is None:
            self._paused_since = time.monotonic()

        if snap.track_key != prev_key:
            self._like_local_lock_until = 0.0
            self._marquee_offset = 0.0
            self._marquee_pause_ticks = 45
            self.is_liked = self._resolve_is_liked(snap)
            self._lyrics_lines = []
            self._lyrics_track_key = snap.track_key
            if self.settings.data.get("show_lyrics", False) and snap.connected and snap.title:
                self.api.request_lyrics_async(snap.track_key, snap.artist, snap.title)
            self._sync_window_size()
        elif self.api.is_connected and time.monotonic() >= self._like_local_lock_until:
            self.is_liked = self._resolve_is_liked(snap)

        if (
            snap.ym_volume is not None
            and not self._vol_dragging
            and time.monotonic() >= self._vol_local_lock_until
        ):
            self.ym_volume = snap.ym_volume

        if snap.cover_bytes != prev_cover:
            if snap.cover_bytes:
                img = QImage.fromData(snap.cover_bytes)
                if not img.isNull():
                    self.ambient_color = extract_accent_color(img)
                    self.cover_pixmap = self._make_rounded_cover(img, 50, 12)
                    self.cover_small_pixmap = self._make_rounded_cover(img, 34, 9)
                else:
                    self.cover_pixmap = self.cover_small_pixmap = None
            else:
                self.cover_pixmap = self.cover_small_pixmap = None
                self.ambient_color = QColor(255, 196, 45)

        self.update()

    def _check_smart_autohide(self) -> None:
        if self._user_hidden:
            return
        if not self.settings.data.get("smart_autohide", False):
            if self._auto_hidden:
                self._auto_hidden = False
                self.show()
                self._apply_window_styles()
            return

        # 1. Hide when another window is fullscreen (game / video)
        fullscreen = is_foreground_fullscreen(ignore_hwnd=int(self.winId()))
        # 2. Hide when paused / disconnected for > 90 seconds
        idle_paused = (
            not self.snapshot.is_playing
            and self._paused_since is not None
            and (time.monotonic() - self._paused_since) > 90.0
        )
        should_hide = fullscreen or idle_paused
        if should_hide and not self._auto_hidden:
            self._auto_hidden = True
            self.hide()
        elif not should_hide and self._auto_hidden:
            self._auto_hidden = False
            self.show()
            self._apply_window_styles()

    def _maybe_collapse_to_pill(self) -> None:
        if (
            self.settings.data.get("compact_auto_hover", False)
            and not self._widget_hovered
            and not self._dragging
            and not self._seeking
            and not self._vol_dragging
        ):
            self._set_compact_mode(True)

    @staticmethod
    def _make_rounded_cover(img: QImage, size: int, radius: int) -> QPixmap:
        dpr = 2.0
        px_size = int(size * dpr)
        scaled = img.scaled(
            px_size,
            px_size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        if scaled.width() != px_size or scaled.height() != px_size:
            x = max(0, (scaled.width() - px_size) // 2)
            y = max(0, (scaled.height() - px_size) // 2)
            scaled = scaled.copy(x, y, px_size, px_size)

        out = QPixmap(px_size, px_size)
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, px_size, px_size), radius * dpr, radius * dpr)
        p.setClipPath(clip)
        p.drawImage(0, 0, scaled)
        p.end()
        out.setDevicePixelRatio(dpr)
        return out

    def _on_ui_tick(self) -> None:
        if not self.isVisible():
            return

        needs_repaint = (
            (self.snapshot.connected and self.snapshot.is_playing)
            or (self._toast_text and time.monotonic() <= self._toast_until)
        )
        if self._toast_text and time.monotonic() > self._toast_until:
            self._toast_text = ""
            needs_repaint = True

        # Marquee tick
        title = self._display_title()
        font = QFont("Segoe UI", 10 if not self._is_compact_view else 9, QFont.Weight.DemiBold)
        fm = QFontMetrics(font)
        avail_w = (
            self.COMPACT_WIDTH - 136
            if self._is_compact_view
            else int(self._btn_rects["prev"].left() - 8 - 76)
        )
        text_w = fm.horizontalAdvance(title)
        if text_w <= avail_w:
            if self._marquee_offset != 0.0:
                self._marquee_offset = 0.0
                needs_repaint = True
        else:
            if self._marquee_pause_ticks > 0:
                self._marquee_pause_ticks -= 1
            else:
                self._marquee_offset += 0.85
                if self._marquee_offset >= text_w + 38.0:
                    self._marquee_offset = 0.0
                    self._marquee_pause_ticks = 55
                needs_repaint = True

        if needs_repaint:
            self.update()

    def _display_title(self) -> str:
        if self.snapshot.connected and self.snapshot.title:
            return self.snapshot.title
        return "Яндекс Музыка"

    def _display_artist(self) -> str:
        if self.snapshot.connected:
            if self.snapshot.artist:
                return self.snapshot.artist
            return "Воспроизведение" if self.snapshot.is_playing else "На паузе"
        if self.snapshot.ym_process_running:
            return "Нажмите ▶ для старта"
        return "Ожидание Яндекс Музыки"

    # -------------------------------------------------------------------------
    # Global Hotkey Handler (Idea 4)
    # -------------------------------------------------------------------------

    def _on_global_hotkey(self, hotkey_id: int) -> None:
        if hotkey_id == HOTKEY_LIKE:
            self._trigger_button("like")
            self._show_toast("♥ Лайк" if self.is_liked else "♡ Лайк снят", 1.6)
        elif hotkey_id == HOTKEY_DISLIKE:
            self._trigger_button("dislike")
        elif hotkey_id == HOTKEY_TOGGLE_VIS:
            self._toggle_visibility()
        elif hotkey_id == HOTKEY_CLICK_THROUGH:
            new_state = not bool(self.settings.data.get("click_through", False))
            self._toggle_click_through(new_state)

    # -------------------------------------------------------------------------
    # Liquid Glass Custom Painting (Full + Compact Dynamic Island + Lyrics)
    # -------------------------------------------------------------------------

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.fillRect(self.rect(), Qt.GlobalColor.transparent)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        rect = QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5)
        r = (rect.height() / 2.0) if self._is_compact_view else float(self.RADIUS)
        glass_path = QPainterPath()
        glass_path.addRoundedRect(rect, r, r)

        trans_pct = self._transparency_pct()
        opacity_ratio = (100.0 - trans_pct) / 100.0
        base_alpha = int(round(opacity_ratio * 225))

        p.save()
        p.setClipPath(glass_path)

        # 1. Pure translucent Liquid Glass body tint (native OS per-pixel alpha, zero ghosting)
        body_grad = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.bottom())
        top_white_alpha = min(125, max(12, int(base_alpha * 0.50) + 14))
        mid_dark_alpha = min(220, max(10, base_alpha))
        bot_dark_alpha = min(235, max(14, int(base_alpha * 1.15) + 8))
        body_grad.setColorAt(0.0, QColor(255, 255, 255, top_white_alpha))
        body_grad.setColorAt(0.42, QColor(20, 22, 30, mid_dark_alpha))
        body_grad.setColorAt(1.0, QColor(12, 14, 20, bot_dark_alpha))
        p.fillRect(rect, body_grad)

        # 2. Dynamic album-art ambient glow inside the glass
        amb = QColor(self.ambient_color)
        amb_base = 48 if self.snapshot.is_playing else 24
        amb.setAlpha(max(12, min(95, int(amb_base * (0.45 + opacity_ratio)))))
        radial = QRadialGradient(QPointF(rect.left() + 38, rect.top() + 38), 130)
        radial.setColorAt(0.0, amb)
        amb_zero = QColor(amb)
        amb_zero.setAlpha(0)
        radial.setColorAt(1.0, amb_zero)
        p.fillRect(rect, radial)

        # 3. Top Liquid Glass caustic sheen
        sheen_h = rect.height() * 0.45
        sheen_grad = QLinearGradient(0, rect.top(), 0, rect.top() + sheen_h)
        sheen_top = 52 if self._widget_hovered else 36
        sheen_grad.setColorAt(0.0, QColor(255, 255, 255, sheen_top))
        sheen_grad.setColorAt(0.55, QColor(255, 255, 255, 8))
        sheen_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(QRectF(rect.left(), rect.top(), rect.width(), sheen_h), sheen_grad)

        # 4. Crisp Compact Pill OR Full Player layout (instant switch, zero overlap)
        if self._is_compact_view:
            self._draw_cover(p, QRectF(10, 10, 34, 34), 9.0, show_overlay_eq=False)

            avail_w = self.COMPACT_WIDTH - 136.0
            title_font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
            artist_font = QFont("Segoe UI", 8, QFont.Weight.Normal)
            self._draw_marquee_line(
                p, 52.0, 12.0, avail_w, 22.0, title_font, self._display_title(), QColor(255, 255, 255, 252)
            )
            p.setFont(artist_font)
            fm_a = QFontMetrics(artist_font)
            elided_artist = fm_a.elidedText(self._display_artist(), Qt.TextElideMode.ElideRight, int(avail_w))
            p.setPen(QColor(0, 0, 0, 160))
            p.drawText(QPointF(52.0, 42.1), elided_artist)
            p.setPen(QColor(255, 255, 255, 215))
            p.drawText(QPointF(52.0, 41.0), elided_artist)

            if self.settings.data.get("audio_visualizer", True):
                self._draw_visualizer_bars(p, QRectF(self.COMPACT_WIDTH - 76, 15, 26, 24))

            tr_btn = self._compact_toggle_rect
            hovered_tog = self._hovered_btn == "toggle_size"
            pressed_tog = self._pressed_btn == "toggle_size"
            p.save()
            p.translate(tr_btn.center())
            sc = 0.90 if pressed_tog else (1.08 if hovered_tog else 1.0)
            p.scale(sc, sc)
            local_t = QRectF(-tr_btn.width() / 2, -tr_btn.height() / 2, tr_btn.width(), tr_btn.height())
            p.setBrush(QColor(255, 255, 255, 62 if hovered_tog else 28))
            p.setPen(QPen(QColor(255, 255, 255, 130 if hovered_tog else 70), 1.0))
            p.drawEllipse(local_t)
            self._draw_toggle_size_icon(p, expanded=False, color=QColor(255, 255, 255, 245 if hovered_tog else 215))
            p.restore()

            if self.snapshot.connected and self.snapshot.duration_sec > 1.0:
                ratio = max(0.0, min(1.0, self._live_position_sec() / self.snapshot.duration_sec))
                tr = QRectF(24, self.COMPACT_HEIGHT - 4.0, self.COMPACT_WIDTH - 48, 2.0)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(255, 255, 255, 32))
                p.drawRoundedRect(tr, 1.0, 1.0)
                if ratio > 0.005:
                    p.setBrush(QColor(255, 255, 255, 220))
                    p.drawRoundedRect(QRectF(tr.left(), tr.top(), tr.width() * ratio, 2.0), 1.0, 1.0)
        else:
            self._draw_cover(p, self._cover_rect, 12.0, show_overlay_eq=True)
            avail_w = max(40.0, self._btn_rects["prev"].left() - 8.0 - 76.0)
            title_font = QFont("Segoe UI", 10, QFont.Weight.DemiBold)
            artist_font = QFont("Segoe UI", 9, QFont.Weight.Normal)
            self._draw_marquee_line(
                p, 76.0, 15.0, avail_w, 24.0, title_font, self._display_title(), QColor(255, 255, 255, 252)
            )
            p.setFont(artist_font)
            fm_a = QFontMetrics(artist_font)
            elided_artist = fm_a.elidedText(self._display_artist(), Qt.TextElideMode.ElideRight, int(avail_w))
            p.setPen(QColor(0, 0, 0, 160))
            p.drawText(QPointF(76.0, 54.1), elided_artist)
            p.setPen(QColor(255, 255, 255, 215))
            p.drawText(QPointF(76.0, 53.0), elided_artist)

            self._draw_controls(p)
            self._draw_bottom_bars(p)
            if self._has_active_lyrics_strip():
                self._draw_lyrics_strip(p)

        p.restore()

        # 6. Specular Liquid Glass Rim
        rim_grad = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.bottom())
        if self.settings.data.get("click_through", False):
            rim_grad.setColorAt(0.0, QColor(130, 225, 255, 190))
            rim_grad.setColorAt(0.5, QColor(255, 255, 255, 65))
            rim_grad.setColorAt(1.0, QColor(130, 225, 255, 150))
        else:
            rim_boost = 35 if self._widget_hovered else 0
            rim_grad.setColorAt(0.0, QColor(255, 255, 255, min(238, 170 + rim_boost)))
            rim_grad.setColorAt(0.35, QColor(255, 255, 255, 60))
            rim_grad.setColorAt(0.70, QColor(255, 255, 255, 36))
            rim_grad.setColorAt(1.0, QColor(255, 255, 255, min(200, 110 + rim_boost)))
        p.setPen(QPen(rim_grad, 1.25))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(glass_path)

        if self._toast_text and time.monotonic() <= self._toast_until:
            self._draw_toast_pill(p)

    def _paint_compact_pill(self, p: QPainter) -> None:
        cr = QRectF(10, 10, 34, 34)
        self._draw_cover(p, cr, 9, small=True)

        left_x = 52.0
        avail_w = self.COMPACT_WIDTH - 102.0
        title = self._display_title()
        artist = self._display_artist()

        title_font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        artist_font = QFont("Segoe UI", 8, QFont.Weight.Normal)

        # Title (marquee if long)
        self._draw_marquee_line(p, left_x, 12, avail_w, 20, title_font, title, QColor(255, 255, 255, 250))

        # Artist
        p.setFont(artist_font)
        fm_a = QFontMetrics(artist_font)
        elided_a = fm_a.elidedText(artist, Qt.TextElideMode.ElideRight, int(avail_w))
        p.setPen(QColor(0, 0, 0, 150))
        p.drawText(QPointF(left_x, 42.0), elided_a)
        p.setPen(QColor(255, 255, 255, 200))
        p.drawText(QPointF(left_x, 41.0), elided_a)

        # Right side live 5-bar equalizer in compact pill
        if self.settings.data.get("audio_visualizer", True):
            self._draw_visualizer_bars(p, QRectF(self.COMPACT_WIDTH - 42, 16, 26, 22))

        # Ultra-thin bottom progress shimmer
        if self.snapshot.connected and self.snapshot.duration_sec > 1.0:
            ratio = max(0.0, min(1.0, self._live_position_sec() / self.snapshot.duration_sec))
            tr = QRectF(24, self.COMPACT_HEIGHT - 4.0, self.COMPACT_WIDTH - 48, 2.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 32))
            p.drawRoundedRect(tr, 1.0, 1.0)
            if ratio > 0.005:
                p.setBrush(QColor(255, 255, 255, 220))
                p.drawRoundedRect(QRectF(tr.left(), tr.top(), tr.width() * ratio, 2.0), 1.0, 1.0)

    def _draw_cover(self, p: QPainter, cr: QRectF, radius: float, show_overlay_eq: bool = False) -> None:
        if self.cover_pixmap is not None:
            p.save()
            clip = QPainterPath()
            clip.addRoundedRect(cr, radius, radius)
            p.setClipPath(clip)
            p.drawPixmap(cr, self.cover_pixmap, QRectF(self.cover_pixmap.rect()))
            p.restore()
        else:
            grad = QLinearGradient(cr.topLeft(), cr.bottomRight())
            grad.setColorAt(0.0, QColor(255, 214, 58, 215))
            grad.setColorAt(0.6, QColor(255, 92, 77, 210))
            grad.setColorAt(1.0, QColor(225, 42, 108, 210))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(grad)
            p.drawRoundedRect(cr, radius, radius)

        # Live WASAPI equalizer badge overlaid clearly at bottom of full cover art
        if show_overlay_eq and self.settings.data.get("audio_visualizer", True) and self.snapshot.is_playing:
            badge_r = QRectF(cr.left() + 7, cr.bottom() - 22, cr.width() - 14, 18)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 125))
            p.drawRoundedRect(badge_r.adjusted(-3, -2, 3, 2), 6, 6)
            self._draw_visualizer_bars(p, badge_r)

        p.setPen(QPen(QColor(255, 255, 255, 80), 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(cr, radius, radius)

    def _draw_visualizer_bars(self, p: QPainter, rect: QRectF) -> None:
        bars = self.audio_meter.get_bars(self.snapshot.is_playing)
        count = len(bars)
        gap = 2.4
        bw = (rect.width() - gap * (count - 1)) / count
        p.setPen(Qt.PenStyle.NoPen)
        acc = QColor(self.ambient_color)
        acc.setAlpha(240)
        for i, level in enumerate(bars):
            bh = max(3.2, rect.height() * level)
            bx = rect.left() + i * (bw + gap)
            by = rect.bottom() - bh
            grad = QLinearGradient(bx, by, bx, rect.bottom())
            grad.setColorAt(0.0, QColor(255, 255, 255, 245))
            grad.setColorAt(1.0, acc)
            p.setBrush(grad)
            p.drawRoundedRect(QRectF(bx, by, bw, bh), bw / 2.0, bw / 2.0)

    def _draw_marquee_line(
        self,
        p: QPainter,
        x: float,
        y_top: float,
        avail_w: float,
        height: float,
        font: QFont,
        text: str,
        color: QColor,
    ) -> None:
        fm = QFontMetrics(font)
        tw = fm.horizontalAdvance(text)
        baseline = height * 0.72

        def draw_sh(painter: QPainter, tx: float, ty: float) -> None:
            painter.setPen(QColor(0, 0, 0, 170))
            painter.drawText(QPointF(tx, ty + 1.1), text)
            painter.setPen(color)
            painter.drawText(QPointF(tx, ty), text)

        if tw <= avail_w:
            p.setFont(font)
            draw_sh(p, x, y_top + baseline)
            return

        dpr = self.devicePixelRatioF()
        buf_w = max(1, int(round(avail_w * dpr)))
        buf_h = max(1, int(round(height * dpr)))
        pix = QPixmap(buf_w, buf_h)
        pix.fill(Qt.GlobalColor.transparent)
        pix.setDevicePixelRatio(dpr)

        tp = QPainter(pix)
        tp.setRenderHint(QPainter.RenderHint.Antialiasing)
        tp.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        tp.setFont(font)
        x1 = -self._marquee_offset
        draw_sh(tp, x1, baseline)
        draw_sh(tp, x1 + tw + 38.0, baseline)

        tp.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
        fade = QLinearGradient(0, 0, avail_w, 0)
        if self._marquee_offset > 1.0:
            fade.setColorAt(0.0, QColor(0, 0, 0, 0))
            fade.setColorAt(0.08, QColor(0, 0, 0, 255))
        else:
            fade.setColorAt(0.0, QColor(0, 0, 0, 255))
        fade.setColorAt(0.89, QColor(0, 0, 0, 255))
        fade.setColorAt(1.0, QColor(0, 0, 0, 0))
        tp.fillRect(QRectF(0, 0, avail_w, height), fade)
        tp.end()
        p.drawPixmap(int(x), int(y_top), pix)

    def _draw_track_text(self, p: QPainter) -> None:
        left_x = 76.0
        right_x = self._btn_rects["prev"].left() - 8.0
        avail_w = max(40.0, right_x - left_x)

        title_font = QFont("Segoe UI", 10, QFont.Weight.DemiBold)
        artist_font = QFont("Segoe UI", 9, QFont.Weight.Normal)

        self._draw_marquee_line(
            p, left_x, 15.0, avail_w, 25.0, title_font, self._display_title(), QColor(255, 255, 255, 252)
        )

        p.setFont(artist_font)
        fm_a = QFontMetrics(artist_font)
        elided_artist = fm_a.elidedText(self._display_artist(), Qt.TextElideMode.ElideRight, int(avail_w))
        p.setPen(QColor(0, 0, 0, 160))
        p.drawText(QPointF(left_x, 54.1), elided_artist)
        p.setPen(QColor(255, 255, 255, 215))
        p.drawText(QPointF(left_x, 53.0), elided_artist)

    def _draw_controls(self, p: QPainter) -> None:
        for name, r in self._btn_rects.items():
            hovered = self._hovered_btn == name
            pressed = self._pressed_btn == name
            is_primary = name == "play"

            p.save()
            center = r.center()
            scale = 0.91 if pressed else (1.07 if hovered else 1.0)
            if name == "like" and self._heart_pulse > 0.0:
                scale *= 1.0 + 0.22 * math.sin(self._heart_pulse * math.pi)
            p.translate(center)
            p.scale(scale, scale)
            local_r = QRectF(-r.width() / 2, -r.height() / 2, r.width(), r.height())

            if is_primary or hovered or (name == "like" and self.is_liked):
                if name == "like" and self.is_liked:
                    bg = QColor(255, 56, 92, 82 if hovered else 58)
                    border = QColor(255, 120, 145, 160)
                elif name == "dislike" and hovered:
                    bg = QColor(255, 95, 70, 56)
                    border = QColor(255, 140, 120, 140)
                elif is_primary:
                    bg = QColor(255, 255, 255, 65 if hovered else 44)
                    border = QColor(255, 255, 255, 135 if hovered else 90)
                elif name == "toggle_size":
                    bg = QColor(255, 255, 255, 58 if hovered else 24)
                    border = QColor(255, 255, 255, 130 if hovered else 65)
                else:
                    bg = QColor(255, 255, 255, 40)
                    border = QColor(255, 255, 255, 90)
                p.setBrush(bg)
                p.setPen(QPen(border, 1.0))
                p.drawEllipse(local_r)

            icon_color = QColor(255, 255, 255, 250 if (hovered or is_primary) else 222)
            if name == "prev":
                self._draw_skip_icon(p, -1, icon_color)
            elif name == "next":
                self._draw_skip_icon(p, 1, icon_color)
            elif name == "play":
                self._draw_play_pause_icon(p, self.snapshot.is_playing, icon_color)
            elif name == "like":
                self._draw_heart_icon(p, self.is_liked, hovered)
            elif name == "dislike":
                self._draw_dislike_icon(p, hovered)
            elif name == "toggle_size":
                self._draw_toggle_size_icon(p, expanded=True, color=icon_color)
            elif name == "mute":
                self._draw_speaker_icon(p, self.ym_volume, self.ym_muted, icon_color)

            p.restore()

        # Subtle vertical hairline separating transport buttons from the collapse button
        p.setPen(QPen(QColor(255, 255, 255, 36), 1.0))
        p.drawLine(QPointF(self.FULL_WIDTH - 31.5, 26.0), QPointF(self.FULL_WIDTH - 31.5, 50.0))

    def _draw_bottom_bars(self, p: QPainter) -> None:
        div_grad = QLinearGradient(16, 0, self.width() - 16, 0)
        div_grad.setColorAt(0.0, QColor(255, 255, 255, 0))
        div_grad.setColorAt(0.15, QColor(255, 255, 255, 28))
        div_grad.setColorAt(0.85, QColor(255, 255, 255, 28))
        div_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setPen(QPen(div_grad, 1.0))
        p.drawLine(QPointF(16, 68.5), QPointF(self.width() - 16, 68.5))

        time_font = QFont("Segoe UI", 8, QFont.Weight.Medium)
        p.setFont(time_font)

        dur = self.snapshot.duration_sec if self.snapshot.connected else 0.0
        pos = self._live_position_sec() if self.snapshot.connected else 0.0
        ratio = max(0.0, min(1.0, pos / dur)) if dur > 0.5 else 0.0

        pos_str = format_mmss(pos) if dur > 0.5 else "0:00"
        dur_str = format_mmss(dur) if dur > 0.5 else "0:00"

        p.setPen(QColor(0, 0, 0, 150))
        p.drawText(QRectF(12, 74, 34, 18), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, pos_str)
        p.setPen(QColor(255, 255, 255, 210))
        p.drawText(QRectF(12, 73, 34, 18), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, pos_str)

        p.setPen(QColor(0, 0, 0, 150))
        p.drawText(QRectF(271, 74, 34, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, dur_str)
        p.setPen(QColor(255, 255, 255, 190))
        p.drawText(QRectF(271, 73, 34, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, dur_str)

        # Seek bar
        sr = self._seek_bar_rect
        active_seek = self._seeking or self._seek_hovered
        bar_h = 5.4 if active_seek else 3.8
        cy = sr.center().y()
        track = QRectF(sr.left(), cy - bar_h / 2.0, sr.width(), bar_h)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 45))
        p.drawRoundedRect(track, bar_h / 2.0, bar_h / 2.0)

        if ratio > 0.002:
            fill_w = max(bar_h, track.width() * ratio)
            fill_grad = QLinearGradient(track.left(), 0, track.right(), 0)
            c_acc = QColor(self.ambient_color)
            c_acc.setAlpha(240)
            fill_grad.setColorAt(0.0, QColor(255, 255, 255, 240))
            fill_grad.setColorAt(1.0, c_acc)
            p.setBrush(fill_grad)
            p.drawRoundedRect(QRectF(track.left(), track.top(), fill_w, bar_h), bar_h / 2.0, bar_h / 2.0)

        if active_seek and dur > 0.5:
            tx = track.left() + track.width() * ratio
            tr = 5.2 if self._seeking else 4.3
            p.setBrush(QColor(255, 255, 255, 252))
            p.setPen(QPen(QColor(0, 0, 0, 75), 0.9))
            p.drawEllipse(QPointF(tx, cy), tr, tr)

        # Volume bar
        vr = self._vol_bar_rect
        active_vol = self._vol_dragging or self._vol_hovered
        vbar_h = 5.0 if active_vol else 3.6
        vcy = vr.center().y()
        vtrack = QRectF(vr.left(), vcy - vbar_h / 2.0, vr.width(), vbar_h)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 42))
        p.drawRoundedRect(vtrack, vbar_h / 2.0, vbar_h / 2.0)

        eff_vol = 0.0 if self.ym_muted else max(0.0, min(1.0, self.ym_volume))
        if eff_vol > 0.01:
            vw = max(vbar_h, vtrack.width() * eff_vol)
            p.setBrush(QColor(255, 255, 255, 230 if active_vol else 195))
            p.drawRoundedRect(QRectF(vtrack.left(), vtrack.top(), vw, vbar_h), vbar_h / 2.0, vbar_h / 2.0)

        if active_vol:
            vx = vtrack.left() + vtrack.width() * eff_vol
            vtr = 4.8 if self._vol_dragging else 4.0
            p.setBrush(QColor(255, 255, 255, 252))
            p.setPen(QPen(QColor(0, 0, 0, 75), 0.9))
            p.drawEllipse(QPointF(vx, vcy), vtr, vtr)

    def _draw_lyrics_strip(self, p: QPainter) -> None:
        y_top = self.FULL_HEIGHT - 2
        div = QLinearGradient(20, 0, self.width() - 20, 0)
        div.setColorAt(0.0, QColor(255, 255, 255, 0))
        div.setColorAt(0.2, QColor(255, 255, 255, 26))
        div.setColorAt(0.8, QColor(255, 255, 255, 26))
        div.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setPen(QPen(div, 1.0))
        p.drawLine(QPointF(20, y_top), QPointF(self.width() - 20, y_top))

        line = self._current_lyric_line() or "♪  ♪  ♪"
        font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        font.setItalic(True)
        p.setFont(font)
        fm = QFontMetrics(font)
        box = QRectF(16, y_top + 2, self.width() - 32, self.LYRICS_EXTRA_H - 4)
        elided = fm.elidedText(line, Qt.TextElideMode.ElideRight, int(box.width()))

        p.setPen(QColor(0, 0, 0, 175))
        p.drawText(box.translated(0, 1.0), Qt.AlignmentFlag.AlignCenter, elided)
        p.setPen(QColor(255, 245, 215, 245))
        p.drawText(box, Qt.AlignmentFlag.AlignCenter, elided)

    def _draw_toast_pill(self, p: QPainter) -> None:
        font = QFont("Segoe UI", 8, QFont.Weight.DemiBold)
        p.setFont(font)
        fm = QFontMetrics(font)
        tw = min(self.width() - 30, fm.horizontalAdvance(self._toast_text) + 22)
        rect = QRectF((self.width() - tw) / 2.0, 6, tw, 22)
        p.setPen(QPen(QColor(255, 255, 255, 130), 1.0))
        p.setBrush(QColor(18, 20, 28, 220))
        p.drawRoundedRect(rect, 11, 11)
        p.setPen(QColor(255, 230, 130, 250))
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._toast_text)

    # --- Vector Icon Painters ---

    @staticmethod
    def _draw_skip_icon(p: QPainter, direction: int, color: QColor) -> None:
        p.save()
        if direction < 0:
            p.scale(-1.0, 1.0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        tri = QPainterPath()
        tri.moveTo(-5.2, -5.2)
        tri.lineTo(3.0, 0.0)
        tri.lineTo(-5.2, 5.2)
        tri.closeSubpath()
        p.drawPath(tri)
        p.drawRoundedRect(QRectF(3.6, -5.2, 2.1, 10.4), 1.0, 1.0)
        p.restore()

    @staticmethod
    def _draw_play_pause_icon(p: QPainter, playing: bool, color: QColor) -> None:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        if playing:
            p.drawRoundedRect(QRectF(-5.2, -6.2, 3.4, 12.4), 1.4, 1.4)
            p.drawRoundedRect(QRectF(1.8, -6.2, 3.4, 12.4), 1.4, 1.4)
        else:
            tri = QPainterPath()
            tri.moveTo(-3.8, -6.6)
            tri.lineTo(6.8, 0.0)
            tri.lineTo(-3.8, 6.6)
            tri.closeSubpath()
            p.drawPath(tri)

    @staticmethod
    def _draw_heart_icon(p: QPainter, liked: bool, hovered: bool) -> None:
        heart = QPainterPath()
        heart.moveTo(0.0, 5.8)
        heart.cubicTo(-8.2, 0.5, -8.6, -6.0, -4.0, -6.2)
        heart.cubicTo(-1.7, -6.3, -0.4, -4.5, 0.0, -3.2)
        heart.cubicTo(0.4, -4.5, 1.7, -6.3, 4.0, -6.2)
        heart.cubicTo(8.6, -6.0, 8.2, 0.5, 0.0, 5.8)
        if liked:
            grad = QLinearGradient(-6, -6, 6, 6)
            grad.setColorAt(0.0, QColor(255, 94, 126))
            grad.setColorAt(1.0, QColor(255, 42, 85))
            p.setPen(QPen(QColor(255, 175, 190, 210), 1.0))
            p.setBrush(grad)
            p.drawPath(heart)
        else:
            p.setPen(
                QPen(
                    QColor(255, 255, 255, 245 if hovered else 205),
                    1.6,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            )
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(heart)

    @staticmethod
    def _draw_dislike_icon(p: QPainter, hovered: bool) -> None:
        """Clean broken-heart / thumbs-down ban icon for 'Моя волна'."""
        col = QColor(255, 140, 120, 245) if hovered else QColor(255, 255, 255, 175)
        pen = QPen(col, 1.55, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        # Compact minimalist thumbs-down vector
        p.drawRoundedRect(QRectF(3.2, -5.2, 2.8, 6.2), 1.0, 1.0)
        hand = QPainterPath()
        hand.moveTo(2.4, -4.8)
        hand.lineTo(-3.4, -4.8)
        hand.cubicTo(-4.8, -4.8, -5.6, -3.5, -5.3, -2.0)
        hand.lineTo(-4.4, 0.8)
        hand.cubicTo(-4.1, 1.6, -3.4, 1.9, -2.4, 1.9)
        hand.lineTo(-0.5, 1.9)
        hand.lineTo(-1.1, 5.0)
        hand.cubicTo(-1.2, 5.7, -0.3, 6.1, 0.3, 5.5)
        hand.lineTo(2.4, 2.4)
        hand.closeSubpath()
        p.drawPath(hand)

    @staticmethod
    def _draw_toggle_size_icon(p: QPainter, expanded: bool, color: QColor) -> None:
        """
        Minimal intuitive collapse/expand glyph:
        - When expanded (full mode): clean inward collapse chevron / minimize line (⤡ / chevron-down).
        - When collapsed (compact pill): clean diagonal expand arrows (⤢).
        """
        pen = QPen(color, 1.55, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if expanded:
            # Crisp inward-pointing chevron-right / collapse minus+arrows
            p.drawLine(QPointF(-4.2, -1.2), QPointF(0.0, 2.8))
            p.drawLine(QPointF(0.0, 2.8), QPointF(4.2, -1.2))
        else:
            # Crisp outward diagonal expand arrows (⤢)
            p.drawLine(QPointF(-3.6, 3.6), QPointF(3.6, -3.6))
            p.drawLine(QPointF(0.4, -3.6), QPointF(3.6, -3.6))
            p.drawLine(QPointF(3.6, -3.6), QPointF(3.6, -0.4))
            p.drawLine(QPointF(-0.4, 3.6), QPointF(-3.6, 3.6))
            p.drawLine(QPointF(-3.6, 3.6), QPointF(-3.6, 0.4))

    @staticmethod
    def _draw_speaker_icon(p: QPainter, volume: float, muted: bool, color: QColor) -> None:
        body = QPainterPath()
        body.moveTo(-6.2, -2.2)
        body.lineTo(-3.4, -2.2)
        body.lineTo(-0.4, -5.0)
        body.lineTo(-0.4, 5.0)
        body.lineTo(-3.4, 2.2)
        body.lineTo(-6.2, 2.2)
        body.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawPath(body)

        if muted or volume <= 0.01:
            p.setPen(QPen(QColor(255, 92, 110, 240), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(1.8, -2.6), QPointF(6.2, 2.6))
            p.drawLine(QPointF(6.2, -2.6), QPointF(1.8, 2.6))
        else:
            p.setPen(QPen(color, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(QRectF(-0.5, -3.2, 4.4, 6.4), -50 * 16, 100 * 16)
            if volume >= 0.45:
                p.drawArc(QRectF(-0.8, -5.2, 7.6, 10.4), -52 * 16, 104 * 16)

    # -------------------------------------------------------------------------
    # Mouse & Wheel Interaction
    # -------------------------------------------------------------------------

    def _hit_button(self, pos: QPointF) -> Optional[str]:
        if self._is_compact_view:
            if self._compact_toggle_rect.contains(pos):
                return "toggle_size"
            return None
        for name, rect in self._btn_rects.items():
            if rect.contains(pos):
                return name
        return None

    def _seek_ratio_at(self, x: float) -> float:
        sr = self._seek_bar_rect
        return max(0.0, min(1.0, (x - sr.left()) / sr.width())) if sr.width() > 0 else 0.0

    def _vol_ratio_at(self, x: float) -> float:
        vr = self._vol_bar_rect
        return max(0.0, min(1.0, (x - vr.left()) / vr.width())) if vr.width() > 0 else 0.0

    def _apply_volume_delta_steps(self, steps: int) -> None:
        if steps == 0:
            return
        self.ym_muted = False
        self.ym_volume = max(0.0, min(1.0, round((self.ym_volume + steps * 0.05) * 20) / 20.0))
        self._vol_local_lock_until = time.monotonic() + 2.5
        self.bridge.send_command(f"vol_steps:{steps}")
        self.update()

    def enterEvent(self, event) -> None:
        self._widget_hovered = True
        self._collapse_timer.stop()
        if self.settings.data.get("compact_auto_hover", False) and self._is_compact_view:
            self._set_compact_mode(False)
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._widget_hovered = False
        self._hovered_btn = None
        self._seek_hovered = False
        self._vol_hovered = False
        self.unsetCursor()
        if self.settings.data.get("compact_auto_hover", False) and not self._is_compact_view:
            self._collapse_timer.start()
        self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._seeking:
            if self.snapshot.duration_sec > 0.5:
                self._seek_preview_sec = self._seek_ratio_at(pos.x()) * self.snapshot.duration_sec
                self.update()
            return
        if self._vol_dragging:
            self.ym_muted = False
            self.ym_volume = self._vol_ratio_at(pos.x())
            self._vol_local_lock_until = time.monotonic() + 2.5
            self.update()
            return
        if self._dragging:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            return

        hit = self._hit_button(pos)
        seek_h = (
            not self._is_compact_view
            and self._seek_hit_rect.contains(pos)
            and self.snapshot.connected
            and self.snapshot.duration_sec > 0.5
        )
        vol_h = not self._is_compact_view and self._vol_hit_rect.contains(pos)

        if hit != self._hovered_btn or seek_h != self._seek_hovered or vol_h != self._vol_hovered:
            self._hovered_btn = hit
            self._seek_hovered = seek_h
            self._vol_hovered = vol_h
            if hit or seek_h or vol_h:
                self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            else:
                self.unsetCursor()
            self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            if not self._is_compact_view:
                if self._seek_hit_rect.contains(pos) and self.snapshot.connected and self.snapshot.duration_sec > 0.5:
                    self._seeking = True
                    self._seek_preview_sec = self._seek_ratio_at(pos.x()) * self.snapshot.duration_sec
                    self.update()
                    return
                if self._vol_hit_rect.contains(pos):
                    self._vol_dragging = True
                    self._vol_drag_start_val = self.ym_volume
                    self.ym_muted = False
                    self.ym_volume = self._vol_ratio_at(pos.x())
                    self._vol_local_lock_until = time.monotonic() + 2.5
                    self.update()
                    return
            hit = self._hit_button(pos)
            if hit:
                self._pressed_btn = hit
                self.update()
                return

            if not self.settings.data.get("locked", False):
                self._dragging = True
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if self._seeking:
                target = self._seek_preview_sec
                self._seeking = False
                self.snapshot.position_sec = target
                self.snapshot.timeline_anchor_mono = time.monotonic()
                self.bridge.send_command(f"seek:{target:.3f}")
                self.update()
                return

            if self._vol_dragging:
                self._vol_dragging = False
                target_snapped = round(self.ym_volume * 20) / 20.0
                steps = int(round((target_snapped - self._vol_drag_start_val) / 0.05))
                if steps == 0 and abs(target_snapped - self._vol_drag_start_val) >= 0.025:
                    steps = 1 if target_snapped > self._vol_drag_start_val else -1
                self.ym_volume = max(0.0, min(1.0, self._vol_drag_start_val + steps * 0.05))
                self._vol_local_lock_until = time.monotonic() + 2.5
                if steps != 0:
                    self.bridge.send_command(f"vol_steps:{steps}")
                self.update()
                return

            if self._pressed_btn:
                released_over = self._hit_button(event.position())
                clicked = self._pressed_btn if released_over == self._pressed_btn else None
                self._pressed_btn = None
                if clicked:
                    self._trigger_button(clicked)
                self.update()
                return

            if self._dragging:
                self._dragging = False
                self.settings.data["x"] = self.x()
                self.settings.data["y"] = self.y()
                self.settings.save()
                self.update()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            if (
                not self._hit_button(pos)
                and not self._seek_hit_rect.contains(pos)
                and not self._vol_hit_rect.contains(pos)
            ):
                activate_or_launch_yandex_music()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            super().wheelEvent(event)
            return
        pos = event.position()
        ctrl_held = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if not self._is_compact_view and not ctrl_held and self._vol_area_rect.contains(pos):
            self._apply_volume_delta_steps(1 if delta > 0 else -1)
        else:
            step = 4 if delta > 0 else -4
            self._set_transparency_pct(self._transparency_pct() + step)
        event.accept()

    def contextMenuEvent(self, event) -> None:
        self._collapse_timer.stop()
        menu = self._build_context_menu()
        menu.exec(event.globalPos())

    def _trigger_button(self, name: str) -> None:
        if name == "toggle_size":
            go_compact = not self._is_compact_view
            self.settings.data["compact_island"] = go_compact
            self.settings.save()
            self._set_compact_mode(go_compact)
            self._tray.setContextMenu(self._build_context_menu())
            return
        if name == "prev":
            self.bridge.send_command("prev")
        elif name == "play":
            self.bridge.send_command("play_pause")
        elif name == "next":
            self.bridge.send_command("next")
        elif name == "mute":
            self.ym_muted = not self.ym_muted
            self.bridge.send_command("mute")
            self.update()
        elif name == "like":
            want_liked = not self.is_liked
            self.is_liked = want_liked
            self._like_local_lock_until = time.monotonic() + 3.5
            self.settings.set_track_liked(self.snapshot.track_key, want_liked)
            self._pulse_anim.stop()
            self._pulse_anim.setStartValue(0.0)
            self._pulse_anim.setEndValue(1.0)
            self._pulse_anim.start()
            if self.api.is_connected and self.snapshot.title:
                threading.Thread(
                    target=self._api_like_worker,
                    args=(self.snapshot.artist, self.snapshot.title, want_liked),
                    daemon=True,
                ).start()
            else:
                self.bridge.send_command("like")
        elif name == "dislike":
            self.is_liked = False
            self._like_local_lock_until = time.monotonic() + 3.5
            self.settings.set_track_liked(self.snapshot.track_key, False)
            self._show_toast("👎 Дизлайк отправлен", 1.8)
            if self.api.is_connected and self.snapshot.title:
                threading.Thread(
                    target=self._api_dislike_worker,
                    args=(self.snapshot.artist, self.snapshot.title),
                    daemon=True,
                ).start()
            else:
                self.bridge.send_command("dislike")

    def _api_like_worker(self, artist: str, title: str, want_liked: bool) -> None:
        # 1. Toggle heart immediately in Yandex Music desktop UI without stealing focus
        send_yandex_music_shortcut(0x46)
        # 2. Idempotent API call guarantees server & local cache match want_liked
        time.sleep(0.25)
        self.api.set_like(artist, title, want_liked)

    def _api_dislike_worker(self, artist: str, title: str) -> None:
        self.api.dislike_track(artist, title)
        # Also send KeyD so Yandex Music desktop skips the disliked track in "Моя волна"
        send_yandex_music_shortcut(0x44)

    # -------------------------------------------------------------------------
    # Right-Click & System Tray Context Menu
    # -------------------------------------------------------------------------

    def _build_context_menu(self) -> QMenu:
        menu = QMenu()
        menu.setStyleSheet(
            """
            QMenu {
                background-color: #1C1D24;
                color: #F4F4F6;
                border: 1px solid #3A3B48;
                border-radius: 9px;
                padding: 6px;
                font-family: 'Segoe UI';
                font-size: 12px;
            }
            QMenu::item { padding: 6px 22px 6px 12px; border-radius: 5px; }
            QMenu::item:selected { background-color: #323444; }
            QMenu::separator { height: 1px; background: #30323E; margin: 5px 8px; }
            """
        )

        act_open = QAction("Открыть Яндекс Музыку", menu)
        act_open.triggered.connect(activate_or_launch_yandex_music)
        menu.addAction(act_open)

        # Quick Add to Playlist submenu (Idea 5)
        if self.api.is_connected and self.snapshot.connected and self.snapshot.title:
            pl_list = self.api.get_playlists()
            if pl_list:
                pl_menu = menu.addMenu("Добавить трек в плейлист")
                for kind, ptitle in pl_list[:15]:
                    a = QAction(ptitle, pl_menu)
                    a.triggered.connect(
                        lambda _chk, k=kind, t=ptitle: self.api.add_track_to_playlist_async(
                            k, t, self.snapshot.artist, self.snapshot.title
                        )
                    )
                    pl_menu.addAction(a)

        act_vis = QAction("Скрыть виджет (Ctrl+Alt+H)" if self.isVisible() else "Показать виджет (Ctrl+Alt+H)", menu)
        act_vis.triggered.connect(self._toggle_visibility)
        menu.addAction(act_vis)

        menu.addSeparator()

        # Live Transparency Slider
        slider_holder = QWidget(menu)
        vbox = QVBoxLayout(slider_holder)
        vbox.setContentsMargins(12, 6, 12, 8)
        vbox.setSpacing(4)

        top_row = QHBoxLayout()
        lbl_title = QLabel("Прозрачность стекла", slider_holder)
        lbl_title.setStyleSheet("color: #EAEAF0; font-family: 'Segoe UI'; font-size: 12px;")
        lbl_val = QLabel(f"{self._transparency_pct()}%", slider_holder)
        lbl_val.setStyleSheet("color: #FFD54F; font-family: 'Segoe UI'; font-size: 12px; font-weight: 600;")
        top_row.addWidget(lbl_title)
        top_row.addStretch(1)
        top_row.addWidget(lbl_val)
        vbox.addLayout(top_row)

        slider = QSlider(Qt.Orientation.Horizontal, slider_holder)
        slider.setRange(10, 95)
        slider.setValue(self._transparency_pct())
        slider.setMinimumWidth(210)
        slider.setStyleSheet(
            """
            QSlider::groove:horizontal { height: 4px; background: #353542; border-radius: 2px; }
            QSlider::sub-page:horizontal {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #FFD54F, stop:1 #FF5C4D);
                border-radius: 2px;
            }
            QSlider::handle:horizontal {
                background: #FFFFFF; border: 1px solid #B0B0C0;
                width: 13px; height: 13px; margin: -5px 0; border-radius: 6px;
            }
            """
        )

        def on_slider_changed(val: int) -> None:
            lbl_val.setText(f"{val}%")
            self._set_transparency_pct(val)

        slider.valueChanged.connect(on_slider_changed)
        vbox.addWidget(slider)

        hint_lbl = QLabel("Колёсико над звуком — громкость, над фоном — стекло", slider_holder)
        hint_lbl.setStyleSheet("color: #8E8E9E; font-family: 'Segoe UI'; font-size: 10px;")
        vbox.addWidget(hint_lbl)

        slider_action = QWidgetAction(menu)
        slider_action.setDefaultWidget(slider_holder)
        menu.addAction(slider_action)

        # Visual & Mode Toggles
        act_lyrics = QAction("Показывать тексты песен (LRC)", menu)
        act_lyrics.setCheckable(True)
        act_lyrics.setChecked(bool(self.settings.data.get("show_lyrics", False)))
        act_lyrics.triggered.connect(self._toggle_show_lyrics)
        menu.addAction(act_lyrics)

        act_eq = QAction("Живой аудио-эквалайзер", menu)
        act_eq.setCheckable(True)
        act_eq.setChecked(bool(self.settings.data.get("audio_visualizer", True)))
        act_eq.triggered.connect(self._toggle_visualizer)
        menu.addAction(act_eq)

        menu.addSeparator()

        act_compact = QAction("Компактный режим (пилюля)", menu)
        act_compact.setCheckable(True)
        act_compact.setChecked(bool(self._is_compact_view))
        act_compact.triggered.connect(self._toggle_compact_island)
        menu.addAction(act_compact)

        act_hover = QAction("Сворачивать автоматически при уходе курсора", menu)
        act_hover.setCheckable(True)
        act_hover.setChecked(bool(self.settings.data.get("compact_auto_hover", False)))
        act_hover.triggered.connect(self._toggle_compact_auto_hover)
        menu.addAction(act_hover)

        act_autohide = QAction("Умное автоскрытие (пауза / игры)", menu)
        act_autohide.setCheckable(True)
        act_autohide.setChecked(bool(self.settings.data.get("smart_autohide", False)))
        act_autohide.triggered.connect(self._toggle_smart_autohide)
        menu.addAction(act_autohide)

        act_ct = QAction("Режим «Сквозь мышь» (Ctrl+Alt+T)", menu)
        act_ct.setCheckable(True)
        act_ct.setChecked(bool(self.settings.data.get("click_through", False)))
        act_ct.triggered.connect(self._toggle_click_through)
        menu.addAction(act_ct)

        act_hk = QAction("Глобальные хоткеи (Ctrl+Alt+F/D/H/T)", menu)
        act_hk.setCheckable(True)
        act_hk.setChecked(bool(self.settings.data.get("global_hotkeys", True)))
        act_hk.triggered.connect(self._toggle_hotkeys)
        menu.addAction(act_hk)

        menu.addSeparator()

        act_top = QAction("Поверх всех окон", menu)
        act_top.setCheckable(True)
        act_top.setChecked(bool(self.settings.data.get("always_on_top", True)))
        act_top.triggered.connect(self._toggle_always_on_top)
        menu.addAction(act_top)

        act_lock = QAction("Закрепить позицию", menu)
        act_lock.setCheckable(True)
        act_lock.setChecked(bool(self.settings.data.get("locked", False)))
        act_lock.triggered.connect(self._toggle_locked)
        menu.addAction(act_lock)

        act_auto = QAction("Запускать вместе с Windows", menu)
        act_auto.setCheckable(True)
        act_auto.setChecked(is_autostart_enabled())
        act_auto.triggered.connect(set_autostart_enabled)
        menu.addAction(act_auto)

        menu.addSeparator()

        api_label = (
            f"♥ Яндекс Музыка API: {self.api.status_text}"
            if self.api.is_connected
            else "♥ Подключить Яндекс Музыка API (лайки, тексты)..."
        )
        act_api = QAction(api_label, menu)
        act_api.triggered.connect(self._open_api_dialog)
        menu.addAction(act_api)

        menu.addSeparator()

        act_quit = QAction("Выход", menu)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_quit)

        return menu

    # -------------------------------------------------------------------------
    # Settings Actions
    # -------------------------------------------------------------------------

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._toggle_visibility()

    def _toggle_visibility(self) -> None:
        if self.isVisible():
            self._user_hidden = True
            self.hide()
        else:
            self._user_hidden = False
            self._auto_hidden = False
            self.show()
            self._apply_window_styles()
        self._tray.setContextMenu(self._build_context_menu())

    def _toggle_show_lyrics(self, checked: bool) -> None:
        self.settings.data["show_lyrics"] = bool(checked)
        self.settings.save()
        if checked:
            if not self.api.is_connected:
                self._show_toast("Для текстов подключите токен в меню ПКМ", 2.8)
            elif self.snapshot.connected and self.snapshot.title:
                self.api.request_lyrics_async(
                    self.snapshot.track_key, self.snapshot.artist, self.snapshot.title
                )
        self._sync_window_size()
        self.update()
        self._tray.setContextMenu(self._build_context_menu())

    def _toggle_visualizer(self, checked: bool) -> None:
        self.settings.data["audio_visualizer"] = bool(checked)
        self.settings.save()
        self.audio_meter.set_enabled(bool(checked))
        self.update()
        self._tray.setContextMenu(self._build_context_menu())

    def _toggle_compact_island(self, checked: bool) -> None:
        self.settings.data["compact_island"] = bool(checked)
        self.settings.save()
        self._set_compact_mode(bool(checked))
        self._tray.setContextMenu(self._build_context_menu())

    def _toggle_compact_auto_hover(self, checked: bool) -> None:
        self.settings.data["compact_auto_hover"] = bool(checked)
        self.settings.save()
        if not checked:
            self._collapse_timer.stop()
        elif not self._widget_hovered and not self._is_compact_view:
            self._collapse_timer.start()
        self._tray.setContextMenu(self._build_context_menu())

    def _toggle_smart_autohide(self, checked: bool) -> None:
        self.settings.data["smart_autohide"] = bool(checked)
        self.settings.save()
        if not checked and self._auto_hidden and not self._user_hidden:
            self._auto_hidden = False
            self.show()
            self._apply_window_styles()
        self._tray.setContextMenu(self._build_context_menu())

    def _toggle_click_through(self, checked: bool) -> None:
        self.settings.data["click_through"] = bool(checked)
        self.settings.save()
        self._apply_window_styles()
        self._show_toast(
            "Сквозь мышь: ВКЛ (Ctrl+Alt+T для выхода)" if checked else "Сквозь мышь: ВЫКЛ",
            2.4,
        )
        self._tray.setContextMenu(self._build_context_menu())

    def _toggle_hotkeys(self, checked: bool) -> None:
        self.settings.data["global_hotkeys"] = bool(checked)
        self.settings.save()
        if checked:
            self.hotkey_mgr.register_all()
        else:
            self.hotkey_mgr.unregister_all()
        self._tray.setContextMenu(self._build_context_menu())

    def _toggle_always_on_top(self, checked: bool) -> None:
        self.settings.data["always_on_top"] = checked
        self.settings.save()
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        if checked:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        was_vis = self.isVisible()
        self.setWindowFlags(flags)
        if was_vis:
            self.show()
            self._apply_window_styles()

    def _toggle_locked(self, checked: bool) -> None:
        self.settings.data["locked"] = checked
        self.settings.save()

    def _set_transparency_pct(self, pct: int) -> None:
        clamped = max(10, min(95, int(pct)))
        if self.settings.data.get("transparency_pct") == clamped:
            return
        self.settings.data["transparency_pct"] = clamped
        self.update()
        self._save_timer.start()

    def _open_api_dialog(self) -> None:
        cur_token = str(self.settings.data.get("ym_token", "") or "")
        dlg = LikesSyncDialog(cur_token, self.api.status_text, parent=None)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_token = dlg.get_token()
            self.settings.data["ym_token"] = new_token
            self.settings.save()
            self.api.set_token_and_sync(new_token)

    def _quit_app(self) -> None:
        self.hotkey_mgr.unregister_all()
        self.audio_meter.stop()
        self._tray.hide()
        self.bridge.stop()
        QApplication.quit()


def acquire_single_instance_mutex() -> Optional[int]:
    if sys.platform != "win32":
        return 1
    mutex_name = "Local\\YandexMusicLiquidGlassWidgetMutex_v1"
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    if kernel32.GetLastError() == 183:
        if handle:
            kernel32.CloseHandle(handle)
        return None
    return handle


def main() -> int:
    mutex = acquire_single_instance_mutex()
    if mutex is None:
        return 0

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_DISPLAY_NAME)

    hotkey_mgr = GlobalHotkeyManager()
    app.installNativeEventFilter(hotkey_mgr)

    widget = LiquidGlassWidget(hotkey_mgr)
    widget.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
