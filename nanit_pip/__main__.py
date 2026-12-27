"""CLI entry point for Nanit PiP."""

from __future__ import annotations

import argparse
import os
import signal
import sys

# Skip probing video/audio encoders in QtMultimedia (we only decode) for faster startup
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtWidgets import QApplication

from . import APP_ID, APP_NAME, __version__
from .app import NanitPipWindow, load_app_icon
from .config import AppConfig


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="nanit-pip",
        description="Floating Picture-in-Picture Nanit monitor for KDE Plasma 6 Wayland.",
    )
    parser.add_argument(
        "--url",
        help="Stream URL (rtmp://, rtsp://, http://...m3u8, or local file). Saved to config.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Launch with the built-in animated Demo Nursery Feed (great for testing crop & PiP).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = AppConfig.load()

    if args.url:
        config.stream_url = args.url.strip()
        config.demo_mode = False
        config.save()
    elif args.demo:
        config.demo_mode = True

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName(APP_ID)
    app.setWindowIcon(load_app_icon())
    app.setQuitOnLastWindowClosed(False)

    # Allow Ctrl+C in terminal to quit cleanly
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    window = NanitPipWindow(config)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
