#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"

refresh_caches() {
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "${APP_DIR}" >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t "${HOME}/.local/share/icons/hicolor" >/dev/null 2>&1 || true
    fi
}

if [[ "${1:-}" == "--uninstall" ]]; then
    rm -f "${BIN_DIR}/nanit-pip" \
          "${APP_DIR}/io.github.nanit_pip.desktop" \
          "${ICON_DIR}/io.github.nanit_pip.svg"
    refresh_caches
    echo "Uninstalled Nanit PiP (config kept in ~/.config/nanit-pip/config.json)."
    exit 0
fi

mkdir -p "${BIN_DIR}" "${APP_DIR}" "${ICON_DIR}"

cat > "${BIN_DIR}/nanit-pip" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="${REPO_DIR}\${PYTHONPATH:+:\${PYTHONPATH}}"
exec python3 -m nanit_pip "\$@"
EOF
chmod +x "${BIN_DIR}/nanit-pip"

cp "${REPO_DIR}/assets/io.github.nanit_pip.svg" "${ICON_DIR}/io.github.nanit_pip.svg"

cat > "${APP_DIR}/io.github.nanit_pip.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Nanit PiP
GenericName=Baby Monitor Viewer
Comment=Floating Picture-in-Picture viewer for Nanit baby monitor streams
Exec=${BIN_DIR}/nanit-pip
Icon=io.github.nanit_pip
Terminal=false
Categories=AudioVideo;Video;Utility;
StartupWMClass=io.github.nanit_pip
EOF

refresh_caches

echo "Installed Nanit PiP!"
echo "  Launcher: ${BIN_DIR}/nanit-pip"
echo "  Desktop:  ${APP_DIR}/io.github.nanit_pip.desktop"
echo ""
echo "Try it right away with the built-in crib demo:"
echo "  nanit-pip --demo"
