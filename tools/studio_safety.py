"""操作許可と、操作の完了を確認できるまで維持する端末別台帳。"""
from contextlib import contextmanager
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4


class StudioError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True).encode("utf-8"))


def reject_redirects(root, path):
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise StudioError("unsafe_output", "リンクや再解析ポイントを通る出力は禁止です")
    if path.resolve() != path:
        raise StudioError("unsafe_output", "出力先の実パスが一致しません")


class SafetyState:
    def __init__(self, path=None, *, repository=None, serial=None):
        self.path = path
        self.repository = repository
        self.serial = serial
        self.memory = {"version": 3, "pending": None, "mono": None, "last_recovery": None}

    @classmethod
    def for_device(cls, serial):
        repository = Path(__file__).resolve().parent.parent
        return cls(repository / "local" / "safety" / (digest(serial.encode("utf-8")) + ".json"),
                   repository=repository, serial=serial)

    def read(self):
        if self.path is None:
            return self.memory.copy()
        if self.repository is not None:
            reject_redirects(self.repository, self.path)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self.memory.copy()
        if isinstance(data, dict) and data.get("version") == 1 and set(data) == {"version", "pending", "mono"}:
            data = {**self.memory, "pending": data["pending"]}
        if isinstance(data, dict) and data.get("version") == 2 and set(data) == set(self.memory):
            data["version"] = 3
            for record in (data["pending"], data["mono"]):
                if isinstance(record, dict) and record.get("environment") is not None:
                    record["identity"] = restoration_identity(record.pop("environment"))
        if (not isinstance(data, dict) or data.get("version") != 3
                or set(data) != set(self.memory)
                or (data["pending"] is not None and not isinstance(data["pending"], dict))
                or (data["mono"] is not None and not isinstance(data["mono"], dict))):
            raise StudioError("invalid_safety_state", "安全台帳を読み取れません")
        return data

    def write(self, data):
        if self.path is None:
            self.memory = data.copy()
            return
        if self.repository is not None:
            reject_redirects(self.repository, self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.path.parent, delete=False, mode="w",
                                encoding="utf-8") as stream:
            temporary = Path(stream.name)
            try:
                json.dump(data, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                stream.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)


def restoration_identity(value):
    fields = {"board", "os", "build", "storage"}
    if (not isinstance(value, dict) or not fields <= value.keys()
            or any(not isinstance(value[key], str) or not value[key].strip() for key in fields)):
        raise StudioError("environment_unknown", "端末・OS・ストレージを検証できません")
    return {key: value[key] for key in fields}


def drawing_conditions(value):
    if (not isinstance(value, dict) or not isinstance(value.get("language"), str)
            or not value["language"].strip()
            or not isinstance(value.get("display"), dict) or not value["display"]
            or any(not isinstance(key, str) or not key.strip() or not isinstance(setting, str)
                   or not setting.strip() for key, setting in value["display"].items())):
        raise StudioError("environment_unknown", "言語・表示条件を検証できません")
    return {"language": value["language"], "display": value["display"]}


def environment_identity(value):
    return {**restoration_identity(value), **drawing_conditions(value)}


