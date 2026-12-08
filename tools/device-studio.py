"""Device Studio の端末 CLI。"""
import argparse
import subprocess
from pathlib import Path

from studio_device import (
    ACTIVE, BOOT, KEYS, MARK, Studio, cli, device_session, error_code, load_baseline,
)
from studio_io import private_output
from studio_safety import Operations, SafetyState, StudioError, digest
from studio_service import DIRECTIONS, Backup, Input, Read, ReadKind, Recovery, RecoveryKind, StudioService, Tap, Theme, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--serial")
    parser.add_argument("--operate", action="store_true", help="指定端末への操作を許可")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("identify", "theme-picker"):
        sub.add_parser(name)
    for name in ("settings", "themes", "environment", "inspect-recovery"):
        sub.add_parser(name).add_argument("path", type=Path)
    sub.choices["theme-picker"].add_argument("--screen-sha256", required=True)
    p = sub.add_parser("theme-verify")
    p.add_argument("name")
    p = sub.add_parser("key")
    p.add_argument("key", choices=KEYS)
    p.add_argument("--screen-sha256", required=True)
    p = sub.add_parser("tap", help="方向キーを1回送り、前後の画面を保存")
    p.add_argument("key", choices=DIRECTIONS)
    p.add_argument("path", type=Path)
    for name in ("screenshot", "backup", "evidence"):
        sub.add_parser(name).add_argument("path", type=Path)
    args = parser.parse_args()
    if args.command in ("key", "tap", "theme-picker") and not (args.operate and args.serial):
        parser.error("操作には --serial と --operate が必要です")
    if hasattr(args, "path"):
        args.path = private_output(args.path)
    device = Studio(args.adb, args.serial, allow_keys=args.command in ("key", "tap") and args.operate)
    operations = Operations(device, SafetyState.for_device(device.serial),
                            authorised=args.operate and bool(args.serial))
    report(StudioService(device, operations, audit=True).execute(to_request(args)))


def to_request(args):
    command = args.command
    if command == "key":
        return Input((args.key,), args.screen_sha256)
    if command == "tap":
        return Tap(args.key, args.path)
    if command == "theme-picker":
        return Theme(screen_sha256=args.screen_sha256)
    if command == "backup":
        return Backup(args.path)
    if command == "inspect-recovery":
        return Recovery(RecoveryKind.INSPECT, args.path)
    return Read(ReadKind(command), getattr(args, "path", None), getattr(args, "name", None))


if __name__ == "__main__":
    cli(main)
