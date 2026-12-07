"""Device Studio の端末 CLI。"""
import argparse
import subprocess
from pathlib import Path

from studio_device import (
    ACTIVE, BOOT, KEYS, MARK, Studio, cli, device_session, error_code, load_baseline,
)
from studio_io import private_output
from studio_safety import Operations, SafetyState, StudioError, digest
from studio_service import Backup, Input, Read, ReadKind, Recovery, RecoveryKind, StudioService, Theme, report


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
    operations = Operations(device, SafetyState.for_device(device.serial),
                            authorised=args.operate and bool(args.serial))
    report(StudioService(device, operations, audit=True).execute(to_request(args)))


def to_request(args):
    command = args.command
    if command == "key":
        return Input((args.key,), args.screen_sha256)
    if command == "theme-picker":
        return Theme(screen_sha256=args.screen_sha256)
    if command == "backup":
        return Backup(args.path)
    if command == "restore-boot":
        return Recovery(RecoveryKind.RESTORE, args.path, tuple(args.expect))
    if command == "recover-boot":
        return Recovery(RecoveryKind.RESUME, args.backup)
    if command == "verify-mono":
        return Recovery(RecoveryKind.VERIFY_MONO, args.backup, record=args.recovery_record)
    if command == "inspect-recovery":
        return Recovery(RecoveryKind.INSPECT, args.path)
    if command == "approve-recovery":
        return Recovery(RecoveryKind.APPROVE, confirmation=args.confirmation, record=args.input_record)
    return Read(ReadKind(command), getattr(args, "path", None), getattr(args, "name", None))


if __name__ == "__main__":
    cli(main)
