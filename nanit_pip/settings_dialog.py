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
from .sleep import NanitAuthClient


class NanitLoginDialog(QDialog):
    """Modal dialog for signing in to Nanit Cloud (with 2FA support)."""

    def __init__(self, initial_email: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Sign in to Nanit Cloud")
        self.setMinimumWidth(380)

        self.email = initial_email.strip()
        self.access_token = ""
        self.refresh_token = ""
        self._mfa_token = ""

        self._auth_client = NanitAuthClient(self)
        self._auth_client.authenticated.connect(self._on_authenticated)
        self._auth_client.mfa_required.connect(self._on_mfa_required)
        self._auth_client.auth_failed.connect(self._on_auth_failed)

        layout = QVBoxLayout(self)

        intro = QLabel(
            "Sign in with your Nanit account for asleep/awake timelines and live breathing status. "
            "Your password is not saved; only refresh tokens are stored locally."
        )
        intro.setWordWrap(True)
        intro.setStyleSheet("color: #8892a0; font-size: 11px;")
        layout.addWidget(intro)

        form = QFormLayout()
        self.email_edit = QLineEdit(self.email)
        self.email_edit.setPlaceholderText("you@example.com")
        form.addRow("Email:", self.email_edit)

        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Nanit password")
        form.addRow("Password:", self.password_edit)

        self._mfa_label = QLabel("2FA code:")
        self.mfa_edit = QLineEdit()
        self.mfa_edit.setPlaceholderText("Verification code")
        self._mfa_label.hide()
        self.mfa_edit.hide()
        form.addRow(self._mfa_label, self.mfa_edit)

        layout.addLayout(form)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        self.submit_btn = QPushButton("Sign In")
        self.submit_btn.setDefault(True)
        self.submit_btn.clicked.connect(self._on_submit)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.submit_btn)
        layout.addLayout(btn_row)

        self.password_edit.returnPressed.connect(self._on_submit)
        self.mfa_edit.returnPressed.connect(self._on_submit)

    def _set_busy(self, busy: bool, message: str = "", *, is_error: bool = False) -> None:
        in_mfa = bool(self._mfa_token)
        self.email_edit.setEnabled(not busy and not in_mfa)
        self.password_edit.setEnabled(not busy and not in_mfa)
        self.mfa_edit.setEnabled(not busy)
        self.submit_btn.setEnabled(not busy)
        if message:
            color = "#f87171" if is_error else "#38bdf8"
            self.status_label.setStyleSheet(f"color: {color}; font-size: 11px;")
            self.status_label.setText(message)
            self.status_label.show()
        else:
            self.status_label.hide()

    def _on_submit(self) -> None:
        email = self.email_edit.text().strip()
        password = self.password_edit.text()
        if not email or not password:
            self._set_busy(False, "Enter both email and password.", is_error=True)
            return

        if self._mfa_token:
            code = self.mfa_edit.text().strip()
            if not code:
                self._set_busy(False, "Enter the 2FA verification code.", is_error=True)
                return
            self._set_busy(True, "Verifying 2FA code...")
            self._auth_client.verify_mfa(email, password, self._mfa_token, code)
            return

        self._set_busy(True, "Signing in to Nanit...")
        self._auth_client.login(email, password)

    def _on_mfa_required(self, mfa_token: str, hint: str) -> None:
        self._mfa_token = mfa_token
        self._mfa_label.show()
        self.mfa_edit.show()
        self.submit_btn.setText("Verify Code")
        self._set_busy(False, hint or "Enter the 2FA verification code sent by Nanit.")
        self.mfa_edit.setFocus()

    def _clear_password(self) -> None:
        self.password_edit.clear()
        self.mfa_edit.clear()
        self._mfa_token = ""

    def _on_authenticated(self, access_token: str, refresh_token: str) -> None:
        self.email = self.email_edit.text().strip()
        self.access_token = access_token
        self.refresh_token = refresh_token
        self._clear_password()
        self.accept()

    def _on_auth_failed(self, message: str) -> None:
        self._set_busy(False, message, is_error=True)

    def reject(self) -> None:
        self._auth_client.cancel()
        self._clear_password()
        super().reject()

    def closeEvent(self, event) -> None:
        self._auth_client.cancel()
        self._clear_password()
        super().closeEvent(event)


