"""Persistent JSON configuration for Nanit PiP."""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "nanit-pip" / "config.json"


def credentials_path_for(config_path: Path | None = None) -> Path:
    cfg_path = config_path or default_config_path()
    return cfg_path.with_name("credentials.json")


_CREDENTIAL_FIELDS = frozenset({"nanit_cloud_email", "nanit_access_token", "nanit_refresh_token"})
_INT32_MIN = -(1 << 31)
_INT32_MAX = (1 << 31) - 1


def _safe_str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _safe_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _safe_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return parsed if math.isfinite(parsed) else default


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    parsed = _safe_float(value, float("nan"))
    return int(parsed) if math.isfinite(parsed) else default


def _safe_optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if _INT32_MIN <= value <= _INT32_MAX else None
    if isinstance(value, float) and math.isfinite(value):
        parsed = int(value)
        return parsed if _INT32_MIN <= parsed <= _INT32_MAX else None
    return None


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _write_atomic_json(path: Path, data: dict[str, Any], *, private: bool = False) -> None:
    """Atomically write JSON via a unique temp file in the target directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            if os.name == "posix" and private:
                os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(payload)
        tmp_path.replace(path)
    except BaseException:
        _unlink_quietly(tmp_path)
        raise


def _write_private_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON with 0600 permissions from creation on POSIX."""
    _write_atomic_json(path, data, private=True)


@dataclass
class CropRect:
    """Normalized crop rectangle in [0.0, 1.0] image coordinates."""

    x: float = 0.0
    y: float = 0.0
    w: float = 1.0
    h: float = 1.0

    def clamped(self, min_size: float = 0.05) -> CropRect:
        ms = max(0.01, min(1.0, _safe_float(min_size, 0.05)))
        w = max(ms, min(1.0, _safe_float(self.w, 1.0)))
        h = max(ms, min(1.0, _safe_float(self.h, 1.0)))
        x = max(0.0, min(1.0 - w, _safe_float(self.x, 0.0)))
        y = max(0.0, min(1.0 - h, _safe_float(self.y, 0.0)))
        return CropRect(x=round(x, 5), y=round(y, 5), w=round(w, 5), h=round(h, 5))

    def is_full_frame(self) -> bool:
        return self.x <= 0.001 and self.y <= 0.001 and self.w >= 0.999 and self.h >= 0.999


