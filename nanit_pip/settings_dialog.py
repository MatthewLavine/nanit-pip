"""Settings dialog for Nanit PiP."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .config import AppConfig, CropRect


class SettingsDialog(QDialog):
    opacity_changed = Signal(float)

    def __init__(self, config: AppConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Nanit PiP Settings")
        self.setMinimumWidth(460)
        self._reset_crop_requested = False

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.url_edit = QLineEdit(config.stream_url)
        self.url_edit.setPlaceholderText("rtmp://192.168.1.100:1935/local/<baby_uid>")
        form.addRow("Stream URL:", self.url_edit)

        hint = QLabel(
            "Supports local RTMP (from nanit-web), HLS (.m3u8), RTSP, or a local video file."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #8892a0; font-size: 11px;")
        form.addRow("", hint)

        self.demo_cb = QCheckBox("Use built-in Demo Nursery Feed (for testing crop and PiP)")
        self.demo_cb.setChecked(config.demo_mode)
        form.addRow("", self.demo_cb)

        self.api_url_edit = QLineEdit(config.api_url)
        self.api_url_edit.setPlaceholderText("Auto from stream URL (e.g. http://host:8080)")
        form.addRow("Nanit Web API:", self.api_url_edit)

        sensor_row = QHBoxLayout()
        self.show_sensors_cb = QCheckBox("Show temp and humidity")
        self.show_sensors_cb.setChecked(config.show_sensors)
        self.unit_combo = QComboBox()
        self.unit_combo.addItems(["°F", "°C"])
        self.unit_combo.setCurrentIndex(1 if config.temperature_unit == "C" else 0)
        sensor_row.addWidget(self.show_sensors_cb)
        sensor_row.addStretch()
        sensor_row.addWidget(self.unit_combo)
        form.addRow("Sensors:", sensor_row)

        self.always_on_top_cb = QCheckBox("Display over other windows (KWin Keep Above)")
        self.always_on_top_cb.setChecked(config.always_on_top)
        form.addRow("Window:", self.always_on_top_cb)

        self.all_desktops_cb = QCheckBox("Show on all virtual desktops")
        self.all_desktops_cb.setChecked(config.on_all_desktops)
        form.addRow("", self.all_desktops_cb)

        self.skip_taskbar_cb = QCheckBox("Hide from taskbar (control via system tray)")
        self.skip_taskbar_cb.setChecked(config.skip_taskbar)
        form.addRow("", self.skip_taskbar_cb)

        self.lock_aspect_cb = QCheckBox("Lock window aspect ratio to cropped stream")
        self.lock_aspect_cb.setChecked(config.lock_aspect_ratio)
        form.addRow("", self.lock_aspect_cb)

        # Opacity slider
        opacity_row = QHBoxLayout()
        self.opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.opacity_slider.setRange(40, 100)
        self.opacity_slider.setValue(round(config.opacity * 100))
        self.opacity_label = QLabel(f"{self.opacity_slider.value()}%")
        self.opacity_label.setMinimumWidth(38)
        self.opacity_slider.valueChanged.connect(self._on_opacity_slider_changed)
        opacity_row.addWidget(self.opacity_slider)
        opacity_row.addWidget(self.opacity_label)
        form.addRow("Opacity:", opacity_row)

        # Stale frame watchdog
        self.stale_spin = QSpinBox()
        self.stale_spin.setRange(4, 60)
        self.stale_spin.setSuffix(" sec")
        self.stale_spin.setValue(config.stale_timeout_sec)
        form.addRow("Reconnect if frozen:", self.stale_spin)

        # Crop summary + reset
        crop_row = QHBoxLayout()
        c = config.crop
        self.crop_label = QLabel(
            "Full frame"
            if c.is_full_frame()
            else f"x={c.x:.2f}, y={c.y:.2f}, w={c.w:.2f}, h={c.h:.2f}"
        )
        reset_btn = QPushButton("Reset Crop")
        reset_btn.clicked.connect(self._on_reset_crop)
        crop_row.addWidget(self.crop_label)
        crop_row.addStretch()
        crop_row.addWidget(reset_btn)
        form.addRow("Current crop:", crop_row)

        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_opacity_slider_changed(self, value: int) -> None:
        self.opacity_label.setText(f"{value}%")
        self.opacity_changed.emit(value / 100.0)

    def _on_reset_crop(self) -> None:
        self._reset_crop_requested = True
        self.crop_label.setText("Full frame (will apply on Save)")

    def apply_to_config(self, config: AppConfig) -> None:
        config.stream_url = self.url_edit.text().strip()
        config.api_url = self.api_url_edit.text().strip()
        config.show_sensors = self.show_sensors_cb.isChecked()
        config.temperature_unit = "C" if self.unit_combo.currentIndex() == 1 else "F"
        config.demo_mode = self.demo_cb.isChecked()
        config.always_on_top = self.always_on_top_cb.isChecked()
        config.on_all_desktops = self.all_desktops_cb.isChecked()
        config.skip_taskbar = self.skip_taskbar_cb.isChecked()
        config.lock_aspect_ratio = self.lock_aspect_cb.isChecked()
        config.opacity = self.opacity_slider.value() / 100.0
        config.stale_timeout_sec = self.stale_spin.value()
        if self._reset_crop_requested:
            config.crop = CropRect()
