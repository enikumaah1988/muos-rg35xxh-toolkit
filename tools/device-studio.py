"""USB直結で使うmuOS開発用CLI。既定の操作は読み取り専用。"""
import argparse
from contextlib import contextmanager
import base64
import json
import re
import shlex
import struct
import subprocess
import tempfile
import sys
from pathlib import Path
from uuid import uuid4

from studio_io import decode_screen, private_output
from studio_safety import Operations, SafetyState, StudioError, digest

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
KEYS = ("up", "down", "left", "right", "a", "b", "x", "y", "menu")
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
        print(json.dumps({"ok": False, "code": code}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(130 if code == "interrupted" else 1) from None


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


BOOT_MOUNT = """awk '$1=="/dev/mmcblk0p2" && $2=="/mnt/boot" && $3=="vfat" {ok=1} END {exit !ok}' /proc/mounts"""


class Studio:
    def __init__(self, adb="adb", serial=None, runner=subprocess.run, *, environment_probe=None):
        self.adb, self.runner = adb, runner
        self.environment_probe = environment_probe
        self.deadline = None
        # -l の usb: 属性でTCP、エミュレーター、USBを識別できない端末を除外する。
        rows = self.run("devices", "-l").decode().splitlines()
        devices = [match[1] for row in rows
                   if (match := re.fullmatch(r"\s*([A-Za-z0-9_-]+)\s+device\s+(.+)", row))
                   and not match[1].startswith("emulator-")
                   and any(field.startswith("usb:") and len(field) > 4 for field in match[2].split())]
        if (serial and serial not in devices) or (not serial and len(devices) != 1):
            raise StudioError("device_selection", "対象のUSB端末を一意に選択できません")
        self.serial = serial or devices[0]

    def environment(self):
        if self.environment_probe is None:
            raise StudioError("environment_unknown", "OS・SD 構成・表示条件の取得方法が未検証です")
        return self.environment_probe(self)

    @contextmanager
    def time_budget(self, deadline):
        previous = self.deadline
        self.deadline = deadline
        try:
            yield
        finally:
            self.deadline = previous

    def run(self, *args):
        deadline = self.deadline
        timeout = min(45, deadline.remaining()) if deadline is not None else 45
        result = self.runner([self.adb, *args], capture_output=True, check=True, timeout=timeout)
        if deadline is not None:
            deadline.remaining()
        return result.stdout

    def shell(self, command):
        raw = self.run("-s", self.serial, "shell", "( " + command + " ) && printf '\\n" + MARK + "\\n'")
        report = raw.replace(b"\r", b"")
        body, mark, remainder = report.rpartition(("\n" + MARK + "\n").encode())
        if not mark or remainder:
            raise StudioError("remote_failed", "ADB上の操作に失敗しました")
        return body

    def input_shell(self, command):
        try:
            self.shell(command)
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
        payload = self.shell(
            'f=$(mktemp /tmp/device-studio-cap-XXXXXX) || exit 1; trap \'rm -f "$f"\' EXIT; '
            'fbgrab -a -w 640 -h 480 "$f" >/dev/null 2>&1 && base64 "$f"'
        )
        png = base64.b64decode(b"".join(payload.split()), validate=True)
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
        self.input_shell(
            'set -- $(pidof muinput); [ "$#" -eq 1 ] || exit 1; '
            'exe=$(readlink "/proc/$1/exe"); case "$exe" in /opt/muos/*) ;; *) exit 1 ;; esac; '
            f'test -S /run/muinput/remote.sock && release={up} && '
            """trap '"$exe" --send "$release" >/dev/null 2>&1' EXIT && """
            "trap 'exit 129' HUP && trap 'exit 130' INT && trap 'exit 143' TERM && "
            f'"$exe" --send {down} && sleep {hold_ms / 1000:.3f} && '
            '"$exe" --send "$release" && trap - EXIT'
        )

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
        self.shell(f"umask 077 && mkdir {stage}")
        for i, (path, entry) in enumerate(files.items()):
            if current[path] == entry["target"]:
                entry["phase"] = "verified"
                checkpoint()
                continue
            staged = f"{stage}/{i}.bmp"
            entry["phase"] = "staging"
            checkpoint()
            self.run("-s", self.serial, "push", str(local / f"{i}.bmp"), staged)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--serial")
    parser.add_argument("--operate", action="store_true", help="指定端末への操作を許可")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("identify", "theme-picker"):
        sub.add_parser(name)
    for name in ("settings", "themes", "inspect-recovery"):
        sub.add_parser(name).add_argument("path", type=Path)
    sub.choices["theme-picker"].add_argument("--screen-sha256", required=True)
    p = sub.add_parser("verify-mono")
    p.add_argument("backup", type=Path)
    p.add_argument("--recovery-record", type=Path, required=True)
    p.add_argument("--confirm-independent-recovery", action="store_true", required=True)
    sub.add_parser("recover-boot").add_argument("backup", type=Path)
    p = sub.add_parser("approve-recovery")
    p.add_argument("confirmation")
    p.add_argument("--input-record", type=Path)
    p = sub.add_parser("theme-verify")
    p.add_argument("name")
    p = sub.add_parser("key")
    p.add_argument("key", choices=KEYS)
    p.add_argument("--screen-sha256", required=True)
    for name in ("screenshot", "backup", "evidence", "restore-boot"):
        p = sub.add_parser(name)
        p.add_argument("path", type=Path)
        if name == "restore-boot":
            p.add_argument("--expect", nargs=2, required=True, metavar="SHA256")
    args = parser.parse_args()
    if args.command in ("key", "theme-picker", "restore-boot", "recover-boot", "verify-mono", "approve-recovery") and not (args.operate and args.serial):
        parser.error("操作には --serial と --operate が必要です")
    if hasattr(args, "path") and args.command != "restore-boot":
        args.path = private_output(args.path)
    device = Studio(args.adb, args.serial)
    with device_session(device.serial):
        dispatch(args, device, Operations(device, SafetyState.for_device(device.serial),
                                          authorised=args.operate and bool(args.serial)))


def dispatch(args, device, operations):
    board = device.identify()
    if args.command == "identify":
        print(board)
    elif args.command == "settings":
        write_json(args.path, {k: device.read(p).decode().strip() for k, p in SETTINGS.items()})
    elif args.command == "themes":
        write_json(args.path, {"active": device.read(ACTIVE).decode().strip(), "themes": device.themes()})
    elif args.command == "theme-verify":
        if device.read(ACTIVE).decode().strip() != args.name:
            raise RuntimeError("指定テーマへ切り替わっていません")
        print("ok")
    elif args.command == "theme-picker":
        operations.manual(device.picker, args.screen_sha256)
    elif args.command == "key":
        operations.manual(lambda: device.key(args.key), args.screen_sha256)
    elif args.command == "screenshot":
        png = device.screenshot()
        with args.path.open("xb") as f:
            f.write(png)
    elif args.command == "backup":
        device.snapshot(args.path)
    elif args.command == "restore-boot":
        device.restore_boot(args.path, args.expect, operations)
    elif args.command == "recover-boot":
        device.recover_boot(args.backup, operations)
    elif args.command == "verify-mono":
        baseline, _ = load_baseline(args.backup)
        report = args.recovery_record.read_bytes()
        verification = json.loads(report)
        if (not isinstance(verification, dict) or verification.get("restored_sha256") != baseline["files"]
                or verification.get("manifest_sha256") != baseline["manifest_sha256"]
                or not isinstance(verification.get("theme_id"), str) or not verification["theme_id"].strip()
                or verification.get("boot_checked") is not True
                or verification.get("theme_checked") is not True
                or verification.get("charging_checked") is not True
                or not isinstance(verification.get("method"), str) or not verification["method"].strip()):
            raise ValueError("独立復元記録のハッシュ、確認項目、または手順が不正です")
        operations.record_mono(baseline, {**verification, "sha256": digest(report)},
                               device.verify_mono_baseline, manifest=args.backup / "manifest.json")
    elif args.command == "inspect-recovery":
        write_json(args.path, operations.inspect(device.observe_recovery))
    elif args.command == "approve-recovery":
        record = json.loads(args.input_record.read_bytes()) if args.input_record else None
        print(operations.acknowledge(args.confirmation, device.observe_recovery, input_record=record))
    elif args.command == "evidence":
        png = device.screenshot()
        theme = device.read(ACTIVE).decode().strip()
        args.path.mkdir()
        (args.path / "screen.png").write_bytes(png)
        (args.path / "evidence.json").write_text(
            json.dumps({"board": board, "theme": theme, "png_sha256": digest(png)}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    cli(main)