class SettingsDialog(QDialog):
    opacity_changed = Signal(float)

    def __init__(self, config: AppConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Nanit PiP Settings")
        self.setMinimumWidth(460)
        self._reset_crop_requested = False
        self._auth_modified = False
        self._nanit_email = config.nanit_cloud_email
        self._nanit_access_token = config.nanit_access_token
        self._nanit_refresh_token = config.nanit_refresh_token
        self._nanit_baby_uid = config.nanit_baby_uid
        self._nanit_camera_uid = config.nanit_camera_uid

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

        self.show_sleep_cb = QCheckBox("Show asleep / awake duration (Nanit Cloud)")
        self.show_sleep_cb.setChecked(config.show_sleep_status)
        form.addRow("Sleep overlay:", self.show_sleep_cb)

        self.show_breathing_cb = QCheckBox("Show breathing rate when active (Nanit Cloud)")
        self.show_breathing_cb.setChecked(config.show_breathing)
        form.addRow("Breathing:", self.show_breathing_cb)

        self.show_activity_cb = QCheckBox(
            "Show subtle motion & sound indicators (nanit-web / Nanit Cloud)"
        )
        self.show_activity_cb.setChecked(config.show_activity_indicators)
        form.addRow("Activity:", self.show_activity_cb)

        name_row = QHBoxLayout()
        self.show_baby_name_cb = QCheckBox("Show baby name")
        self.show_baby_name_cb.setChecked(config.show_baby_name)
        self.baby_name_edit = QLineEdit(config.baby_name)
        self.baby_name_edit.setPlaceholderText("Auto from Nanit")
        name_row.addWidget(self.show_baby_name_cb)
        name_row.addWidget(self.baby_name_edit)
        form.addRow("Baby name:", name_row)

        cloud_row = QHBoxLayout()
        self.nanit_auth_status_label = QLabel("")
        self.nanit_auth_btn = QPushButton("")
        self.nanit_auth_btn.clicked.connect(self._on_nanit_auth_clicked)
        cloud_row.addWidget(self.nanit_auth_status_label)
        cloud_row.addStretch()
        cloud_row.addWidget(self.nanit_auth_btn)
        form.addRow("Nanit Cloud:", cloud_row)
        self._refresh_nanit_auth_ui()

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

    def _refresh_nanit_auth_ui(self) -> None:
        signed_in = bool(self._nanit_access_token or self._nanit_refresh_token)
        if signed_in:
            if self._nanit_email:
                self.nanit_auth_status_label.setText(f"Signed in ({self._nanit_email})")
            else:
                self.nanit_auth_status_label.setText("Signed in")
            self.nanit_auth_status_label.setStyleSheet("color: #4ade80;")
            self.nanit_auth_btn.setText("Sign Out")
        else:
            self.nanit_auth_status_label.setText("Not signed in")
            self.nanit_auth_status_label.setStyleSheet("color: #8892a0;")
            self.nanit_auth_btn.setText("Sign In...")

    def _on_nanit_auth_clicked(self) -> None:
        if self._nanit_access_token or self._nanit_refresh_token:
            self._nanit_access_token = ""
            self._nanit_refresh_token = ""
            self._nanit_baby_uid = ""
            self._nanit_camera_uid = ""
            self._auth_modified = True
            self._refresh_nanit_auth_ui()
            return
        dlg = NanitLoginDialog(initial_email=self._nanit_email, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._nanit_email = dlg.email
            self._nanit_access_token = dlg.access_token
            self._nanit_refresh_token = dlg.refresh_token
            self._nanit_baby_uid = ""
            self._nanit_camera_uid = ""
            self._auth_modified = True
            self._refresh_nanit_auth_ui()

    def _on_reset_crop(self) -> None:
        self._reset_crop_requested = True
        self.crop_label.setText("Full frame (will apply on Save)")

    def apply_to_config(self, config: AppConfig) -> None:
        config.stream_url = self.url_edit.text().strip()
        config.api_url = self.api_url_edit.text().strip()
        config.show_sensors = self.show_sensors_cb.isChecked()
        config.temperature_unit = "C" if self.unit_combo.currentIndex() == 1 else "F"
        config.show_sleep_status = self.show_sleep_cb.isChecked()
        config.show_breathing = self.show_breathing_cb.isChecked()
        config.show_activity_indicators = self.show_activity_cb.isChecked()
        config.show_baby_name = self.show_baby_name_cb.isChecked()
        config.baby_name = self.baby_name_edit.text().strip()
        if self._auth_modified:
            config.nanit_cloud_email = self._nanit_email
            config.nanit_access_token = self._nanit_access_token
            config.nanit_refresh_token = self._nanit_refresh_token
            config.nanit_baby_uid = self._nanit_baby_uid
            config.nanit_camera_uid = self._nanit_camera_uid
        config.demo_mode = self.demo_cb.isChecked()
        config.always_on_top = self.always_on_top_cb.isChecked()
        config.on_all_desktops = self.all_desktops_cb.isChecked()
        config.skip_taskbar = self.skip_taskbar_cb.isChecked()
        config.lock_aspect_ratio = self.lock_aspect_cb.isChecked()
        config.opacity = self.opacity_slider.value() / 100.0
        config.stale_timeout_sec = self.stale_spin.value()
        if self._reset_crop_requested:
            config.crop = CropRect()
