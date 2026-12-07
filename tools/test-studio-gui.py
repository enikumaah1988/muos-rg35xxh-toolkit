"""Qt の画面操作とモック状態を実機なしで確認する。"""
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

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


if __name__ == "__main__":
    unittest.main()
