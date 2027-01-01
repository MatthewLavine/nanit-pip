"""Main floating Picture-in-Picture application for Nanit on KDE Plasma 6 Wayland."""

from __future__ import annotations

import math
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QPointF, QRect, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
)
from PySide6.QtMultimedia import (
    QAudioDevice,
    QAudioOutput,
    QMediaDevices,
    QMediaPlayer,
    QPlaybackOptions,
    QVideoFrame,
    QVideoSink,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from . import APP_ID, APP_NAME
from .about_dialog import AboutDialog
from .breathing import BreathingMonitor, BreathingStatus
from .config import AppConfig, CropRect
from .demo import render_demo_frame
from .kwin import (
    KWinPositionReceiver,
    apply_window_state,
    arm_window_placement,
    cleanup_pending_scripts,
    is_kwin_available,
    request_window_position,
    set_blur_behind,
)
from .sensors import (
    ActivityPoller,
    SensorPoller,
    SensorReading,
    derive_status_url,
    extract_baby_uid,
)
from .settings_dialog import SettingsDialog
from .sleep import SLEEP_STATE_ASLEEP, SleepPoller, SleepStatus, format_activity_age
from .video_canvas import VideoCanvas

ACTIVITY_VISIBLE_SEC = 5 * 60.0
ACTIVITY_PULSE_MAX_AGE_SEC = 150.0
ACTIVITY_DEDUPE_SEC = 5.0
ACTIVITY_MAX_FUTURE_SKEW_SEC = 60.0
WALL_CLOCK_JUMP_SEC = 60.0
RESUME_POLL_DELAY_MS = 5_000
CAMERA_LOOKUP_RETRY_MS = 30_000

HUD_STYLE = """
QFrame#HudBar {
    background-color: rgba(15, 23, 42, 215);
    border: 1px solid rgba(148, 163, 184, 75);
    border-radius: 10px;
}
QPushButton {
    background-color: rgba(30, 41, 59, 190);
    color: #e2e8f0;
    border: 1px solid rgba(148, 163, 184, 60);
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 12px;
    font-weight: 500;
}
QPushButton:hover {
    background-color: rgba(51, 65, 85, 230);
    border-color: rgba(148, 163, 184, 140);
}
QPushButton:checked {
    background-color: rgba(14, 165, 233, 210);
    color: #ffffff;
    border-color: rgba(125, 211, 252, 230);
}
QPushButton#PrimaryBtn {
    background-color: rgba(14, 165, 233, 225);
    color: #ffffff;
    border-color: rgba(125, 211, 252, 220);
}
QPushButton#PrimaryBtn:hover {
    background-color: rgba(2, 132, 199, 240);
}
QPushButton#CloseBtn:hover {
    background-color: rgba(220, 38, 38, 220);
    border-color: rgba(248, 113, 113, 220);
}
QSlider::groove:horizontal {
    height: 4px;
    background: rgba(148, 163, 184, 80);
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #38bdf8;
    width: 11px;
    margin: -4px 0;
    border-radius: 5px;
}
"""


def _icon_asset_path() -> Path:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if isinstance(meipass, str):
            bundled = Path(meipass) / "assets" / f"{APP_ID}.svg"
            if bundled.exists():
                return bundled
    return Path(__file__).resolve().parent.parent / "assets" / f"{APP_ID}.svg"


def load_app_icon() -> QIcon:
    asset_svg = _icon_asset_path()
    if asset_svg.exists():
        icon = QIcon(str(asset_svg))
        if not icon.isNull():
            return icon
    # Fallback programmatic icon
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setBrush(QColor(14, 165, 233))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    p.setBrush(QColor(255, 255, 255))
    p.drawEllipse(18, 18, 28, 28)
    p.setBrush(QColor(15, 23, 42))
    p.drawEllipse(25, 25, 14, 14)
    p.end()
    return QIcon(pm)


def _audio_device_id(device: QAudioDevice) -> bytes:
    if device.isNull():
        return b""
    return bytes(device.id().data())


def _clamp_position_to_screens(
    x: int,
    y: int,
    width: int,
    height: int,
    screen_rects: list[QRect] | None = None,
) -> tuple[int, int]:
    """Ensure a restored window position stays visible on an active screen."""
    if screen_rects is None:
        rects: list[QRect] = []
        for screen in QGuiApplication.screens():
            avail = screen.availableGeometry()
            if avail.width() <= 0 or avail.height() <= 0:
                avail = screen.geometry()
            if avail.width() > 0 and avail.height() > 0:
                rects.append(avail)
    else:
        rects = [r for r in screen_rects if r.width() > 0 and r.height() > 0]

    if not rects:
        return (x, y)

    w = max(1, int(width))
    h = max(1, int(height))
    min_vis_w = min(80, w)
    min_vis_h = min(60, h)
    # Use Python arbitrary-precision ints (QRect overflows on int32-edge coordinates)
    for rect in rects:
        ix1 = max(rect.x(), x)
        iy1 = max(rect.y(), y)
        ix2 = min(rect.x() + rect.width(), x + w)
        iy2 = min(rect.y() + rect.height(), y + h)
        if (ix2 - ix1) >= min_vis_w and (iy2 - iy1) >= min_vis_h:
            return (x, y)

    win_cx = x + w // 2
    win_cy = y + h // 2
    best = min(
        rects,
        key=lambda r: (
            max(r.x() - win_cx, 0, win_cx - (r.x() + r.width()))
            + max(r.y() - win_cy, 0, win_cy - (r.y() + r.height()))
        ),
    )
    max_x = max(best.x(), best.x() + best.width() - w)
    max_y = max(best.y(), best.y() + best.height() - h)
    cx = max(best.x(), min(max_x, x))
    cy = max(best.y(), min(max_y, y))
    return (cx, cy)


def build_restart_command(
    *,
    demo_mode: bool = False,
    executable: str | None = None,
    frozen: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Build argv for relaunching Nanit PiP across source, PyInstaller, and AppImage runs."""
    exe = sys.executable if executable is None else executable
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    env = os.environ if environ is None else environ
    forwarded = ["--demo"] if demo_mode else []

    appimage = env.get("APPIMAGE", "").strip()
    appdir = env.get("APPDIR", "").strip()
    if is_frozen and appimage and appdir and Path(appimage).is_file():
        try:
            if Path(exe).resolve().is_relative_to(Path(appdir).resolve()):
                return [appimage, *forwarded]
        except OSError:
            pass
    if is_frozen:
        return [exe, *forwarded]
    return [exe, "-m", "nanit_pip", *forwarded]


def _restart_env(
    environ: Mapping[str, str] | None = None,
    *,
    frozen: bool | None = None,
) -> dict[str, str]:
    env = dict(os.environ if environ is None else environ)
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if is_frozen:
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
        else:
            env.pop("LD_LIBRARY_PATH", None)
    return env


def spawn_restarted_process(
    *,
    demo_mode: bool = False,
    executable: str | None = None,
    frozen: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Launch a detached replacement Nanit PiP process."""
    cmd = build_restart_command(
        demo_mode=demo_mode,
        executable=executable,
        frozen=frozen,
        environ=environ,
    )
    if not cmd or not cmd[0]:
        raise OSError("Cannot determine executable path for restart.")
    env = _restart_env(environ, frozen=frozen)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
        "env": env,
    }
    if os.name == "nt":
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
        detached = getattr(subprocess, "DETACHED_PROCESS", 0)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        kwargs["creationflags"] = detached | new_group
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)


