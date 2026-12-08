"""USB直結で使うmuOS開発用CLI。既定の操作は読み取り専用。"""
from contextlib import contextmanager
import base64
import json
import re
import shlex
import struct
import subprocess
import tempfile
import time
import sys
from pathlib import Path
from uuid import uuid4
from typing import NotRequired, Protocol, TypedDict

from studio_io import NO_CONSOLE, decode_screen
from studio_environment import BOOT_SOURCE, read_environment
from studio_safety import StudioError, digest

ACTIVE = "/opt/muos/config/theme/active"
BOOT = ("/mnt/boot/bootlogo.bmp", "/mnt/boot/bat/battery_charge.bmp")
SETTINGS = {
    "theme": ACTIVE,
    "font": "/opt/muos/config/settings/advanced/font",
    "footer-glyph": "/opt/muos/config/settings/theme/glyph_size_footer",
    "power-confirmation-bypass": "/opt/muos/config/settings/advanced/trust_power",
    "colour-mode": "/opt/muos/config/settings/colour/schedule_mode",
    "colour-sunrise": "/opt/muos/config/settings/colour/sunrise_temp",
    "colour-sunset": "/opt/muos/config/settings/colour/sunset_temp",
    "colour-sunrise-time": "/opt/muos/config/settings/colour/sunrise_time",
    "colour-sunset-time": "/opt/muos/config/settings/colour/sunset_time",
}
KEYS = ("up", "down", "left", "right", "a", "b", "x", "y", "menu",
        "select", "start", "l1", "l2", "r1", "r2")
MARK = "__DEVICE_STUDIO_OK__"


@contextmanager
def device_session(serial):
    # OSがプロセス終了時にロックを解放する。ロックファイルは削除しない。
    lock = Path(tempfile.gettempdir()) / ("muos-studio-" + digest(serial.encode()) + ".lock")
    with lock.open("a+b") as handle:
        handle.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise StudioError("device_busy", "同じ端末を別の処理が使用中です") from error
        yield


def error_code(error):
    if isinstance(error, StudioError):
        return error.code
    if isinstance(error, subprocess.TimeoutExpired):
        return "adb_timeout"
    if isinstance(error, subprocess.CalledProcessError):
        return "adb_failed"
    if isinstance(error, (ValueError, KeyError, TypeError)):
        return "invalid_data"
    if isinstance(error, OSError):
        return "io_failed"
    return "operation_failed"


def cli(entry):
    try:
        entry()
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        code = "interrupted" if isinstance(error, KeyboardInterrupt) else error_code(error)
        from studio_service import Result, report
        report(Result("cli", ok=False, code=code))


def load_baseline(source):
    manifest = (source / "manifest.json").read_bytes()
    records = json.loads(manifest)
    if not isinstance(records, dict) or set(records) != {ACTIVE, *BOOT}:
        raise ValueError("保全台帳の対象が不正です")
    originals = {path: (source / Path(path).name).read_bytes() for path in records}
    if any(digest(value) != records[path] for path, value in originals.items()):
        raise ValueError("保全データと台帳のSHA-256が一致しません")
    if not originals[ACTIVE].decode("utf-8").strip():
        raise ValueError("基準テーマの active 値が空です")
    for path in BOOT:
        validate_bmp(originals[path])
    return {"files": records, "manifest_sha256": digest(manifest)}, originals


