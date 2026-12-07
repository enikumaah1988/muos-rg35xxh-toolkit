"""読み取った画面と一致する場合に標準UIを操作する。"""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import re
import time

from PIL import Image

SPEC = importlib.util.spec_from_file_location("studio", Path(__file__).with_name("device-studio.py"))
studio = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(studio)


def image_hash(data, rect):
    x1, y1, x2, y2 = rect
    if not (0 <= x1 < x2 <= 640 and 0 <= y1 < y2 <= 480):
        raise ValueError("識別領域が範囲外です")
    with Image.open(BytesIO(data)) as image:
        if image.format != "PNG" or image.size != (640, 480):
            raise ValueError("参照画面は640×480が必要です")
        return hashlib.sha256(image.convert("RGB").crop(rect).tobytes()).hexdigest()


class Flow:
    def __init__(self, device, spec, operations=None):
        self.device = device
        self.spec = spec
        self.operations = operations
        self.rect = tuple(spec["region"])
        x1, y1, x2, y2 = self.rect
        if not (0 <= x1 < x2 <= 640 and 0 <= y1 < y2 <= 480 and (x2-x1)*(y2-y1) >= 16000):
            raise ValueError("識別領域が小さいか範囲外です")
        self.states = spec["states"]
        if any(type(value) is not int for value in self.rect):
            raise ValueError("識別領域は整数で指定してください")
        index = {}
        for name, state in self.states.items():
            if not state["hashes"]:
                raise ValueError("画面シグネチャが空です")
            for digest in state["hashes"]:
                if digest in index or not re.fullmatch("[0-9a-f]{64}", digest):
                    raise ValueError("画面シグネチャが重複または不正です")
                index[digest] = name
        self.index = index

    def capture(self):
        png = self.device.screenshot()
        return self.index.get(image_hash(png, self.rect)), png

    def require(self, state):
        for _ in range(2):
            actual, png = self.capture()
            if actual is None or actual != state:
                raise studio.StudioError("unexpected_screen", "画面が一致しません")
        return png

    def transition(self, edge, evidence, i, timeout=3, target=None):
        def send():
            if edge.get("action") == "open-picker":
                self.device.picker()
            else:
                self.device.press(edge["keys"], edge.get("hold_ms", 120))

        def verify():
            png = self.wait_for_destination(edge, timeout)
            if target is not None and self.device.read(studio.ACTIVE).decode().strip() != target:
                raise studio.StudioError("theme_mismatch", "選択されたテーマ名が一致しません")
            (evidence / f"step-{i:02}.png").write_bytes(png)

        self.operations.automatic(send, recognise_source=lambda: self.require(edge["from"]),
                                  verify_destination=verify)

    def wait_for_destination(self, edge, timeout):
        deadline = time.monotonic() + timeout
        while True:
            try:
                actual, _ = self.capture()
            except (studio.subprocess.TimeoutExpired, studio.subprocess.CalledProcessError):
                # 再試行は画面取得だけに限定する。
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
                continue
            if actual == edge["to"]:
                return self.require(actual)
            # 次画面の描画待ち中だけ既知の遷移元を許す。未知画面では操作を再送しない。
            if actual != edge["from"] or time.monotonic() >= deadline:
                raise studio.StudioError("transition_unconfirmed", "画面遷移を確認できません")
            time.sleep(0.1)

    def record(self, out, name):
        png = self.device.screenshot()
        settings = {key: self.device.read(path).decode().strip() for key, path in studio.SETTINGS.items()}
        boot = {path: studio.digest(self.device.read(path)) for path in studio.BOOT}
        colour = None
        try:
            raw = self.device.read("/sys/class/disp/disp/attr/color_temperature").decode().strip()
            if re.fullmatch(r"-?\d+", raw):
                colour = int(raw)
        except RuntimeError:
            # 機種ノードが使えないときは証跡から分かるよう欠損を記録する。
            pass
        (out / f"{name}.png").write_bytes(png)
        (out / f"{name}.json").write_text(json.dumps({
            "time_utc": datetime.now(timezone.utc).isoformat(),
            "settings": settings, "screen_colour_temperature": colour, "boot_sha256": boot, "png_sha256": studio.digest(png),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def sequence(self, start, edges, evidence, target=None):
        if start not in self.states or not edges or len(edges) > 30:
            raise ValueError("不正な遷移数です")
        current = start
        for i, edge in enumerate(edges):
            if edge["from"] != current or edge["to"] not in self.states:
                raise ValueError("遷移定義が連続していません")
            if edge.get("action") == "open-picker":
                if target is None or i != 0 or "keys" in edge:
                    raise ValueError("テーマ選択モジュールを開く位置が不正です")
            elif edge.get("action") is None:
                self.device.validate_press(edge["keys"], edge.get("hold_ms", 120))
            else:
                raise ValueError("不明な操作です")
            current = edge["to"]
        evidence.mkdir()
        completed = 0
        try:
            self.require(start)
            self.record(evidence, "before")
            for i, edge in enumerate(edges, 1):
                self.transition(edge, evidence, i, target=target if i == len(edges) else None)
                completed = i
            self.require(current)
            self.record(evidence, "after")
        except (OSError, ValueError, RuntimeError, studio.subprocess.SubprocessError, KeyboardInterrupt) as error:
            code = "interrupted" if isinstance(error, KeyboardInterrupt) else studio.error_code(error)
            (evidence / "stopped.json").write_text(
                json.dumps({"ok": False, "code": code, "confirmed_steps": completed}) + "\n",
                encoding="utf-8",
            )
            raise

    def select(self, name, evidence):
        plan = self.spec["themes"].get(name)
        if not plan or name not in self.device.themes():
            raise ValueError("テーマの認識プロファイルまたは独立ディレクトリがありません")
        self.sequence(plan["start"], plan["steps"], evidence, target=name)


def burst(device, out, count, interval):
    if not 1 <= count <= 60 or not 0.25 <= interval <= 60:
        raise ValueError("取得枚数または間隔が範囲外です")
    out.mkdir()
    with (out / "frames.jsonl").open("x", encoding="utf-8") as index:
        for n in range(1, count + 1):
            png = device.screenshot()
            name = f"frame-{n:03}.png"
            (out / name).write_bytes(png)
            index.write(json.dumps({"file": name, "sha256": studio.digest(png),
                                    "time_utc": datetime.now(timezone.utc).isoformat()})+"\n")
            index.flush()
            if n < count:
                time.sleep(interval)


def metrics(png, region, colour=None):
    from collections import Counter
    x1, y1, x2, y2 = region
    if not (0 <= x1 < x2 <= 640 and 0 <= y1 < y2 <= 480):
        raise ValueError("測定範囲が不正です")
    with Image.open(png) as image:
        if image.size != (640, 480):
            raise ValueError("640×480のPNGが必要です")
        crop = image.convert("RGB").crop(region)
        pixels = list(crop.get_flattened_data() if hasattr(crop, "get_flattened_data") else crop.getdata())
    result = {"dominant_rgb": Counter(pixels).most_common(6)}
    if colour is not None:
        positions = [x1 + i % (x2 - x1) for i, pixel in enumerate(pixels) if pixel == tuple(colour)]
        result["rightmost_matching_x"] = max(positions, default=None)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--serial")
    parser.add_argument("--operate", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    signature = sub.add_parser("signature")
    signature.add_argument("png", type=Path)
    signature.add_argument("region", type=int, nargs=4)
    calibrate = sub.add_parser("calibrate")
    calibrate.add_argument("manifest", type=Path)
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
        profile = {"region": region, "states": states}
        Flow(None, profile)
        print(json.dumps(profile, ensure_ascii=False, indent=2))
        return
    if args.command == "metrics":
        print(json.dumps(metrics(args.png, args.region, args.rgb)))
        return
    if args.command != "capture-series" and not (args.operate and args.serial):
        parser.error("入力操作には --serial と --operate が必要です")
    device = studio.Studio(args.adb, args.serial)
    with studio.device_session(device.serial):
        dispatch(args, device, studio.Operations(device, studio.SafetyState.for_device(device.serial),
                                                 authorised=args.operate and bool(args.serial)))


def dispatch(args, device, operations):
    device.identify()
    if args.command == "capture-series":
        burst(device, args.out, args.count, args.interval)
    else:
        flow = Flow(device, json.loads(args.profile.read_text(encoding="utf-8")), operations)
        if args.command == "press":
            flow.sequence(args.from_state, [{"from": args.from_state, "to": args.to_state,
                                            "keys": args.keys, "hold_ms": args.hold_ms}], args.out)
        elif args.command == "select-theme":
            flow.select(args.name, args.out)
        else:
            plan = flow.spec["scenarios"][args.name]
            flow.sequence(plan["start"], plan["steps"], args.out)


if __name__ == "__main__":
    studio.cli(main)