class NanitPipWindow(QWidget):
    def __init__(self, config: AppConfig) -> None:
        super().__init__()
        self._config = config
        self._kwin_available = is_kwin_available()
        self._last_frame_at: float = 0.0
        self._stream_started_at: float = 0.0
        self._reconnect_attempt: int = 0
        self._has_received_frame = False
        self._pre_crop_size: tuple[int, int] | None = None
        self._snapping_aspect = False
        self._last_settled_size: tuple[int, int] = (
            self._config.window_width,
            self._config.window_height,
        )
        self._last_resize_edges: Qt.Edge | None = None
        self._did_initial_aspect_snap = False
        self._awaiting_move_finish = False
        self._pending_position_restore = True
        self._armed_initial_placement = False
        self._quitting = False
        self._restarting = False
        self._player_signals_connected = False
        self._app_signals_connected = False
        self._blur_enabled = False

        self._pos_receiver = KWinPositionReceiver(self)
        self._pos_receiver.position_received.connect(self._on_kwin_position_received)

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(load_app_icon())
        self.setMinimumSize(200, 140)
        self.resize(self._config.window_width, self._config.window_height)
        self.setMouseTracking(True)

        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window
        if not self._kwin_available and self._config.always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        # Layout & VideoCanvas
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._canvas = VideoCanvas(self)
        self._canvas.set_crop(self._config.crop)
        self._canvas.double_clicked.connect(self._toggle_always_on_top)
        self._canvas.context_menu_requested.connect(self._show_context_menu)
        self._canvas.resize_started.connect(self._on_canvas_resize_started)
        self._canvas.move_started.connect(self._on_canvas_move_started)
        self._canvas.window_drag_finished.connect(self._on_canvas_window_drag_finished)
        self._canvas.pointer_activity.connect(self._on_canvas_pointer_activity)
        root.addWidget(self._canvas)

        # Hover HUD overlay (normal mode)
        self._hud = self._build_normal_hud()
        self._hud.hide()

        # Crop HUD overlay (crop mode)
        self._crop_hud = self._build_crop_hud()
        self._crop_hud.hide()

        # HUD auto-hide timer
        self._hud_hide_timer = QTimer(self)
        self._hud_hide_timer.setSingleShot(True)
        self._hud_hide_timer.timeout.connect(self._maybe_hide_hud)

        # Debounced resize persistence & aspect-ratio snap timers
        self._resize_save_timer = QTimer(self)
        self._resize_save_timer.setSingleShot(True)
        self._resize_save_timer.timeout.connect(self._persist_window_size)

        self._aspect_snap_timer = QTimer(self)
        self._aspect_snap_timer.setSingleShot(True)
        self._aspect_snap_timer.timeout.connect(self._snap_window_to_aspect)

        self._pos_query_timer = QTimer(self)
        self._pos_query_timer.setSingleShot(True)
        self._pos_query_timer.timeout.connect(self._capture_window_position)

        # Media player & audio
        self._media_devices = QMediaDevices(self)
        self._media_devices.audioOutputsChanged.connect(self._on_audio_outputs_changed)

        default_audio = QMediaDevices.defaultAudioOutput()
        self._last_default_audio_id = _audio_device_id(default_audio)
        self._audio = QAudioOutput(self)
        if not default_audio.isNull():
            self._audio.setDevice(default_audio)
        self._audio.setMuted(self._config.muted)
        self._audio.setVolume(self._config.volume)

        self._sink = QVideoSink(self)
        self._sink.videoFrameChanged.connect(self._on_video_frame)

        self._player = self._create_player()

        # Reconnect timer & stale-frame watchdog
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.timeout.connect(self._connect_stream)

        self._watchdog_timer = QTimer(self)
        self._watchdog_timer.setInterval(1000)
        self._watchdog_timer.timeout.connect(self._on_watchdog_tick)
        self._watchdog_timer.start()

        # Demo feed timer
        self._demo_timer = QTimer(self)
        self._demo_timer.setInterval(66)  # ~15 fps
        self._demo_timer.timeout.connect(self._on_demo_tick)

        # Live temperature & humidity poller (nanit-web /api/status)
        self._latest_reading: SensorReading | None = None
        self._detected_baby_name = ""
        self._sensor_poller = SensorPoller(self)
        self._sensor_poller.reading_updated.connect(self._on_sensor_reading)

        # Live motion & sound activity poller (nanit-web /api/history/events)
        self._activity_by_source: dict[str, tuple[float | None, float | None]] = {}
        self._seeded_activity_sources: set[str] = set()
        self._activity_poller = ActivityPoller(self)
        self._activity_poller.activity_updated.connect(self._on_local_activity_events)

        # Live asleep/awake timeline poller (Nanit Cloud API)
        self._latest_sleep_status: SleepStatus | None = None
        self._sleep_poller_active = False
        self._sleep_poller = SleepPoller(self)
        self._sleep_poller.status_updated.connect(self._on_sleep_status)
        self._sleep_poller.activity_updated.connect(self._on_cloud_activity_events)
        self._sleep_poller.tokens_updated.connect(self._on_nanit_tokens_updated)
        self._sleep_poller.baby_uid_resolved.connect(self._on_nanit_baby_uid_resolved)
        self._sleep_poller.baby_name_resolved.connect(self._on_nanit_baby_name_resolved)
        self._sleep_poller.camera_uid_resolved.connect(self._on_nanit_camera_uid_resolved)
        self._sleep_poller.babies_lookup_failed.connect(self._on_nanit_babies_lookup_failed)
        self._sleep_poller.auth_expired.connect(self._on_nanit_auth_expired)

        # Live breathing motion monitor (Nanit camera WebSocket, passive read-only)
        self._latest_breathing_status: BreathingStatus | None = None
        self._breathing_monitor = BreathingMonitor(self)
        self._breathing_monitor.status_updated.connect(self._on_breathing_status)
        self._breathing_monitor.auth_refresh_needed.connect(self._on_breathing_auth_refresh_needed)

        self._camera_lookup_retry_timer = QTimer(self)
        self._camera_lookup_retry_timer.setSingleShot(True)
        self._camera_lookup_retry_timer.timeout.connect(self._on_camera_lookup_retry)

        self._last_overlay_tick_wall_ts: float = time.time()
        self._resume_poll_timer = QTimer(self)
        self._resume_poll_timer.setSingleShot(True)
        self._resume_poll_timer.timeout.connect(self._on_resume_poll_timeout)

        self._sleep_tick_timer = QTimer(self)
        self._sleep_tick_timer.setInterval(15_000)
        self._sleep_tick_timer.timeout.connect(self._on_overlay_tick)
        self._sleep_tick_timer.start()

        # System tray icon
        self._tray: QSystemTrayIcon | None = None
        self._setup_tray()
        self._setup_shortcuts()
        self._sync_controls_from_config()

        app = QApplication.instance()
        if isinstance(app, QGuiApplication):
            app.commitDataRequest.connect(self._on_commit_data_request)
            app.aboutToQuit.connect(self._on_app_about_to_quit)
            self._app_signals_connected = True

        # Start playback
        self.start_feed()

    # ------------------------------------------------------------------ UI builders
    def _build_normal_hud(self) -> QFrame:
        bar = QFrame(self)
        bar.setObjectName("HudBar")
        bar.setStyleSheet(HUD_STYLE)
        bar.setMouseTracking(True)

        lay = QHBoxLayout(bar)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(5)

        self._pin_btn = QPushButton("On Top")
        self._pin_btn.setCheckable(True)
        self._pin_btn.setToolTip("Display over other windows (T)")
        self._pin_btn.clicked.connect(self._on_pin_clicked)
        lay.addWidget(self._pin_btn)

        self._crop_btn = QPushButton("Crop")
        self._crop_btn.setToolTip("Select crib crop region (C)")
        self._crop_btn.clicked.connect(self._enter_crop_mode)
        lay.addWidget(self._crop_btn)

        self._mute_btn = QPushButton("Muted")
        self._mute_btn.setCheckable(True)
        self._mute_btn.setToolTip("Mute / Unmute audio (M)")
        self._mute_btn.clicked.connect(self._on_mute_clicked)
        lay.addWidget(self._mute_btn)

        self._vol_slider = QSlider(Qt.Orientation.Horizontal)
        self._vol_slider.setRange(0, 100)
        self._vol_slider.setFixedWidth(56)
        self._vol_slider.setToolTip("Volume")
        self._vol_slider.valueChanged.connect(self._on_volume_changed)
        lay.addWidget(self._vol_slider)

        self._reconnect_btn = QPushButton("↻")
        self._reconnect_btn.setToolTip("Reconnect stream (R)")
        self._reconnect_btn.setFixedWidth(28)
        self._reconnect_btn.clicked.connect(self._manual_reconnect)
        lay.addWidget(self._reconnect_btn)

        self._settings_btn = QPushButton("⚙")
        self._settings_btn.setToolTip("Settings (S)")
        self._settings_btn.setFixedWidth(28)
        self._settings_btn.clicked.connect(self.open_settings)
        lay.addWidget(self._settings_btn)

        self._hide_btn = QPushButton("—")
        self._hide_btn.setToolTip("Hide to system tray")
        self._hide_btn.setFixedWidth(28)
        self._hide_btn.clicked.connect(self._hide_to_tray)
        lay.addWidget(self._hide_btn)

        self._close_btn = QPushButton("✕")
        self._close_btn.setObjectName("CloseBtn")
        self._close_btn.setToolTip("Quit Nanit PiP (Q)")
        self._close_btn.setFixedWidth(28)
        self._close_btn.clicked.connect(self._quit_app)
        lay.addWidget(self._close_btn)

        return bar

    def _build_crop_hud(self) -> QFrame:
        bar = QFrame(self)
        bar.setObjectName("HudBar")
        bar.setStyleSheet(HUD_STYLE)

        lay = QHBoxLayout(bar)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(6)

        apply_btn = QPushButton("Apply Crop")
        apply_btn.setObjectName("PrimaryBtn")
        apply_btn.clicked.connect(self._apply_crop)
        lay.addWidget(apply_btn)

        reset_btn = QPushButton("Full Frame")
        reset_btn.clicked.connect(self._canvas.reset_draft_crop)
        lay.addWidget(reset_btn)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self._cancel_crop_mode)
        lay.addWidget(cancel_btn)

        return bar

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(load_app_icon(), self)
        tray.setToolTip(APP_NAME)
        tray.activated.connect(self._on_tray_activated)

        menu = QMenu()
        self._act_show_hide = QAction("Hide PiP Window", self)
        self._act_show_hide.triggered.connect(self._toggle_visibility)
        menu.addAction(self._act_show_hide)

        menu.addSeparator()

        self._act_on_top = QAction("Display Over Other Windows", self)
        self._act_on_top.setCheckable(True)
        self._act_on_top.triggered.connect(self._set_always_on_top)
        menu.addAction(self._act_on_top)

        self._act_all_desktops = QAction("Show on All Desktops", self)
        self._act_all_desktops.setCheckable(True)
        self._act_all_desktops.triggered.connect(self._set_on_all_desktops)
        menu.addAction(self._act_all_desktops)

        self._act_crop = QAction("Crop to Crib...", self)
        self._act_crop.triggered.connect(self._enter_crop_mode_from_tray)
        menu.addAction(self._act_crop)

        self._act_mute = QAction("Mute Audio", self)
        self._act_mute.setCheckable(True)
        self._act_mute.triggered.connect(self._set_muted)
        menu.addAction(self._act_mute)

        menu.addSeparator()

        act_reconnect = QAction("Reconnect Stream", self)
        act_reconnect.triggered.connect(self._manual_reconnect)
        menu.addAction(act_reconnect)

        act_settings = QAction("Settings...", self)
        act_settings.triggered.connect(self.open_settings)
        menu.addAction(act_settings)

        act_about = QAction(f"About {APP_NAME}...", self)
        act_about.triggered.connect(self.open_about)
        menu.addAction(act_about)

        menu.addSeparator()

        self._act_restart = QAction("Restart", self)
        self._act_restart.triggered.connect(self._restart_app)
        menu.addAction(self._act_restart)

        act_quit = QAction("Quit", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.show()
        self._tray = tray

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("T"), self, self._toggle_always_on_top)
        QShortcut(QKeySequence("C"), self, self._toggle_crop_mode)
        QShortcut(QKeySequence("M"), self, self._toggle_mute)
        QShortcut(QKeySequence("R"), self, self._manual_reconnect)
        QShortcut(QKeySequence("S"), self, self.open_settings)
        QShortcut(QKeySequence("Escape"), self, self._cancel_crop_mode)
        QShortcut(QKeySequence("Q"), self, self._quit_app)

    def _sync_controls_from_config(self) -> None:
        self._pin_btn.setChecked(self._config.always_on_top)
        self._pin_btn.setText("On Top" if self._config.always_on_top else "Normal")

        self._mute_btn.setChecked(self._config.muted)
        self._mute_btn.setText("Muted" if self._config.muted else "Audio")

        self._vol_slider.blockSignals(True)
        self._vol_slider.setValue(round(self._config.volume * 100))
        self._vol_slider.blockSignals(False)

        self._audio.setMuted(self._config.muted)
        self._audio.setVolume(self._config.volume)
        self._apply_surface_opacity(self._config.opacity)

        if self._tray is not None:
            self._act_on_top.setChecked(self._config.always_on_top)
            self._act_all_desktops.setChecked(self._config.on_all_desktops)
            self._act_mute.setChecked(self._config.muted)

    # ------------------------------------------------------------------ KWin Wayland sync
    def setVisible(self, visible: bool) -> None:
        if visible and not self.isVisible():
            pos = self._saved_position()
            if self._kwin_available:
                res = arm_window_placement(
                    resource_class=APP_ID,
                    window_title=APP_NAME,
                    keep_above=self._config.always_on_top,
                    on_all_desktops=self._config.on_all_desktops,
                    skip_taskbar=self._config.skip_taskbar,
                    opacity=1.0,
                    position=pos,
                    fallback_size=(self.width(), self.height()),
                    ttl_ms=2000,
                )
                self._armed_initial_placement = res.ok
            elif pos is not None:
                cx, cy = _clamp_position_to_screens(pos[0], pos[1], self.width(), self.height())
                self.move(cx, cy)
                self._armed_initial_placement = True
        super().setVisible(visible)

    def schedule_kwin_sync(self, *, restore_position: bool = False) -> None:
        """Apply KWin state after Wayland maps the window surface."""
        if restore_position:
            self._pending_position_restore = True
        # If pre-show windowAdded hook was armed, skip post-show position jump;
        # only sync blur and state flags as a lightweight safety net.
        do_pos = restore_position and not self._armed_initial_placement
        QTimer.singleShot(150, lambda: self._apply_kwin_state(restore_position=do_pos))
        QTimer.singleShot(700, lambda: self._apply_kwin_state(restore_position=False))

    def _saved_position(self) -> tuple[int, int] | None:
        if self._config.window_x is not None and self._config.window_y is not None:
            return (self._config.window_x, self._config.window_y)
        return None

    def _apply_surface_opacity(self, opacity: float) -> None:
        alpha = max(0.35, min(1.0, float(opacity)))
        self._canvas.set_opacity(alpha)
        want_blur = (alpha < 0.999) and not self._canvas.is_crop_mode()
        if want_blur or self._blur_enabled:
            applied = set_blur_behind(self.windowHandle(), want_blur)
            self._blur_enabled = want_blur and applied

    def _apply_kwin_state(self, *, restore_position: bool = False) -> None:
        if self._quitting:
            return
        self._apply_surface_opacity(self._config.opacity)
        pos = (
            self._saved_position()
            if (restore_position and self._pending_position_restore)
            else None
        )
        if self._kwin_available:
            apply_window_state(
                resource_class=APP_ID,
                window_title=APP_NAME,
                keep_above=self._config.always_on_top,
                on_all_desktops=self._config.on_all_desktops,
                skip_taskbar=self._config.skip_taskbar,
                opacity=1.0,
                position=pos,
            )
            return

        # Fallback for non-KWin environments (e.g., X11)
        if pos is not None:
            self._pending_position_restore = False
            cx, cy = _clamp_position_to_screens(pos[0], pos[1], self.width(), self.height())
            self.move(cx, cy)
        has_flag = bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        if has_flag != self._config.always_on_top:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._config.always_on_top)
            self.show()

    def _on_canvas_move_started(self) -> None:
        self._pending_position_restore = False
        self._awaiting_move_finish = True
        # Backup timer in case pointer leaves screen after drag
        self._pos_query_timer.start(1500)

    def _on_canvas_pointer_activity(self) -> None:
        if self._awaiting_move_finish:
            self._awaiting_move_finish = False
            self._pos_query_timer.start(150)

    def _capture_window_position(self) -> None:
        if not self.isVisible() or self._canvas.is_crop_mode() or self._canvas.is_window_dragging():
            return
        if self._kwin_available:
            request_window_position(
                resource_class=APP_ID,
                window_title=APP_NAME,
                receiver=self._pos_receiver,
            )
        else:
            self._on_kwin_position_received(self.x(), self.y())

    def _on_kwin_position_received(self, x: int, y: int) -> None:
        if self._config.window_x != x or self._config.window_y != y:
            self._config.window_x = x
            self._config.window_y = y
            self._config.save()

    def _on_pin_clicked(self, checked: bool) -> None:
        self._set_always_on_top(checked)

    def _toggle_always_on_top(self) -> None:
        self._set_always_on_top(not self._config.always_on_top)

    def _set_always_on_top(self, enabled: bool) -> None:
        self._config.always_on_top = bool(enabled)
        self._config.save()
        self._sync_controls_from_config()
        self._apply_kwin_state()

    def _set_on_all_desktops(self, enabled: bool) -> None:
        self._config.on_all_desktops = bool(enabled)
        self._config.save()
        self._sync_controls_from_config()
        self._apply_kwin_state()

    # ------------------------------------------------------------------ Audio controls
    def _on_audio_outputs_changed(self) -> None:
        self._sync_audio_output_device()

    def _sync_audio_output_device(self) -> None:
        """Follow system default audio output changes (e.g., PipeWire/Plasma switches).

        Qt 6's PipeWire backend pins QAudioOutput to the device active at creation time
        (node.dont-reconnect = true), so rebind explicitly whenever the default output
        changes or the currently bound device disappears.
        """
        default_out = QMediaDevices.defaultAudioOutput()
        if default_out.isNull():
            return
        default_id = _audio_device_id(default_out)
        current_id = _audio_device_id(self._audio.device())
        available_ids = {_audio_device_id(d) for d in QMediaDevices.audioOutputs()}

        default_changed = default_id != self._last_default_audio_id
        current_missing = (
            bool(current_id) and bool(available_ids) and current_id not in available_ids
        )
        current_unset = not current_id

        self._last_default_audio_id = default_id
        if (default_changed or current_missing or current_unset) and current_id != default_id:
            self._audio.setDevice(default_out)
            self._audio.setMuted(self._config.muted)
            self._audio.setVolume(self._config.volume)

    def _on_mute_clicked(self, checked: bool) -> None:
        self._set_muted(checked)

    def _toggle_mute(self) -> None:
        self._set_muted(not self._config.muted)

    def _set_muted(self, muted: bool) -> None:
        self._config.muted = bool(muted)
        self._config.save()
        if not self._config.muted:
            self._sync_audio_output_device()
        self._sync_controls_from_config()

    def _on_volume_changed(self, value: int) -> None:
        self._config.volume = max(0.0, min(1.0, value / 100.0))
        if self._config.muted and value > 0:
            self._config.muted = False
            self._sync_audio_output_device()
        self._config.save()
        self._sync_controls_from_config()

    # ------------------------------------------------------------------ Crop mode
    def _toggle_crop_mode(self) -> None:
        if self._canvas.is_crop_mode():
            self._cancel_crop_mode()
        else:
            self._enter_crop_mode()

    def _enter_crop_mode_from_tray(self) -> None:
        if not self.isVisible():
            self._show_from_tray()
        self._enter_crop_mode()

    def _enter_crop_mode(self) -> None:
        if self._canvas.is_crop_mode():
            return
        self._pre_crop_size = (self.width(), self.height())
        # Give comfortable room to draw the crib rectangle if the PiP window is very small
        if self.width() < 560 or self.height() < 340:
            self.resize(max(self.width(), 640), max(self.height(), 390))
        self._canvas.set_crop_mode(True)
        if self._blur_enabled:
            set_blur_behind(self.windowHandle(), False)
            self._blur_enabled = False
        self._hud.hide()
        self._position_huds()
        self._crop_hud.show()
        self._crop_hud.raise_()

    def _apply_crop(self) -> None:
        if not self._canvas.is_crop_mode():
            return
        new_crop = self._canvas.draft_crop().clamped()
        self._config.crop = new_crop
        self._canvas.set_crop(new_crop)
        self._canvas.set_crop_mode(False)
        self._crop_hud.hide()

        # Fit PiP window cleanly to the cropped crib aspect ratio
        target_w = self._pre_crop_size[0] if self._pre_crop_size else self.width()
        aspect = self._displayed_aspect_ratio()
        if aspect is not None:
            w, h = self._fit_size_to_aspect(
                target_w, round(target_w / aspect), aspect, prefer_width=True
            )
            self._apply_snapped_size(w, h)
        elif self._pre_crop_size is not None:
            self._apply_snapped_size(*self._pre_crop_size)

        self._pre_crop_size = None
        self._config.window_width = self.width()
        self._config.window_height = self.height()
        self._config.save()
        self._apply_surface_opacity(self._config.opacity)

    def _cancel_crop_mode(self) -> None:
        if not self._canvas.is_crop_mode():
            return
        self._canvas.set_crop_mode(False)
        self._crop_hud.hide()
        if self._pre_crop_size is not None:
            self.resize(*self._pre_crop_size)
            self._pre_crop_size = None
        self._apply_surface_opacity(self._config.opacity)

    # ------------------------------------------------------------------ Stream playback
    def _create_player(self, *, fast_probe: bool = True) -> QMediaPlayer:
        player = QMediaPlayer(self)
        player.setAudioOutput(self._audio)
        player.setVideoSink(self._sink)
        opts = QPlaybackOptions()
        # Use a small probe size (32 KB vs FFmpeg's 5 MB default) so live RTMP/FLV
        # streams begin decoding on the first keyframe instead of waiting ~5s.
        opts.setProbeSize(32768 if fast_probe else 131072)
        opts.setNetworkTimeout(8000)
        player.setPlaybackOptions(opts)
        player.errorOccurred.connect(self._on_player_error)
        player.mediaStatusChanged.connect(self._on_media_status)
        self._player_signals_connected = True
        return player

    def _reset_player(self, *, fast_probe: bool = True) -> None:
        """Tear down the current QMediaPlayer so reconnecting opens a fresh socket/demuxer.

        Qt6's QMediaPlayer.setSource() is a no-op when given the same URL, which causes
        stop()+play() on live RTMP streams to fail trying to seek to pos 0 instead of
        reconnecting.
        """
        old = self._player
        if self._player_signals_connected:
            self._player_signals_connected = False
            try:
                old.errorOccurred.disconnect(self._on_player_error)
            except RuntimeError:
                pass
            try:
                old.mediaStatusChanged.disconnect(self._on_media_status)
            except RuntimeError:
                pass
        old.stop()
        old.setSource(QUrl())
        old.setVideoSink(None)  # type: ignore[arg-type]
        old.setAudioOutput(None)  # type: ignore[arg-type]
        old.deleteLater()
        self._player = self._create_player(fast_probe=fast_probe)

    def start_feed(self, *, reconnecting: bool = False) -> None:
        self._reconnect_timer.stop()
        self._demo_timer.stop()
        self._reconnect_attempt = 0
        self._has_received_frame = False
        self._last_frame_at = 0.0

        self._detected_baby_name = ""
        self._refresh_baby_name_badge()
        self._restart_sensor_polling()
        self._restart_sleep_polling()
        self._restart_breathing_monitor(allow_metadata_fetch=False)
        self._restart_activity_polling()

        if self._config.demo_mode:
            self._reset_player()
            self._canvas.set_status("", warning=False, live=True)
            self._demo_timer.start()
            self._on_demo_tick()
            return

        if not self._config.stream_url:
            self._reset_player()
            self._canvas.clear_frame()
            self._canvas.set_status(
                "No stream URL configured.\n\n"
                "Hover and click ⚙ Settings (or press S)\n"
                "to enter your Nanit RTMP URL or try Demo Mode.",
                warning=False,
                live=False,
            )
            return

        self._connect_stream(reconnecting=reconnecting)

    def _connect_stream(self, *, reconnecting: bool = False) -> None:
        if self._quitting or self._config.demo_mode or not self._config.stream_url:
            return
        self._sync_audio_output_device()
        # Always recreate the player so FFmpeg opens a brand-new live RTMP connection.
        # On repeated errors, relax probe size slightly in case a stream needs larger headers.
        self._reset_player(fast_probe=(self._reconnect_attempt < 2))
        self._stream_started_at = time.monotonic()
        self._last_frame_at = 0.0
        self._has_received_frame = False
        if reconnecting or self._reconnect_attempt > 0:
            self._canvas.set_status(
                "Reconnecting to Nanit stream...",
                warning=False,
                live=False,
                badge="Reconnecting",
                badge_color=QColor(245, 158, 11),
            )
        else:
            self._canvas.set_status(
                "Connecting to Nanit stream...",
                warning=False,
                live=False,
                badge="Connecting",
                badge_color=QColor(56, 189, 248),
            )
        url = QUrl.fromUserInput(self._config.stream_url)
        self._player.setSource(url)
        self._player.play()

    def _manual_reconnect(self) -> None:
        self._reconnect_attempt = 0
        self.start_feed(reconnecting=True)

    def _schedule_reconnect(self, reason: str) -> None:
        if self._quitting or self._config.demo_mode or not self._config.stream_url:
            return
        if self._reconnect_timer.isActive():
            return
        self._reconnect_attempt += 1
        delay_sec = min(10, 2 * self._reconnect_attempt)
        self._canvas.set_status(
            f"{reason} — reconnecting in {delay_sec}s", warning=True, live=False
        )
        self._reconnect_timer.start(delay_sec * 1000)

    def _on_demo_tick(self) -> None:
        img = render_demo_frame()
        self._last_frame_at = time.monotonic()
        self._has_received_frame = True
        self._canvas.set_frame(img)
        if not self._did_initial_aspect_snap and not self._canvas.is_window_dragging():
            self._did_initial_aspect_snap = True
            if self._config.lock_aspect_ratio:
                self._snap_window_to_aspect(prefer_width=True)

    def _on_video_frame(self, frame: QVideoFrame) -> None:
        if not frame.isValid():
            return
        img = frame.toImage()
        if img.isNull():
            return
        self._last_frame_at = time.monotonic()
        self._has_received_frame = True
        self._reconnect_attempt = 0
        self._canvas.set_frame(img)
        self._canvas.set_status("", warning=False, live=True)
        if not self._did_initial_aspect_snap and not self._canvas.is_window_dragging():
            self._did_initial_aspect_snap = True
            if self._config.lock_aspect_ratio:
                self._snap_window_to_aspect(prefer_width=True)

    def _on_player_error(self, error: QMediaPlayer.Error, msg: str) -> None:
        if error == QMediaPlayer.Error.NoError:
            return
        short = msg.strip() or str(error.name)
        self._schedule_reconnect(f"Stream error ({short[:42]})")

    def _on_media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if status in (
            QMediaPlayer.MediaStatus.EndOfMedia,
            QMediaPlayer.MediaStatus.InvalidMedia,
        ):
            self._schedule_reconnect("Stream ended")

    def _on_watchdog_tick(self) -> None:
        if self._quitting or self._config.demo_mode or not self._config.stream_url:
            return
        if self._reconnect_timer.isActive():
            return

        now = time.monotonic()
        ref = self._last_frame_at if self._last_frame_at > 0 else self._stream_started_at
        if ref <= 0:
            return

        elapsed = now - ref
        if elapsed >= self._config.stale_timeout_sec:
            self._schedule_reconnect("Stream stalled")
        elif self._has_received_frame and self._last_frame_at > 0 and elapsed >= 4.0:
            secs = math.floor(elapsed)
            self._canvas.set_status(f"Feed frozen ({secs}s) — waiting...", warning=True, live=False)

    # ------------------------------------------------------------------ Live sensors
    def _restart_sensor_polling(self) -> None:
        self._sensor_poller.stop()
        self._latest_reading = None
        if not self._config.show_sensors:
            self._canvas.set_sensor_text("")
            return
        if self._config.demo_mode:
            self._latest_reading = SensorReading(temperature_c=20.6, humidity=48.0)
            self._refresh_sensor_badge()
            return
        status_url = derive_status_url(self._config.stream_url, self._config.api_url)
        if not status_url:
            self._canvas.set_sensor_text("")
            return
        self._canvas.set_sensor_text("")
        self._sensor_poller.configure(
            status_url,
            preferred_uid=extract_baby_uid(self._config.stream_url),
        )

    def _on_sensor_reading(self, reading: SensorReading | None) -> None:
        self._latest_reading = reading
        if reading is not None and reading.baby_name:
            self._detected_baby_name = reading.baby_name
            self._refresh_baby_name_badge()
        self._refresh_sensor_badge()

    def _refresh_sensor_badge(self) -> None:
        if not self._config.show_sensors or self._latest_reading is None:
            self._canvas.set_sensor_text("")
            return
        self._canvas.set_sensor_text(
            self._latest_reading.format_badge(self._config.temperature_unit)
        )

    def _set_show_sensors(self, enabled: bool) -> None:
        self._config.show_sensors = bool(enabled)
        self._config.save()
        self._restart_sensor_polling()

    # ------------------------------------------------------------------ Sleep timeline
    def _want_cloud_sleep_poller(self) -> bool:
        return (
            not self._config.demo_mode
            and self._config.has_nanit_cloud_auth()
            and (self._config.show_sleep_status or self._config.show_activity_indicators)
        )

    def _restart_sleep_polling(self) -> None:
        self._resume_poll_timer.stop()
        self._sleep_poller.stop()
        self._sleep_poller_active = False
        self._seeded_activity_sources.discard("cloud")
        self._activity_by_source.pop("cloud", None)
        self._latest_sleep_status = None
        if not self._config.show_sleep_status:
            self._canvas.set_sleep_badge("")
        if self._config.demo_mode:
            if self._config.show_sleep_status:
                self._latest_sleep_status = SleepStatus(
                    state=SLEEP_STATE_ASLEEP,
                    since_ts=time.time() - 42 * 60,
                )
                self._refresh_sleep_badge()
            return
        if not self._want_cloud_sleep_poller():
            self._canvas.set_sleep_badge("")
            self._refresh_activity_badges()
            self._maybe_fetch_cloud_baby_name()
            return
        self._canvas.set_sleep_badge("")
        self._refresh_activity_badges()
        baby_uid = extract_baby_uid(self._config.stream_url) or self._config.nanit_baby_uid
        need_name = (
            self._config.show_baby_name
            and not self._config.baby_name
            and not self._detected_baby_name
        )
        need_camera = self._need_cloud_camera_uid()
        self._sleep_poller_active = True
        self._sleep_poller.configure(
            access_token=self._config.nanit_access_token,
            refresh_token=self._config.nanit_refresh_token,
            baby_uid=baby_uid,
            need_baby_name=need_name,
            need_camera_uid=need_camera,
        )

    def _sync_sleep_poller_state(self) -> bool:
        """Start or stop SleepPoller only when its desired active state changes."""
        if self._config.demo_mode:
            self._restart_sleep_polling()
            return True
        if self._want_cloud_sleep_poller() != self._sleep_poller_active:
            self._restart_sleep_polling()
            return True
        self._refresh_sleep_badge()
        return False

    def _on_sleep_status(self, status: SleepStatus | None) -> None:
        self._latest_sleep_status = status
        self._refresh_sleep_badge()

    def _refresh_sleep_badge(self) -> None:
        if not self._config.show_sleep_status or self._latest_sleep_status is None:
            self._canvas.set_sleep_badge("")
            return
        self._canvas.set_sleep_badge(
            self._latest_sleep_status.format_badge(),
            self._latest_sleep_status.dot_color(),
        )

    def _on_nanit_tokens_updated(self, access_token: str, refresh_token: str) -> None:
        self._config.nanit_access_token = access_token
        self._config.nanit_refresh_token = refresh_token
        self._config.save()
        if self._want_breathing_monitor() and self._config.nanit_camera_uid:
            if self._breathing_monitor.is_active_session():
                self._breathing_monitor.update_access_token(access_token)
            else:
                self._breathing_monitor.configure(
                    camera_uid=self._config.nanit_camera_uid,
                    access_token=access_token,
                )

    def _on_nanit_baby_uid_resolved(self, baby_uid: str) -> None:
        if baby_uid and self._config.nanit_baby_uid != baby_uid:
            self._config.nanit_baby_uid = baby_uid
            self._config.save()
            self._restart_activity_polling()

    def _on_nanit_baby_name_resolved(self, name: str) -> None:
        clean = name.strip()
        if clean and clean != self._detected_baby_name:
            self._detected_baby_name = clean
            self._refresh_baby_name_badge()

    def _on_nanit_camera_uid_resolved(self, camera_uid: str) -> None:
        clean = camera_uid.strip()
        if not clean:
            return
        self._camera_lookup_retry_timer.stop()
        if self._config.nanit_camera_uid != clean:
            self._config.nanit_camera_uid = clean
            self._config.save()
        if (
            self._want_breathing_monitor()
            and self._config.nanit_access_token
            and (
                not self._breathing_monitor.is_active_session()
                or self._breathing_monitor.camera_uid() != clean
            )
        ):
            self._breathing_monitor.configure(
                camera_uid=clean,
                access_token=self._config.nanit_access_token,
            )

    def _on_nanit_babies_lookup_failed(self) -> None:
        if (
            not self._quitting
            and self._need_cloud_camera_uid()
            and not self._camera_lookup_retry_timer.isActive()
        ):
            self._camera_lookup_retry_timer.start(CAMERA_LOOKUP_RETRY_MS)

    def _on_camera_lookup_retry(self) -> None:
        if not self._quitting and self._need_cloud_camera_uid():
            self._maybe_fetch_cloud_baby_name()

    def _need_cloud_camera_uid(self) -> bool:
        return (
            not self._config.demo_mode
            and self._config.show_breathing
            and not self._config.nanit_camera_uid.strip()
            and self._config.has_nanit_cloud_auth()
        )

    def _effective_baby_name(self) -> str:
        if not self._config.show_baby_name:
            return ""
        if self._config.baby_name.strip():
            return self._config.baby_name.strip()
        if self._config.demo_mode:
            return "Baby"
        return self._detected_baby_name

    def _refresh_baby_name_badge(self) -> None:
        self._canvas.set_baby_name(self._effective_baby_name())

    def _maybe_fetch_cloud_baby_name(self) -> None:
        need_name = (
            not self._config.demo_mode
            and self._config.show_baby_name
            and not bool(self._config.baby_name.strip())
            and not bool(self._detected_baby_name)
            and self._config.has_nanit_cloud_auth()
        )
        need_camera = self._need_cloud_camera_uid()
        if not need_name and not need_camera:
            return
        if self._sleep_poller_active:
            if need_camera:
                self._sleep_poller.request_camera_uid()
            if need_name:
                self._sleep_poller.request_baby_name()
        else:
            baby_uid = extract_baby_uid(self._config.stream_url) or self._config.nanit_baby_uid
            self._sleep_poller.fetch_baby_name_once(
                access_token=self._config.nanit_access_token,
                refresh_token=self._config.nanit_refresh_token,
                baby_uid=baby_uid,
                need_camera_uid=need_camera,
            )

    def _set_show_baby_name(self, enabled: bool) -> None:
        self._config.show_baby_name = bool(enabled)
        self._config.save()
        self._maybe_fetch_cloud_baby_name()
        self._refresh_baby_name_badge()

    def _on_nanit_auth_expired(self, _reason: str) -> None:
        self._resume_poll_timer.stop()
        self._camera_lookup_retry_timer.stop()
        self._config.nanit_access_token = ""
        self._config.nanit_refresh_token = ""
        self._config.save()
        self._sleep_poller_active = False
        self._seeded_activity_sources.discard("cloud")
        self._activity_by_source.pop("cloud", None)
        self._latest_sleep_status = None
        self._canvas.set_sleep_badge("")
        self._breathing_monitor.stop()
        self._latest_breathing_status = None
        self._canvas.set_breathing_badge("")
        sensor_name = self._latest_reading.baby_name if self._latest_reading is not None else ""
        self._detected_baby_name = sensor_name
        self._refresh_baby_name_badge()
        self._restart_activity_polling()

    def _set_show_sleep_status(self, enabled: bool) -> None:
        self._config.show_sleep_status = bool(enabled)
        self._config.save()
        self._sync_sleep_poller_state()

    # ------------------------------------------------------------------ Breathing monitor
    def _want_breathing_monitor(self) -> bool:
        return (
            not self._config.demo_mode
            and self._config.has_nanit_cloud_auth()
            and self._config.show_breathing
        )

    def _restart_breathing_monitor(self, *, allow_metadata_fetch: bool = True) -> None:
        self._camera_lookup_retry_timer.stop()
        self._breathing_monitor.stop()
        self._latest_breathing_status = None
        if not self._config.show_breathing:
            self._canvas.set_breathing_badge("")
            return
        if self._config.demo_mode:
            self._latest_breathing_status = BreathingStatus(
                session_state="running",
                breathing="normal",
                breaths_per_minute=28,
                alert_level="green",
                received_mono=time.monotonic(),
                received_wall=time.time(),
            )
            self._refresh_breathing_badge()
            return
        self._canvas.set_breathing_badge("")
        if not self._want_breathing_monitor():
            return
        camera_uid = self._config.nanit_camera_uid.strip()
        if camera_uid:
            if self._config.nanit_access_token:
                self._breathing_monitor.configure(
                    camera_uid=camera_uid,
                    access_token=self._config.nanit_access_token,
                )
            elif self._config.nanit_refresh_token:
                self._sleep_poller.request_token_refresh(
                    refresh_token=self._config.nanit_refresh_token,
                )
        elif allow_metadata_fetch:
            self._maybe_fetch_cloud_baby_name()

    def _on_breathing_status(self, status: BreathingStatus | None) -> None:
        self._latest_breathing_status = status
        self._refresh_breathing_badge()

    def _on_breathing_auth_refresh_needed(self) -> None:
        if not self._want_breathing_monitor():
            return
        self._sleep_poller.request_token_refresh(
            access_token=self._config.nanit_access_token,
            refresh_token=self._config.nanit_refresh_token,
        )

    def _refresh_breathing_badge(self) -> None:
        if not self._config.show_breathing or self._latest_breathing_status is None:
            self._canvas.set_breathing_badge("")
            return
        text = self._latest_breathing_status.format_badge(
            ignore_staleness=self._config.demo_mode,
        )
        if not text:
            self._canvas.set_breathing_badge("")
            return
        self._canvas.set_breathing_badge(
            text,
            self._latest_breathing_status.dot_color(),
            alert=self._latest_breathing_status.is_alert(),
        )

    def _set_show_breathing(self, enabled: bool) -> None:
        self._config.show_breathing = bool(enabled)
        self._config.save()
        self._restart_breathing_monitor()

    # ------------------------------------------------------------------ Motion & sound activity
    def _on_overlay_tick(self) -> None:
        now = time.time()
        elapsed_wall = now - self._last_overlay_tick_wall_ts
        self._last_overlay_tick_wall_ts = now
        self._refresh_sleep_badge()
        self._refresh_breathing_badge()
        self._refresh_activity_badges()
        if (
            (
                self._sleep_poller_active
                or self._breathing_monitor.is_active_session()
                or self._need_cloud_camera_uid()
            )
            and not self._quitting
            and (elapsed_wall < 0.0 or elapsed_wall >= WALL_CLOCK_JUMP_SEC)
        ):
            self._resume_poll_timer.start(RESUME_POLL_DELAY_MS)

    def _on_resume_poll_timeout(self) -> None:
        if self._quitting:
            return
        if self._sleep_poller_active:
            self._sleep_poller.poll_now(retry_babies=self._need_cloud_camera_uid())
        elif self._need_cloud_camera_uid():
            self._maybe_fetch_cloud_baby_name()
        if self._breathing_monitor.is_active_session():
            self._breathing_monitor.reconnect_now()

    def _latest_activity_timestamps(self) -> tuple[float | None, float | None]:
        latest_motion: float | None = None
        latest_sound: float | None = None
        for motion_ts, sound_ts in self._activity_by_source.values():
            if motion_ts is not None and (latest_motion is None or motion_ts > latest_motion):
                latest_motion = motion_ts
            if sound_ts is not None and (latest_sound is None or sound_ts > latest_sound):
                latest_sound = sound_ts
        return (latest_motion, latest_sound)

    def _restart_activity_polling(self) -> None:
        self._activity_poller.stop()
        self._activity_by_source.pop("local", None)
        self._activity_by_source.pop("demo", None)
        self._seeded_activity_sources.discard("local")
        self._seeded_activity_sources.discard("demo")
        self._canvas.clear_activity_pulse()
        if not self._config.show_activity_indicators:
            self._canvas.set_activity_badges("", "")
            return
        if self._config.demo_mode:
            now = time.time()
            self._activity_by_source.pop("cloud", None)
            self._seeded_activity_sources.discard("cloud")
            self._activity_by_source["demo"] = (now - 35.0, now - 135.0)
            self._seeded_activity_sources.update({"local", "cloud", "demo"})
            self._refresh_activity_badges()
            return
        self._refresh_activity_badges()
        status_url = derive_status_url(self._config.stream_url, self._config.api_url)
        baby_uid = extract_baby_uid(self._config.stream_url) or self._config.nanit_baby_uid
        if status_url and baby_uid:
            self._activity_poller.configure(status_url, baby_uid)

    def _on_local_activity_events(
        self,
        motion_ts: float | None,
        sound_ts: float | None,
    ) -> None:
        self._on_activity_events(motion_ts, sound_ts, source="local")

    def _on_cloud_activity_events(
        self,
        motion_ts: float | None,
        sound_ts: float | None,
    ) -> None:
        self._on_activity_events(motion_ts, sound_ts, source="cloud")

    def _on_activity_events(
        self,
        motion_ts: float | None,
        sound_ts: float | None,
        *,
        source: str = "local",
    ) -> None:
        now = time.time()
        was_seeded = source in self._seeded_activity_sources
        self._seeded_activity_sources.add(source)

        valid_motion = motion_ts is not None and (motion_ts - now) <= ACTIVITY_MAX_FUTURE_SKEW_SEC
        valid_sound = sound_ts is not None and (sound_ts - now) <= ACTIVITY_MAX_FUTURE_SKEW_SEC

        prev_motion, prev_sound = self._latest_activity_timestamps()
        src_motion, src_sound = self._activity_by_source.get(source, (None, None))
        if (
            valid_motion
            and motion_ts is not None
            and (src_motion is None or motion_ts > src_motion)
        ):
            src_motion = motion_ts
        if valid_sound and sound_ts is not None and (src_sound is None or sound_ts > src_sound):
            src_sound = sound_ts
        self._activity_by_source[source] = (src_motion, src_sound)

        if was_seeded and self._config.show_activity_indicators:
            sound_is_distinct = (
                valid_sound
                and sound_ts is not None
                and (prev_sound is None or (sound_ts - prev_sound) > ACTIVITY_DEDUPE_SEC)
                and (now - sound_ts) <= ACTIVITY_PULSE_MAX_AGE_SEC
            )
            motion_is_distinct = (
                valid_motion
                and motion_ts is not None
                and (prev_motion is None or (motion_ts - prev_motion) > ACTIVITY_DEDUPE_SEC)
                and (now - motion_ts) <= ACTIVITY_PULSE_MAX_AGE_SEC
            )
            if sound_is_distinct:
                self._canvas.trigger_activity_pulse("sound")
            elif motion_is_distinct:
                self._canvas.trigger_activity_pulse("motion")
        self._refresh_activity_badges()

    def _refresh_activity_badges(self) -> None:
        if not self._config.show_activity_indicators:
            self._canvas.set_activity_badges("", "")
            return
        now = time.time()
        latest_motion, latest_sound = self._latest_activity_timestamps()
        motion_text = ""
        if latest_motion is not None:
            raw_age = now - latest_motion
            if -ACTIVITY_MAX_FUTURE_SKEW_SEC <= raw_age < ACTIVITY_VISIBLE_SEC:
                motion_text = format_activity_age(max(0.0, raw_age))
        sound_text = ""
        if latest_sound is not None:
            raw_age = now - latest_sound
            if -ACTIVITY_MAX_FUTURE_SKEW_SEC <= raw_age < ACTIVITY_VISIBLE_SEC:
                sound_text = format_activity_age(max(0.0, raw_age))
        self._canvas.set_activity_badges(motion_text, sound_text)

    def _set_show_activity_indicators(self, enabled: bool) -> None:
        self._config.show_activity_indicators = bool(enabled)
        self._config.save()
        self._sync_sleep_poller_state()
        self._restart_activity_polling()

    # ------------------------------------------------------------------ Settings & menus
    def open_settings(self) -> None:
        dlg = SettingsDialog(self._config, self)
        dlg.opacity_changed.connect(self._apply_surface_opacity)
        if dlg.exec() == SettingsDialog.DialogCode.Accepted:
            old_url = self._config.stream_url
            old_api_url = self._config.api_url
            old_show_sensors = self._config.show_sensors
            old_show_sleep = self._config.show_sleep_status
            old_show_breathing = self._config.show_breathing
            old_show_activity = self._config.show_activity_indicators
            old_access = self._config.nanit_access_token
            old_refresh = self._config.nanit_refresh_token
            old_baby_uid = self._config.nanit_baby_uid
            old_camera_uid = self._config.nanit_camera_uid
            old_demo = self._config.demo_mode
            dlg.apply_to_config(self._config)
            self._config.save()
            self._canvas.set_crop(self._config.crop)
            self._sync_controls_from_config()
            self._apply_kwin_state()
            if self._config.lock_aspect_ratio:
                self._snap_window_to_aspect(prefer_width=True)
            if self._config.stream_url != old_url or self._config.demo_mode != old_demo:
                if extract_baby_uid(self._config.stream_url) != extract_baby_uid(old_url):
                    self._config.nanit_camera_uid = ""
                    self._config.save()
                self._did_initial_aspect_snap = False
                self.start_feed()
            else:
                if (
                    self._config.api_url != old_api_url
                    or self._config.show_sensors != old_show_sensors
                ):
                    self._restart_sensor_polling()
                else:
                    self._refresh_sensor_badge()
                cloud_auth_changed = (
                    self._config.nanit_access_token != old_access
                    or self._config.nanit_refresh_token != old_refresh
                    or self._config.nanit_baby_uid != old_baby_uid
                    or self._config.nanit_camera_uid != old_camera_uid
                )
                if cloud_auth_changed:
                    sensor_name = (
                        self._latest_reading.baby_name if self._latest_reading is not None else ""
                    )
                    self._detected_baby_name = sensor_name
                restarted_sleep = False
                if cloud_auth_changed:
                    self._restart_sleep_polling()
                    restarted_sleep = True
                elif (
                    self._config.show_sleep_status != old_show_sleep
                    or self._config.show_activity_indicators != old_show_activity
                ):
                    restarted_sleep = self._sync_sleep_poller_state()
                else:
                    self._refresh_sleep_badge()
                if cloud_auth_changed or self._config.show_breathing != old_show_breathing:
                    self._restart_breathing_monitor(allow_metadata_fetch=False)
                else:
                    self._refresh_breathing_badge()
                if (
                    self._config.api_url != old_api_url
                    or self._config.show_activity_indicators != old_show_activity
                    or cloud_auth_changed
                ):
                    self._restart_activity_polling()
                else:
                    self._refresh_activity_badges()
                if not restarted_sleep:
                    self._maybe_fetch_cloud_baby_name()
                self._refresh_baby_name_badge()
        else:
            # Revert live opacity preview if user cancelled
            self._apply_surface_opacity(self._config.opacity)

    def open_about(self) -> None:
        dlg = AboutDialog(self.windowIcon(), self)
        dlg.exec()

    def _build_context_menu(self) -> QMenu:
        menu = QMenu(self)

        act_top = menu.addAction("Display Over Other Windows")
        act_top.setCheckable(True)
        act_top.setChecked(self._config.always_on_top)
        act_top.triggered.connect(self._set_always_on_top)

        act_desk = menu.addAction("Show on All Desktops")
        act_desk.setCheckable(True)
        act_desk.setChecked(self._config.on_all_desktops)
        act_desk.triggered.connect(self._set_on_all_desktops)

        act_aspect = menu.addAction("Lock Aspect Ratio")
        act_aspect.setCheckable(True)
        act_aspect.setChecked(self._config.lock_aspect_ratio)
        act_aspect.triggered.connect(self._set_lock_aspect_ratio)

        act_sensors = menu.addAction("Show Temp and Humidity")
        act_sensors.setCheckable(True)
        act_sensors.setChecked(self._config.show_sensors)
        act_sensors.triggered.connect(self._set_show_sensors)

        act_sleep = menu.addAction("Show Sleep Status")
        act_sleep.setCheckable(True)
        act_sleep.setChecked(self._config.show_sleep_status)
        act_sleep.triggered.connect(self._set_show_sleep_status)

        act_breathing = menu.addAction("Show Breathing Rate")
        act_breathing.setCheckable(True)
        act_breathing.setChecked(self._config.show_breathing)
        act_breathing.triggered.connect(self._set_show_breathing)

        act_activity = menu.addAction("Show Motion & Sound")
        act_activity.setCheckable(True)
        act_activity.setChecked(self._config.show_activity_indicators)
        act_activity.triggered.connect(self._set_show_activity_indicators)

        act_name = menu.addAction("Show Baby Name")
        act_name.setCheckable(True)
        act_name.setChecked(self._config.show_baby_name)
        act_name.triggered.connect(self._set_show_baby_name)

        menu.addSeparator()

        act_crop = menu.addAction("Crop to Crib...")
        act_crop.triggered.connect(self._enter_crop_mode)

        if not self._config.crop.is_full_frame():
            act_reset_crop = menu.addAction("Reset Crop (Full Frame)")
            act_reset_crop.triggered.connect(self._reset_crop_now)

        act_mute = menu.addAction("Mute Audio")
        act_mute.setCheckable(True)
        act_mute.setChecked(self._config.muted)
        act_mute.triggered.connect(self._set_muted)

        menu.addSeparator()

        act_reconnect = menu.addAction("Reconnect Stream")
        act_reconnect.triggered.connect(self._manual_reconnect)

        act_settings = menu.addAction("Settings...")
        act_settings.triggered.connect(self.open_settings)

        act_about = menu.addAction(f"About {APP_NAME}...")
        act_about.triggered.connect(self.open_about)

        menu.addSeparator()

        if self._tray is not None:
            act_hide = menu.addAction("Hide to Tray")
            act_hide.triggered.connect(self._hide_to_tray)

        act_restart = menu.addAction("Restart")
        act_restart.triggered.connect(self._restart_app)

        act_quit = menu.addAction("Quit")
        act_quit.triggered.connect(self._quit_app)

        return menu

    def _show_context_menu(self, global_pos: QPointF) -> None:
        menu = self._build_context_menu()
        try:
            menu.exec(global_pos.toPoint())
        finally:
            menu.deleteLater()

    def _set_lock_aspect_ratio(self, enabled: bool) -> None:
        self._config.lock_aspect_ratio = bool(enabled)
        self._config.save()
        if self._config.lock_aspect_ratio:
            self._snap_window_to_aspect(prefer_width=True)

    def _reset_crop_now(self) -> None:
        self._config.crop = CropRect()
        self._config.save()
        self._canvas.set_crop(self._config.crop)
        if self._config.lock_aspect_ratio:
            self._snap_window_to_aspect(prefer_width=True)

    # ------------------------------------------------------------------ Aspect-ratio locking
    def _displayed_aspect_ratio(self) -> float | None:
        frame_sz = self._canvas.current_frame_size()
        if frame_sz is None:
            return None
        crop = self._canvas.crop()
        cw = frame_sz[0] * crop.w
        ch = frame_sz[1] * crop.h
        if cw <= 0 or ch <= 0:
            return None
        return cw / ch

    def _fit_size_to_aspect(
        self,
        width: int,
        height: int,
        aspect: float,
        *,
        prefer_width: bool,
    ) -> tuple[int, int]:
        min_w = self.minimumWidth()
        min_h = self.minimumHeight()
        max_w, max_h = 2200, 1400

        if prefer_width:
            w = float(width)
            h = w / aspect
        else:
            h = float(height)
            w = h * aspect

        # Enforce minimum bounds while preserving aspect ratio
        if w < min_w:
            w = float(min_w)
            h = w / aspect
        if h < min_h:
            h = float(min_h)
            w = h * aspect

        # Enforce maximum bounds while preserving aspect ratio
        if w > max_w:
            w = float(max_w)
            h = w / aspect
        if h > max_h:
            h = float(max_h)
            w = h * aspect

        return (max(min_w, round(w)), max(min_h, round(h)))

    def _apply_snapped_size(self, width: int, height: int) -> None:
        self._snapping_aspect = True
        try:
            self.resize(width, height)
            self._last_settled_size = (self.width(), self.height())
        finally:
            self._snapping_aspect = False

    def _on_canvas_resize_started(self, edges: Qt.Edge) -> None:
        self._pending_position_restore = False
        self._last_resize_edges = edges
        self._aspect_snap_timer.stop()
        self._resize_save_timer.stop()
        # Left/top edge resizes also change the window's top-left (x, y)
        if edges & (Qt.Edge.LeftEdge | Qt.Edge.TopEdge):
            self._awaiting_move_finish = True
            self._pos_query_timer.start(1500)

    def _snap_window_to_aspect(self, *, prefer_width: bool | None = None) -> None:
        if (
            self._snapping_aspect
            or not self._config.lock_aspect_ratio
            or self._canvas.is_crop_mode()
            or self._canvas.is_window_dragging()
        ):
            return
        aspect = self._displayed_aspect_ratio()
        if aspect is None:
            return

        cur_w, cur_h = self.width(), self.height()
        prev_w, prev_h = self._last_settled_size

        # Already matches aspect ratio within rounding tolerance
        expected_h = round(cur_w / aspect)
        expected_w = round(cur_h * aspect)
        if abs(cur_h - expected_h) <= 2 or abs(cur_w - expected_w) <= 2:
            self._last_settled_size = (cur_w, cur_h)
            self._last_resize_edges = None
            return

        if prefer_width is None:
            edges = self._last_resize_edges
            if edges is not None:
                horiz = bool(edges & (Qt.Edge.LeftEdge | Qt.Edge.RightEdge))
                vert = bool(edges & (Qt.Edge.TopEdge | Qt.Edge.BottomEdge))
                if horiz and not vert:
                    prefer_width = True
                elif vert and not horiz:
                    prefer_width = False

        if prefer_width is None:
            rel_dw = abs(cur_w - prev_w) / max(1, prev_w)
            rel_dh = abs(cur_h - prev_h) / max(1, prev_h)
            prefer_width = rel_dw >= rel_dh

        target_w, target_h = self._fit_size_to_aspect(
            cur_w, cur_h, aspect, prefer_width=prefer_width
        )
        self._last_resize_edges = None
        if (target_w, target_h) != (cur_w, cur_h):
            self._apply_snapped_size(target_w, target_h)
            self._config.window_width = self.width()
            self._config.window_height = self.height()
            self._config.save()
        else:
            self._last_settled_size = (cur_w, cur_h)

    # ------------------------------------------------------------------ Tray & lifecycle
    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._toggle_visibility()

    def _toggle_visibility(self) -> None:
        if self.isVisible():
            self._hide_to_tray()
        else:
            self._show_from_tray()

    def _has_visible_tray(self) -> bool:
        return self._tray is not None and self._tray.isVisible()

    def _hide_to_tray(self) -> None:
        if not self._has_visible_tray():
            self.showMinimized()
            return
        if self._kwin_available and self.isVisible():
            self._capture_window_position()
            QTimer.singleShot(140, self._finish_hide_to_tray)
        else:
            self._finish_hide_to_tray()

    def _finish_hide_to_tray(self) -> None:
        if self._quitting:
            return
        self.hide()
        if self._tray is not None:
            self._act_show_hide.setText("Show PiP Window")

    def _show_from_tray(self) -> None:
        was_visible = self.isVisible()
        self.show()
        self.raise_()
        self.activateWindow()
        if self._tray is not None:
            self._act_show_hide.setText("Hide PiP Window")
        if was_visible:
            self.schedule_kwin_sync(restore_position=True)

    def _stop_runtime_activity(self) -> None:
        self._sensor_poller.stop()
        self._activity_poller.stop()
        self._sleep_poller.stop()
        self._breathing_monitor.stop()
        self._camera_lookup_retry_timer.stop()
        self._resume_poll_timer.stop()
        self._sleep_tick_timer.stop()
        self._watchdog_timer.stop()
        self._reconnect_timer.stop()
        self._hud_hide_timer.stop()
        self._resize_save_timer.stop()
        self._aspect_snap_timer.stop()
        self._pos_query_timer.stop()
        self._demo_timer.stop()
        self._canvas.clear_activity_pulse()
        if self._player_signals_connected:
            self._player_signals_connected = False
            try:
                self._player.errorOccurred.disconnect(self._on_player_error)
            except RuntimeError:
                pass
            try:
                self._player.mediaStatusChanged.disconnect(self._on_media_status)
            except RuntimeError:
                pass
        self._player.stop()

    def _on_commit_data_request(self, _manager: object) -> None:
        self._quitting = True
        self._restarting = False
        self._stop_runtime_activity()

    def _on_app_about_to_quit(self) -> None:
        self._quitting = True
        self._restarting = False
        self._stop_runtime_activity()
        cleanup_pending_scripts()
        if self._tray is not None:
            self._tray.hide()

    def _restart_app(self) -> None:
        if self._quitting:
            return
        self._restarting = True
        self._quit_app()

    def _recover_from_restart_failure(self, exc: OSError) -> None:
        self._quitting = False
        self._restarting = False
        if self._tray is not None:
            self._tray.show()
        self._last_overlay_tick_wall_ts = time.time()
        self._sleep_tick_timer.start()
        self._watchdog_timer.start()
        self.start_feed()
        if not self.isVisible():
            self._show_from_tray()
        print(f"{APP_NAME}: failed to restart: {exc}", file=sys.stderr)
        QMessageBox.warning(self, APP_NAME, f"Could not restart {APP_NAME}:\n{exc}")

    def _quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        if self._resize_save_timer.isActive():
            self._persist_window_size()
        self._stop_runtime_activity()
        if self._kwin_available and self.isVisible() and not self._canvas.is_crop_mode():
            self._capture_window_position()
            QTimer.singleShot(180, self._finalize_quit)
        else:
            self._finalize_quit()

    def _finalize_quit(self) -> None:
        self._quitting = True
        self._stop_runtime_activity()
        cleanup_pending_scripts()
        if self._tray is not None:
            self._tray.hide()
        if self._restarting:
            self._restarting = False
            try:
                spawn_restarted_process(demo_mode=self._config.demo_mode)
            except OSError as exc:
                self._recover_from_restart_failure(exc)
                return
        self.hide()
        app = QApplication.instance()
        if self._app_signals_connected and isinstance(app, QGuiApplication):
            self._app_signals_connected = False
            try:
                app.commitDataRequest.disconnect(self._on_commit_data_request)
            except RuntimeError:
                pass
            try:
                app.aboutToQuit.disconnect(self._on_app_about_to_quit)
            except RuntimeError:
                pass
        if app is not None:
            app.quit()

    # ------------------------------------------------------------------ HUD positioning & events
    def _position_huds(self) -> None:
        for bar in (self._hud, self._crop_hud):
            bar.adjustSize()
            bw = min(bar.sizeHint().width(), self.width() - 16)
            bh = bar.sizeHint().height()
            bx = max(8, (self.width() - bw) // 2)
            by = max(8, self.height() - bh - 10)
            bar.setGeometry(bx, by, bw, bh)

    def _show_hud(self) -> None:
        if self._canvas.is_crop_mode():
            return
        self._hud_hide_timer.stop()
        self._position_huds()
        self._hud.show()
        self._hud.raise_()

    def _maybe_hide_hud(self) -> None:
        if not self.underMouse() and not self._hud.underMouse():
            self._hud.hide()

    def _persist_window_size(self) -> None:
        if not self._canvas.is_crop_mode() and not self._canvas.is_window_dragging():
            self._config.window_width = self.width()
            self._config.window_height = self.height()
            self._config.save()

    def _on_canvas_window_drag_finished(self, mode: str) -> None:
        if self._quitting or self._canvas.is_crop_mode():
            return
        if mode == "resize":
            if self._config.lock_aspect_ratio:
                self._snap_window_to_aspect()
            self._resize_save_timer.start(150)
        if self._awaiting_move_finish or mode == "move":
            self._awaiting_move_finish = False
            self._pos_query_timer.start(150)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_huds()
        if not self._snapping_aspect and not self._canvas.is_window_dragging():
            if self._config.lock_aspect_ratio and not self._canvas.is_crop_mode():
                self._aspect_snap_timer.start(100)
            self._resize_save_timer.start(450)

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self._show_hud()

    def leaveEvent(self, event: QEvent) -> None:
        super().leaveEvent(event)
        self._hud_hide_timer.start(900)
        if self._canvas.is_window_dragging():
            return
        if self._awaiting_move_finish:
            self._awaiting_move_finish = False
            self._pos_query_timer.start(150)
        elif not self._canvas.is_crop_mode():
            # Also catches KWin Alt+Drag moves once cursor leaves the PiP window
            self._pos_query_timer.start(600)

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if (
            not self._kwin_available
            and self.isVisible()
            and not self._canvas.is_crop_mode()
            and not self._canvas.is_window_dragging()
        ):
            self._pos_query_timer.start(350)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._position_huds()
        self._apply_surface_opacity(self._config.opacity)
        self.schedule_kwin_sync(restore_position=True)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._quitting:
            event.accept()
            return
        if self._has_visible_tray():
            event.ignore()
            self._hide_to_tray()
            return
        if self._kwin_available and self.isVisible() and not self._canvas.is_crop_mode():
            event.ignore()
            self._quit_app()
            return
        self._quit_app()
        event.accept()
