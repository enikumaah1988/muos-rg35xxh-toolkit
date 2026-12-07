"""USB直結で使うmuOS開発用CLI。既定の操作は読み取り専用。"""
import argparse
from contextlib import contextmanager
import base64
import hashlib
import json
import re
import shlex
import struct
import subprocess
import tempfile
import sys
from pathlib import Path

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


def digest(data):
    return hashlib.sha256(data).hexdigest()


class StudioError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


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


class Studio:
    def __init__(self, adb="adb", serial=None, runner=subprocess.run):
        self.adb, self.runner = adb, runner
        # -l の usb: 属性でTCP、エミュレーター、USBを識別できない端末を除外する。
        rows = self.run("devices", "-l").decode().splitlines()
        devices = [match[1] for row in rows
                   if (match := re.fullmatch(r"\s*([A-Za-z0-9_-]+)\s+device\s+(.+)", row))
                   and not match[1].startswith("emulator-")
                   and any(field.startswith("usb:") and len(field) > 4 for field in match[2].split())]
        if (serial and serial not in devices) or (not serial and len(devices) != 1):
            raise StudioError("device_selection", "対象のUSB端末を一意に選択できません")
        self.serial = serial or devices[0]

    def run(self, *args):
        return self.runner([self.adb, *args], capture_output=True, check=True, timeout=45).stdout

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
        if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR" or struct.unpack("!II", png[16:24]) != (640, 480):
            raise RuntimeError("原寸640×480のPNGを取得できません")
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

    def restore_boot(self, source, expected):
        records = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        if set(records) != {ACTIVE, *BOOT} or len(expected) != 2 or any(not re.fullmatch("[0-9a-f]{64}", value) for value in expected):
            raise ValueError("台帳または復元前SHA-256が不正です")
        active = self.read(ACTIVE)
        if digest(active) != records[ACTIVE]:
            raise RuntimeError("保全時のテーマに標準UIで戻してください")
        originals = {path: (source / Path(path).name).read_bytes() for path in BOOT}
        for i, path in enumerate(BOOT):
            if digest(originals[path]) != records[path] or digest(self.read(path)) != expected[i]:
                raise RuntimeError("復元元または現行BMPのSHA-256が一致しません")
            if len(originals[path]) < 54 or originals[path][:2] != b"BM" or struct.unpack_from("<ii", originals[path], 18) != (640, 480):
                raise RuntimeError("復元元のBMP形式が対象と一致しません")
        stage = self.shell("mktemp -d /tmp/device-studio-restore-XXXXXX").decode().strip()
        if not re.fullmatch(r"/tmp/device-studio-restore-[A-Za-z0-9]+", stage):
            raise RuntimeError("端末の一時パスが不正です")
        for i, path in enumerate(BOOT):
            staged = f"{stage}/{i}.bmp"
            self.run("-s", self.serial, "push", str(source / Path(path).name), staged)
            if digest(self.read(staged)) != records[path]:
                raise RuntimeError("転送データに差分があります")
        for i, path in enumerate(BOOT):
            staged = f"{stage}/{i}.bmp"
            check = f'[ "$(sha256sum {ACTIVE} | cut -d " " -f1)" = {records[ACTIVE]} ] && '
            check += f'[ "$(sha256sum {path} | cut -d " " -f1)" = {expected[i]} ] && '
            check += '''awk '$1=="/dev/mmcblk0p2" && $2=="/mnt/boot" && $3=="vfat" {ok=1} END {exit !ok}' /proc/mounts && '''
            temporary = f"{path}.device-studio-tmp"
            self.shell(check + f"test ! -e {temporary} && test ! -L {temporary} && "
                       f"cp {staged} {temporary} && "
                       f'[ "$(sha256sum {temporary} | cut -d " " -f1)" = {records[path]} ] && '
                       f"mv -f {temporary} {path} && sync")
        if any(digest(self.read(path)) != records[path] for path in BOOT):
            raise RuntimeError("復元後の照合に失敗しました")
        self.shell(f"rm -f {stage}/0.bmp {stage}/1.bmp && rmdir {stage}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--serial")
    parser.add_argument("--operate", action="store_true", help="指定端末への操作を許可")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("identify", "settings", "themes", "theme-picker"):
        sub.add_parser(name)
    p = sub.add_parser("theme-verify")
    p.add_argument("name")
    p = sub.add_parser("key")
    p.add_argument("key", choices=KEYS)
    for name in ("screenshot", "backup", "evidence", "restore-boot"):
        p = sub.add_parser(name)
        p.add_argument("path", type=Path)
        if name == "restore-boot":
            p.add_argument("--expect", nargs=2, required=True, metavar="SHA256")
    args = parser.parse_args()
    if args.command in ("key", "theme-picker", "restore-boot") and not (args.operate and args.serial):
        parser.error("操作には --serial と --operate が必要です")
    device = Studio(args.adb, args.serial)
    with device_session(device.serial):
        dispatch(args, device)


def dispatch(args, device):
    board = device.identify()
    if args.command == "identify":
        print(board)
    elif args.command == "settings":
        print(json.dumps({k: device.read(p).decode().strip() for k, p in SETTINGS.items()}, ensure_ascii=False))
    elif args.command == "themes":
        print(json.dumps({"active": device.read(ACTIVE).decode().strip(), "themes": device.themes()}, ensure_ascii=False))
    elif args.command == "theme-verify":
        if device.read(ACTIVE).decode().strip() != args.name:
            raise RuntimeError("指定テーマへ切り替わっていません")
        print(args.name)
    elif args.command == "theme-picker":
        device.picker()
    elif args.command == "key":
        device.key(args.key)
    elif args.command == "screenshot":
        png = device.screenshot()
        with args.path.open("xb") as f:
            f.write(png)
    elif args.command == "backup":
        device.snapshot(args.path)
    elif args.command == "restore-boot":
        device.restore_boot(args.path, args.expect)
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
