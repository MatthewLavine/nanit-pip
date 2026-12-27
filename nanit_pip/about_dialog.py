"""About dialog for Nanit PiP."""

from __future__ import annotations

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, REPO_URL, __version__


class AboutDialog(QDialog):
    def __init__(self, icon: QIcon, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"About {APP_NAME}")
        self.setWindowIcon(icon)
        self.setMinimumWidth(360)

        root = QVBoxLayout(self)
        root.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(14)

        icon_label = QLabel()
        icon_label.setPixmap(icon.pixmap(56, 56))
        icon_label.setAlignment(Qt.AlignmentFlag.AlignTop)
        header.addWidget(icon_label)

        info = QVBoxLayout()
        info.setSpacing(4)

        title = QLabel(f"<b>{APP_NAME}</b> &nbsp;v{__version__}")
        title.setStyleSheet("font-size: 15px;")
        info.addWidget(title)

        desc = QLabel(
            "Floating Picture-in-Picture viewer for Nanit baby monitor streams "
            "with interactive crib cropping and KDE Plasma 6 Wayland integration."
        )
        desc.setWordWrap(True)
        info.addWidget(desc)

        self.links_label = QLabel(
            f'<a href="{REPO_URL}">GitHub Repository</a> &nbsp;·&nbsp; '
            f'<a href="{REPO_URL}/releases">Releases</a>'
        )
        self.links_label.setOpenExternalLinks(True)
        self.links_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        info.addWidget(self.links_label)

        license_label = QLabel("Licensed under the MIT License")
        license_label.setStyleSheet("color: #8892a0; font-size: 11px;")
        info.addWidget(license_label)

        header.addLayout(info, 1)
        root.addLayout(header)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        open_btn = QPushButton("Open GitHub")
        open_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(REPO_URL)))
        buttons.addButton(open_btn, QDialogButtonBox.ButtonRole.ActionRole)
        buttons.rejected.connect(self.accept)
        root.addWidget(buttons)
