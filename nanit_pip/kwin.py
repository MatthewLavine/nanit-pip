"""KDE Plasma 6 Wayland window controls via KWin D-Bus scripting.

On Wayland, clients cannot set Always-on-Top (keepAbove), On-All-Desktops, or
Skip-Taskbar directly through Qt window flags. KWin 6 exposes a D-Bus scripting
API (`org.kde.KWin /Scripting`) that lets us toggle these properties live on our
own window with zero flicker.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import ClassInfo, QObject, QTimer, Signal, Slot
from PySide6.QtGui import QGuiApplication, QRegion, QWindow

shiboken6: Any
try:
    import shiboken6 as _shiboken6

    shiboken6 = _shiboken6
except ImportError:
    shiboken6 = None

QDBusConnection: Any
QDBusInterface: Any
QDBusMessage: Any
try:
    from PySide6.QtDBus import QDBusConnection as _QDBusConnection
    from PySide6.QtDBus import QDBusInterface as _QDBusInterface
    from PySide6.QtDBus import QDBusMessage as _QDBusMessage

    QDBusConnection = _QDBusConnection
    QDBusInterface = _QDBusInterface
    QDBusMessage = _QDBusMessage
except ImportError:
    QDBusConnection = None
    QDBusInterface = None
    QDBusMessage = None

HAS_QT_DBUS = QDBusConnection is not None

DBUS_POS_PATH = "/NanitPip/Position"
DBUS_POS_INTERFACE = "io.github.nanit_pip.Position"


_INT32_MIN = -(1 << 31)
_INT32_MAX = (1 << 31) - 1


@ClassInfo({"D-Bus Interface": DBUS_POS_INTERFACE})  # type: ignore[call-arg, operator]
class KWinPositionReceiver(QObject):
    """Receives window (x, y) coordinates pushed back from KWin via callDBus."""

    position_received = Signal(int, int)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._registered = False
        if QDBusConnection is None:
            return
        bus = QDBusConnection.sessionBus()
        if bus.isConnected():
            self._registered = bus.registerObject(
                DBUS_POS_PATH,
                self,
                QDBusConnection.RegisterOption.ExportAllSlots,
            )

    @property
    def service_name(self) -> str:
        if QDBusConnection is None or not self._registered:
            return ""
        bus = QDBusConnection.sessionBus()
        return bus.baseService() if bus.isConnected() else ""

    @Slot(str)
    def reportPosition(self, coords: str) -> None:
        parts = coords.split(",")
        if len(parts) != 2:
            return
        try:
            fx = float(parts[0].strip())
            fy = float(parts[1].strip())
        except ValueError:
            return
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return
        x = round(fx)
        y = round(fy)
        if not (_INT32_MIN <= x <= _INT32_MAX and _INT32_MIN <= y <= _INT32_MAX):
            return
        self.position_received.emit(x, y)


_BLUR_FN = None
_BLUR_LOADED = False
_PENDING_CLEANUPS: dict[str, tuple[str, QTimer]] = {}
_SYSTEM_LIB_PREFIXES = ("/usr/lib/", "/usr/lib64/", "/lib/", "/lib64/")


def _is_safe_for_system_kf6_blur() -> bool:
    """Only call system libKF6WindowSystem when running against system Qt6 on Linux."""
    if sys.platform != "linux" or getattr(sys, "frozen", False):
        return False
    app = QGuiApplication.instance()
    if isinstance(app, QGuiApplication) and app.platformName() not in ("wayland", "xcb"):
        return False
    try:
        import PySide6

        pyside_file = getattr(PySide6, "__file__", None)
        if not pyside_file:
            return False
        if (Path(pyside_file).resolve().parent / "Qt" / "lib").is_dir():
            return False
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return False
    try:
        maps_text = Path("/proc/self/maps").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    found_qt_gui = False
    for line in maps_text.splitlines():
        if "libQt6Gui.so" not in line:
            continue
        parts = line.split(maxsplit=5)
        if len(parts) < 6:
            continue
        lib_path = parts[5].strip()
        if (
            not lib_path.startswith(_SYSTEM_LIB_PREFIXES)
            or "site-packages" in lib_path
            or "dist-packages" in lib_path
        ):
            return False
        found_qt_gui = True
    return found_qt_gui


def _load_blur_fn():
    global _BLUR_FN, _BLUR_LOADED
    if _BLUR_LOADED:
        return _BLUR_FN
    _BLUR_LOADED = True
    if not _is_safe_for_system_kf6_blur():
        _BLUR_FN = None
        return None
    try:
        lib = ctypes.CDLL("libKF6WindowSystem.so.6")
        fn = lib._ZN14KWindowEffects16enableBlurBehindEP7QWindowbRK7QRegion
        fn.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_void_p]
        fn.restype = None
        _BLUR_FN = fn
    except (OSError, AttributeError):
        _BLUR_FN = None
    return _BLUR_FN


def set_blur_behind(window: QWindow | None, enabled: bool) -> bool:
    """Enable or disable KDE KWin native blur behind a translucent QWindow."""
    if window is None or shiboken6 is None:
        return False
    fn = _load_blur_fn()
    if fn is None:
        return False
    try:
        region = QRegion()
        win_ptr = shiboken6.getCppPointer(window)[0]
        reg_ptr = shiboken6.getCppPointer(region)[0]
        fn(win_ptr, bool(enabled), reg_ptr)
        return True
    except (OSError, RuntimeError, TypeError, ValueError, IndexError):
        return False


@dataclass
class KWinResult:
    ok: bool
    message: str = ""


def _build_kwin_js(
    *,
    resource_class: str,
    window_title: str,
    keep_above: bool | None = None,
    on_all_desktops: bool | None = None,
    skip_taskbar: bool | None = None,
    opacity: float | None = None,
    position: tuple[int, int] | None = None,
    report_to_service: str | None = None,
) -> str:
    cls_js = json.dumps(resource_class.lower())
    title_js = json.dumps(window_title)

    assignments: list[str] = []
    if keep_above is not None:
        assignments.append(f"w.keepAbove = {'true' if keep_above else 'false'};")
    if on_all_desktops is not None:
        assignments.append(f"w.onAllDesktops = {'true' if on_all_desktops else 'false'};")
    if skip_taskbar is not None:
        assignments.append(f"w.skipTaskbar = {'true' if skip_taskbar else 'false'};")
    if opacity is not None:
        clamped = max(0.2, min(1.0, float(opacity)))
        assignments.append(f"w.opacity = {clamped:.3f};")
    if position is not None:
        px, py = int(position[0]), int(position[1])
        assignments.append(
            f"""const geo = Object.assign({{}}, w.frameGeometry);
            const vs = workspace.virtualScreenGeometry;
            let nx = {px};
            let ny = {py};
            if (vs && vs.width > 0 && vs.height > 0) {{
                nx = Math.max(vs.x, Math.min(vs.x + vs.width - geo.width, nx));
                ny = Math.max(vs.y, Math.min(vs.y + vs.height - geo.height, ny));
            }}
            geo.x = nx;
            geo.y = ny;
            w.frameGeometry = geo;"""
        )
    if report_to_service:
        svc_js = json.dumps(report_to_service)
        path_js = json.dumps(DBUS_POS_PATH)
        iface_js = json.dumps(DBUS_POS_INTERFACE)
        assignments.append(
            f"""callDBus({svc_js}, {path_js}, {iface_js}, "reportPosition",
                String(Math.round(w.frameGeometry.x)) + "," + String(Math.round(w.frameGeometry.y)));"""
        )

    body = "\n            ".join(assignments)
    return f"""(function() {{
    const targetClass = {cls_js};
    const targetTitle = {title_js};
    const windows = workspace.windowList();
    for (let i = 0; i < windows.length; i++) {{
        const w = windows[i];
        const rc = String(w.resourceClass || "").toLowerCase();
        const cap = String(w.caption || "");
        const isMain = cap === targetTitle && !w.dialog;
        if (isMain && (rc === targetClass || rc === "" || rc.indexOf("python") === 0)) {{
            {body}
        }}
    }}
}})();
"""


def is_kwin_available() -> bool:
    if QDBusConnection is None or QDBusInterface is None:
        return False
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return False
    iface = QDBusInterface(
        "org.kde.KWin",
        "/Scripting",
        "org.kde.kwin.Scripting",
        bus,
    )
    return iface.isValid()


def _cleanup_script(plugin_name: str) -> None:
    entry = _PENDING_CLEANUPS.pop(plugin_name, None)
    if entry is None:
        return
    tmp_path, timer = entry
    try:
        timer.stop()
        timer.deleteLater()
    except RuntimeError:
        pass
    try:
        if QDBusConnection is not None and QDBusInterface is not None:
            bus = QDBusConnection.sessionBus()
            if bus.isConnected():
                iface = QDBusInterface(
                    "org.kde.KWin",
                    "/Scripting",
                    "org.kde.kwin.Scripting",
                    bus,
                )
                if iface.isValid():
                    iface.call("unloadScript", plugin_name)
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def cleanup_pending_scripts() -> None:
    """Synchronously unload any deferred KWin scripts and remove their temp JS files."""
    for name in list(_PENDING_CLEANUPS):
        _cleanup_script(name)


def _run_kwin_js(js_code: str, *, defer_unload_ms: int = 0) -> KWinResult:
    if QDBusConnection is None or QDBusInterface is None or QDBusMessage is None:
        return KWinResult(False, "QtDBus is unavailable on this platform")
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return KWinResult(False, "Session D-Bus is not connected")

    scripting = QDBusInterface(
        "org.kde.KWin",
        "/Scripting",
        "org.kde.kwin.Scripting",
        bus,
    )
    if not scripting.isValid():
        return KWinResult(False, "KWin /Scripting D-Bus interface unavailable")

    plugin_name = f"nanit_pip_{uuid.uuid4().hex[:10]}"
    fd, tmp_path = tempfile.mkstemp(prefix="nanit_pip_kwin_", suffix=".js")
    cleanup_deferred = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(js_code)

        reply = scripting.call("loadScript", tmp_path, plugin_name)
        if reply.type() == QDBusMessage.MessageType.ErrorMessage:
            return KWinResult(False, f"loadScript failed: {reply.errorMessage()}")

        args = reply.arguments()
        if not args:
            return KWinResult(False, "loadScript returned no script ID")

        script_id = int(args[0])
        if script_id < 0:
            return KWinResult(False, f"loadScript returned invalid ID {script_id}")

        script_obj = QDBusInterface(
            "org.kde.KWin",
            f"/Scripting/Script{script_id}",
            "org.kde.kwin.Script",
            bus,
        )
        if script_obj.isValid():
            run_reply = script_obj.call("run")
            if run_reply.type() == QDBusMessage.MessageType.ErrorMessage:
                scripting.call("unloadScript", plugin_name)
                return KWinResult(False, f"Script.run failed: {run_reply.errorMessage()}")
        else:
            # Fallback for KWin builds where Scripting.start runs queued scripts
            scripting.call("start")

        if defer_unload_ms > 0:
            timer = QTimer()
            timer.setSingleShot(True)
            timer.setInterval(defer_unload_ms)
            timer.timeout.connect(lambda name=plugin_name: _cleanup_script(name))
            _PENDING_CLEANUPS[plugin_name] = (tmp_path, timer)
            timer.start()
            cleanup_deferred = True
        else:
            scripting.call("unloadScript", plugin_name)

        return KWinResult(True, "Applied via KWin D-Bus")
    finally:
        if not cleanup_deferred:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def apply_window_state(
    *,
    resource_class: str,
    window_title: str,
    keep_above: bool | None = None,
    on_all_desktops: bool | None = None,
    skip_taskbar: bool | None = None,
    opacity: float | None = None,
    position: tuple[int, int] | None = None,
) -> KWinResult:
    """Apply KWin 6 window properties to the matching window via D-Bus."""
    js_code = _build_kwin_js(
        resource_class=resource_class,
        window_title=window_title,
        keep_above=keep_above,
        on_all_desktops=on_all_desktops,
        skip_taskbar=skip_taskbar,
        opacity=opacity,
        position=position,
    )
    return _run_kwin_js(js_code)


def _build_arm_placement_js(
    *,
    resource_class: str,
    window_title: str,
    keep_above: bool | None = None,
    on_all_desktops: bool | None = None,
    skip_taskbar: bool | None = None,
    opacity: float | None = None,
    position: tuple[int, int] | None = None,
    fallback_size: tuple[int, int] | None = None,
) -> str:
    cls_js = json.dumps(resource_class.lower())
    title_js = json.dumps(window_title)

    assignments: list[str] = []
    if keep_above is not None:
        assignments.append(f"w.keepAbove = {'true' if keep_above else 'false'};")
    if on_all_desktops is not None:
        assignments.append(f"w.onAllDesktops = {'true' if on_all_desktops else 'false'};")
    if skip_taskbar is not None:
        assignments.append(f"w.skipTaskbar = {'true' if skip_taskbar else 'false'};")
    if opacity is not None:
        clamped = max(0.2, min(1.0, float(opacity)))
        assignments.append(f"w.opacity = {clamped:.3f};")
    if position is not None:
        px, py = int(position[0]), int(position[1])
        fw = int(fallback_size[0]) if fallback_size else 440
        fh = int(fallback_size[1]) if fallback_size else 280
        assignments.append(
            f"""const geo = Object.assign({{}}, w.frameGeometry);
            const vs = workspace.virtualScreenGeometry;
            const gw = geo.width > 0 ? geo.width : {fw};
            const gh = geo.height > 0 ? geo.height : {fh};
            let nx = {px};
            let ny = {py};
            if (vs && vs.width > 0 && vs.height > 0) {{
                nx = Math.max(vs.x, Math.min(vs.x + vs.width - gw, nx));
                ny = Math.max(vs.y, Math.min(vs.y + vs.height - gh, ny));
            }}
            geo.x = nx;
            geo.y = ny;
            geo.width = gw;
            geo.height = gh;
            w.frameGeometry = geo;"""
        )

    body = "\n            ".join(assignments)
    return f"""(function() {{
    const targetClass = {cls_js};
    const targetTitle = {title_js};
    let applied = false;

    function matches(w) {{
        if (!w || w.dialog) return false;
        const rc = String(w.resourceClass || "").toLowerCase();
        const cap = String(w.caption || "");
        if (cap === targetTitle && (rc === targetClass || rc === "" || rc.indexOf("python") === 0)) {{
            return true;
        }}
        return rc === targetClass && cap === "";
    }}

    function tryApply(w) {{
        if (applied || !matches(w)) return;
        applied = true;
        {body}
    }}

    // Catch window right as KWin maps it (before first frame is composited)
    workspace.windowAdded.connect(function(w) {{
        tryApply(w);
        if (!applied && w && !w.dialog) {{
            w.captionChanged.connect(function() {{
                tryApply(w);
            }});
        }}
    }});
}})();
"""


def arm_window_placement(
    *,
    resource_class: str,
    window_title: str,
    keep_above: bool | None = None,
    on_all_desktops: bool | None = None,
    skip_taskbar: bool | None = None,
    opacity: float | None = None,
    position: tuple[int, int] | None = None,
    fallback_size: tuple[int, int] | None = None,
    ttl_ms: int = 2000,
) -> KWinResult:
    """Arm a one-shot KWin windowAdded hook BEFORE mapping the window so it opens directly at pos."""
    js_code = _build_arm_placement_js(
        resource_class=resource_class,
        window_title=window_title,
        keep_above=keep_above,
        on_all_desktops=on_all_desktops,
        skip_taskbar=skip_taskbar,
        opacity=opacity,
        position=position,
        fallback_size=fallback_size,
    )
    return _run_kwin_js(js_code, defer_unload_ms=ttl_ms)


def request_window_position(
    *,
    resource_class: str,
    window_title: str,
    receiver: KWinPositionReceiver,
) -> KWinResult:
    """Ask KWin 6 to report the window's current global (x, y) via callDBus."""
    service = receiver.service_name
    if not service:
        return KWinResult(False, "Position D-Bus receiver is not registered")
    js_code = _build_kwin_js(
        resource_class=resource_class,
        window_title=window_title,
        report_to_service=service,
    )
    return _run_kwin_js(js_code, defer_unload_ms=250)
