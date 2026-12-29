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
        if not cfg_path.exists():
            return cls()
        try:
            raw: dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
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

        return cls(
            stream_url=str(raw.get("stream_url", "")),
            api_url=str(raw.get("api_url", "")),
            show_sensors=bool(raw.get("show_sensors", True)),
            temperature_unit=temperature_unit,
            show_sleep_status=bool(raw.get("show_sleep_status", True)),
            nanit_cloud_email=str(raw.get("nanit_cloud_email", "")),
            nanit_access_token=str(raw.get("nanit_access_token", "")),
            nanit_refresh_token=str(raw.get("nanit_refresh_token", "")),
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

    def has_nanit_cloud_auth(self) -> bool:
        return bool(self.nanit_access_token or self.nanit_refresh_token)

    def save(self, path: Path | None = None) -> None:
        cfg_path = path or default_config_path()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        self.crop = self.crop.clamped()
        data = asdict(self)
        tmp_path = cfg_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        if os.name == "posix":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        tmp_path.replace(cfg_path)
