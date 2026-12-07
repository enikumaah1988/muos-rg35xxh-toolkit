"""Device Studio のモック GUI。"""
import argparse
from io import BytesIO
from pathlib import Path
import sys

from PIL import Image, ImageChops
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout,
    QLabel, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from studio_mock import MockDevice
from studio_safety import Operations, SafetyState, digest


class StudioWindow(QWidget):
    def __init__(self, device):
        super().__init__()
        self.device = device
        self.operations = Operations(device, SafetyState(), authorised=True, simulated=True)
        self.backup = None
        self.reference = None
        self.frames = []
        self.timer = QTimer(self, interval=500)
        self.timer.timeout.connect(self.capture_frame)
        self.setWindowTitle("muOS Device Studio")
        self.setStyleSheet("""
            QWidget { background: #111b26; color: #e8f0f8; font-size: 14px; }
            QGroupBox { border: 1px solid #354759; border-radius: 8px;
                        margin-top: 12px; padding: 14px 9px 7px; }
            QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 4px; }
            QPushButton, QComboBox { background: #223449; border: 1px solid #40556a;
                                    border-radius: 5px; padding: 7px; }
            QPushButton:hover { background: #2c5060; }
            QPushButton:disabled { color: #778796; }
            QPlainTextEdit { background: #0e1721; border: 1px solid #354759; }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        outer.addWidget(self.scroll)
        content = QWidget()
        self.scroll.setWidget(content)
        root = QVBoxLayout(content)
        root.setContentsMargins(22, 16, 22, 16)
        title = QLabel("muOS Device Studio")
        title.setStyleSheet("font-size: 26px; font-weight: 700;")
        root.addWidget(title)
        status = QLabel("モックモード ｜ USB 未接続 ｜ RG35XX H / Andromeda 2606.0（想定）")
        status.setStyleSheet("color: #9af1dc; padding-bottom: 8px;")
        root.addWidget(status)

        columns = QHBoxLayout()
        root.addLayout(columns, 1)
        left, right = QVBoxLayout(), QVBoxLayout()
        columns.addLayout(left, 5)
        columns.addLayout(right, 3)

        screen, screen_layout = self.group("シミュレーター画面")
        left.addWidget(screen, 1)
        self.canvas = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.canvas.setMinimumSize(320, 240)
        self.canvas.installEventFilter(self)
        self.canvas.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        screen_layout.addWidget(self.canvas, 1)
        capture, capture_layout = self.group("キャプチャ")
        left.addWidget(capture)
        row = QHBoxLayout()
        capture_layout.addLayout(row)
        row.addWidget(self.button("PNG 保存", self.save_png))
        self.series = self.button("連続取得（5 枚）", self.start_series)
        row.addWidget(self.series)
        row.addWidget(self.button("比較元に設定", self.set_reference))
        row.addWidget(self.button("RGB 比較", self.compare))
        self.result = QLabel("比較元を設定すると、画面全体の差分を計測できます。")
        self.result.setWordWrap(True)
        capture_layout.addWidget(self.result)

        controls, control_layout = self.group("仮想コントローラー")
        right.addWidget(controls)
        grid = QGridLayout()
        control_layout.addLayout(grid)
        bindings = (
            ("up", "↑", "Up", 0, 1), ("down", "↓", "Down", 1, 1),
            ("left", "←", "Left", 1, 0), ("right", "→", "Right", 1, 2),
            ("a", "A", "Z", 0, 3), ("b", "B", "X", 0, 4),
            ("x", "X", "A", 1, 3), ("y", "Y", "S", 1, 4),
            ("menu", "Menu", "Escape", 2, 3),
        )
        for key, label, binding, y, x in bindings:
            send = lambda key=key: self.tap(key)
            button = self.button(label, lambda _checked=False, send=send: send())
            button.setObjectName(f"controller_{key}")
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            grid.addWidget(button, y, x)
            shortcut = QShortcut(QKeySequence(binding), self)
            shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(send)
        control_layout.addWidget(QLabel("方向キー / Z・X・A・S / Esc"))

        settings, settings_layout = self.group("テーマと設定")
        right.addWidget(settings)
        self.theme = QComboBox()
        self.theme.addItems(device.themes)
        self.theme.setCurrentText(device.theme)
        self.theme.currentTextChanged.connect(self.select_theme)
        settings_layout.addWidget(self.theme)
        settings_layout.addWidget(QLabel("色温度  6500 K ｜ 明るさ  70%（固定のサンプル値）"))

        recovery, recovery_layout = self.group("バックアップと検証")
        right.addWidget(recovery)
        row = QHBoxLayout()
        recovery_layout.addLayout(row)
        row.addWidget(self.button("状態を保存", self.save_state))
        self.restore_button = self.button("状態を復元", self.restore)
        self.restore_button.setEnabled(False)
        row.addWidget(self.restore_button)
        recovery_layout.addWidget(self.button("シナリオ実行：入力と復元", self.scenario))

        log, log_layout = self.group("操作ログ")
        right.addWidget(log, 1)
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.log.setMinimumHeight(75)
        self.log.document().setMaximumBlockCount(100)
        log_layout.addWidget(self.log)
        self.note("モックセッション開始")

    def fit_to_work_area(self, available=None):
        available = self.screen().availableGeometry() if available is None else available
        margins = self.windowHandle().frameMargins()
        self.resize(min(self.width(), max(1, available.width() - margins.left() - margins.right())),
                    min(self.height(), max(1, available.height() - margins.top() - margins.bottom())))
        frame = self.frameGeometry()
        self.move(max(available.left(), min(frame.left(), available.right() - frame.width() + 1)),
                  max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1)))

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self.fit_to_work_area)

    def eventFilter(self, watched, event):
        if watched is self.canvas and event.type() == QEvent.Type.Resize:
            self.show_frame()
        return super().eventFilter(watched, event)


    def group(self, title):
        box = QGroupBox(title)
        return box, QVBoxLayout(box)

    def button(self, text, action):
        button = QPushButton(text)
        button.clicked.connect(action)
        return button

    def note(self, text):
        self.log.appendPlainText(text)

    def show_frame(self):
        pixmap = QPixmap()
        pixmap.loadFromData(self.device.screenshot())
        self.canvas.setPixmap(pixmap.scaled(self.canvas.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                            Qt.TransformationMode.SmoothTransformation))

    def manual(self, action):
        try:
            self.operations.manual(action, digest(self.device.screenshot()))
        except (OSError, RuntimeError, ValueError):
            self.note("モック操作を停止しました。状態を確認してください")
            return False
        self.show_frame()
        return True

    def tap(self, key):
        if self.manual(lambda: self.device.tap(key)):
            self.note(f"入力: {key}")

    def select_theme(self, theme):
        if self.manual(lambda: self.device.select_theme(theme)):
            self.note(f"テーマを照合: {self.device.theme}")
        else:
            self.sync_theme()

    def sync_theme(self):
        blocked = self.theme.blockSignals(True)
        try:
            self.theme.setCurrentText(self.device.theme)
        finally:
            self.theme.blockSignals(blocked)

    def save_png(self):
        name, _ = QFileDialog.getSaveFileName(self, "モック画面を保存", "mock-screen.png", "PNG (*.png)")
        if name:
            try:
                Path(name).write_bytes(self.device.screenshot())
            except OSError:
                self.note("PNG の保存に失敗")
            else:
                self.note("PNG を保存")

    def start_series(self):
        self.frames.clear()
        self.series.setEnabled(False)
        self.timer.start()
        self.capture_frame()

    def capture_frame(self):
        self.frames.append(self.device.screenshot())
        self.result.setText(f"連続取得 {len(self.frames)}/5 枚（メモリ）")
        if len(self.frames) == 5:
            self.timer.stop()
            self.series.setEnabled(True)
            self.note("連続取得完了")

    def set_reference(self):
        self.reference = self.device.screenshot()
        self.result.setText("比較元を設定しました。")

    def compare(self):
        if self.reference is None:
            self.result.setText("先に比較元を設定してください。")
            return
        with Image.open(BytesIO(self.reference)) as reference, Image.open(BytesIO(self.device.screenshot())) as current:
            diff = ImageChops.difference(reference, current)
            pixels = diff.get_flattened_data() if hasattr(diff, "get_flattened_data") else diff.getdata()
            changed = sum(pixel != (0, 0, 0) for pixel in pixels)
            rgb = current.getpixel((0, 100))
        self.result.setText(f"差分 {changed:,} / 307,200 px ｜ (0, 100) の RGB {rgb}")

    def save_state(self):
        self.backup = self.device.snapshot()
        self.restore_button.setEnabled(True)
        self.note("モック状態をメモリに保存")

    def restore(self):
        if self.manual(lambda: self.device.restore(self.backup)):
            self.sync_theme()
            self.note("モック状態を復元")

    def scenario(self):
        original = self.device.snapshot()
        before = self.device.screenshot()
        expected = MockDevice()
        expected.restore(original)
        expected.tap("down")
        after = expected.screenshot()

        def require_screen(png):
            if self.device.screenshot() != png or self.device.screenshot() != png:
                raise ValueError("シナリオの画面が一致しません")

        def step(action, source, destination):
            self.operations.automatic(action, recognise_source=lambda: require_screen(source),
                                      verify_destination=lambda: require_screen(destination))

        try:
            step(lambda: self.device.tap("down"), before, after)
            step(lambda: self.device.restore(original), after, before)
        except (OSError, RuntimeError, ValueError):
            self.note("シナリオ失敗")
        else:
            self.note("シナリオ成功")
        self.show_frame()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", type=Path, help="モック GUI の画面を PNG に保存")
    args = parser.parse_args()
    app = QApplication(sys.argv[:1])
    window = StudioWindow(MockDevice())
    window.resize(1120, 780)
    window.show()
    window.windowHandle().screenChanged.connect(lambda _screen: window.fit_to_work_area())
    if args.preview:
        app.processEvents()
        window.show_frame()
        if not window.grab().save(str(args.preview), "PNG"):
            raise SystemExit("プレビューを保存できません")
    else:
        sys.exit(app.exec())


if __name__ == "__main__":
    main()
