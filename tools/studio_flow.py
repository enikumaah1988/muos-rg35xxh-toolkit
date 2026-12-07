"""読み取った画面と一致する場合に標準UIを操作する。"""
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import time

from studio_io import Deadline, decode_screen
from studio_safety import drawing_conditions, environment_identity, fingerprint, sha256_value, restoration_identity

import studio_device as studio


def image_hash(data, rect):
    x1, y1, x2, y2 = rect
    if not (0 <= x1 < x2 <= 640 and 0 <= y1 < y2 <= 480):
        raise ValueError("識別領域が範囲外です")
    return hashlib.sha256(decode_screen(data).crop(rect).tobytes()).hexdigest()


class Flow:
    def __init__(self, device, spec, operations=None):
        self.device = device
        self.spec = spec
        if operations is not None and operations.backend is not device:
            raise studio.StudioError("binding_mismatch", "画面照合対象と操作許可が一致しません")
        self.operations = operations
        self.confirmed_steps = 0
        self.evidence_directory = None
        self.image_sha256 = []
        self.evidence_failed = False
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

    def check_profile(self, *, starting):
        if self.operations.simulated:
            return
        approval = self.operations.state.read()["mono"]
        applicability = self.spec.get("applicability")
        if (type(self.spec.get("profile_version")) is not int or self.spec["profile_version"] != 1
                or not isinstance(applicability, dict)
                or applicability.get("resolution") != [640, 480]
                or environment_identity(applicability.get("environment"))
                != environment_identity(self.device.environment())
                or restoration_identity(applicability.get("environment")) != approval["identity"]
                or applicability.get("baseline_theme_id") != approval["theme_id"]
                or not sha256_value(applicability.get("start_active_sha256"))
                or self.spec.get("calibration") != {
                    "method": "rgb-exact", "signatures_sha256": fingerprint([self.rect, self.states])
                }):
            raise studio.StudioError("profile_mismatch", "画面プロファイルの適用条件が一致しません")
        if starting and studio.digest(self.device.read(studio.ACTIVE)) != applicability["start_active_sha256"]:
            raise studio.StudioError("profile_mismatch", "画面プロファイルの開始テーマが一致しません")

    def check_navigation_profile(self):
        applicability = self.spec.get("applicability")
        if (type(self.spec.get("profile_version")) is not int or self.spec["profile_version"] != 1
                or not isinstance(applicability, dict) or applicability.get("resolution") != [640, 480]
                or not sha256_value(applicability.get("start_active_sha256"))
                or self.spec.get("calibration") != {
                    "method": "rgb-exact", "signatures_sha256": fingerprint([self.rect, self.states])
                }):
            raise studio.StudioError("profile_mismatch", "画面プロファイルの適用条件が一致しません")
        expected = applicability.get("environment")
        actual = self.device.screen_environment()
        if (drawing_conditions(expected) != drawing_conditions(actual)
                or any(not actual.get(key) or expected.get(key) != actual[key]
                       for key in ("board", "os", "build"))):
            raise studio.StudioError("profile_mismatch", "端末または描画条件が一致しません")

    def navigate(self, edge, evidence, *, timeout, cancelled=None):
        keys, hold_ms = edge["keys"], edge.get("hold_ms", 120)
        studio.Studio.validate_press(keys, hold_ms)
        active = self.starting_active()
        before, after = self.active_pair(edge, active)
        if (len(keys) != 1 or keys[0] not in ("up", "down", "left", "right")
                or edge.get("action") is not None or before != active or after != active
                or edge["from"] not in self.states or edge["to"] not in self.states
                or edge["from"] == edge["to"]):
            raise ValueError("短い実機操作は、異なる既知画面間の方向キー1回に限ります")
        deadline = Deadline.start(timeout, cancelled)
        evidence.mkdir()
        self.evidence_directory = evidence

        def recognise():
            self.check_navigation_profile()
            self.check_active(active)
            self.require(edge["from"])

        def verify():
            frame = self.wait_for_destination(edge, deadline)
            self.check_active(active)
            return frame

        with self.device.time_budget(deadline):
            frame = self.operations.automatic(lambda: self.device.press(keys, hold_ms),
                                              recognise_source=recognise, verify_destination=verify,
                                              check=deadline.remaining, limited_keys=True)
        self.confirmed_steps = 1
        self.image_sha256.append(studio.digest(frame))
        try:
            (evidence / "step-01.png").write_bytes(frame)
        except OSError:
            self.evidence_failed = True

    def check_active(self, expected):
        if expected is not None and studio.digest(self.device.read(studio.ACTIVE)) != expected:
            raise studio.StudioError("theme_mismatch", "遷移の active が指定条件と一致しません")

    def starting_active(self):
        applicability = self.spec.get("applicability", {})
        if not isinstance(applicability, dict):
            raise studio.StudioError("profile_mismatch", "画面プロファイルの適用条件が不正です")
        return applicability.get("start_active_sha256")

    def active_pair(self, edge, previous):
        keys = ("from_active_sha256", "to_active_sha256")
        present = [key in edge for key in keys]
        if any(present) and (not all(present) or not all(sha256_value(edge[key]) for key in keys)):
            raise ValueError("明示した active 条件には有効な SHA-256 が必要です")
        before, after = (edge[keys[0]], edge[keys[1]]) if all(present) else (previous, previous)
        if (previous is not None and not sha256_value(previous)) or (
            not self.operations.simulated and not (sha256_value(before) and sha256_value(after))
        ):
            raise ValueError("active の照合条件が不正です")
        return before, after

    def transition(self, edge, evidence, i, timeout=3, target=None, cancelled=None):
        deadline = Deadline.start(timeout, cancelled)
        start_active = self.starting_active()
        before_active, after_active = self.active_pair(edge, start_active)

        def recognise():
            deadline.remaining()
            self.check_profile(starting=i == 1)
            self.check_active(before_active)
            self.require(edge["from"])

        def send():
            if edge.get("action") == "open-picker":
                self.device.picker()
            else:
                self.device.press(edge["keys"], edge.get("hold_ms", 120))

        def verify():
            png = self.wait_for_destination(edge, deadline)
            self.check_active(after_active)
            self.check_profile(starting=False)
            if target is not None and self.device.read(studio.ACTIVE).decode().strip() != target:
                raise studio.StudioError("theme_mismatch", "選択されたテーマ名が一致しません")
            self.image_sha256.append(studio.digest(png))
            try:
                (evidence / f"step-{i:02}.png").write_bytes(png)
            except OSError:
                self.evidence_failed = True

        with self.device.time_budget(deadline):
            deadline.remaining()
            self.operations.automatic(send, recognise_source=recognise, verify_destination=verify,
                                      check=deadline.remaining)

    def wait_for_destination(self, edge, deadline):
        while True:
            deadline.remaining()
            try:
                actual, _ = self.capture()
            except (studio.subprocess.TimeoutExpired, studio.subprocess.CalledProcessError):
                # 再試行は画面取得だけに限定する。
                time.sleep(min(0.1, deadline.remaining()))
                continue
            deadline.remaining()
            if actual == edge["to"]:
                return self.require(actual)
            if actual != edge["from"]:
                raise studio.StudioError("transition_unconfirmed", "画面遷移を確認できません")
            time.sleep(min(0.1, deadline.remaining()))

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
        self.image_sha256.append(studio.digest(png))
        try:
            (out / f"{name}.png").write_bytes(png)
            (out / f"{name}.json").write_text(json.dumps({
                "time_utc": datetime.now(timezone.utc).isoformat(),
                "settings": settings, "screen_colour_temperature": colour,
                "boot_sha256": boot, "png_sha256": studio.digest(png),
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError:
            self.evidence_failed = True


    def sequence(self, start, edges, evidence, target=None, *, timeout=3, cancelled=None):
        if start not in self.states or not edges or len(edges) > 30:
            raise ValueError("不正な遷移数です")
        current = start
        active = self.starting_active()
        qualified = []
        for i, edge in enumerate(edges):
            before, after = self.active_pair(edge, active)
            if before != active:
                raise ValueError("active の遷移条件が連続していません")
            qualified.append({**edge, "from_active_sha256": before, "to_active_sha256": after}
                             if before is not None else edge)
            active = after
            if edge["from"] != current or edge["to"] not in self.states:
                raise ValueError("遷移定義が連続していません")
            if edge.get("action") == "open-picker":
                if target is None or i != 0 or "keys" in edge:
                    raise ValueError("テーマ選択モジュールを開く位置が不正です")
            elif edge.get("action") is None:
                studio.Studio.validate_press(edge["keys"], edge.get("hold_ms", 120))
            else:
                raise ValueError("不明な操作です")
            current = edge["to"]
        evidence.mkdir()
        self.evidence_directory = evidence
        self.confirmed_steps = 0
        try:
            if cancelled is not None and cancelled():
                raise studio.StudioError("cancelled", "操作がキャンセルされました")
            self.require(start)
            self.record(evidence, "before")
            for i, edge in enumerate(qualified, 1):
                self.transition(edge, evidence, i, timeout=timeout,
                                target=target if i == len(edges) else None, cancelled=cancelled)
                self.confirmed_steps = i
            self.require(current)
            self.record(evidence, "after")
        except (OSError, ValueError, RuntimeError, studio.subprocess.SubprocessError, KeyboardInterrupt) as error:
            code = "interrupted" if isinstance(error, KeyboardInterrupt) else studio.error_code(error)
            try:
                (evidence / "stopped.json").write_text(
                    json.dumps({"ok": False, "code": code, "confirmed_steps": self.confirmed_steps}) + "\n",
                    encoding="utf-8",
                )
            except OSError:
                self.evidence_failed = True
            raise

    def select(self, name, evidence, **options):
        plan = self.spec["themes"].get(name)
        if not plan or name not in self.device.themes():
            raise ValueError("テーマの認識プロファイルまたは独立ディレクトリがありません")
        self.sequence(plan["start"], plan["steps"], evidence, target=name, **options)


def capture_frames(device, count, interval, cancelled=None):
    if type(count) is not int or not 1 <= count <= 60 or not math.isfinite(interval) or not 0.25 <= interval <= 60:
        raise ValueError("取得枚数または間隔が範囲外です")
    origin = time.monotonic()
    for slot in range(count):
        due = origin + slot * interval
        delay = max(0, due - time.monotonic())
        if cancelled is None:
            time.sleep(delay)
        elif cancelled.wait(delay):
            raise studio.StudioError("cancelled", "連続取得を停止しました")
        started = time.monotonic()
        late = started - due
        record = {"slot": slot + 1, "scheduled_ms": round(slot * interval * 1000),
                  "late_ms": round(late * 1000), "time_utc": datetime.now(timezone.utc).isoformat()}
        if late >= interval:
            yield {**record, "status": "missed"}, None
            continue
        png = device.screenshot()
        if cancelled is not None and cancelled.is_set():
            raise studio.StudioError("cancelled", "連続取得を停止しました")
        yield {**record, "status": "delayed" if late >= min(interval / 10, 0.05) else "captured",
               "file": f"frame-{slot + 1:03}.png", "sha256": studio.digest(png),
               "duration_ms": round((time.monotonic() - started) * 1000)}, png


def burst(device, out, count, interval):
    out.mkdir()
    with (out / "frames.jsonl").open("x", encoding="utf-8") as index:
        for record, png in capture_frames(device, count, interval):
            if png is not None:
                (out / record["file"]).write_bytes(png)
            index.write(json.dumps(record) + "\n")
            index.flush()


def metrics(png, region, colour=None):
    from collections import Counter
    x1, y1, x2, y2 = region
    if not (0 <= x1 < x2 <= 640 and 0 <= y1 < y2 <= 480):
        raise ValueError("測定範囲が不正です")
    crop = decode_screen(png.read_bytes()).crop(region)
    pixels = list(crop.get_flattened_data() if hasattr(crop, "get_flattened_data") else crop.getdata())
    result = {"dominant_rgb": Counter(pixels).most_common(6)}
    if colour is not None:
        positions = [x1 + i % (x2 - x1) for i, pixel in enumerate(pixels) if pixel == tuple(colour)]
        result["rightmost_matching_x"] = max(positions, default=None)
    return result
