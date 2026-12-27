# Nanit PiP for KDE Plasma 6 (Wayland)

[![CI](https://github.com/MatthewLavine/nanit-pip/actions/workflows/ci.yml/badge.svg)](https://github.com/MatthewLavine/nanit-pip/actions/workflows/ci.yml)

A lightweight, floating Picture-in-Picture baby monitor viewer tailored for **KDE Plasma 6 on Wayland**, paired with a Docker bridge that restreams your Nanit camera locally over LAN.

## Screenshots

| Floating PiP (Cropped to Crib + Native Blur) | Interactive Crib Crop Mode |
|---|---|
| ![Floating PiP window cropped to crib with hover HUD and frosted blur](docs/screenshots/pip-floating.png) | ![Interactive crop mode showing full nursery frame and cyan crib selection box](docs/screenshots/crop-mode.png) |

<details>
<summary>Settings dialog</summary>

![Nanit PiP Settings dialog](docs/screenshots/settings.png)

</details>

## Features
- **Display over other windows (live toggle)** — Uses KDE KWin 6's D-Bus scripting API (`org.kde.KWin /Scripting`) to toggle `keepAbove`, `onAllDesktops`, and `skipTaskbar` natively on Wayland without flicker.
- **Native KDE Blur behind translucent windows** — Uses a true translucent Wayland ARGB surface (`WA_TranslucentBackground`) and registers KWin's native `org_kde_kwin_blur_manager` (`KWindowEffects::enableBlurBehind`) whenever opacity is `< 100%`, with live preview in Settings.
- **Interactive Crib Cropping** — Click **Crop** (`C`), drag a rectangle directly over the crib, and click **Apply Crop**. Saves normalized coordinates so crops remain aligned across resolution changes.
- **Aspect-Ratio Locked Resizing** — Automatically maintains the exact aspect ratio of your full or cropped stream while resizing from any edge or corner (can be toggled in Settings or the right-click menu).
- **Remembers Window Position (Jump-Free)** — Saves and restores global coordinates via KWin 6 D-Bus using a pre-show `workspace.windowAdded` hook so the window opens directly at its saved position (clamped to connected screens) without visibly jumping.
- **Fast RTMP Startup & Frozen-Feed Watchdog** — Uses a 32 KB FFmpeg probe size (`QPlaybackOptions`) for quick time-to-first-frame, alerts you if frames freeze for >4s, and automatically reconnects if the stream drops.
- **Native Wayland Drag & Resize + System Tray** — Frameless window with `startSystemMove()` / `startSystemResize()`, hover-reveal HUD, and a Plasma System Tray icon for instant show/hide while keeping the stream warm.
- **Zero extra Python packages** — Uses your distro's system `PySide6` (`QtMultimedia` with FFmpeg backend), `QtDBus`, and `KF6WindowSystem`.

---

## Platform & Desktop Support

The core application (streaming, crib cropping, aspect-locked resizing, hover HUD, audio controls, frozen-feed watchdog, and system tray) uses standard Qt 6 / PySide6 and runs anywhere PySide6 is available. KDE Plasma / KWin-specific integrations in `nanit_pip/kwin.py` are detected at runtime and degrade gracefully elsewhere:

| Environment | Always on Top | Saved Position | All Desktops / Skip Taskbar | Frosted Blur |
|---|---|---|---|---|
| **KDE Plasma 6 (Wayland)** | Live toggle (KWin D-Bus) | Yes, jump-free (KWin D-Bus) | Yes (KWin D-Bus) | Yes (`KF6WindowSystem`) |
| **Linux X11** (XFCE, Cinnamon, i3, etc.) | Yes (Qt fallback) | Yes (Qt `move()` fallback) | Not wired | Compositor-dependent (e.g. Picom) |
| **Other Wayland DEs** (GNOME, Hyprland, Sway) | Via WM rule / `Alt+Space` | Via WM rule | Via WM rule | Via compositor rule |
| **Windows / macOS** | Yes (Qt fallback) | Yes (Qt `move()` fallback) | Not wired | No (translucency only) |

---

## Requirements (Desktop)

* **KDE Plasma 6** (Wayland recommended; basic X11 fallback supported)
* **Python 3.10+**, **PySide6** (`QtMultimedia`, `QtDBus`), **Qt6 Multimedia (FFmpeg backend)** with H.264/AAC decoding, and **KF6WindowSystem** (optional, for native blur)

On **Fedora** (with RPM Fusion enabled for H.264/AAC):
```bash
sudo dnf install python3-pyside6 qt6-qtmultimedia kf6-kwindowsystem ffmpeg
```

---

## Step 1: Run the Nanit Bridge on Your Docker Host

Copy `docker/docker-compose.yml` and `docker/.env.example` to your Docker host:

```bash
cp .env.example .env
# Edit .env and set NANIT_HOST_IP to your Docker host's LAN IP (not 127.0.0.1!)
docker compose up -d
```

1. Open `http://<DOCKER_HOST_IP>:8080` in your browser and sign in with your Nanit account (the web UI handles 2FA).
2. Find your `baby_uid` from the web UI — or directly from the container logs (even if the web dashboard briefly reports "no babies", check the logs for `baby_uid=...`):
   ```bash
   docker logs nanit-web | grep baby_uid
   ```
3. Your local RTMP stream URL will be:
   ```text
   rtmp://<DOCKER_HOST_IP>:1935/local/<baby_uid>
   ```

---

## Step 2: Install & Run Nanit PiP

```bash
./install.sh
```

Test cropping, opacity/blur, aspect-locked resizing, and **On Top** immediately using the built-in animated nursery demo:
```bash
nanit-pip --demo
```

Connect directly to your Docker stream (saved automatically to `~/.config/nanit-pip/config.json`):
```bash
nanit-pip --url rtmp://<DOCKER_HOST_IP>:1935/local/<baby_uid>
```

After that, launch **Nanit PiP** from your KDE application launcher or run `nanit-pip` with no arguments.

To uninstall:
```bash
./install.sh --uninstall
```

---

## Controls & Shortcuts
| Action | Mouse / HUD | Shortcut |
|---|---|---|
| Move floating window | Drag anywhere on video | — |
| Resize floating window | Drag any edge or corner | — |
| Toggle **Display over other windows** | Hover → **On Top** (or double-click video) | `T` |
| **Crop to crib** | Hover → **Crop** | `C` |
| Mute / Unmute audio | Hover → **Muted / Audio** | `M` |
| Reconnect stream | Hover → **↻** | `R` |
| Settings (URL, opacity, aspect lock, desktops) | Hover → **⚙** (or right-click menu) | `S` |
| Hide / Show window (keeps stream warm) | System tray icon click | — |
| Quit | Hover → **✕** or tray menu | `Q` |

---

## Running Tests

```bash
QT_QPA_PLATFORM=offscreen python3 -m unittest discover -s tests -v
```