@dataclass
class AppConfig:
    stream_url: str = ""
    api_url: str = ""
    show_sensors: bool = True
    temperature_unit: str = "F"
    show_sleep_status: bool = True
    show_breathing: bool = True
    show_activity_indicators: bool = True
    show_baby_name: bool = True
    baby_name: str = ""
    nanit_cloud_email: str = ""
    nanit_access_token: str = ""
    nanit_refresh_token: str = ""
    nanit_baby_uid: str = ""
    nanit_camera_uid: str = ""
    crop: CropRect = field(default_factory=CropRect)
    always_on_top: bool = True
    on_all_desktops: bool = True
    skip_taskbar: bool = False
    lock_aspect_ratio: bool = True
    muted: bool = True
    volume: float = 0.7
    opacity: float = 1.0
    window_x: int | None = None
    window_y: int | None = None
    window_width: int = 440
    window_height: int = 280
    demo_mode: bool = False
    stale_timeout_sec: int = 10

    @classmethod
    def load(cls, path: Path | None = None) -> AppConfig:
        cfg_path = path or default_config_path()
        creds_path = credentials_path_for(cfg_path)

        raw: dict[str, Any] = {}
        if cfg_path.exists():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except (OSError, json.JSONDecodeError):
                raw = {}

        creds_raw: dict[str, Any] = {}
        if creds_path.exists():
            try:
                loaded_creds = json.loads(creds_path.read_text(encoding="utf-8"))
                if isinstance(loaded_creds, dict):
                    creds_raw = loaded_creds
            except (OSError, json.JSONDecodeError):
                creds_raw = {}

        if not raw and not creds_raw:
            return cls()

        crop_raw = raw.get("crop")
        if isinstance(crop_raw, dict):
            crop = CropRect(
                x=_safe_float(crop_raw.get("x"), 0.0),
                y=_safe_float(crop_raw.get("y"), 0.0),
                w=_safe_float(crop_raw.get("w"), 1.0),
                h=_safe_float(crop_raw.get("h"), 1.0),
            ).clamped()
        else:
            crop = CropRect()

        window_x = _safe_optional_int(raw.get("window_x"))
        window_y = _safe_optional_int(raw.get("window_y"))

        raw_unit = _safe_str(raw.get("temperature_unit"), "F").upper()
        temperature_unit = "C" if raw_unit == "C" else "F"

        has_legacy_creds = any(field in raw for field in _CREDENTIAL_FIELDS)
        email = _safe_str(creds_raw.get("nanit_cloud_email")) or _safe_str(
            raw.get("nanit_cloud_email")
        )
        access = _safe_str(creds_raw.get("nanit_access_token")) or _safe_str(
            raw.get("nanit_access_token")
        )
        refresh = _safe_str(creds_raw.get("nanit_refresh_token")) or _safe_str(
            raw.get("nanit_refresh_token")
        )

        cfg = cls(
            stream_url=_safe_str(raw.get("stream_url")),
            api_url=_safe_str(raw.get("api_url")),
            show_sensors=_safe_bool(raw.get("show_sensors"), True),
            temperature_unit=temperature_unit,
            show_sleep_status=_safe_bool(raw.get("show_sleep_status"), True),
            show_breathing=_safe_bool(raw.get("show_breathing"), True),
            show_activity_indicators=_safe_bool(raw.get("show_activity_indicators"), True),
            show_baby_name=_safe_bool(raw.get("show_baby_name"), True),
            baby_name=_safe_str(raw.get("baby_name")).strip(),
            nanit_cloud_email=email,
            nanit_access_token=access,
            nanit_refresh_token=refresh,
            nanit_baby_uid=_safe_str(raw.get("nanit_baby_uid")),
            nanit_camera_uid=_safe_str(raw.get("nanit_camera_uid")),
            crop=crop,
            always_on_top=_safe_bool(raw.get("always_on_top"), True),
            on_all_desktops=_safe_bool(raw.get("on_all_desktops"), True),
            skip_taskbar=_safe_bool(raw.get("skip_taskbar"), False),
            lock_aspect_ratio=_safe_bool(raw.get("lock_aspect_ratio"), True),
            muted=_safe_bool(raw.get("muted"), True),
            volume=max(0.0, min(1.0, _safe_float(raw.get("volume"), 0.7))),
            opacity=max(0.35, min(1.0, _safe_float(raw.get("opacity"), 1.0))),
            window_x=window_x,
            window_y=window_y,
            window_width=max(200, min(2560, _safe_int(raw.get("window_width"), 440))),
            window_height=max(140, min(1440, _safe_int(raw.get("window_height"), 280))),
            demo_mode=_safe_bool(raw.get("demo_mode"), False),
            stale_timeout_sec=max(4, min(60, _safe_int(raw.get("stale_timeout_sec"), 10))),
        )
        # Migrate any legacy tokens out of config.json into credentials.json.
        if has_legacy_creds:
            try:
                cfg.save(cfg_path)
            except OSError:
                pass
        return cfg

    def has_nanit_cloud_auth(self) -> bool:
        return bool(self.nanit_access_token or self.nanit_refresh_token)

    def save(self, path: Path | None = None) -> None:
        cfg_path = path or default_config_path()
        creds_path = credentials_path_for(cfg_path)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        self.crop = self.crop.clamped()

        all_data = asdict(self)
        cfg_data = {k: v for k, v in all_data.items() if k not in _CREDENTIAL_FIELDS}
        _write_atomic_json(cfg_path, cfg_data)

        if self.has_nanit_cloud_auth():
            creds_data = {
                "nanit_cloud_email": self.nanit_cloud_email,
                "nanit_access_token": self.nanit_access_token,
                "nanit_refresh_token": self.nanit_refresh_token,
            }
            _write_private_json(creds_path, creds_data)
        else:
            try:
                creds_path.unlink(missing_ok=True)
            except OSError:
                pass
