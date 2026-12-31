# Nanit PiP

[![CI](https://github.com/MatthewLavine/nanit-pip/actions/workflows/ci.yml/badge.svg)](https://github.com/MatthewLavine/nanit-pip/actions/workflows/ci.yml)

Floating Picture-in-Picture viewer for Nanit baby monitor streams, built with PySide6 and native KDE Plasma 6 (Wayland) integration.

| Floating PiP (Cropped + Blur) | Interactive Crop Mode |
|---|---|
| ![Floating PiP window cropped to crib with hover HUD and frosted blur](docs/screenshots/pip-floating.png) | ![Interactive crop mode showing full nursery frame and cyan crib selection box](docs/screenshots/crop-mode.png) |

<details>
<summary>Settings dialog</summary>

![Nanit PiP Settings dialog](docs/screenshots/settings.png)

</details>

## Features

- **Always on top, all desktops & blur** — Live Wayland toggles and frosted KWin blur when opacity `< 100%`.
- **Crib cropping & aspect lock** — Drag a box around the crib; resizing keeps the cropped aspect ratio.
- **Remembers layout** — Restores size, crop, and window position cleanly without jumping.
- **Fast start & watchdog** — Low-probe RTMP startup, frozen-feed warning, and automatic reconnect.
- **Live room sensors** — Polls `nanit-web` for temperature (°F/°C) and humidity as a corner badge.
- **Asleep / awake timer** — Sign in to Nanit Cloud in Settings to display live `Asleep 42m` / `Awake 23m` duration overlays and a top-center baby name pill from Nanit's API.
- **Live breathing rate** — Passively reads Nanit Breathing Wear (`STING`) updates over Nanit's camera WebSocket when signed in to Nanit Cloud, showing an auto-hiding `32 bpm` pill with green/amber/red status dot while a session is active (read-only convenience display; keep Nanit app alerts enabled).
- **Subtle motion & sound indicators** — Auto-hiding corner recency pill and gentle border pulse for recent Nanit motion/sound events (from `nanit-web` and Nanit Cloud).
- **System tray** — Toggle visibility instantly while keeping the stream warm.

## Setup

### 1. Nanit Docker bridge

Copy `docker/docker-compose.yml` and `docker/.env.example` to your Docker host:

```bash
cp .env.example .env   # set NANIT_HOST_IP to your Docker host's LAN IP
docker compose up -d
```

Sign in with 2FA at `http://<DOCKER_HOST_IP>:8080`, then grab your `baby_uid` from the UI or logs (`docker logs nanit-web | grep baby_uid`). Your stream URL is:

```text
rtmp://<DOCKER_HOST_IP>:1935/local/<baby_uid>
```

### 2. Desktop app

Download a prebuilt binary (Linux AppImage / `.tar.gz`, Windows `.exe`, or macOS `.app`) from [Releases](https://github.com/MatthewLavine/nanit-pip/releases), or install from source.

**From source:** requires Python 3.10+, PySide6, Qt6 Multimedia (with H.264/AAC FFmpeg codecs), and optionally `kf6-kwindowsystem` for KDE blur. On Fedora (with RPM Fusion):

```bash
sudo dnf install python3-pyside6 qt6-qtmultimedia kf6-kwindowsystem ffmpeg
```

Install and run:

```bash
./install.sh
nanit-pip --demo                                        # test with built-in demo feed
nanit-pip --url rtmp://<DOCKER_HOST_IP>:1935/local/<baby_uid>
```

The URL and settings are saved to `~/.config/nanit-pip/config.json` (Nanit Cloud tokens are stored separately in `~/.config/nanit-pip/credentials.json` with `0600` permissions). Run `./install.sh --uninstall` to remove.

## Controls

| Action | Mouse / HUD | Key |
|---|---|---|
| Move / Resize | Drag video / Drag edge or corner | — |
| Always on top | Hover → **On Top** (or double-click) | `T` |
| Crop to crib | Hover → **Crop** | `C` |
| Mute / Unmute | Hover → **Muted / Audio** | `M` |
| Reconnect / Settings | Hover → **↻** / **⚙** (or right-click) | `R` / `S` |
| Hide / Show / Quit | Tray click / Hover → **✕** | `Q` |

## Platform Support

Core playback, cropping, aspect lock, HUD, and tray work anywhere PySide6 runs; KDE KWin features degrade gracefully elsewhere.

| Environment | Always on Top | Saved Position | All Desktops / Skip Taskbar | Frosted Blur |
|---|---|---|---|---|
| **KDE Plasma 6 (Wayland)** | Live toggle (KWin) | Yes, jump-free | Yes | Yes |
| **Linux X11** | Yes (Qt) | Yes (Qt) | — | Compositor |
| **Other Wayland** (GNOME, Hyprland, Sway) | WM rule | WM rule | WM rule | Compositor |
| **Windows / macOS** | Yes (Qt) | Yes (Qt) | — | — |

## Tests

```bash
QT_QPA_PLATFORM=offscreen python3 -m unittest discover -s tests -v
```
