"""Qt の画面操作とモック状態を実機なしで確認する。"""
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, Qt, QTimer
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
        self.wait_for(lambda: self.window.frame is not None and self.window.pending is None)

    def wait_for(self, predicate, seconds=5):
        until = time.monotonic() + seconds
        while not predicate() and time.monotonic() < until:
            QTest.qWait(15)
        self.assertTrue(predicate())

    def wait_idle(self):
        self.wait_for(lambda: self.window.pending is None)

    def test_keyboard_and_comparison(self):
        win = self.window
        win.set_reference()
        QTest.keyClick(win, Qt.Key.Key_Down)
        self.wait_idle()
        self.assertEqual(win.device.cursor, 1)
        win.compare()
        self.assertNotIn("差分 0 /", win.result.text())
        QTest.keyClick(win, Qt.Key.Key_Up)
        self.wait_idle()
        win.compare()
        self.assertIn("差分 0 /", win.result.text())

    def test_clipboard_keeps_original_pixels(self):
        win = self.window
        win.copy_button.click()
        clipboard_image = self.app.clipboard().image()
        if self.app.platformName() == "windows" and clipboard_image.isNull():
            self.assertIn("コピーできませんでした", win.result.text())
            self.skipTest("実行セッションではWindows共有クリップボードを利用できません")
        self.assertEqual((clipboard_image.width(), clipboard_image.height()), (640, 480))
        with gui.decode_screen(win.frame) as frame:
            self.assertEqual(clipboard_image.pixelColor(80, 30).getRgb()[:3], frame.getpixel((80, 30)))

    def test_picker_at_scaled_size(self):
        win = self.window
        win.resize(990, 650)
        self.app.processEvents()
        win.picker_button.click()
        rect = win.display_rect
        self.assertAlmostEqual(rect.width() / rect.height(), 4 / 3, places=2)
        point = QPoint(rect.x() + rect.width() // 8, rect.y() + rect.height() // 16)
        x = (point.x() - rect.x()) * 640 // rect.width()
        y = (point.y() - rect.y()) * 480 // rect.height()
        with gui.decode_screen(win.frame) as frame:
            red, green, blue = frame.getpixel((x, y))
        QTest.mouseClick(win.canvas, Qt.MouseButton.LeftButton, pos=point)
        self.assertIn(f"X: {x}  Y: {y}", win.rgb_result.text())
        self.assertIn(f"#{red:02X}{green:02X}{blue:02X}", win.rgb_result.text())
        last = win.rgb_result.text()
        win.pick_colour(QPoint(rect.left() - 1, rect.top()))
        self.assertEqual(win.rgb_result.text(), last)

    def test_capture_series_and_png(self):
        win = self.window
        win.series.click()
        self.wait_idle()
        self.assertFalse(win.timer.isActive())
        self.assertEqual(len(win.frames), 5)
        self.assertTrue(win.series.isEnabled())
        with TemporaryDirectory() as directory:
            png = Path(directory) / "mock.png"
            with patch.object(gui.QFileDialog, "getSaveFileName", return_value=(str(png), "")):
                win.save_png()
                self.wait_idle()
            self.assertEqual(png.read_bytes(), win.device.screenshot())


    def test_all_controller_clicks_and_shortcuts(self):
        win = self.window
        win.activateWindow()
        bindings = (
            ("up", Qt.Key.Key_Up), ("down", Qt.Key.Key_Down),
            ("left", Qt.Key.Key_Left), ("right", Qt.Key.Key_Right),
            ("a", Qt.Key.Key_Z), ("b", Qt.Key.Key_X),
            ("x", Qt.Key.Key_A), ("y", Qt.Key.Key_S), ("menu", Qt.Key.Key_Escape),
            ("l1", Qt.Key.Key_F1), ("l2", Qt.Key.Key_F2), ("r1", Qt.Key.Key_F3),
            ("r2", Qt.Key.Key_F4), ("select", Qt.Key.Key_F5), ("start", Qt.Key.Key_F6),
        )
        with patch.object(win.device, "tap", wraps=win.device.tap) as tap:
            for key, shortcut in bindings:
                with self.subTest(key=key):
                    button = win.findChild(QPushButton, f"controller_{key}")
                    win.scroll.ensureWidgetVisible(button)
                    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                    self.wait_idle()
                    tap.assert_called_with(key)
                    tap.reset_mock()
                    QTest.keyClick(win, shortcut)
                    self.wait_idle()
                    tap.assert_called_once_with(key)
                    tap.reset_mock()

    def test_controller_failure_blocks_followup_and_keeps_window_open(self):
        win = self.window
        button = win.findChild(QPushButton, "controller_down")
        with patch.object(win.device, "tap", side_effect=RuntimeError("mock failure")) as tap:
            button.click()
            button.click()
            self.wait_idle()
            tap.assert_called_once_with("down")
        self.assertIn("操作に失敗", win.log.toPlainText())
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
        buttons = [button for button in buttons if button.isVisible()]
        self.assertEqual(len(buttons), 16)
        for button in buttons:
            win.scroll.ensureWidgetVisible(button, 0, 0)
            viewport = win.scroll.viewport()
            self.assertTrue(viewport.rect().contains(button.mapTo(viewport, button.rect().center())),
                            button.text())


    def test_live_frames_do_not_toggle_controls(self):
        win = self.window
        button = win.findChild(QPushButton, "controller_down")
        with patch.object(win, "update_controls", wraps=win.update_controls) as update:
            win.live_frame()
            self.assertTrue(button.isEnabled())
            self.wait_idle()
            self.assertTrue(button.isEnabled())
            update.assert_not_called()

    def test_busy_live_read_drops_input_and_keeps_qt_responsive(self):
        win = self.window
        entered, release = Event(), Event()
        original = win.device.screenshot
        qt_thread = get_ident()
        worker_threads = []
        qt_ticks = []

        def slow_capture():
            worker_threads.append(get_ident())
            entered.set()
            release.wait(2)
            return original()

        with patch.object(win.device, "screenshot", side_effect=slow_capture), patch.object(
            win.device, "tap", wraps=win.device.tap
        ) as tap:
            try:
                win.live_frame()
                self.wait_for(entered.is_set)
                QTimer.singleShot(0, lambda: qt_ticks.append(get_ident()))
                win.tap("down")
                win.live_frame()
                self.wait_for(lambda: bool(qt_ticks))
                tap.assert_not_called()
                self.assertEqual(qt_ticks, [qt_thread])
                self.assertEqual(len(worker_threads), 1)
                self.assertNotEqual(worker_threads[0], qt_thread)
            finally:
                release.set()
                self.wait_idle()
            tap.assert_not_called()

    def test_close_waits_for_cancelled_input_and_preserves_unknown_state(self):
        win = self.window
        entered, release = Event(), Event()
        applied = win.device.tap

        def slow_tap(key):
            applied(key)
            entered.set()
            release.wait(2)

        with patch.object(win.device, "tap", side_effect=slow_tap) as tap:
            try:
                win.tap("down")
                self.wait_for(entered.is_set)
                win.close()
                self.assertTrue(win.isVisible())
                self.assertTrue(win.service.cancelled.is_set())
                win.tap("a")
                tap.assert_called_once_with("down")
            finally:
                release.set()
                self.wait_idle()
            self.assertFalse(win.isVisible())
            self.assertEqual(win.operations.state.read()["pending"]["status"], "state_unknown")
            tap.assert_called_once_with("down")

    def test_disconnected_device_has_no_sample_value_or_mutation(self):
        from studio_service import Input
        disconnected = gui.StudioWindow(None)
        self.addCleanup(disconnected.close)
        disconnected.show()
        self.app.processEvents()
        self.assertFalse(disconnected.copy_button.isEnabled())
        self.assertEqual(disconnected.device_info.toPlainText(), "")
        self.assertTrue(all(not button.isEnabled() for button in disconnected.mutation_widgets))
        self.assertIn("未接続", disconnected.safety_label.text())
        self.assertEqual(disconnected.service.execute(Input(("a",), "0" * 64)).code, "disconnected")


    def test_gui_hold_and_combination_send_once(self):
        win = self.window
        with patch.object(win.device, "press", wraps=win.device.press) as press:
            win.combination.setChecked(True)
            win.hold.setValue(30)
            win.tap("a")
            press.assert_not_called()
            win.send_keys.click()
            self.wait_idle()
            press.assert_called_once_with(("a",), 30)
            win.hold.setValue(1000)
            for key in ("a", "b", "x", "y"):
                win.tap(key)
            win.send_keys.click()
            self.wait_idle()
            self.assertEqual(press.call_args.args, (("a", "b", "x"), 1000))
            win.tap("y")
            win.stop()
            win.send_keys.click()
            self.assertEqual(press.call_count, 2)
            self.assertEqual(win.selected_keys, [])

    def test_mock_disconnect_reconnect_keeps_mode(self):
        win = self.window
        win.connection_button.click()
        self.wait_idle()
        self.assertFalse(win.service.connected)
        self.assertIsNone(win.frame)
        self.assertFalse(win.copy_button.isEnabled())
        win.stop()
        self.assertTrue(win.resume_button.isEnabled())
        win.resume_button.click()
        win.connection_button.click()
        self.wait_idle()
        self.assertTrue(win.service.connected)
        self.assertIsNotNone(win.frame)


if __name__ == "__main__":
    unittest.main()
