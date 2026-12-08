"""CLI と GUI から使う型付き端末操作。"""
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
from pathlib import Path
import subprocess
from threading import Event, Lock
import time
from uuid import uuid4

import studio_device as backend
from studio_flow import Flow, capture_frames
from studio_io import Deadline, REPOSITORY, private_output
from studio_safety import Operations, SafetyState, StudioError, digest, fingerprint


class ReadKind(str, Enum):
    IDENTIFY = "identify"
    STATUS = "status"
    SETTINGS = "settings"
    ENVIRONMENT = "environment"
    THEMES = "themes"
    VERIFY_THEME = "theme-verify"
    SCREEN = "screenshot"
    EVIDENCE = "evidence"


@dataclass(frozen=True)
class Read:
    kind: ReadKind
    output: Path | None = None
    name: str | None = None


@dataclass(frozen=True)
class Input:
    keys: tuple[str, ...]
    screen_sha256: str
    hold_ms: int = 120
    use_displayed_frame: bool = False


DIRECTIONS = ("up", "down", "left", "right")


@dataclass(frozen=True)
class Tap:
    key: str
    output: Path


@dataclass(frozen=True)
class Theme:
    name: str | None = None
    profile: Path | None = None
    evidence: Path | None = None
    screen_sha256: str | None = None
    timeout: float = 3


@dataclass(frozen=True)
class Scenario:
    name: str | None = None
    profile: Path | None = None
    evidence: Path | None = None
    edge: dict | None = None
    timeout: float = 3


@dataclass(frozen=True)
class CaptureSeries:
    count: int = 5
    interval: float = 0.5
    output: Path | None = None


@dataclass(frozen=True)
class Backup:
    output: Path | None = None


class RecoveryKind(str, Enum):
    INSPECT = "inspect-recovery"
    APPROVE = "approve-recovery"
    VERIFY_MONO = "verify-mono"
    RESTORE = "restore-boot"
    RESUME = "recover-boot"


@dataclass(frozen=True)
class Recovery:
    kind: RecoveryKind
    path: Path | None = None
    expected: tuple[str, ...] = ()
    confirmation: str | None = None
    record: Path | None = None
    screen_sha256: str | None = None


@dataclass(frozen=True)
class Stop:
    resume: bool = False


Request = Read | Input | Tap | Theme | Scenario | CaptureSeries | Backup | Recovery | Stop


@dataclass
class Result:
    operation: str
    run_id: str = field(default_factory=lambda: uuid4().hex)
    time_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    ok: bool = True
    code: str = "ok"
    safety: str = "disconnected"
    target: dict = field(default_factory=dict)
    confirmed_steps: int = 0
    image_sha256: list[str] = field(default_factory=list)
    elapsed_ms: int = 0
    operation_ids: list[str] = field(default_factory=list)
    evidence_code: str = "not_requested"
    value: object = None
    frame: bytes | None = None

    def evidence(self):
        return {key: value for key, value in vars(self).items() if key not in {"frame", "value"}}


def report(result):
    data = result.evidence()
    if isinstance(result.value, (str, bool)):
        data["value"] = result.value
    print(json.dumps(data, ensure_ascii=False))
    if not result.ok:
        raise SystemExit(130 if result.code == "interrupted" else 1)


