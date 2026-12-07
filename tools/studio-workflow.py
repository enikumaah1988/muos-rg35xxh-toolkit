"""画面照合と連続取得の CLI。"""
import argparse
import json
import math
from pathlib import Path

from studio_flow import Flow, burst, image_hash, metrics, studio
from studio_io import private_output
from studio_safety import Operations, SafetyState, fingerprint
from studio_service import CaptureSeries, Scenario, StudioService, Theme, report

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--serial")
    parser.add_argument("--operate", action="store_true")
    parser.add_argument("--timeout", type=float, help="1回の画面遷移の上限秒数（press は暫定12秒）")
    sub = parser.add_subparsers(dest="command", required=True)
    signature = sub.add_parser("signature")
    signature.add_argument("png", type=Path)
    signature.add_argument("region", type=int, nargs=4)
    calibrate = sub.add_parser("calibrate")
    calibrate.add_argument("manifest", type=Path)
    calibrate.add_argument("--out", type=Path, required=True)
    measure = sub.add_parser("metrics")
    measure.add_argument("png", type=Path)
    measure.add_argument("region", type=int, nargs=4)
    measure.add_argument("--rgb", type=int, nargs=3)
    captures = sub.add_parser("capture-series")
    captures.add_argument("out", type=Path)
    captures.add_argument("--count", type=int, default=5)
    captures.add_argument("--interval", type=float, default=1)
    press = sub.add_parser("press")
    press.add_argument("keys", nargs="+")
    press.add_argument("--hold-ms", type=int, default=120)
    press.add_argument("--profile", type=Path, required=True)
    press.add_argument("--from-state", required=True)
    press.add_argument("--to-state", required=True)
    press.add_argument("--out", type=Path, required=True)
    for name in ("select-theme", "scenario"):
        p = sub.add_parser(name)
        p.add_argument("name")
        p.add_argument("--profile", type=Path, required=True)
        p.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "signature":
        print(image_hash(args.png.read_bytes(), args.region))
        return
    if args.command == "calibrate":
        source = json.loads(args.manifest.read_text(encoding="utf-8"))
        region = source["region"]
        states = {name: {"hashes": sorted({
            image_hash((args.manifest.parent / filename).read_bytes(), region)
            for filename in filenames
        })} for name, filenames in source["captures"].items()}
        profile = {"profile_version": 1, "region": region, "states": states,
                   "calibration": {"method": "rgb-exact", "signatures_sha256": fingerprint([region, states])}}
        if "applicability" in source:
            profile["applicability"] = source["applicability"]
        Flow(None, profile)
        studio.write_json(private_output(args.out), profile)
        return
    if args.command == "metrics":
        print(json.dumps(metrics(args.png, args.region, args.rgb)))
        return
    if args.command != "capture-series" and not (args.operate and args.serial):
        parser.error("入力操作には --serial と --operate が必要です")
    if args.timeout is None:
        args.timeout = 12 if args.command == "press" else 3
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 120:
        parser.error("画面遷移の上限は0秒を超え120秒以下です")
    args.out = private_output(args.out)
    device = studio.Studio(args.adb, args.serial, allow_keys=args.command == "press" and args.operate)
    operations = Operations(device, SafetyState.for_device(device.serial),
                            authorised=args.operate and bool(args.serial))
    report(StudioService(device, operations, audit=True).execute(to_request(args)))


def to_request(args):
    if args.command == "capture-series":
        return CaptureSeries(args.count, args.interval, args.out)
    if args.command == "select-theme":
        return Theme(args.name, args.profile, args.out, timeout=args.timeout)
    if args.command == "press":
        edge = {"from": args.from_state, "to": args.to_state,
                "keys": args.keys, "hold_ms": args.hold_ms}
        return Scenario(profile=args.profile, evidence=args.out, edge=edge, timeout=args.timeout)
    return Scenario(args.name, args.profile, args.out, timeout=args.timeout)


if __name__ == "__main__":
    studio.cli(main)
