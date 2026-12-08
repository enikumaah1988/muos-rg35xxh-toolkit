"""Device Studio の Windows GUI。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from uuid import uuid4

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QImage, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout,
    QFormLayout, QLabel, QMenuBar, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox,
    QTabWidget, QVBoxLayout, QWidget,
)

from studio_device import Studio
from studio_mock import MockDevice
from studio_io import REPOSITORY
from studio_safety import digest
from studio_service import Input, Read, ReadKind, Stop, StudioService


def toolbar_icon(strokes):
    image = QPixmap(32, 32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.scale(2, 2)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor("#EEEEEE"))
    pen.setWidthF(1.25)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    for stroke in strokes:
        painter.drawPolyline([QPoint(x, y) for x, y in stroke])
    painter.end()
    image.setDevicePixelRatio(2)
    return QIcon(image)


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
        self.info_requested = False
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
        menu_bar = QMenuBar(self)
        menu = menu_bar.addMenu("操作")
        self.stop_action = menu.addAction("操作停止", self.stop)
        self.resume_action = menu.addAction("停止解除", self.resume)
        outer.setMenuBar(menu_bar)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        outer.addLayout(toolbar)
        self.connection_button = self.button("接続", self.toggle_connection)
        self.live = QPushButton("ライブ表示", checkable=True)
        self.live.toggled.connect(lambda enabled: self.timer.start() if enabled else self.timer.stop())
        save = self.button("画像保存", self.save_png)
        self.copy_button = self.button("画像コピー", self.copy_screen)
        icons = (
            (self.connection_button, (((4, 3), (4, 7), (12, 7), (12, 3)),
                                      ((6, 7), (6, 10), (8, 12), (10, 10), (10, 7)), ((8, 12), (8, 14)))),
            (self.live, (((6, 4), (12, 8), (6, 12), (6, 4)),)),
            (save, (((8, 2), (8, 10)), ((5, 7), (8, 10), (11, 7)), ((3, 10), (3, 13), (13, 13), (13, 10)))),
            (self.copy_button, (((6, 6), (13, 6), (13, 13), (6, 13), (6, 6)),
                                ((3, 10), (3, 3), (10, 3)))),
        )
        for button, strokes in icons:
            button.setIcon(toolbar_icon(strokes))
            button.setMinimumSize(104, 34)
            toolbar.addWidget(button)
        toolbar.addStretch()
        self.read_widgets.append(save)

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
        self.result = QLabel("画面を取得すると、保存・コピーができます。", wordWrap=True)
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

        right.addStretch()

        info_tab = QWidget()
        info_layout = QFormLayout(info_tab)
        info_layout.setVerticalSpacing(10)
        info_layout.setContentsMargins(16, 16, 16, 16)
        self.tabs.addTab(info_tab, "端末情報")
        self.info_values = {}
        for key, caption in (("board", "機種名"), ("os_name", "OS名"), ("os_version", "OSバージョン"),
                             ("resolution", "解像度"), ("theme", "適用中テーマ"), ("language", "言語")):
            label = QLabel("—", wordWrap=True)
            self.info_values[key] = label
            info_layout.addRow(caption, label)
        self.tabs.currentChanged.connect(self.refresh_device_info)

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
        if self.frame is None:
            self.canvas.setText("画面未取得")
            return
        pixmap = QPixmap()
        pixmap.loadFromData(self.frame)
        self.canvas.setPixmap(pixmap.scaled(self.canvas.contentsRect().size(), Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.SmoothTransformation))

    def copy_screen(self):
        if self.frame is not None:
            image = QImage.fromData(self.frame)
            clipboard = QApplication.clipboard()
            clipboard.setImage(image)
            if clipboard.ownsClipboard() or clipboard.image() == image:
                self.result.setText("原寸画像をクリップボードにコピーしました。")
            else:
                self.result.setText("クリップボードにコピーできませんでした。")

    def update_controls(self):
        stopped = self.service.cancelled.is_set()
        idle = (self.pending is None or self.callback == self.silent_frame) and not self.closing
        connected = self.service.connected
        writable = idle and connected and not stopped and self.safety == "ready"
        for widget in self.mutation_widgets:
            widget.setEnabled(writable)
        for widget in self.read_widgets:
            widget.setEnabled(idle and connected and not stopped)
        self.copy_button.setEnabled(self.frame is not None and connected)
        self.hold.setEnabled(writable and self.combination.isChecked())
        self.send_keys.setEnabled(writable and bool(self.selected_keys))
        self.connection_button.setEnabled(self.can_connect and idle and not stopped)
        self.connection_button.setText("切断" if connected else "接続")
        self.stop_action.setEnabled((connected or self.connecting) and not stopped)
        self.resume_action.setEnabled(self.can_connect and idle and stopped)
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
            board = result.target["board"]
            name = {"rg35xx-h": "RG35XX H", "mock": "モック"}.get(board, board)
            self.info_values["board"].setText(name)
            self.submit(Read(ReadKind.SCREEN))
        else:
            self.clear_view()

    def refresh_device_info(self, _index=None):
        if self.tabs.currentIndex() == 1 and self.service.connected and not self.info_requested:
            if self.submit(Read(ReadKind.STATUS), self.show_device_info):
                self.info_requested = True

    def clear_view(self):
        self.frame = None
        self.info_requested = False
        for label in self.info_values.values():
            label.setText("—")
        self.result.setText("画面を取得すると、保存・コピーができます。")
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
                self.info_values["resolution"].setText("640×480")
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
                    self.refresh_device_info()
                    return
        self.update_controls()
        if self.closing:
            self.close()
        else:
            self.refresh_device_info()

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
        name, _, version = result.value.get("os", "").partition(" ")
        for key, value in (("os_name", name), ("os_version", version),
                           ("theme", result.value.get("theme")), ("language", result.value.get("language"))):
            self.info_values[key].setText(value or "—")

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
    app.setWindowIcon(QIcon(str(Path(__file__).with_name("device-studio.ico"))))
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
