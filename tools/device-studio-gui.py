"""Device Studio の Windows GUI。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from uuid import uuid4

from PIL import ImageChops
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout,
    QLabel, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)

from studio_device import Studio
from studio_mock import MockDevice
from studio_io import REPOSITORY, decode_screen
from studio_safety import digest
from studio_service import (
    Backup, CaptureSeries, Input, Read, ReadKind, Recovery, RecoveryKind, Scenario,
    Stop, StudioService, Theme,
)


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
        self.backup = False
        self.reference = None
        self.frames = []
        self.current_theme = None
        self.previous_theme = None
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
        toolbar = QHBoxLayout()
        outer.addLayout(toolbar)
        self.safety_label = QLabel()
        toolbar.addWidget(self.safety_label, 1)
        self.stop_button = self.button("操作停止", self.stop)
        toolbar.addWidget(self.stop_button)
        self.resume_button = self.button("停止解除", self.resume)
        toolbar.addWidget(self.resume_button)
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
        device_group, device_layout = self.group("Device / 端末")
        root.addWidget(device_group)
        self.device_label = QLabel("モックモード ｜ USB 未接続 ｜ 合成データ" if device is not None else
                        "実機モード ｜ 未接続 ｜ 環境情報未取得")
        self.device_label.setWordWrap(True)
        self.device_label.setStyleSheet("color: #9af1dc; padding-bottom: 8px;")
        device_layout.addWidget(self.device_label)
        self.connection_button = self.button("接続確認", self.toggle_connection)
        device_layout.addWidget(self.connection_button)

        columns = QHBoxLayout()
        root.addLayout(columns, 1)
        left, right = QVBoxLayout(), QVBoxLayout()
        columns.addLayout(left, 5)
        columns.addLayout(right, 3)

        screen, screen_layout = self.group("Control / 画面")
        left.addWidget(screen, 1)
        self.canvas = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.canvas.setMinimumSize(320, 240)
        self.canvas.installEventFilter(self)
        self.canvas.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        screen_layout.addWidget(self.canvas, 1)
        capture, capture_layout = self.group("Inspector / キャプチャ")
        left.addWidget(capture)
        row = QHBoxLayout()
        capture_layout.addLayout(row)
        save = self.button("PNG 保存", self.save_png)
        row.addWidget(save)
        self.read_widgets.append(save)
        self.series = self.button("連続取得（5 枚）", self.start_series)
        row.addWidget(self.series)
        self.read_widgets.append(self.series)
        self.reference_button = self.button("比較元に設定", self.set_reference)
        self.compare_button = self.button("RGB 比較", self.compare)
        row.addWidget(self.reference_button)
        row.addWidget(self.compare_button)
        self.read_widgets.extend((self.reference_button, self.compare_button))
        self.live = QCheckBox("ライブ表示")
        self.live.toggled.connect(lambda enabled: self.timer.start() if enabled else self.timer.stop())
        capture_layout.addWidget(self.live)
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
            self.mutation_widgets.append(button)
            shortcut = QShortcut(QKeySequence(binding), self)
            shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(send)
        control_layout.addWidget(QLabel("方向キー / Z・X・A・S / Esc"))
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
        control_layout.addLayout(row)
        self.key_selection = QLabel("選択キーなし")
        control_layout.addWidget(self.key_selection)

        settings, settings_layout = self.group("Theme / テーマ")
        right.addWidget(settings)
        self.theme = QComboBox()
        self.theme.currentTextChanged.connect(self.select_theme)
        settings_layout.addWidget(self.theme)
        self.rollback = self.button("前のテーマに戻す", self.rollback_theme)
        settings_layout.addWidget(self.rollback)
        self.mutation_widgets.extend((self.theme, self.rollback))

        recovery, recovery_layout = self.group("Recovery / 保全と復旧")
        right.addWidget(recovery)
        row = QHBoxLayout()
        recovery_layout.addLayout(row)
        save_state = self.button("状態を保存", self.save_state)
        row.addWidget(save_state)
        self.read_widgets.append(save_state)
        self.restore_button = self.button("状態を復元", self.restore)
        self.restore_button.setEnabled(False)
        row.addWidget(self.restore_button)
        scenario = self.button("シナリオ実行（入力・復元）", self.scenario)
        recovery_layout.addWidget(scenario)
        self.mutation_widgets.extend((self.restore_button, scenario))

        log, log_layout = self.group("Logs / 操作ログ")
        right.addWidget(log, 1)
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.log.setMinimumHeight(75)
        self.log.document().setMaximumBlockCount(100)
        log_layout.addWidget(self.log)
        evidence = self.button("画面と操作証跡を保存", self.save_evidence)
        log_layout.addWidget(evidence)
        self.read_widgets.append(evidence)
        self.device_info = None
        if device is None:
            self.theme.hide()
            self.rollback.hide()
            recovery.hide()
            self.device_info = QPlainTextEdit(readOnly=True)
            self.device_info.setMaximumHeight(130)
            self.device_info.setPlaceholderText("テーマ・設定は未取得")
            settings_layout.addWidget(self.device_info)
            for caption, kind in (("テーマ一覧を読む", ReadKind.THEMES), ("設定を読む", ReadKind.SETTINGS)):
                button = self.button(caption, lambda _checked=False, kind=kind: self.submit(Read(kind), self.show_device_info))
                settings_layout.addWidget(button)
                self.read_widgets.append(button)
        self.update_controls()
        if device is not None:
            self.toggle_connection()
        else:
            self.note("実機は未接続です。対象端末をUSB接続して接続確認を選んでください。")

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
        self.canvas.setPixmap(pixmap.scaled(self.canvas.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                            Qt.TransformationMode.SmoothTransformation))

    def update_controls(self):
        stopped = self.service.cancelled.is_set()
        idle = self.pending is None and not self.closing
        connected = self.service.connected
        writable = idle and connected and not stopped and self.safety == "ready"
        for widget in self.mutation_widgets:
            widget.setEnabled(writable)
        for widget in self.read_widgets:
            widget.setEnabled(idle and connected and not stopped)
        self.hold.setEnabled(writable and self.combination.isChecked())
        self.send_keys.setEnabled(writable and bool(self.selected_keys))
        self.connection_button.setEnabled(self.can_connect and idle and not stopped)
        self.connection_button.setText("切断" if connected else "接続確認")
        self.restore_button.setEnabled(writable and self.backup)
        self.rollback.setEnabled(writable and self.previous_theme is not None)
        self.stop_button.setEnabled((connected or self.connecting) and not stopped)
        self.resume_button.setEnabled(self.can_connect and idle and stopped)
        self.live.setEnabled(connected and not stopped and not self.closing)
        labels = {"ready": "操作可能", "state_unknown": "状態不明・入力禁止",
                  "recovery_only": "復旧専用", "disconnected": "未接続",
                  "read_only": "読み取り専用", "state_unavailable": "台帳の状態を確認できません"}
        status = "接続確認中" if self.connecting else labels.get(self.safety, self.safety)
        busy = " ｜ 処理中" if not idle else ""
        stop = " ｜ 停止要求済み" if stopped else ""
        self.safety_label.setText(f"安全状態　{status}{busy}{stop}")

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
            if self.service.simulated:
                self.submit(Read(ReadKind.STATUS), self.populate)
            else:
                self.device_label.setText(f"実機モード ｜ USB 接続済み ｜ {result.target['board']}")
                self.submit(Read(ReadKind.SCREEN))
        else:
            self.clear_view()

    def clear_view(self):
        if not self.service.simulated:
            self.device_label.setText("実機モード ｜ 未接続")
        self.frame = self.reference = None
        self.frames = []
        if self.device_info is not None:
            self.device_info.clear()
        self.current_theme = self.previous_theme = None
        self.timer.stop()
        self.live.setChecked(False)
        self.clear_keys()
        blocked = self.theme.blockSignals(True)
        try:
            self.theme.clear()
        finally:
            self.theme.blockSignals(blocked)
        self.canvas.clear()
        self.show_frame()

    def submit(self, request, callback=None):
        if self.pending is not None or self.closing or self.service.cancelled.is_set():
            return False
        self.callback = callback
        self.pending = self.worker.submit(self.service.execute, request)
        self.update_controls()
        self.poller.start()
        return True

    def poll_worker(self):
        if self.pending is None or not self.pending.done():
            return
        future, callback = self.pending, self.callback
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
            if result.frame is not None:
                self.frame = result.frame
                self.show_frame()
            if not result.ok:
                self.note(f"操作に失敗しました [{result.code}] {result.run_id[:8]}")
                if self.service.connected:
                    self.sync_theme()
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
        self.update_controls()
        if self.closing:
            self.close()

    def populate(self, result):
        self.current_theme = result.value["theme"]
        blocked = self.theme.blockSignals(True)
        try:
            self.theme.clear()
            self.theme.addItems(result.value["themes"])
            self.theme.setCurrentText(self.current_theme)
        finally:
            self.theme.blockSignals(blocked)

    def sync_theme(self):
        if self.current_theme is None:
            return
        blocked = self.theme.blockSignals(True)
        try:
            self.theme.setCurrentText(self.current_theme)
        finally:
            self.theme.blockSignals(blocked)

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

    def select_theme(self, theme):
        if self.frame is None or self.safety != "ready":
            return
        if not self.submit(Theme(name=theme, screen_sha256=digest(self.frame)), self.theme_applied):
            self.sync_theme()

    def theme_applied(self, result):
        if self.current_theme != result.value:
            self.previous_theme = self.current_theme
        self.current_theme = result.value
        self.sync_theme()

    def rollback_theme(self):
        if self.previous_theme is not None:
            self.select_theme(self.previous_theme)

    def save_png(self):
        if not self.service.simulated:
            path = REPOSITORY / "local" / "device-data" / f"screen-{uuid4().hex}.png"
            self.submit(Read(ReadKind.SCREEN, path), lambda _: self.note(f"PNG を保存 {path.name}"))
            return
        name, _ = QFileDialog.getSaveFileName(self, "モック画面を保存", "mock-screen.png", "PNG (*.png)")
        if name:
            self.submit(Read(ReadKind.SCREEN, Path(name)), lambda _: self.note("PNG を保存"))

    def save_evidence(self):
        path = REPOSITORY / "local" / "device-data" / f"studio-{uuid4().hex}"
        self.submit(Read(ReadKind.EVIDENCE, path), lambda _: self.note(f"証跡を保存 {path.name}"))

    def live_frame(self):
        self.submit(Read(ReadKind.SCREEN), self.silent_frame)

    def silent_frame(self, _result):
        pass

    def show_device_info(self, result):
        if result.operation == ReadKind.THEMES.value:
            data = result.value
            lines = [f"適用中: {data['active']}", "インストール済み", *data["themes"]]
        else:
            lines = [f"{name}: {value}" for name, value in result.value.items()]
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
            rgb = current.getpixel((0, 100))
        self.result.setText(f"差分 {changed:,} / 307,200 px ｜ (0, 100) の RGB {rgb}")

    def save_state(self):
        self.submit(Backup(), self.backup_finished)

    def backup_finished(self, result):
        self.backup = result.value

    def restore(self):
        if self.frame is not None:
            self.submit(Recovery(RecoveryKind.RESTORE, screen_sha256=digest(self.frame)), self.theme_applied)

    def scenario(self):
        self.submit(Scenario(), lambda _: self.note("シナリオ成功"))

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
            return Studio(args.adb, args.serial, allow_keys=args.operate, cancelled=cancelled)
        window = StudioWindow(None, device_factory=create_device)
    window.resize(1120, 780)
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