class StudioService:
    def __init__(self, device=None, operations=None, *, simulated=False, audit=False, connected=True,
                 device_factory=None):
        if simulated and isinstance(device, backend.Studio):
            raise ValueError("ADB バックエンドにモック権限は使えません")
        if device is not None and operations is None and not simulated:
            raise ValueError("実機バックエンドには永続安全台帳が必要です")
        self.device = device
        self.device_factory = device_factory
        self.operations = operations or (
            Operations(device, SafetyState(), authorised=True, simulated=True) if device else None
        )
        self.simulated = simulated
        self.audit = audit
        self.connected = connected and device is not None
        self.phase = None
        if self.operations is not None and self.operations.simulated != simulated:
            raise ValueError("操作モードと安全台帳の種類が一致しません")
        self.busy = Lock()
        self.cancelled = Event()
        self.backup = None
        self.displayed_frame = None
        if self.operations is not None:
            self.validate_binding()

    def validate_binding(self):
        if self.device is None or self.operations is None:
            raise StudioError("disconnected", "端末は未接続です")
        if self.simulated and isinstance(self.device, backend.Studio):
            raise StudioError("binding_mismatch", "実機ではモック権限を使用できません")
        self.operations.bind(self.device, self.simulated, canonical=isinstance(self.device, backend.Studio))
        return self.operations.serial

    def connect(self):
        return self.change_connection(True)

    def disconnect(self):
        return self.change_connection(False)

    def change_connection(self, connect):
        result = Result("connect" if connect else "disconnect")
        if not self.busy.acquire(blocking=False):
            result.ok, result.code = False, "device_busy"
            return result
        self.phase = "connecting" if connect else None
        self.connected = False
        self.displayed_frame = None
        try:
            if connect:
                self.check_cancelled()
                if self.device_factory is not None:
                    self.device = self.device_factory(self.cancelled.is_set)
                    self.operations = Operations(
                        self.device, SafetyState.for_device(self.device.serial),
                        authorised=self.device.key_boot_id is not None,
                    )
                serial = self.validate_binding()
                with (nullcontext() if self.simulated else backend.device_session(serial)):
                    scope = getattr(self.device, "cancellation_scope", None)
                    with scope(self.cancelled.is_set) if scope else nullcontext():
                        result.target["board"] = self.device.identify()
                        self.check_cancelled()
                self.connected = True
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            result.ok, result.code = False, backend.error_code(error)
        finally:
            if not self.connected and self.device_factory is not None:
                self.device = self.operations = None
            self.phase = None
            result.safety = self.safety_status()
            self.busy.release()
        return result

    def session_status(self):
        if self.cancelled.is_set() and self.connected:
            return "stopping"
        return self.phase or self.safety_status()

    def check_cancelled(self):
        if self.cancelled.is_set():
            raise StudioError("cancelled", "操作がキャンセルされました")

    def execute(self, request: Request) -> Result:
        operation = request.kind.value if isinstance(request, (Read, Recovery)) else type(request).__name__
        result = Result(operation)
        if isinstance(request, Stop):
            return self.stop(request, result)
        if not self.busy.acquire(blocking=False):
            result.ok, result.code = False, "device_busy"
            return result
        started = time.monotonic()
        self.flow = None
        self.audit_directory = None
        try:
            if not self.connected:
                raise StudioError("disconnected", "端末は未接続です")
            serial = self.validate_binding()
            self.phase = "busy"
            self.check_cancelled()
            with (nullcontext() if self.simulated else backend.device_session(serial)):
                scope = getattr(self.device, "cancellation_scope", None)
                with scope(self.cancelled.is_set) if scope else nullcontext():
                    result.target = {"mode": "mock" if self.simulated else "device",
                                     "board": self.device.identify()}
                    with self.operations.trace(result.run_id, result.operation_ids):
                        self.perform(request, result)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError,
                KeyboardInterrupt) as error:
            result.ok = False
            result.code = "interrupted" if isinstance(error, KeyboardInterrupt) else backend.error_code(error)
            if (isinstance(error, ConnectionError)
                    or result.code in ("device_disconnected", "input_uncertain")
                    or (isinstance(self.device, backend.Studio)
                        and result.code in ("adb_failed", "adb_timeout", "remote_failed"))):
                self.connected = False
            if isinstance(error, KeyboardInterrupt):
                self.cancelled.set()
        finally:
            try:
                self.phase = None
                self.finish(request, result, started)
            finally:
                self.busy.release()
        return result

    def stop(self, request, result):
        if not request.resume:
            self.cancelled.set()
            result.code = "stop_requested"
        elif self.busy.acquire(blocking=False):
            try:
                self.displayed_frame = None
                self.cancelled.clear()
                result.code = "stop_reset"
            finally:
                self.busy.release()
        else:
            result.ok, result.code = False, "device_busy"
        result.safety = "stopped" if self.cancelled.is_set() else self.safety_status()
        return result

    def safety_status(self):
        if self.operations is None:
            return "disconnected"
        try:
            data = self.operations.state.read()
        except (OSError, ValueError, StudioError):
            return "state_unavailable"
        state = self.operations.status(data["pending"])
        if (state == "ready" and self.connected and not self.simulated
                and not self.limited_keys_allowed()):
            return "read_only"
        return "disconnected" if not self.connected and state == "ready" else state

    def finish(self, request, result, started):
        result.safety = self.safety_status()
        result.elapsed_ms = round((time.monotonic() - started) * 1000)
        if self.flow is not None:
            result.confirmed_steps = self.flow.confirmed_steps
        if result.frame is not None:
            image_hash = digest(result.frame)
            result.image_sha256.append(image_hash)
            if result.ok and self.connected and self.limited_keys_allowed() and not self.cancelled.is_set():
                self.displayed_frame = (image_hash, time.monotonic())
        if self.operations is not None:
            try:
                data = self.operations.state.read()
                identity = (data["mono"] or {}).get("identity")
                if identity:
                    result.target["approved_identity_sha256"] = fingerprint(identity)
            except (OSError, ValueError, StudioError):
                pass
        if self.flow is not None and self.flow.evidence_failed:
            result.evidence_code = "evidence_write_failed"
        paths = []
        if self.audit_directory is not None:
            paths.append(self.audit_directory / "operation.json")
        try:
            if self.audit and isinstance(request, (Input, Tap, Theme, Scenario, Recovery)):
                paths.append(private_output(REPOSITORY / "local" / "device-data" / f"run-{result.run_id}.json"))
            if paths and result.evidence_code == "not_requested":
                result.evidence_code = "saved"
            for path in paths:
                backend.write_json(path, result.evidence())
        except (OSError, StudioError, subprocess.SubprocessError):
            result.evidence_code = "evidence_write_failed"

    def output(self, path):
        return path if self.simulated else private_output(path)

    def capture(self):
        self.check_cancelled()
        frame = self.device.screenshot()
        self.check_cancelled()
        return frame

    def limited_keys_allowed(self):
        return (isinstance(self.device, backend.Studio) and self.device.key_boot_id is not None
                and self.operations.authorised)

    def perform(self, request, result):
        navigation = (isinstance(request, Scenario) and request.edge is not None
                      and request.name is None and self.limited_keys_allowed())
        if isinstance(self.device, backend.Studio) and (
            isinstance(request, Theme) or (isinstance(request, Scenario) and not navigation)
            or (isinstance(request, Input) and not self.limited_keys_allowed())
            or (isinstance(request, Recovery) and request.kind is not RecoveryKind.INSPECT)
        ):
            self.device.require_changes_allowed()
        if isinstance(request, Read):
            self.read_request(request, result)
        elif isinstance(request, Input):
            self.validate_input(request)
            limited_keys = self.limited_keys_allowed()
            check_frame = None
            if limited_keys and request.use_displayed_frame:
                check_frame = lambda: self.require_displayed_frame(request.screen_sha256)
            self.manual(lambda: self.press(request.keys, request.hold_ms), request.screen_sha256, result,
                        limited_keys=limited_keys, check_frame=check_frame)
        elif isinstance(request, Tap):
            self.tap(request, result)
        elif isinstance(request, (Theme, Scenario)):
            self.run_workflow(request, result, navigation=navigation)
        elif isinstance(request, Backup):
            if self.simulated:
                self.backup = self.device.snapshot()
                result.value = True
            else:
                output = self.output(request.output)
                self.device.snapshot(output)
                self.audit_directory = output
        elif isinstance(request, Recovery):
            self.recover(request, result)
        elif isinstance(request, CaptureSeries):
            self.capture_series(request, result)
        else:
            raise ValueError("操作要求が不正です")

    def read_request(self, request, result):
        kind = request.kind
        if kind is ReadKind.EVIDENCE:
            output = private_output(request.output)
        else:
            output = self.output(request.output) if request.output is not None else None
        if kind is ReadKind.IDENTIFY:
            result.value = result.target["board"]
        elif kind is ReadKind.STATUS:
            result.value = {"theme": self.active_theme()}
            if not self.simulated:
                environment = self.device.screen_environment()
                result.value.update({key: environment[key] for key in ("os", "language") if key in environment})
        elif kind is ReadKind.SCREEN:
            result.frame = self.capture()
            if output is not None:
                with output.open("xb") as stream:
                    stream.write(result.frame)
        elif kind is ReadKind.THEMES:
            result.value = {"active": self.active_theme(), "themes": self.theme_names()}
            if output is not None:
                backend.write_json(output, result.value)
        elif kind is ReadKind.ENVIRONMENT:
            if output is None or self.simulated:
                raise ValueError("実機環境情報にはローカル保存先が必要です")
            backend.write_json(output, self.device.environment())
        elif kind is ReadKind.SETTINGS:
            result.value = ({"theme": self.device.theme} if self.simulated else
                            {k: self.device.read(p).decode().strip() for k, p in backend.SETTINGS.items()})
            if output is not None:
                backend.write_json(output, result.value)
        elif kind is ReadKind.VERIFY_THEME:
            if self.active_theme() != request.name:
                raise StudioError("theme_mismatch", "指定テーマへ切り替わっていません")
        elif kind is ReadKind.EVIDENCE:
            result.frame = self.capture()
            theme = self.active_theme()
            output.mkdir()
            self.audit_directory = output
            (output / "screen.png").write_bytes(result.frame)
            backend.write_json(output / "evidence.json", {"board": result.target["board"], "theme": theme,
                                                            "png_sha256": digest(result.frame)})

    def active_theme(self):
        return self.device.theme if self.simulated else self.device.read(backend.ACTIVE).decode().strip()

    def theme_names(self):
        return self.device.themes if self.simulated else self.device.themes()

    @staticmethod
    def validate_input(request):
        backend.Studio.validate_press(request.keys, request.hold_ms)

    def press(self, keys, hold_ms):
        self.device.press(keys, hold_ms)

    def tap(self, request, result):
        if request.key not in DIRECTIONS:
            raise ValueError("単発操作に対応しているのは方向キーだけです")
        if not self.limited_keys_allowed():
            raise StudioError("permission_required", "単発操作には USB 端末の指定と操作許可が必要です")
        data = self.operations.ready(limited_keys=True)
        output = self.output(request.output)
        output.mkdir()
        self.audit_directory = output
        deadline = Deadline.start(12, self.cancelled.is_set)
        with self.device.time_budget(deadline):
            before = self.capture()
            (output / "before.png").write_bytes(before)
            result.image_sha256.append(digest(before))
            deadline.remaining()
            with self.operations.operation("limited_keys", data=data):
                self.press((request.key,), 120)
            result.confirmed_steps = 1
            after = self.capture()
            (output / "after.png").write_bytes(after)
            result.frame = after

    def require_displayed_frame(self, expected):
        if self.displayed_frame is not None:
            image_hash, captured_at = self.displayed_frame
            if expected == image_hash and time.monotonic() - captured_at <= 5:
                return
        raise StudioError("stale_screen", "表示画面が古くなりました。画面を取得し直してください")

    def manual(self, action, screen, result, *, limited_keys=False, check_frame=None):
        frame = self.operations.manual(action, screen, check=self.check_cancelled,
                                       limited_keys=limited_keys, check_frame=check_frame)
        if limited_keys:
            result.frame = frame
        result.confirmed_steps = 1
        if self.simulated:
            result.frame = self.capture()
            result.value = self.device.theme

    def run_workflow(self, request, result, *, navigation=False):
        if isinstance(request, Theme) and request.profile is None:
            if self.simulated:
                action = lambda: self.device.select_theme(request.name)
            else:
                action = self.device.picker if request.name is None else None
            if action is None:
                raise ValueError("テーマ変更には適用プロファイルが必要です")
            self.manual(action, request.screen_sha256, result)
            return
        if isinstance(request, Scenario) and self.simulated and request.profile is None:
            if request.name not in (None, "input-restore") or request.edge is not None:
                raise ValueError("モック用シナリオが指定されていません")
            self.mock_scenario(result)
            return
        if request.profile is None or request.evidence is None:
            raise ValueError("画面プロファイルと証跡の保存先が必要です")
        profile = json.loads(request.profile.read_bytes())
        output = self.output(request.evidence)
        self.flow = Flow(self.device, profile, self.operations)
        options = {"timeout": request.timeout, "cancelled": self.cancelled.is_set}
        try:
            if navigation:
                self.flow.navigate(request.edge, output, **options)
            elif isinstance(request, Theme):
                self.flow.select(request.name, output, **options)
            elif request.edge is not None:
                self.flow.sequence(request.edge["from"], [request.edge], output, **options)
            else:
                plan = profile["scenarios"][request.name]
                self.flow.sequence(plan["start"], plan["steps"], output, **options)
        finally:
            if self.flow.evidence_directory == output:
                self.audit_directory = output
                result.image_sha256.extend(self.flow.image_sha256)

    def mock_scenario(self, result):
        from studio_mock import MockDevice
        original = self.device.snapshot()
        before = self.capture()
        model = MockDevice()
        model.restore(original)
        model.tap("down")
        after = model.screenshot()

        def expect(frame):
            if self.capture() != frame or self.capture() != frame:
                raise StudioError("unexpected_screen", "シナリオの画面が一致しません")

        for source, destination, action in (
            (before, after, lambda: self.press(("down",), 120)),
            (after, before, lambda: self.device.restore(original)),
        ):
            self.operations.automatic(action, recognise_source=lambda: expect(source),
                                      verify_destination=lambda: expect(destination),
                                      check=self.check_cancelled)
            result.confirmed_steps += 1
            result.image_sha256.append(digest(destination))
        result.frame = before

    def capture_series(self, request, result):
        output = self.output(request.output) if request.output is not None else None
        if output is None and not self.simulated:
            raise ValueError("実機画像の保存先が必要です")
        if output is not None:
            output.mkdir()
            self.audit_directory = output
        frames = []
        for record, png in capture_frames(self.device, request.count, request.interval, self.cancelled):
            if png is not None:
                frames.append(png)
                result.image_sha256.append(record["sha256"])
            if output is not None:
                if png is not None:
                    (output / record["file"]).write_bytes(png)
                with (output / "frames.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record) + "\n")
        result.value = frames
        result.frame = frames[-1] if frames else None

    def recover(self, request, result):
        kind = request.kind
        if kind is RecoveryKind.INSPECT:
            output = self.output(request.path)
            backend.write_json(output, self.operations.inspect(self.device.observe_recovery))
        elif kind is RecoveryKind.APPROVE:
            record = json.loads(request.record.read_bytes()) if request.record else None
            result.value = self.operations.acknowledge(request.confirmation, self.device.observe_recovery,
                                                        input_record=record)
        elif kind is RecoveryKind.RESTORE:
            if self.simulated:
                if self.backup is None:
                    raise StudioError("backup_missing", "保存状態がありません")
                self.manual(lambda: self.device.restore(self.backup), request.screen_sha256, result)
            else:
                self.device.restore_boot(request.path, request.expected, self.operations)
        elif kind is RecoveryKind.RESUME:
            self.device.recover_boot(request.path, self.operations)
        elif kind is RecoveryKind.VERIFY_MONO:
            baseline, _ = backend.load_baseline(request.path)
            report_data = request.record.read_bytes()
            verification = json.loads(report_data)
            if (not isinstance(verification, dict) or verification.get("restored_sha256") != baseline["files"]
                    or verification.get("manifest_sha256") != baseline["manifest_sha256"]
                    or not isinstance(verification.get("theme_id"), str) or not verification["theme_id"].strip()
                    or not isinstance(verification.get("method"), str) or not verification["method"].strip()
                    or any(verification.get(key) is not True
                           for key in ("boot_checked", "theme_checked", "charging_checked"))):
                raise ValueError("独立復元確認記録が不正です")
            self.operations.record_mono(baseline, {**verification, "sha256": digest(report_data)},
                                        self.device.verify_mono_baseline, manifest=request.path / "manifest.json")
