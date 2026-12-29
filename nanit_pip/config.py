"""Persistent JSON configuration for Nanit PiP."""

from __future__ import annotations

import json
import os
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


def _write_private_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON with 0600 permissions from creation on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    tmp_path = path.with_suffix(".tmp")
    if os.name == "posix":
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, payload)
        finally:
            os.close(fd)
    else:
        tmp_path.write_bytes(payload)
    tmp_path.replace(path)


@dataclass
class CropRect:
    """Normalized crop rectangle in [0.0, 1.0] image coordinates."""

    x: float = 0.0
    y: float = 0.0
    w: float = 1.0
    h: float = 1.0

    def clamped(self, min_size: float = 0.05) -> CropRect:
        w = max(min_size, min(1.0, float(self.w)))
        h = max(min_size, min(1.0, float(self.h)))
        x = max(0.0, min(1.0 - w, float(self.x)))
        y = max(0.0, min(1.0 - h, float(self.y)))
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
    show_activity_indicators: bool = True
    show_baby_name: bool = True
    baby_name: str = ""
    nanit_cloud_email: str = ""
    nanit_access_token: str = ""
    nanit_refresh_token: str = ""
    nanit_baby_uid: str = ""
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
                x=float(crop_raw.get("x", 0.0)),
                y=float(crop_raw.get("y", 0.0)),
                w=float(crop_raw.get("w", 1.0)),
                h=float(crop_raw.get("h", 1.0)),
            ).clamped()
        else:
            crop = CropRect()

        raw_x = raw.get("window_x")
        raw_y = raw.get("window_y")
        window_x = int(raw_x) if isinstance(raw_x, (int, float)) else None
        window_y = int(raw_y) if isinstance(raw_y, (int, float)) else None

        raw_unit = str(raw.get("temperature_unit", "F")).upper()
        temperature_unit = "C" if raw_unit == "C" else "F"

        has_legacy_creds = any(field in raw for field in _CREDENTIAL_FIELDS)
        email = str(creds_raw.get("nanit_cloud_email", "") or raw.get("nanit_cloud_email", ""))
        access = str(creds_raw.get("nanit_access_token", "") or raw.get("nanit_access_token", ""))
        refresh = str(
            creds_raw.get("nanit_refresh_token", "") or raw.get("nanit_refresh_token", "")
        )

        cfg = cls(
            stream_url=str(raw.get("stream_url", "")),
            api_url=str(raw.get("api_url", "")),
            show_sensors=bool(raw.get("show_sensors", True)),
            temperature_unit=temperature_unit,
            show_sleep_status=bool(raw.get("show_sleep_status", True)),
            show_activity_indicators=bool(raw.get("show_activity_indicators", True)),
            show_baby_name=bool(raw.get("show_baby_name", True)),
            baby_name=str(raw.get("baby_name", "")).strip(),
            nanit_cloud_email=email,
            nanit_access_token=access,
            nanit_refresh_token=refresh,
            nanit_baby_uid=str(raw.get("nanit_baby_uid", "")),
            crop=crop,
            always_on_top=bool(raw.get("always_on_top", True)),
            on_all_desktops=bool(raw.get("on_all_desktops", True)),
            skip_taskbar=bool(raw.get("skip_taskbar", False)),
            lock_aspect_ratio=bool(raw.get("lock_aspect_ratio", True)),
            muted=bool(raw.get("muted", True)),
            volume=max(0.0, min(1.0, float(raw.get("volume", 0.7)))),
            opacity=max(0.35, min(1.0, float(raw.get("opacity", 1.0)))),
            window_x=window_x,
            window_y=window_y,
            window_width=max(200, min(2560, int(raw.get("window_width", 440)))),
            window_height=max(140, min(1440, int(raw.get("window_height", 280)))),
            demo_mode=bool(raw.get("demo_mode", False)),
            stale_timeout_sec=max(4, min(60, int(raw.get("stale_timeout_sec", 10)))),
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
        tmp_path = cfg_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(cfg_path)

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