def sha256_value(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


class Operations:
    def __init__(self, backend, state, *, authorised, simulated=False):
        if simulated and getattr(backend, "physical_backend", False):
            raise ValueError("実機バックエンドではモックの操作許可を使用できません")
        if state.path is None and not simulated:
            raise ValueError("実機の操作には永続台帳が必要です")
        self.backend, self.state, self.authorised = backend, state, authorised
        self.simulated = simulated
        self.serial = getattr(backend, "serial", None)
        self.bound_state = state
        self.bound_path = state.path
        self.run_id = None
        self.operation_ids = None

    def bind(self, device, simulated, *, canonical=False):
        if (self.backend is not device or self.simulated != simulated
                or self.serial != getattr(device, "serial", None)
                or self.state is not self.bound_state or self.state.path != self.bound_path):
            raise StudioError("binding_mismatch", "端末と操作許可が一致しません")
        if not simulated:
            if not self.serial:
                raise StudioError("binding_mismatch", "端末識別子がありません")
            expected = SafetyState.for_device(self.serial)
            if (self.state.serial != self.serial or self.state.path is None
                    or (canonical and (self.state.path != expected.path
                                       or self.state.repository != expected.repository))):
                raise StudioError("binding_mismatch", "端末と永続安全台帳が一致しません")

    @contextmanager
    def trace(self, run_id, operation_ids):
        self.run_id, self.operation_ids = run_id, operation_ids
        try:
            yield
        finally:
            self.run_id = self.operation_ids = None

    def track(self, pending):
        if self.operation_ids is not None and pending["id"] not in self.operation_ids:
            self.operation_ids.append(pending["id"])

    def live_identity(self):
        board = self.backend.identify()
        environment = restoration_identity(self.backend.environment())
        if environment["board"] != board:
            raise StudioError("environment_mismatch", "端末の機種情報が一致しません")
        return environment

    def require_permission(self):
        if not self.authorised:
            raise StudioError("permission_required", "操作許可が必要です")

    def require_approval(self, data, boot_baseline):
        mono = data["mono"]
        if not mono or (boot_baseline is not None and mono["baseline"] != boot_baseline):
            raise StudioError("mono_unverified", "MONO の保全・独立復元確認が必要です")
        environment = self.live_identity()
        try:
            manifest_matches = digest(Path(mono["manifest_path"]).read_bytes()) == mono["baseline"]["manifest_sha256"]
        except FileNotFoundError:
            manifest_matches = False
        if (not manifest_matches or mono["identity"] != environment
                or mono["device"] != digest(self.backend.serial.encode())):
            data["mono"] = None
            self.state.write(data)
            raise StudioError("mono_expired", "端末環境または保全台帳が変わり、MONO 承認は失効しました")

    def ready(self, *, boot_baseline=None, limited_keys=False):
        data = self.state.read()
        if data["pending"] is not None:
            code = self.status(data["pending"])
            raise StudioError(code, "状態不明または復旧専用です。通常操作はできません")
        self.require_permission()
        if self.simulated:
            self.backend.identify()
        elif not limited_keys:
            self.require_approval(data, boot_baseline)
        return data

    @staticmethod
    def status(pending):
        if pending is None:
            return "ready"
        return pending.get("status", "state_unknown")

    @contextmanager
    def operation(self, risk, *, data, details=None):
        identity = None if self.simulated or risk == "limited_keys" else data["mono"]["identity"]
        pending = {"risk": risk, "id": uuid4().hex, "details": details, "status": "state_unknown",
                   "identity": identity}
        if self.run_id is not None:
            pending["run_id"] = self.run_id
        data["pending"] = pending
        self.state.write(data)
        self.track(pending)
        yield lambda: self.state.write(data)
        data["pending"] = None
        self.state.write(data)

    def manual(self, action, screen, *, check=None, limited_keys=False, check_frame=None):
        data = self.ready(limited_keys=limited_keys)
        if check_frame is not None:
            check_frame()
        elif (digest(self.backend.screenshot()) != screen
                or (not limited_keys and digest(self.backend.screenshot()) != screen)):
            raise StudioError("stale_screen", "確認した画面と現在画面が一致しません")
        if check is not None:
            check()
        with self.operation("limited_keys" if limited_keys else "manual", data=data):
            if check is not None:
                check()
            action()
            if check is not None:
                check()
            frame = self.backend.screenshot()
            if check is not None:
                check()
            return frame

    def automatic(self, action, *, recognise_source, verify_destination, check=None, limited_keys=False):
        data = self.ready(limited_keys=limited_keys)
        recognise_source()
        if check is not None:
            check()
        with self.operation("limited_keys" if limited_keys else "automatic", data=data):
            if check is not None:
                check()
            action()
            if check is not None:
                check()
            result = verify_destination()
            if check is not None:
                check()
            return result

    def record_mono(self, baseline, recovery_record, observe, *, manifest):
        self.require_permission()
        data = self.state.read()
        if data["pending"] is not None:
            raise StudioError("approval_unavailable", "保全確認を登録できません")
        environment = self.live_identity()
        if (restoration_identity(recovery_record["environment"]) != environment or observe() != baseline["files"]
                or observe() != baseline["files"] or self.live_identity() != environment
                or digest(manifest.read_bytes()) != baseline["manifest_sha256"]):
            raise StudioError("baseline_mismatch", "対象環境または保全データが一致しません")
        data["mono"] = {"baseline": baseline, "recovery_record": recovery_record["sha256"],
                        "theme_id": recovery_record["theme_id"], "identity": environment,
                        "manifest_path": str(manifest.resolve()),
                        "device": digest(self.backend.serial.encode())}
        self.state.write(data)

    def inspect(self, observe):
        pending = self.state.read()["pending"]
        if pending is None:
            raise StudioError("no_pending_operation", "再照合が必要な操作はありません")
        self.track(pending)
        self.backend.identify()
        observed = observe(pending)
        if observe(pending) != observed:
            raise StudioError("unstable_state", "再照合中に状態が変わりました")
        return {"status": self.status(pending), "pending": pending, "observed": observed,
                "confirmation": fingerprint([pending, observed])}

    def checked_inspection(self, confirmation, observe):
        self.require_permission()
        inspection = self.inspect(observe)
        if confirmation != inspection["confirmation"]:
            raise StudioError("reconciliation_mismatch", "再照合結果が一致しません")
        if not self.simulated:
            expected = inspection["pending"].get("identity")
            if expected is None or self.live_identity() != expected:
                raise StudioError("environment_mismatch", "中断時の端末環境を確認できません")
        return inspection

    @staticmethod
    def restore_hashes(observed):
        if observed["artifacts"]:
            raise StudioError("restore_artifacts", "復元の残留物があるため操作を再承認できません")
        if not observed["active_matches"] or any(item["state"] == "unexpected"
                                                 for item in observed["boot"].values()):
            raise StudioError("restore_unrecognised", "復元対象の状態を確認できません")
        return {path: item["sha256"] for path, item in observed["boot"].items()}

    def acknowledge(self, confirmation, observe, *, input_record=None):
        inspection = self.checked_inspection(confirmation, observe)
        data = self.state.read()
        pending = data["pending"]
        if pending["risk"] == "boot_write":
            observed = inspection["observed"]
            hashes = self.restore_hashes(observed)
            if any(item["state"] != "target" for item in observed["boot"].values()):
                pending.update(status="recovery_only", approved_hashes=hashes)
                self.state.write(data)
                return "recovery_only"
            recovered = {"id": pending["id"], "confirmation": confirmation, "result": "boot_verified"}
        else:
            if (not isinstance(input_record, dict) or input_record.get("confirmation") != confirmation
                    or input_record.get("keys_released") is not True
                    or input_record.get("processing_stopped") is not True
                    or not isinstance(input_record.get("method"), str) or not input_record["method"].strip()):
                raise StudioError("input_recovery_unverified", "キー解放と残留処理停止の確認記録が必要です")
            recovered = {"id": pending["id"], "confirmation": confirmation,
                         "result": "input_verified", "record_sha256": fingerprint(input_record)}
        if self.run_id is not None:
            recovered["run_id"] = self.run_id
            recovered["origin_run_id"] = pending.get("run_id")
        data["last_recovery"] = recovered
        data["pending"] = None
        self.state.write(data)
        return "ready"

    @contextmanager
    def resume_boot(self, data):
        pending = data["pending"]
        pending["status"] = "state_unknown"
        pending.pop("approved_hashes", None)
        if self.run_id is not None:
            pending["recovery_run_id"] = self.run_id
        self.track(pending)
        self.state.write(data)
        yield lambda: self.state.write(data)
        pending["status"] = "recovery_only"
        self.state.write(data)

    def ready_for_boot_recovery(self, baseline, observe):
        self.require_permission()
        data = self.state.read()
        pending = data["pending"]
        if self.status(pending) != "recovery_only" or pending["risk"] != "boot_write":
            raise StudioError("recovery_not_approved", "復旧専用操作の再承認が必要です")
        if not self.simulated:
            self.require_approval(data, baseline)
            if data["mono"]["identity"] != pending.get("identity"):
                raise StudioError("environment_mismatch", "中断時の端末環境を確認できません")
        hashes = self.restore_hashes(self.inspect(observe)["observed"])
        if hashes != pending.get("approved_hashes"):
            raise StudioError("reconciliation_mismatch", "復旧承認後に BMP の状態が変わりました")
        return data, hashes