def validate_bmp(data):
    if len(data) < 54 or data[:2] != b"BM":
        raise ValueError("BMP ヘッダーが不正です")
    size, reserved, offset = struct.unpack_from("<III", data, 2)
    dib, width, height, planes, depth, compression, pixels = struct.unpack_from("<IiiHHII", data, 14)
    payload = ((width * depth + 31) // 32) * 4 * abs(height)
    if (size != len(data) or reserved != 0 or dib not in (40, 108, 124) or offset < 14 + dib
            or width != 640 or abs(height) != 480 or planes != 1 or depth not in (24, 32)
            or compression != 0 or pixels not in (0, payload) or offset + payload != size):
        raise ValueError("非圧縮 640×480 BMP の形式または画素データが不正です")


BOOT_MOUNT = f"""awk '$1=="{BOOT_SOURCE}" && $2=="/mnt/boot" && $3=="vfat" {{ok=1}} END {{exit !ok}}' /proc/mounts"""


class EnvironmentObservation(TypedDict):
    board: str
    os: str
    build: str
    storage: str
    language: NotRequired[str]
    display: NotRequired[dict[str, str]]


class EnvironmentProbe(Protocol):
    def __call__(self, device: "Studio") -> EnvironmentObservation:
        ...


def run_cancellable(argv, timeout, cancelled):
    until = time.monotonic() + timeout
    if cancelled():
        raise StudioError("cancelled", "操作がキャンセルされました")
    # 子プロセスの終了後もパイプを保持する別プロセスの影響を受けない。
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(argv, stdout=stdout, stderr=stderr, creationflags=NO_CONSOLE)
        try:
            while True:
                if cancelled():
                    raise StudioError("cancelled", "操作がキャンセルされました")
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    process.wait(timeout=min(remaining, 0.1))
                    break
                except subprocess.TimeoutExpired:
                    continue
            if cancelled():
                raise StudioError("cancelled", "操作がキャンセルされました")
            if time.monotonic() >= until:
                raise subprocess.TimeoutExpired(argv, timeout)
            stdout.seek(0)
            output = stdout.read()
            if process.returncode:
                stderr.seek(0)
                raise subprocess.CalledProcessError(process.returncode, argv, output, stderr.read())
            return output
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=1)


