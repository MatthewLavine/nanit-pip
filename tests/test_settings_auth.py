"""Tests for SettingsDialog Nanit Cloud auth preservation during background updates."""

from __future__ import annotations

import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_FFMPEG_DISABLE_ENCODER_PROBE", "1")

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication, QDialog

from nanit_pip.config import AppConfig
from nanit_pip.settings_dialog import SettingsDialog


class SettingsAuthPreservationTests(unittest.TestCase):
    _app: QCoreApplication

    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_apply_to_config_preserves_tokens_rotated_while_dialog_open(self) -> None:
        cfg = AppConfig(
            nanit_cloud_email="parent@example.com",
            nanit_access_token="access_v1",
            nanit_refresh_token="refresh_v1",
            nanit_baby_uid="",
            opacity=1.0,
        )
        dlg = SettingsDialog(cfg)
        self.addCleanup(dlg.close)

        # Simulate background SleepPoller token rotation & baby UID resolution while dialog is open
        cfg.nanit_access_token = "access_v2"
        cfg.nanit_refresh_token = "refresh_v2"
        cfg.nanit_baby_uid = "baby_resolved"

        # User edits an unrelated setting and clicks OK
        dlg.opacity_slider.setValue(80)
        dlg.baby_name_edit.setText("Milo")
        dlg.apply_to_config(cfg)

        self.assertAlmostEqual(cfg.opacity, 0.80, places=2)
        self.assertEqual(cfg.baby_name, "Milo")
        self.assertEqual(cfg.nanit_access_token, "access_v2")
        self.assertEqual(cfg.nanit_refresh_token, "refresh_v2")
        self.assertEqual(cfg.nanit_baby_uid, "baby_resolved")

    def test_apply_to_config_preserves_background_auth_expiration(self) -> None:
        cfg = AppConfig(
            nanit_cloud_email="parent@example.com",
            nanit_access_token="access_v1",
            nanit_refresh_token="refresh_v1",
            nanit_baby_uid="baby_1",
        )
        dlg = SettingsDialog(cfg)
        self.addCleanup(dlg.close)

        # Background auth expiration clears tokens while dialog is open
        cfg.nanit_access_token = ""
        cfg.nanit_refresh_token = ""

        dlg.show_sensors_cb.setChecked(False)
        dlg.apply_to_config(cfg)

        self.assertFalse(cfg.show_sensors)
        self.assertEqual(cfg.nanit_access_token, "")
        self.assertEqual(cfg.nanit_refresh_token, "")

    def test_explicit_sign_out_and_sign_in_still_update_config(self) -> None:
        cfg = AppConfig(
            nanit_cloud_email="parent@example.com",
            nanit_access_token="access_v1",
            nanit_refresh_token="refresh_v1",
            nanit_baby_uid="baby_1",
        )
        dlg = SettingsDialog(cfg)
        self.addCleanup(dlg.close)

        # Explicit Sign Out clears tokens and baby_uid
        dlg._on_nanit_auth_clicked()
        dlg.apply_to_config(cfg)
        self.assertEqual(cfg.nanit_access_token, "")
        self.assertEqual(cfg.nanit_refresh_token, "")
        self.assertEqual(cfg.nanit_baby_uid, "")

        # Explicit Sign In applies newly authenticated credentials
        fake_login = mock.MagicMock()
        fake_login.email = "new@example.com"
        fake_login.access_token = "access_new"
        fake_login.refresh_token = "refresh_new"
        fake_login.exec.return_value = QDialog.DialogCode.Accepted

        with mock.patch("nanit_pip.settings_dialog.NanitLoginDialog", return_value=fake_login):
            dlg._on_nanit_auth_clicked()

        dlg.apply_to_config(cfg)
        self.assertEqual(cfg.nanit_cloud_email, "new@example.com")
        self.assertEqual(cfg.nanit_access_token, "access_new")
        self.assertEqual(cfg.nanit_refresh_token, "refresh_new")
        self.assertEqual(cfg.nanit_baby_uid, "")


if __name__ == "__main__":
    unittest.main()
