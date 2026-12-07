"""操作許可と、操作の完了を確認できるまで維持する端末別台帳。"""
from contextlib import contextmanager
import hashlib
import json
import os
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


class SafetyState:
    def __init__(self, path=None):
        self.path = path
        self.memory = {"version": 1, "pending": None, "mono": None}

    @classmethod
    def for_device(cls, serial):
        return cls(Path(__file__).resolve().parent.parent / "local" / "safety" /
                   (digest(serial.encode("utf-8")) + ".json"))

    def read(self):
        if self.path is None:
            return self.memory.copy()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self.memory.copy()
        if (not isinstance(data, dict) or data.get("version") != 1
                or set(data) != set(self.memory)
                or (data["pending"] is not None and not isinstance(data["pending"], dict))
                or (data["mono"] is not None and not isinstance(data["mono"], dict))):
            raise StudioError("invalid_safety_state", "安全台帳を読み取れません")
        return data

    def write(self, data):
        if self.path is None:
            self.memory = data.copy()
            return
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


class Operations:
    def __init__(self, backend, state, *, authorised, simulated=False):
        if state.path is None and not simulated:
            raise ValueError("実機の操作には永続台帳が必要です")
        self.backend, self.state, self.authorised = backend, state, authorised
        self.simulated = simulated

    def ready(self, *, boot_baseline=None):
        data = self.state.read()
        if data["pending"] is not None:
            raise StudioError("state_unknown", "状態不明です。再照合と再承認が必要です")
        if not self.authorised:
            raise StudioError("permission_required", "操作許可が必要です")
        if not self.simulated:
            if not data["mono"] or (boot_baseline is not None
                                    and data["mono"]["baseline"] != boot_baseline):
                raise StudioError("mono_unverified", "MONO の保全・独立復元確認が必要です")
        self.backend.identify()
        return data

    @contextmanager
    def operation(self, risk, *, data, details=None):
        pending = {"risk": risk, "id": uuid4().hex, "details": details}
        data["pending"] = pending
        self.state.write(data)

        def checkpoint():
            self.state.write(data)

        yield checkpoint
        data["pending"] = None
        self.state.write(data)

    def manual(self, action, screen):
        data = self.ready()
        if digest(self.backend.screenshot()) != screen or digest(self.backend.screenshot()) != screen:
            raise StudioError("stale_screen", "確認した画面と現在画面が一致しません")
        with self.operation("manual", data=data):
            action()
            self.backend.screenshot()

    def automatic(self, action, *, recognise_source, verify_destination):
        data = self.ready()
        recognise_source()
        with self.operation("automatic", data=data):
            action()
            return verify_destination()

    def record_mono(self, baseline, recovery_record, observe):
        data = self.state.read()
        if not self.authorised or data["pending"] is not None:
            raise StudioError("approval_unavailable", "保全確認を登録できません")
        self.backend.identify()
        if observe() != baseline or observe() != baseline:
            raise StudioError("baseline_mismatch", "現在の MONO と保全内容が一致しません")
        data["mono"] = {"baseline": baseline, "recovery_record": recovery_record}
        self.state.write(data)

    def inspect(self, observe):
        pending = self.state.read()["pending"]
        if pending is None:
            raise StudioError("no_pending_operation", "再照合が必要な操作はありません")
        self.backend.identify()
        observed = observe(pending)
        if observe(pending) != observed:
            raise StudioError("unstable_state", "再照合中に状態が変わりました")
        return {"pending": pending, "observed": observed,
                "confirmation": fingerprint([pending, observed])}

    def acknowledge(self, confirmation, observe):
        if not self.authorised:
            raise StudioError("permission_required", "再承認には操作許可が必要です")
        inspection = self.inspect(observe)
        if confirmation != inspection["confirmation"]:
            raise StudioError("reconciliation_mismatch", "再照合結果が一致しません")
        observed = inspection["observed"]
        if observed.get("artifacts"):
            raise StudioError("restore_artifacts", "復元の残留物があるため操作を再承認できません")
        if (not observed.get("active_matches", True)
                or any(item["state"] == "unexpected" for item in observed.get("boot", {}).values())):
            raise StudioError("restore_unrecognised", "復元対象の状態を確認できません")
        data = self.state.read()
        data["pending"] = None
        self.state.write(data)