class Studio:
    physical_backend = True

    def __init__(self, adb="adb", serial=None, runner=subprocess.run, *,
                 environment_probe: EnvironmentProbe | None = None, allow_keys=False, cancelled=None):
        if allow_keys and not serial:
            raise StudioError("permission_required", "キー入力には明示した端末が必要です")
        self.adb, self.runner = adb, runner
        self.environment_probe = environment_probe
        self.deadline = None
        self.cancelled = cancelled
        self.serial, self.transport_id = self.usb_binding(serial)
        self.key_boot_id = None
        if allow_keys:
            self.identify()
            boot_id = self.shell("cat /proc/sys/kernel/random/boot_id").decode("ascii").strip()
            if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot_id):
                raise StudioError("device_selection", "端末の起動識別子を確認できません")
            self.key_boot_id = boot_id

    def usb_binding(self, requested):
        try:
            rows = self.run("devices", "-l").decode("utf-8").splitlines()
            usb = self.run("-d", "get-serialno").decode("ascii").strip()
            matching = [row.split() for row in rows if row.split() and row.split()[0] == usb]
            if (not re.fullmatch(r"[A-Za-z0-9_-]+", usb) or usb.startswith("emulator-")
                    or (requested is not None and requested != usb) or len(matching) != 1
                    or matching[0][1:2] != ["device"]):
                raise ValueError("USB 対象を一意に確認できません")
            ids = [field.removeprefix("transport_id:") for field in matching[0][2:]
                   if field.startswith("transport_id:")]
            if len(ids) != 1 or not re.fullmatch(r"[1-9][0-9]*", ids[0]):
                raise ValueError("transport ID を確認できません")
            if self.run("-t", ids[0], "get-serialno").decode("ascii").strip() != usb:
                raise ValueError("transport ID と USB 選択が一致しません")
            return usb, ids[0]
        except (UnicodeError, ValueError, subprocess.CalledProcessError) as error:
            raise StudioError("device_selection", "対象のUSB端末を一意に選択できません") from error

    def require_connection(self):
        try:
            binding = self.usb_binding(self.serial)
        except StudioError as error:
            if error.code != "device_selection":
                raise
            raise StudioError("device_disconnected", "選択済みのUSB接続を確認できません") from error
        if binding != (self.serial, self.transport_id):
            raise StudioError("device_disconnected", "接続が変更されました。端末を選択し直してください")

    def environment(self):
        return (self.environment_probe or read_environment)(self)

    def screen_environment(self):
        if self.environment_probe is not None:
            return self.environment_probe(self)
        return read_environment(self, include_storage=False)

    def require_changes_allowed(self):
        if self.physical_backend:
            raise StudioError("phase_read_only", "Phase 2 の実機操作は読み取り専用です")

    @contextmanager
    def time_budget(self, deadline):
        previous = self.deadline
        self.deadline = deadline
        try:
            yield
        finally:
            self.deadline = previous

    @contextmanager
    def cancellation_scope(self, cancelled):
        previous = self.cancelled
        self.cancelled = cancelled
        try:
            yield
        finally:
            self.cancelled = previous

    def run(self, *args):
        deadline = self.deadline
        timeout = min(45, deadline.remaining()) if deadline is not None else 45
        argv = [self.adb, *args]
        if self.cancelled and self.cancelled():
            raise StudioError("cancelled", "操作がキャンセルされました")
        if self.cancelled and self.runner is subprocess.run:
            output = run_cancellable(argv, timeout, self.cancelled)
        else:
            output = self.runner(argv, capture_output=True, check=True, timeout=timeout,
                                 creationflags=NO_CONSOLE).stdout
        if self.cancelled and self.cancelled():
            raise StudioError("cancelled", "操作がキャンセルされました")
        if deadline is not None:
            deadline.remaining()
        return output

    def shell(self, command):
        self.require_connection()
        raw = self.run("-t", self.transport_id, "shell", "( " + command + " ) && printf '\\n" + MARK + "\\n'")
        report = raw.replace(b"\r", b"")
        body, mark, remainder = report.rpartition(("\n" + MARK + "\n").encode())
        if not mark or remainder:
            raise StudioError("remote_failed", "ADB上の操作に失敗しました")
        return body

    def input_shell(self, command):
        self.require_changes_allowed()
        self._send_input(command)

    def _send_input(self, command):
        try:
            self.shell(command)
        except ConnectionError:
            raise
        except StudioError as error:
            if error.code == "device_disconnected":
                raise
            raise StudioError("input_uncertain", "端末操作の完了を確認できません") from error
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            # 端末側で実行済みの可能性があるため、呼び出し側は再送しない。
            raise StudioError("input_uncertain", "端末操作の完了を確認できません") from error

    def identify(self):
        board = self.shell("cat /opt/muos/device/config/board/name").decode().strip()
        if board != "rg35xx-h":
            raise RuntimeError("RG35XX Hを確認できません")
        return board

    def read(self, path):
        return base64.b64decode(b"".join(self.shell("base64 " + shlex.quote(path)).split()), validate=True)

    def screenshot(self):
        payload = self.shell("set -o pipefail && fbgrab -a -w 640 -h 480 /dev/stdout 2>&- | base64")
        try:
            encoded = b"".join(payload.splitlines())
            png = base64.b64decode(encoded, validate=True)
            if base64.b64encode(png) != encoded:
                raise ValueError("Base64 の表記が不正です")
        except ValueError as error:
            raise StudioError("invalid_png", "画面データの Base64 が不正です") from error
        decode_screen(png)
        return png

    def key(self, key):
        self.press([key], 120)

    @staticmethod
    def validate_press(keys, hold_ms):
        if not 1 <= len(keys) <= 3 or len(set(keys)) != len(keys) or any(key not in KEYS for key in keys):
            raise ValueError("対応外または重複したキーです")
        if type(hold_ms) is not int or not 30 <= hold_ms <= 1000:
            raise ValueError("長押し時間は30〜1000msです")

    def press(self, keys, hold_ms):
        self.validate_press(keys, hold_ms)
        down = shlex.quote("\n".join(f"{key} 1" for key in keys))
        up = shlex.quote("\n".join(f"{key} 0" for key in keys))
        # まとめて送信し、通常の成功はキー解放の成功まで確認する。
        command = (
            'set -- $(pidof muinput); [ "$#" -eq 1 ] || exit 1; '
            'exe=$(readlink "/proc/$1/exe"); case "$exe" in /opt/muos/*) ;; *) exit 1 ;; esac; '
            f'test -S /run/muinput/remote.sock && release={up} && '
            """trap '"$exe" --send "$release" >/dev/null 2>&1' EXIT && """
            "trap 'exit 129' HUP && trap 'exit 130' INT && trap 'exit 143' TERM && "
            f'"$exe" --send {down} && sleep {hold_ms / 1000:.3f} && '
            '"$exe" --send "$release" && trap - EXIT'
        )

        if self.physical_backend and self.key_boot_id is not None:
            # transport の再照合に加え、送信先のシェル内で起動識別子と機種を検査する。
            self._send_input(
                'test "$(cat /proc/sys/kernel/random/boot_id)" = '
                f'{shlex.quote(self.key_boot_id)} && '
                'test "$(cat /opt/muos/device/config/board/name)" = rg35xx-h && '
                f'( {command} )'
            )
        else:
            self.input_shell(command)

    def picker(self):
        self.input_shell("pidof muxlaunch >/dev/null && . /opt/muos/script/var/service.sh && FRONTEND restart muxtheme")

    def themes(self):
        data = self.shell(
            """for d in /run/muos/storage/theme/*; do
            [ -d "$d" ] && [ -f "$d/version.txt" ] || continue
            case "${d##*/}" in active|override) continue ;; esac; printf '%s\\n' "${d##*/}"
            done"""
        )
        return data.decode().splitlines()

    def snapshot(self, out):
        paths = (ACTIVE, *BOOT)
        gathered = {path: self.read(path) for path in paths}
        if any(self.read(path) != value for path, value in gathered.items()):
            raise RuntimeError("取得中に対象ファイルが変わりました")
        out.mkdir()
        records = {}
        for path, data in gathered.items():
            name = Path(path).name
            (out / name).write_bytes(data)
            records[path] = digest(data)
        (out / "manifest.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")

    def baseline(self):
        return {path: digest(self.read(path)) for path in (ACTIVE, *BOOT)}

    def observe_recovery(self, pending):
        observed = {"screen": digest(self.screenshot()), "active": digest(self.read(ACTIVE))}
        if pending["risk"] != "boot_write":
            return observed
        details = pending["details"]
        stage = self.restore_stage(details["transaction"])
        self.shell(BOOT_MOUNT)
        current = {path: digest(self.read(path)) for path in BOOT}
        observed["boot"] = {
            path: {"sha256": sha, "state": (
                "target" if sha == details["files"][path]["target"]
                else "previous" if sha == details["files"][path]["previous"]
                else "unexpected")}
            for path, sha in current.items()
        }
        observed["active_matches"] = observed["active"] == details["active"]
        observed["partial"] = {entry["state"] for entry in observed["boot"].values()} == {"target", "previous"}
        observed["artifacts"] = [path for path in (stage, *(p + ".device-studio-tmp" for p in BOOT))
                                 if self.remote_exists(path)]
        return observed

    def remote_exists(self, path):
        response = self.shell(f'if test -e {path} || test -L {path}; then printf yes; else printf no; fi')
        if response not in (b"yes", b"no"):
            raise StudioError("restore_probe", "一時ファイルの有無を確認できません")
        return response == b"yes"

    @staticmethod
    def restore_stage(transaction):
        if not re.fullmatch(r"[0-9a-f]{32}", transaction):
            raise ValueError("復元ジャーナルの識別子が不正です")
        return "/tmp/device-studio-restore-" + transaction

    def verify_mono_baseline(self):
        self.shell(BOOT_MOUNT)
        return self.baseline()

    def restore_boot(self, source, expected, operations):
        self.require_changes_allowed()
        if operations.backend is not self:
            raise StudioError("binding_mismatch", "復元対象と操作許可が一致しません")
        if len(expected) != 2 or any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in expected):
            raise ValueError("復元前SHA-256が不正です")
        baseline, originals = load_baseline(source)
        records = baseline["files"]
        data = operations.ready(boot_baseline=baseline)
        self.shell(BOOT_MOUNT)
        current = self.baseline()
        if current[ACTIVE] != records[ACTIVE] or any(current[p] != sha for p, sha in zip(BOOT, expected)):
            raise StudioError("baseline_mismatch", "現在のテーマまたは BMP が確認時と一致しません")
        if any(self.remote_exists(p + ".device-studio-tmp") for p in BOOT):
            raise StudioError("restore_artifacts", "既存の復元一時ファイルがあります")
        if current == records:
            return
        details = {"transaction": uuid4().hex, "active": records[ACTIVE],
                   "manifest_sha256": baseline["manifest_sha256"], "files": {
                       path: {"previous": current[path], "target": records[path], "phase": "planned"}
                       for path in BOOT
                   }}
        with operations.operation("boot_write", data=data, details=details) as checkpoint:
            self.restore_from_bytes(originals, details, current, checkpoint)

    def recover_boot(self, source, operations):
        self.require_changes_allowed()
        if operations.backend is not self:
            raise StudioError("binding_mismatch", "復旧対象と操作許可が一致しません")
        baseline, originals = load_baseline(source)
        data, current = operations.ready_for_boot_recovery(baseline, self.observe_recovery)
        details = data["pending"]["details"]
        if (baseline["manifest_sha256"] != details.get("manifest_sha256")
                or baseline["files"][ACTIVE] != details["active"]
                or any(baseline["files"][p] != details["files"][p]["target"] for p in BOOT)):
            raise StudioError("baseline_mismatch", "復旧元が中断時の保全データと一致しません")
        with operations.resume_boot(data) as checkpoint:
            self.restore_from_bytes(originals, details, current, checkpoint)

    def restore_from_bytes(self, originals, details, current, checkpoint):
        with tempfile.TemporaryDirectory() as directory:
            # 検証したバイト列を送信し、元ファイルの差し替えを反映しない。
            local = Path(directory)
            for i, path in enumerate(BOOT):
                (local / f"{i}.bmp").write_bytes(originals[path])
            self.apply_restore(self.restore_stage(details["transaction"]), local,
                               details["files"], details["active"], current, checkpoint)

    def apply_restore(self, stage, local, files, active, current, checkpoint):
        self.require_changes_allowed()
        self.shell(f"umask 077 && mkdir {stage}")
        for i, (path, entry) in enumerate(files.items()):
            if current[path] == entry["target"]:
                entry["phase"] = "verified"
                checkpoint()
                continue
            staged = f"{stage}/{i}.bmp"
            entry["phase"] = "staging"
            checkpoint()
            self.require_connection()
            self.run("-t", self.transport_id, "push", str(local / f"{i}.bmp"), staged)
            if digest(self.read(staged)) != entry["target"]:
                raise StudioError("restore_transfer", "転送データに差分があります")
            entry["phase"] = "staged"
            checkpoint()
        for i, (path, entry) in enumerate(files.items()):
            if entry["phase"] == "verified":
                continue
            temporary = f"{path}.device-studio-tmp"
            staged = f"{stage}/{i}.bmp"
            check = (f'{BOOT_MOUNT} && [ "$(sha256sum {ACTIVE} | cut -d " " -f1)" = {active} ] && '
                     f'[ "$(sha256sum {path} | cut -d " " -f1)" = {current[path]} ]')
            entry["phase"] = "replacing"
            checkpoint()
            self.shell(check + f" && test ! -e {temporary} && test ! -L {temporary} && "
                       f"cp {staged} {temporary} && "
                       f'[ "$(sha256sum {temporary} | cut -d " " -f1)" = {entry["target"]} ] && '
                       f"mv -f {temporary} {path} && sync")
            if digest(self.read(path)) != entry["target"]:
                raise StudioError("restore_verify", "復元後の照合に失敗しました")
            entry["phase"] = "verified"
            checkpoint()
        if self.baseline() != {ACTIVE: active, **{p: f["target"] for p, f in files.items()}}:
            raise StudioError("restore_verify", "復元後の全体照合に失敗しました")
        self.shell(f"rm -f {stage}/0.bmp {stage}/1.bmp && rmdir {stage}")
        if self.remote_exists(stage) or any(self.remote_exists(p + ".device-studio-tmp") for p in BOOT):
            raise StudioError("restore_artifacts", "復元の一時ファイルが残っています")


def write_json(path, value):
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.write("\n")
