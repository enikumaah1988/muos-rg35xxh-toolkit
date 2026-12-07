"""Device Studio の Windows GUI。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from uuid import uuid4

from PIL import ImageChops
from PySide6.QtCore import QEvent, QRect, Qt, QTimer
from PySide6.QtGui import QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout,
    QLabel, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from studio_device import Studio
from studio_mock import MockDevice
from studio_io import REPOSITORY, decode_screen
from studio_safety import digest
from studio_service import CaptureSeries, Input, Read, ReadKind, Stop, StudioService


class StudioWindow(QWidget):
    def __init__(self, device, *, device_factory=None):
        super().__init__()
        self.device = device
        self.service = StudioService(device, simulated=device is not None, audit=True, connected=False,
                                     device_factory=device_factory)
        self.can_connect = device is not None or device_factory is not None
        self.operations = self.service.operations
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="studio-device")
        self.pending = None
        self.callback = None
        self.closing = False
        self.safety = "disconnected" if device is None else "ready"
        self.frame = None
        self.display_rect = QRect()
        self.reference = None
        self.frames = []
        self.selected_keys = []
        self.connecting = False
        self.mutation_widgets = []
        self.read_widgets = []
        self.poller = QTimer(self, interval=15)
        self.poller.timeout.connect(self.poll_worker)
        self.timer = QTimer(self, interval=1100)
        self.timer.timeout.connect(self.live_frame)
        self.setWindowTitle("muOS Device Studio")
        self.setStyleSheet("""
            QWidget { background: #18181B; color: #FAFAFA; font-size: 14px; }
            QGroupBox { border: 1px solid #3F3F46; border-radius: 6px;
                        margin-top: 9px; padding: 10px 8px 7px; }
            QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 4px; }
            QGroupBox#gamepad { background: #27272A; border-radius: 14px; }
            QGroupBox#gamepad QWidget { background: transparent; }
            QPushButton, QGroupBox#gamepad QPushButton { background: #3F3F46; border: 1px solid #52525B;
                          border-radius: 5px; padding: 6px 8px; }
            QGroupBox#gamepad QPushButton { border-radius: 11px; padding: 3px; }
            QPushButton:hover, QGroupBox#gamepad QPushButton:hover { border-color: #EEEEEE; }
            QPushButton:checked, QTabBar::tab:selected { color: #18181B; background: #EEEEEE; }
            QPushButton:disabled, QGroupBox#gamepad QPushButton:disabled { color: #A1A1AA; }
            QPlainTextEdit, QTabWidget::pane { background: #27272A; border: 1px solid #3F3F46; }
            QTabBar::tab { background: #3F3F46; padding: 7px 14px; }
            QLabel#screen { background: #18181B; color: #FAFAFA; }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 8)
        outer.setSpacing(8)
        toolbar = QGridLayout()
        toolbar.setHorizontalSpacing(6)
        outer.addLayout(toolbar)
        self.connection_button = self.button("接続", self.toggle_connection)
        self.live = QCheckBox("ライブ表示")
        self.live.toggled.connect(lambda enabled: self.timer.start() if enabled else self.timer.stop())
        save = self.button("PNG保存", self.save_png)
        self.copy_button = self.button("画面コピー", self.copy_screen)
        self.series = self.button("連続取得", self.start_series)
        self.reference_button = self.button("比較元に設定", self.set_reference)
        self.compare_button = self.button("画像比較", self.compare)
        self.picker_button = QPushButton("RGB取得", checkable=True)
        self.picker_button.toggled.connect(self.toggle_picker)
        self.stop_button = self.button("操作停止", self.stop)
        self.resume_button = self.button("停止解除", self.resume)
        for column, widget in enumerate((self.connection_button, self.live, save, self.copy_button,
                                         self.series)):
            toolbar.addWidget(widget, 0, column)
        for column, widget in enumerate((self.reference_button, self.compare_button, self.picker_button,
                                         self.stop_button, self.resume_button)):
            toolbar.addWidget(widget, 1, column)
        toolbar.setColumnStretch(5, 1)
        self.read_widgets.extend((save, self.series))
        self.frame_widgets = (self.copy_button, self.reference_button, self.compare_button, self.picker_button)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        outer.addWidget(self.scroll, 1)
        content = QWidget()
        self.scroll.setWidget(content)
        columns = QHBoxLayout(content)
        columns.setContentsMargins(6, 6, 6, 6)
        columns.setSpacing(10)
        left = QVBoxLayout()
        columns.addLayout(left, 5)
        self.canvas = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.canvas.setObjectName("screen")
        self.canvas.setMinimumSize(300, 225)
        self.canvas.installEventFilter(self)
        self.canvas.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        left.addWidget(self.canvas, 1)
        self.result = QLabel("画面を取得すると、保存・コピー・比較ができます。", wordWrap=True)
        left.addWidget(self.result)

        self.tabs = QTabWidget()
        columns.addWidget(self.tabs, 3)
        control_tab = QWidget()
        right = QVBoxLayout(control_tab)
        right.setContentsMargins(8, 8, 8, 8)
        self.tabs.addTab(control_tab, "操作")
        controls, control_layout = self.group("コントローラー")
        controls.setObjectName("gamepad")
        right.addWidget(controls)
        grid = QGridLayout()
        grid.setSpacing(5)
        grid.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        control_layout.addLayout(grid)
        bindings = (
            ("l2", "L2", "F2", 0, 0), ("l1", "L1", "F1", 0, 1),
            ("r1", "R1", "F3", 0, 5), ("r2", "R2", "F4", 0, 6),
            ("up", "↑", "Up", 1, 1), ("down", "↓", "Down", 3, 1),
            ("left", "←", "Left", 2, 0), ("right", "→", "Right", 2, 2),
            ("menu", "MENU", "Escape", 2, 3),
            ("x", "X", "A", 1, 5), ("y", "Y", "S", 2, 4),
            ("a", "A", "Z", 2, 6), ("b", "B", "X", 3, 5),
            ("select", "SELECT", "F5", 4, 2), ("start", "START", "F6", 4, 4),
        )
        for key, label, binding, row, column in bindings:
            send = lambda key=key: self.tap(key)
            button = self.button(label, lambda _checked=False, send=send: send())
            button.setObjectName(f"controller_{key}")
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setFixedSize(54, 35)
            grid.addWidget(button, row, column)
            self.mutation_widgets.append(button)
            shortcut = QShortcut(QKeySequence(binding), self)
            shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(send)
        controls.setMinimumWidth(7 * 54 + 6 * grid.spacing() + 20)
        self.tabs.setMinimumWidth(controls.minimumWidth() + 20)
        controls_hint = QLabel("方向キー・Z/X/A/S・Esc ｜ L1/L2/R1/R2: F1–F4 ｜ SELECT/START: F5/F6", wordWrap=True)
        right.addWidget(controls_hint)
        row = QHBoxLayout()
        self.combination = QCheckBox("長押し・同時押し")
        self.combination.toggled.connect(lambda _: self.clear_keys())
        self.hold = QSpinBox()
        self.hold.setRange(30, 1000)
        self.hold.setValue(600)
        self.hold.setSuffix(" ms")
        self.send_keys = self.button("送信", self.send_combination)
        for widget in (self.combination, self.hold, self.send_keys):
            row.addWidget(widget)
            self.mutation_widgets.append(widget)
        right.addLayout(row)
        self.key_selection = QLabel("選択キーなし")
        right.addWidget(self.key_selection)

        picker, picker_layout = self.group("RGB取得結果")
        self.rgb_result = QLabel("RGB取得を選び、画面をクリックしてください。", wordWrap=True)
        picker_layout.addWidget(self.rgb_result)
        self.rgb_swatch = QLabel()
        self.rgb_swatch.setFixedSize(52, 22)
        picker_layout.addWidget(self.rgb_swatch)
        right.addWidget(picker)
        right.addStretch()

        info_tab = QWidget()
        info_layout = QVBoxLayout(info_tab)
        self.tabs.addTab(info_tab, "端末情報")
        self.device_label = QLabel("モックモード ｜ 合成データ" if self.service.simulated else "実機モード ｜ 未接続")
        self.device_label.setWordWrap(True)
        info_layout.addWidget(self.device_label)
        self.device_info = QPlainTextEdit(readOnly=True)
        self.device_info.setPlaceholderText("テーマ・設定は未取得")
        for caption, kind in (("テーマ一覧を読む", ReadKind.THEMES), ("設定を読む", ReadKind.SETTINGS)):
            button = self.button(caption, lambda _checked=False, kind=kind: self.submit(Read(kind), self.show_device_info))
            info_layout.addWidget(button)
            self.read_widgets.append(button)
        info_layout.addWidget(self.device_info, 1)

        log_tab = QWidget()
        log_layout = QVBoxLayout(log_tab)
        self.tabs.addTab(log_tab, "ログ")
        self.log = QPlainTextEdit(readOnly=True)
        self.log.document().setMaximumBlockCount(100)
        log_layout.addWidget(self.log, 1)

        status_bar = QHBoxLayout()
        outer.addLayout(status_bar)
        self.connection_label = QLabel()
        self.safety_label = QLabel()
        self.resolution_label = QLabel()
        self.live_label = QLabel()
        self.resolution_label.setMinimumWidth(self.fontMetrics().horizontalAdvance("画面: 640×480") + 12)
        for label in (self.connection_label, self.safety_label, self.resolution_label, self.live_label):
            status_bar.addWidget(label)
        status_bar.addStretch()
        self.live.toggled.connect(self.update_controls)
        self.show_frame()
        self.update_controls()
        if self.can_connect:
            QTimer.singleShot(0, self.toggle_connection)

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
        if watched is self.canvas:
            if event.type() == QEvent.Type.Resize:
                self.show_frame()
            elif (event.type() == QEvent.Type.MouseButtonPress and self.picker_button.isChecked()
                  and event.button() == Qt.MouseButton.LeftButton):
                self.pick_colour(event.position().toPoint())
                return True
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
        if self.frame is None:
            self.display_rect = QRect()
            self.canvas.setText("画面未取得")
            return
        pixmap = QPixmap()
        pixmap.loadFromData(self.frame)
        area = self.canvas.contentsRect()
        scaled = pixmap.scaled(area.size(), Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
        self.display_rect = QRect(area.x() + (area.width() - scaled.width()) // 2,
                                  area.y() + (area.height() - scaled.height()) // 2,
                                  scaled.width(), scaled.height())
        self.canvas.setPixmap(scaled)

    def copy_screen(self):
        if self.frame is not None:
            image = QImage.fromData(self.frame)
            clipboard = QApplication.clipboard()
            clipboard.setImage(image)
            if clipboard.ownsClipboard() or clipboard.image() == image:
                self.result.setText("原寸画像をクリップボードにコピーしました。")
            else:
                self.result.setText("クリップボードにコピーできませんでした。")

    def toggle_picker(self, enabled):
        self.canvas.setCursor(Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.ArrowCursor)
        if enabled:
            self.tabs.setCurrentIndex(0)

    def pick_colour(self, point):
        rect = self.display_rect
        if self.frame is None or not rect.contains(point):
            return
        with decode_screen(self.frame) as image:
            x = (point.x() - rect.x()) * image.width // rect.width()
            y = (point.y() - rect.y()) * image.height // rect.height()
            red, green, blue = image.getpixel((x, y))
        color = f"#{red:02X}{green:02X}{blue:02X}"
        self.rgb_result.setText(f"X: {x}  Y: {y} ｜ RGB: {red}, {green}, {blue} ｜ {color}")
        self.rgb_swatch.setStyleSheet(f"background-color: {color}; border: 1px solid #778796;")

    def update_controls(self):
        stopped = self.service.cancelled.is_set()
        idle = (self.pending is None or self.callback == self.silent_frame) and not self.closing
        connected = self.service.connected
        writable = idle and connected and not stopped and self.safety == "ready"
        for widget in self.mutation_widgets:
            widget.setEnabled(writable)
        for widget in self.read_widgets:
            widget.setEnabled(idle and connected and not stopped)
        for widget in self.frame_widgets:
            widget.setEnabled(self.frame is not None and connected)
        self.hold.setEnabled(writable and self.combination.isChecked())
        self.send_keys.setEnabled(writable and bool(self.selected_keys))
        self.connection_button.setEnabled(self.can_connect and idle and not stopped)
        self.connection_button.setText("切断" if connected else "接続")
        self.stop_button.setEnabled((connected or self.connecting) and not stopped)
        self.resume_button.setEnabled(self.can_connect and idle and stopped)
        self.live.setEnabled(connected and not stopped and not self.closing)
        labels = {"ready": "操作可能", "state_unknown": "状態不明・入力禁止",
                  "recovery_only": "復旧専用", "disconnected": "未接続",
                  "read_only": "読み取り専用", "state_unavailable": "台帳の状態を確認できません"}
        status = "接続確認中" if self.connecting else labels.get(self.safety, self.safety)
        busy = " ｜ 処理中" if not idle else ""
        stop = " ｜ 停止要求済み" if stopped else ""
        self.connection_label.setText("モック接続" if connected and self.service.simulated else
                                      "USB接続" if connected else "未接続")
        self.safety_label.setText(f"操作: {status}{busy}{stop}")
        self.resolution_label.setText("画面: 640×480" if self.frame is not None else "画面: 未取得")
        self.live_label.setText("ライブ: 有効" if self.live.isChecked() else "ライブ: 無効")

    def toggle_connection(self):
        if not self.can_connect or self.pending is not None or self.closing or self.service.cancelled.is_set():
            return
        self.connecting = not self.service.connected
        self.callback = self.connection_finished
        work = self.service.connect if self.connecting else self.service.disconnect
        self.pending = self.worker.submit(work)
        self.update_controls()
        self.poller.start()

    def connection_finished(self, result):
        if self.service.connected:
            if not self.service.simulated:
                self.device_label.setText(f"実機モード ｜ USB接続済み ｜ {result.target['board']}")
            self.submit(Read(ReadKind.SCREEN))
        else:
            self.clear_view()

    def clear_view(self):
        if not self.service.simulated:
            self.device_label.setText("実機モード ｜ 未接続")
        self.frame = self.reference = None
        self.frames = []
        self.device_info.clear()
        self.result.setText("画面を取得すると、保存・コピー・比較ができます。")
        self.rgb_result.setText("RGB取得を選び、画面をクリックしてください。")
        self.rgb_swatch.setStyleSheet("")
        self.picker_button.setChecked(False)
        self.live.setChecked(False)
        self.timer.stop()
        self.clear_keys()
        self.show_frame()

    def submit(self, request, callback=None):
        if self.pending is not None or self.closing or self.service.cancelled.is_set():
            return False
        self.callback = callback
        self.pending = self.worker.submit(self.service.execute, request)
        if callback != self.silent_frame:
            self.update_controls()
        self.poller.start()
        return True

    def poll_worker(self):
        if self.pending is None or not self.pending.done():
            return
        future, callback = self.pending, self.callback
        background = callback == self.silent_frame
        had_frame = self.frame is not None
        previous_safety = self.safety
        self.pending = self.callback = None
        self.connecting = False
        self.poller.stop()
        try:
            result = future.result()
        except Exception:
            self.safety = "state_unavailable"
            self.note("端末ワーカーで予期しないエラー")
            self.stop()
        else:
            self.safety = result.safety
            if result.evidence_code == "evidence_write_failed":
                self.note(f"証跡の保存に失敗 [{result.run_id[:8]}]")
            if result.frame is not None and result.frame != self.frame:
                self.frame = result.frame
                self.show_frame()
            if not result.ok:
                self.note(f"操作に失敗しました [{result.code}] {result.run_id[:8]}")
                if self.service.connected:
                    if result.code == "stale_screen" and not self.service.simulated:
                        self.submit(Read(ReadKind.SCREEN))
                else:
                    self.clear_view()
            else:
                if callback is not None:
                    callback(result)
                if callback != self.silent_frame:
                    self.note(f"{result.operation} 完了 [{result.code}] {result.run_id[:8]}"
                              f" ｜ 確認 {result.confirmed_steps} 件 ｜ {result.elapsed_ms} ms")
                if background and had_frame and self.safety == previous_safety and not self.closing:
                    return
        self.update_controls()
        if self.closing:
            self.close()

    def clear_keys(self):
        self.selected_keys.clear()
        self.key_selection.setText("選択キーなし")
        self.update_controls()

    def tap(self, key):
        if (self.frame is None or self.safety != "ready" or self.pending is not None
                or not self.service.connected or self.service.cancelled.is_set()):
            return
        if self.combination.isChecked():
            if key in self.selected_keys:
                self.selected_keys.remove(key)
            elif len(self.selected_keys) < 3:
                self.selected_keys.append(key)
            self.key_selection.setText(" + ".join(self.selected_keys) or "選択キーなし")
            self.update_controls()
        else:
            request = Input((key,), digest(self.frame), use_displayed_frame=not self.service.simulated)
            self.submit(request, lambda _: self.note(f"入力: {key}"))

    def send_combination(self):
        if self.frame is not None and self.safety == "ready" and self.selected_keys:
            request = Input(tuple(self.selected_keys), digest(self.frame), self.hold.value(),
                            use_displayed_frame=not self.service.simulated)
            if self.submit(request):
                self.clear_keys()

    def save_png(self):
        if not self.service.simulated:
            path = REPOSITORY / "local" / "device-data" / f"screen-{uuid4().hex}.png"
            self.submit(Read(ReadKind.SCREEN, path), lambda _: self.note(f"PNG を保存 {path.name}"))
            return
        name, _ = QFileDialog.getSaveFileName(self, "モック画面を保存", "mock-screen.png", "PNG (*.png)")
        if name:
            self.submit(Read(ReadKind.SCREEN, Path(name)), lambda _: self.note("PNG を保存"))

    def live_frame(self):
        self.submit(Read(ReadKind.SCREEN), self.silent_frame)

    def silent_frame(self, _result):
        pass

    def show_device_info(self, result):
        if result.operation == ReadKind.THEMES.value:
            data = result.value
            lines = [f"適用中: {data['active']}", "インストール済み", *data["themes"]]
        else:
            labels = {
                "theme": "適用中のテーマ", "font": "フォント設定", "footer-glyph": "下部アイコンのサイズ",
                "power-confirmation-bypass": "電源操作の確認省略", "colour-mode": "色温度の切替モード",
                "colour-sunrise": "日の出時の色温度", "colour-sunset": "日の入り時の色温度",
                "colour-sunrise-time": "日の出の設定時刻", "colour-sunset-time": "日の入りの設定時刻",
            }
            lines = [f"{labels.get(name, name)}: {value}" for name, value in result.value.items()]
        self.device_info.setPlainText("\n".join(lines))

    def start_series(self):
        if self.service.simulated:
            self.submit(CaptureSeries(), self.series_finished)
        else:
            output = REPOSITORY / "local" / "device-data" / f"series-{uuid4().hex}"
            self.submit(CaptureSeries(interval=1.1, output=output),
                        lambda result: self.series_finished(result, output))

    def series_finished(self, result, output=None):
        self.frames = result.value
        location = "メモリ" if output is None else output.name
        self.result.setText(f"連続取得 {len(self.frames)}/5 枚（{location}）")

    def set_reference(self):
        self.reference = self.frame
        self.result.setText("比較元を設定しました。")

    def compare(self):
        if self.reference is None or self.frame is None:
            self.result.setText("先に比較元を設定してください。")
            return
        with decode_screen(self.reference) as reference, decode_screen(self.frame) as current:
            diff = ImageChops.difference(reference, current)
            pixels = diff.get_flattened_data() if hasattr(diff, "get_flattened_data") else diff.getdata()
            changed = sum(pixel != (0, 0, 0) for pixel in pixels)
        self.result.setText(f"差分 {changed:,} / 307,200 px")

    def stop(self):
        self.timer.stop()
        self.live.setChecked(False)
        self.service.execute(Stop())
        self.clear_keys()
        self.note("操作停止を要求しました")
        self.update_controls()

    def resume(self):
        result = self.service.execute(Stop(resume=True))
        self.safety = result.safety
        self.note("停止要求を解除しました")
        self.update_controls()

    def closeEvent(self, event):
        self.closing = True
        if self.pending is not None:
            self.stop()
            event.ignore()
            return
        self.timer.stop()
        self.worker.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", type=Path, help="モック GUI の画面を PNG に保存")
    parser.add_argument("--mode", choices=("mock", "device"), default="mock")
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--serial", help="操作対象のADBシリアル")
    parser.add_argument("--operate", action="store_true", help="指定端末へのキー入力を許可")
    parser.add_argument("--operate-usb", action="store_true", help="一意に確認したUSB端末へのキー入力を許可")
    args = parser.parse_args()
    if args.operate and (args.mode != "device" or not args.serial):
        parser.error("--operate には --mode device と --serial が必要です")
    app = QApplication(sys.argv[:1])
    if args.preview and args.mode != "mock":
        parser.error("プレビューはモックモードのみ利用できます")
    if args.mode == "mock":
        window = StudioWindow(MockDevice())
    else:
        def create_device(cancelled):
            serial = args.serial
            if args.operate_usb and serial is None:
                serial = Studio(args.adb, cancelled=cancelled).serial
            return Studio(args.adb, serial, allow_keys=args.operate or args.operate_usb, cancelled=cancelled)
        window = StudioWindow(None, device_factory=create_device)
    window.resize(1120, 700)
    window.show()
    window.windowHandle().screenChanged.connect(lambda _screen: window.fit_to_work_area())
    if args.preview:
        def save_preview():
            if window.pending is None:
                timer.stop()
                ok = window.frame is not None and window.grab().save(str(args.preview), "PNG")
                window.close()
                app.exit(0 if ok else 1)

        timer = QTimer(interval=25)
        timer.timeout.connect(save_preview)
        timer.start()
        sys.exit(app.exec())
    else:
        sys.exit(app.exec())


if __name__ == "__main__":
    main()
