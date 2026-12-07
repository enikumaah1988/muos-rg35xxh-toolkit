"""Qt の画面操作とモック状態を実機なしで確認する。"""
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

spec = importlib.util.spec_from_file_location("gui", Path(__file__).with_name("device-studio-gui.py"))
gui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gui)


class GuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = gui.StudioWindow(gui.MockDevice())
        self.window.show()
        self.app.processEvents()
        self.addCleanup(self.window.close)

    def test_keyboard_theme_and_restore(self):
        win = self.window
        initial = win.device.screenshot()
        win.save_state()
        win.set_reference()
        QTest.keyClick(win, Qt.Key.Key_Down)
        self.assertEqual(win.device.cursor, 1)
        win.theme.setCurrentText("Sample Light")
        win.compare()
        self.assertNotIn("差分 0 /", win.result.text())
        win.restore_button.click()
        self.assertEqual(win.device.screenshot(), initial)
        win.compare()
        self.assertIn("差分 0 /", win.result.text())
        win.scenario()
        self.assertIn("シナリオ成功", win.log.toPlainText())
        self.assertEqual(win.device.screenshot(), initial)

    def test_capture_series_and_png(self):
        win = self.window
        win.series.click()
        QTest.qWait(2400)
        self.assertFalse(win.timer.isActive())
        self.assertEqual(len(win.frames), 5)
        self.assertTrue(win.series.isEnabled())
        with TemporaryDirectory() as directory:
            png = Path(directory) / "mock.png"
            with patch.object(gui.QFileDialog, "getSaveFileName", return_value=(str(png), "")):
                win.save_png()
            self.assertEqual(png.read_bytes(), win.device.screenshot())


    def test_all_controller_clicks_and_shortcuts(self):
        win = self.window
        win.activateWindow()
        bindings = (
            ("up", Qt.Key.Key_Up), ("down", Qt.Key.Key_Down),
            ("left", Qt.Key.Key_Left), ("right", Qt.Key.Key_Right),
            ("a", Qt.Key.Key_Z), ("b", Qt.Key.Key_X),
            ("x", Qt.Key.Key_A), ("y", Qt.Key.Key_S), ("menu", Qt.Key.Key_Escape),
        )
        with patch.object(win.device, "tap", wraps=win.device.tap) as tap:
            for key, shortcut in bindings:
                with self.subTest(key=key):
                    button = win.findChild(QPushButton, f"controller_{key}")
                    win.scroll.ensureWidgetVisible(button)
                    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                    tap.assert_called_with(key)
                    tap.reset_mock()
                    QTest.keyClick(win, shortcut)
                    tap.assert_called_once_with(key)
                    tap.reset_mock()

    def test_controller_failure_blocks_followup_and_keeps_window_open(self):
        win = self.window
        button = win.findChild(QPushButton, "controller_down")
        with patch.object(win.device, "tap", side_effect=RuntimeError("mock failure")) as tap:
            button.click()
            button.click()
            tap.assert_called_once_with("down")
        self.assertIn("モック操作を停止", win.log.toPlainText())
        self.assertTrue(win.isVisible())
        self.assertIsNotNone(win.operations.state.read()["pending"])

    def test_compact_work_area_keeps_buttons_accessible(self):
        win = self.window
        screen_area = win.screen().availableGeometry()
        win.resize(1120, 780)
        win.fit_to_work_area()
        self.app.processEvents()
        self.assertTrue(screen_area.contains(win.frameGeometry()), win.frameGeometry())
        if self.app.platformName() == "windows":
            print(f"Windows DPR={win.devicePixelRatio():g} "
                  f"available={screen_area.width()}x{screen_area.height()} "
                  f"frame={win.frameGeometry().width()}x{win.frameGeometry().height()}")
        available = QRect(0, 0, 1024, 651)
        win.resize(1120, 780)
        win.fit_to_work_area(available)
        self.app.processEvents()
        self.assertTrue(available.contains(win.frameGeometry()), win.frameGeometry())
        buttons = win.scroll.widget().findChildren(QPushButton)
        self.assertGreaterEqual(len(buttons), 16)
        for button in buttons:
            win.scroll.ensureWidgetVisible(button, 0, 0)
            viewport = win.scroll.viewport()
            self.assertTrue(viewport.rect().contains(button.mapTo(viewport, button.rect().center())),
                            button.text())


if __name__ == "__main__":
    unittest.main()
