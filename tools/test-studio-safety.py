"""状態不明・復元ジャーナルを合成データだけで検証する。"""
import base64
from contextlib import redirect_stdout
from contextlib import nullcontext
from copy import deepcopy
import importlib.util
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from studio_io import Deadline, REPOSITORY, private_output
from studio_mock import MockDevice
from studio_safety import Operations, SafetyState, StudioError, digest, fingerprint


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


studio = load("device-studio")
workflow = load("studio-workflow")


ENVIRONMENT = {"board": "rg35xx-h", "os": "Synthetic OS", "build": "test-build",
               "storage": "test-sd", "language": "ja", "display": {"font": "fixture"}}
THEME_ID = "sample:baseline-theme"


class SafetyMock(MockDevice):
    serial = "synthetic"

    def __init__(self):
        super().__init__()
        self.conditions = deepcopy(ENVIRONMENT)
        self.active = b"Synthetic baseline alias"

    def identify(self):
        return self.conditions["board"]

    def environment(self):
        return deepcopy(self.conditions)

    def read(self, path):
        assert path == studio.ACTIVE
        return self.active

    def time_budget(self, _deadline):
        return nullcontext()


def calibrated_route(backend, hashes=None):
    region = [0, 40, 640, 430]
    states = {"home": {"hashes": hashes or [workflow.image_hash(backend.screenshot(), region)]}}
    return {"region": region, "states": states, "profile_version": 1, "calibration": {
                "method": "rgb-exact", "signatures_sha256": fingerprint([region, states])},
            "applicability": {"environment": backend.environment(), "baseline_theme_id": THEME_ID,
                              "start_active_sha256": digest(backend.read(studio.ACTIVE)),
                              "resolution": [640, 480]}}


def recovery_record(confirmation):
    return {"confirmation": confirmation, "method": "合成データの確認手順",
            "keys_released": True, "processing_stopped": True}


class RestoreModel(studio.Studio):
    physical_backend = False
    transport_id = "1"

    def require_connection(self):
        pass

    def __init__(self):
        self.serial = "synthetic"
        self.before = b"previous BMP"
        self.files = {studio.ACTIVE: b"Synthetic baseline alias", **dict.fromkeys(studio.BOOT, self.before)}
        self.paths = set()
        self.stage = None
        self.interrupt = None
        self.capture = MockDevice()

    def identify(self):
        return "rg35xx-h"

    def environment(self):
        return deepcopy(ENVIRONMENT)

    def screenshot(self):
        return self.capture.screenshot()

    def read(self, path):
        return self.files[path]

    def run(self, *args):
        if self.interrupt == "transfer":
            raise subprocess.TimeoutExpired("fake push", 1)
        self.files[args[-1]] = Path(args[-2]).read_bytes()

    def shell(self, command):
        if command.startswith("if test"):
            path = command.split()[3]
            return b"yes" if path in self.paths else b"no"
        if command.startswith("umask"):
            self.stage = command.split()[-1]
            self.paths.add(self.stage)
            if self.interrupt == "mkdir":
                raise ConnectionError("fake disconnect after mkdir")
        for i, path in enumerate(studio.BOOT):
            if f"mv -f {path}.device-studio-tmp {path}" in command:
                if self.interrupt == "second-copy" and i == 1:
                    self.paths.add(path + ".device-studio-tmp")
                    raise ConnectionError("fake disconnect during second copy")
                self.files[path] = self.files[f"{self.stage}/{i}.bmp"]
                if self.interrupt == "first-move" and i == 0:
                    raise KeyboardInterrupt
        if command.startswith("rm -f"):
            if self.interrupt == "cleanup":
                raise ConnectionError("fake disconnect before cleanup")
            self.paths.remove(self.stage)
        return b""


class SafetyTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "state.json"
        self.mock = SafetyMock()
        self.operations = Operations(self.mock, SafetyState(self.path, serial=self.mock.serial), authorised=True)

    def approve_mock(self):
        files = {"synthetic": "baseline"}
        baseline = {"files": files, "manifest_sha256": digest(b"synthetic manifest")}
        record = {"environment": self.mock.environment(), "theme_id": THEME_ID, "sha256": digest(b"record")}
        manifest = self.root / "synthetic-manifest.json"
        manifest.write_bytes(b"synthetic manifest")
        self.operations.record_mono(baseline, record, lambda: files, manifest=manifest)

    def test_cli_manual_and_automation_refused_without_mono(self):
        with patch.object(studio, "Studio", return_value=self.mock), patch.object(
            studio.SafetyState, "for_device", return_value=self.operations.state
        ), patch.object(sys, "argv", [
            "device-studio.py", "--serial", "synthetic", "--operate", "key", "down",
            "--screen-sha256", digest(self.mock.screenshot())
        ]):
            self.mock.serial = "synthetic"
            output = StringIO()
            with redirect_stdout(output), self.assertRaises(SystemExit) as error:
                studio.main()
            self.assertEqual(error.exception.code, 1)
            self.assertEqual(json.loads(output.getvalue())["code"], "mono_unverified")
        route = calibrated_route(self.mock)
        self.mock.press = Mock()
        flow = workflow.Flow(self.mock, route, self.operations)
        with self.assertRaisesRegex(StudioError, "MONO"):
            flow.transition({"from": "home", "to": "home", "keys": ["down"]}, self.root, 1)
        self.mock.press.assert_not_called()
        self.assertEqual(self.mock.cursor, 0)

    def test_restore_gate_rejects_wrong_baseline(self):
        device, source, approved = self.restore_fixture()
        with self.assertRaisesRegex(StudioError, "MONO"):
            device.restore_boot(source, [digest(device.before)] * 2,
                                Operations(device, SafetyState(self.root / "unapproved.json"), authorised=True))
        state = approved.state.read()
        state["mono"]["baseline"]["files"][studio.BOOT[0]] = "0" * 64
        approved.state.write(state)
        with self.assertRaisesRegex(StudioError, "MONO"):
            device.restore_boot(source, [digest(device.before)] * 2, approved)
        self.assertIsNone(device.stage)
        self.assertIsNone(approved.state.read()["pending"])

    def test_manual_stale_screen_and_automatic_unknown_screen(self):
        self.approve_mock()
        action = Mock()
        with self.assertRaisesRegex(StudioError, "現在画面"):
            self.operations.manual(action, "0" * 64)
        route = calibrated_route(self.mock, ["0" * 64])
        self.mock.picker = action
        flow = workflow.Flow(self.mock, route, self.operations)
        with self.assertRaisesRegex(StudioError, "画面が一致"):
            flow.transition({"from": "home", "to": "home", "action": "open-picker"}, self.root, 1)
        action.assert_not_called()
        self.assertIsNone(self.operations.state.read()["pending"])

    def test_mock_and_cli_state_unknown_contract(self):
        self.approve_mock()
        for service in (self.operations, Operations(self.mock, SafetyState(), authorised=True, simulated=True)):
            with self.subTest(persistent=service.state.path is not None):
                def disconnect():
                    self.mock.tap("down")
                    raise subprocess.TimeoutExpired("fake adb", 1)
                with self.assertRaises(subprocess.TimeoutExpired):
                    service.manual(disconnect, digest(self.mock.screenshot()))
                followup = Mock()
                with self.assertRaisesRegex(StudioError, "状態不明"):
                    service.manual(followup, digest(self.mock.screenshot()))
                followup.assert_not_called()
                observe = lambda _: {"screen": digest(self.mock.screenshot())}
                inspection = service.inspect(observe)
                self.mock.tap("down")
                with self.assertRaisesRegex(StudioError, "再照合結果"):
                    service.acknowledge(inspection["confirmation"], observe, input_record=recovery_record(inspection["confirmation"]))
                confirmed = service.inspect(observe)["confirmation"]
                service.acknowledge(confirmed, observe, input_record=recovery_record(confirmed))
                service.manual(followup, digest(self.mock.screenshot()))
                followup.assert_called_once()

    def test_automatic_input_disconnect_blocks_manual_and_automatic(self):
        self.approve_mock()
        route = calibrated_route(self.mock)
        self.mock.press = Mock(side_effect=ConnectionError("fake disconnect after input"))
        flow = workflow.Flow(self.mock, route, self.operations)
        edge = {"from": "home", "to": "home", "keys": ["down"]}
        with self.assertRaises(ConnectionError):
            flow.transition(edge, self.root, 1)
        with self.assertRaisesRegex(StudioError, "状態不明"):
            flow.transition(edge, self.root, 1)
        with self.assertRaisesRegex(StudioError, "状態不明"):
            self.operations.manual(self.fail, digest(self.mock.screenshot()))
        self.mock.press.assert_called_once_with(["down"], 120)

    def test_abnormal_process_exit_and_reopen(self):
        child = """
from pathlib import Path
import os, sys
sys.path.insert(0, sys.argv[1])
from studio_mock import MockDevice
from studio_safety import Operations, SafetyState, digest
class Backend(MockDevice):
    serial = "synthetic"
    def environment(self):
        return SafetyState(Path(sys.argv[2])).read()["mono"]["identity"]
    def identify(self):
        return "rg35xx-h"
device = Backend()
session = Operations(device, SafetyState(Path(sys.argv[2])), authorised=True)
session.manual(lambda: os._exit(19), digest(device.screenshot()))
"""
        self.approve_mock()
        result = subprocess.run([sys.executable, "-c", child, str(Path(__file__).resolve().parent),
                                 str(self.path)], timeout=15, check=False)
        self.assertEqual(result.returncode, 19)
        reopened = Operations(self.mock, SafetyState(self.path), authorised=True)
        with self.assertRaisesRegex(StudioError, "状態不明"):
            reopened.manual(self.fail, digest(self.mock.screenshot()))
        self.assertEqual(reopened.state.read()["pending"]["risk"], "manual")

    def restore_fixture(self):
        device = RestoreModel()
        source = self.root / "source"
        source.mkdir(exist_ok=True)
        stream = BytesIO()
        Image.new("RGB", (640, 480)).save(stream, format="BMP")
        bmp = stream.getvalue()
        original = {studio.ACTIVE: device.read(studio.ACTIVE), **dict.fromkeys(studio.BOOT, bmp)}
        for path, data in original.items():
            (source / Path(path).name).write_bytes(data)
        manifest = {path: digest(data) for path, data in original.items()}
        (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        state = SafetyState(self.path)
        data = state.memory.copy()
        state.write(data)
        operations = Operations(device, state, authorised=True)
        baseline, _ = studio.load_baseline(source)
        recovered = {"environment": device.environment(), "theme_id": THEME_ID, "sha256": digest(b"report")}
        operations.record_mono(baseline, recovered, lambda: manifest, manifest=source / "manifest.json")
        return device, source, operations

    def test_restore_interruptions_and_partial_recovery(self):
        for failure, error, phases, partial in (
            ("mkdir", ConnectionError, ["planned", "planned"], False),
            ("transfer", subprocess.TimeoutExpired, ["staging", "planned"], False),
            ("first-move", KeyboardInterrupt, ["replacing", "staged"], True),
            ("second-copy", ConnectionError, ["verified", "replacing"], True),
            ("cleanup", ConnectionError, ["verified", "verified"], False),
        ):
            with self.subTest(failure=failure):
                device, source, operations = self.restore_fixture()
                device.interrupt = failure
                before = [digest(device.before)] * 2
                with self.assertRaises(error):
                    device.restore_boot(source, before, operations)
                reopened = Operations(device, SafetyState(self.path), authorised=True)
                with self.assertRaisesRegex(StudioError, "状態不明"):
                    reopened.manual(self.fail, digest(device.screenshot()))
                inspection = reopened.inspect(device.observe_recovery)
                journal = inspection["pending"]["details"]["files"]
                self.assertEqual([journal[p]["phase"] for p in studio.BOOT], phases)
                self.assertEqual(inspection["observed"]["partial"], partial)
                self.assertIn(device.stage, inspection["observed"]["artifacts"])
                if failure == "second-copy":
                    self.assertIn(studio.BOOT[1] + ".device-studio-tmp",
                                  inspection["observed"]["artifacts"])
                with self.assertRaisesRegex(StudioError, "残留物"):
                    reopened.acknowledge(inspection["confirmation"], device.observe_recovery)
                device.paths.clear()
                result = reopened.inspect(device.observe_recovery)
                status = reopened.acknowledge(result["confirmation"], device.observe_recovery)
                if status == "recovery_only":
                    device.interrupt = None
                    device.recover_boot(source, reopened)
                    result = reopened.inspect(device.observe_recovery)
                    self.assertEqual(reopened.acknowledge(result["confirmation"], device.observe_recovery), "ready")
                self.assertIsNone(reopened.state.read()["pending"])

    def test_invalid_bmp_with_matching_manifest_does_not_start_restore(self):
        device, source, operations = self.restore_fixture()
        path = studio.BOOT[0]
        file = source / Path(path).name
        truncated = file.read_bytes()[:-1]
        file.write_bytes(truncated)
        manifest_file = source / "manifest.json"
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest[path] = digest(truncated)
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "BMP"):
            device.restore_boot(source, [digest(device.before)] * 2, operations)
        self.assertIsNone(device.stage)
        self.assertIsNone(operations.state.read()["pending"])

    def test_input_recovery_requires_both_explicit_confirmations(self):
        self.approve_mock()
        with self.assertRaises(KeyboardInterrupt):
            with self.operations.operation("manual", data=self.operations.ready()):
                raise KeyboardInterrupt
        observe = lambda _: {"screen": digest(self.mock.screenshot()), "active": digest(self.mock.active)}
        confirmation = self.operations.inspect(observe)["confirmation"]
        record = recovery_record(confirmation)
        for incomplete in (None, {**record, "keys_released": False},
                           {**record, "processing_stopped": False}, {**record, "method": " "}):
            with self.subTest(record=incomplete):
                with self.assertRaisesRegex(StudioError, "キー解放"):
                    self.operations.acknowledge(confirmation, observe, input_record=incomplete)
                self.assertEqual(self.operations.state.read()["pending"]["status"], "state_unknown")
        self.assertEqual(self.operations.acknowledge(confirmation, observe, input_record=record), "ready")
        self.assertEqual(self.operations.state.read()["last_recovery"]["record_sha256"], fingerprint(record))

    def partial_restore(self):
        device, source, service = self.restore_fixture()
        device.interrupt = "first-move"
        with self.assertRaises(KeyboardInterrupt):
            device.restore_boot(source, [digest(device.before)] * 2, service)
        device.paths.clear()
        device.interrupt = None
        return device, source, service

    def test_partial_restore_restricts_input_and_requires_final_observation(self):
        device, source, service = self.partial_restore()
        inspection = service.inspect(device.observe_recovery)
        self.assertTrue(inspection["observed"]["partial"])
        with self.assertRaisesRegex(StudioError, "復旧専用操作"):
            device.recover_boot(source, service)
        self.assertEqual(service.acknowledge(inspection["confirmation"], device.observe_recovery),
                         "recovery_only")
        journal = service.state.read()["pending"]
        action = Mock()
        for mutate in (lambda: service.manual(action, digest(device.screenshot())),
                       lambda: service.automatic(action, recognise_source=lambda: None,
                                                 verify_destination=lambda: None)):
            with self.assertRaises(StudioError) as error:
                mutate()
            self.assertEqual(error.exception.code, "recovery_only")
        action.assert_not_called()
        with patch.object(device, "apply_restore", wraps=device.apply_restore) as applied:
            unauthorized = Operations(device, service.state, authorised=False)
            with self.assertRaisesRegex(StudioError, "操作許可"):
                device.recover_boot(source, unauthorized)
            applied.assert_not_called()
        device.recover_boot(source, service)
        final = service.inspect(device.observe_recovery)
        self.assertEqual(final["pending"]["id"], journal["id"])
        self.assertEqual(final["status"], "recovery_only")
        self.assertTrue(all(entry["state"] == "target" for entry in final["observed"]["boot"].values()))
        self.assertEqual(service.acknowledge(final["confirmation"], device.observe_recovery), "ready")
        self.assertIsNone(service.state.read()["pending"])

    def test_abnormal_exit_during_recovery_keeps_original_journal(self):
        device, _, service = self.partial_restore()
        earlier = service.inspect(device.observe_recovery)
        service.acknowledge(earlier["confirmation"], device.observe_recovery)
        child = """
from pathlib import Path
import os, sys
sys.path.insert(0, sys.argv[1])
from studio_safety import Operations, SafetyState
state = SafetyState(Path(sys.argv[2]))
with Operations(None, state, authorised=True).resume_boot(state.read()):
    os._exit(23)
"""
        result = subprocess.run([sys.executable, "-c", child, str(Path(__file__).resolve().parent),
                                 str(self.path)], timeout=15, check=False)
        self.assertEqual(result.returncode, 23)
        reopened = Operations(device, SafetyState(self.path), authorised=True)
        pending = reopened.state.read()["pending"]
        self.assertEqual(pending["id"], earlier["pending"]["id"])
        self.assertEqual(pending["details"], earlier["pending"]["details"])
        self.assertEqual(pending["status"], "state_unknown")
        self.assertNotIn("approved_hashes", pending)
        with self.assertRaisesRegex(StudioError, "復旧専用操作"):
            reopened.ready_for_boot_recovery(None, device.observe_recovery)

    def test_mono_approval_expires_on_build_storage_and_manifest_changes(self):
        for field in ("build", "storage", "manifest"):
            with self.subTest(field=field):
                self.mock.conditions = deepcopy(ENVIRONMENT)
                self.approve_mock()
                self.operations.ready()
                if field == "manifest":
                    (self.root / "synthetic-manifest.json").write_bytes(b"changed")
                else:
                    self.mock.conditions[field] = "changed"
                with self.assertRaises(StudioError) as error:
                    self.operations.ready()
                self.assertEqual(error.exception.code, "mono_expired")
                self.assertIsNone(self.operations.state.read()["mono"])

    def test_v1_journal_survives_but_legacy_approval_is_not_reused(self):
        pending = {"risk": "manual", "id": "earlier", "details": None}
        self.path.write_text(json.dumps({"version": 1, "pending": pending, "mono": {"baseline": {}}}))
        self.assertIsNone(self.operations.state.read()["mono"])
        self.assertEqual(self.operations.state.read()["pending"], pending)
        with self.assertRaises(StudioError):
            self.operations.ready()

    def test_display_changes_keep_approval_but_reject_old_profile(self):
        self.approve_mock()
        profile = calibrated_route(self.mock)
        self.mock.conditions.update(language="en", display={"font": "different"})
        self.assertIsNotNone(self.operations.ready()["mono"])
        flow = workflow.Flow(self.mock, profile, self.operations)
        self.mock.press = Mock()
        with self.assertRaises(StudioError) as error:
            flow.transition({"from": "home", "to": "home", "keys": ["a"]}, self.root, 1)
        self.assertEqual(error.exception.code, "profile_mismatch")
        self.mock.press.assert_not_called()
        self.assertIsNotNone(self.operations.state.read()["mono"])

    def test_v2_migration_preserves_restore_journal_and_drawing_change_allows_recovery(self):
        device, source, service = self.partial_restore()
        data = service.state.read()
        original = deepcopy(data["pending"])
        data["version"] = 2
        for record in (data["pending"], data["mono"]):
            del record["identity"]
            record["environment"] = deepcopy(ENVIRONMENT)
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(service.state.read()["pending"], original)
        with patch.object(device, "environment", return_value={**ENVIRONMENT, "language": "en",
                                                               "display": {"font": "changed"}}):
            inspection = service.inspect(device.observe_recovery)
            self.assertEqual(service.acknowledge(inspection["confirmation"], device.observe_recovery), "recovery_only")
            device.recover_boot(source, service)
            final = service.inspect(device.observe_recovery)
            self.assertEqual(final["pending"]["id"], original["id"])
            self.assertEqual(service.acknowledge(final["confirmation"], device.observe_recovery), "ready")

    def test_theme_transition_checks_active_and_stops_before_second_input(self):
        self.approve_mock()
        profile = calibrated_route(self.mock)
        initial = profile["applicability"]["start_active_sha256"]
        changed = digest(b"expected theme")
        edges = [
            {"from": "home", "to": "home", "keys": ["a"],
             "from_active_sha256": initial, "to_active_sha256": changed},
            {"from": "home", "to": "home", "keys": ["b"],
             "from_active_sha256": changed, "to_active_sha256": changed},
        ]
        self.mock.press = Mock(side_effect=lambda *_: setattr(self.mock, "active", b"unexpected theme"))
        flow = workflow.Flow(self.mock, profile, self.operations)
        with patch.object(flow, "record"), self.assertRaises(StudioError) as error:
            flow.sequence("home", edges, self.root / "evidence")
        self.assertEqual(error.exception.code, "theme_mismatch")
        self.mock.press.assert_called_once_with(["a"], 120)
        self.assertEqual(flow.confirmed_steps, 0)
        self.assertIsNotNone(self.operations.state.read()["pending"])

    def test_profile_refuses_environment_theme_version_and_calibration_mismatch(self):
        self.approve_mock()
        for case in ("build", "language", "display", "version", "theme_id", "active", "resolution",
                     "calibration", "null"):
            with self.subTest(case=case):
                profile = calibrated_route(self.mock)
                applicability = profile["applicability"]
                if case in ("build", "language", "display"):
                    applicability["environment"][case] = {"font": "other"} if case == "display" else "different"
                elif case == "version":
                    profile["profile_version"] = 2
                elif case == "theme_id":
                    applicability["baseline_theme_id"] = "other"
                elif case == "active":
                    applicability["start_active_sha256"] = "0" * 64
                elif case == "resolution":
                    applicability["resolution"] = [320, 240]
                elif case == "calibration":
                    profile["calibration"]["signatures_sha256"] = "0" * 64
                else:
                    profile["applicability"] = None
                self.mock.press = Mock()
                flow = workflow.Flow(self.mock, profile, self.operations)
                edge = {"from": "home", "to": "home", "keys": ["a"]}
                with self.assertRaises(StudioError) as error:
                    flow.transition(edge, self.root, 1)
                self.assertEqual(error.exception.code, "profile_mismatch")
                self.mock.press.assert_not_called()

    def test_later_invalid_active_is_rejected_before_any_input(self):
        self.approve_mock()
        flow = workflow.Flow(self.mock, calibrated_route(self.mock), self.operations)
        self.mock.press = Mock()
        base = {"from": "home", "to": "home", "keys": ["a"]}
        initial = digest(self.mock.active)
        for value in (None, 123, "invalid", "f" * 64):
            with self.subTest(value=value), self.assertRaises(ValueError):
                flow.sequence("home", [base, {**base, "from_active_sha256": value,
                                              "to_active_sha256": initial}], self.root / "never")
        with self.assertRaises(ValueError):
            flow.sequence("home", [base, {**base, "to_active_sha256": initial}], self.root / "never")
        self.mock.press.assert_not_called()
        self.assertIsNone(self.operations.state.read()["pending"])

    def test_deadline_reaches_transport_and_late_success_is_rejected(self):
        clock = [100.0]

        def runner(args, **kwargs):
            if args[-2:] == ["devices", "-l"]:
                return subprocess.CompletedProcess(args, 0, b"synthetic device usb:1-1 transport_id:1\n")
            if args[-1] == "get-serialno":
                return subprocess.CompletedProcess(args, 0, b"synthetic\n")
            self.assertAlmostEqual(kwargs["timeout"], 1.25)
            clock[0] = 102.0
            return subprocess.CompletedProcess(args, 0, b"late success")

        device = studio.Studio(runner=runner)
        with patch("studio_io.time.monotonic", side_effect=lambda: clock[0]):
            with device.time_budget(Deadline.start(1.25)):
                with self.assertRaises(StudioError) as error:
                    device.run("synthetic-read")
        self.assertEqual(error.exception.code, "deadline_exceeded")

    def test_late_precondition_and_cancelled_input_never_send_followup(self):
        self.approve_mock()
        route = calibrated_route(self.mock)
        flow = workflow.Flow(self.mock, route, self.operations)
        edge = {"from": "home", "to": "home", "keys": ["a"]}
        original_screen = self.mock.screenshot
        self.mock.press = Mock()
        clock = [100.0]

        def slow_screen():
            clock[0] = 102.0
            return original_screen()

        with patch("studio_io.time.monotonic", side_effect=lambda: clock[0]), patch.object(
            self.mock, "screenshot", side_effect=slow_screen
        ):
            with self.assertRaises(StudioError):
                flow.transition(edge, self.root, 1, timeout=1)
        self.mock.press.assert_not_called()
        self.assertIsNone(self.operations.state.read()["pending"])

        cancelled = [False]
        self.mock.press = Mock(side_effect=lambda *_: cancelled.__setitem__(0, True))
        with self.assertRaises(StudioError) as error:
            flow.transition(edge, self.root, 1, cancelled=lambda: cancelled[0])
        self.assertEqual(error.exception.code, "cancelled")
        self.mock.press.assert_called_once()
        self.assertEqual(self.operations.state.read()["pending"]["status"], "state_unknown")
        with self.assertRaises(StudioError):
            flow.transition(edge, self.root, 1)
        self.mock.press.assert_called_once()

    def test_unsafe_output_rejected_before_backend_and_private_path_accepted(self):
        base = REPOSITORY / "local" / "device-data"
        safe = base / "合成テスト 未作成.png"
        self.assertEqual(private_output(safe), safe)
        for unsafe in (REPOSITORY / "docs" / "device-studio.md", self.root / "screen.png",
                       base / ".." / "leak.png", base / "screen.png:stream", base / "screen. "):
            with self.subTest(path=unsafe):
                with self.assertRaises(StudioError):
                    private_output(unsafe)
        with patch.object(studio, "Studio") as backend, patch.object(
            sys, "argv", ["device-studio.py", "settings", str(REPOSITORY / "settings.json")]
        ):
            with self.assertRaises(StudioError):
                studio.main()
            backend.assert_not_called()

    def test_broken_png_never_becomes_a_screen_or_manual_permission(self):
        png = self.mock.screenshot()
        corrupt = bytearray(png)
        position = png.index(b"IDAT") + 4
        corrupt[position] ^= 0x80
        for broken in (png[:24], png[:-12], bytes(corrupt)):
            with self.subTest(length=len(broken)):
                def runner(args, **kwargs):
                    if args[-2:] == ["devices", "-l"]:
                        output = b"synthetic device usb:1-1 transport_id:1\n"
                    elif args[-1] == "get-serialno":
                        output = b"synthetic\n"
                    elif "board/name" in args[-1]:
                        output = b"rg35xx-h\n" + studio.MARK.encode() + b"\n"
                    else:
                        output = base64.b64encode(broken) + b"\n" + studio.MARK.encode() + b"\n"
                    return subprocess.CompletedProcess(args, 0, output)

                device = studio.Studio(runner=runner)
                action = Mock()
                synthetic = MockDevice()
                synthetic.screenshot = device.screenshot
                service = Operations(synthetic, SafetyState(), authorised=True, simulated=True)
                for probe in (device.screenshot,
                              lambda: service.manual(action, digest(broken)),
                              lambda: workflow.image_hash(broken, [0, 40, 640, 430])):
                    with self.assertRaises(StudioError) as error:
                        probe()
                    self.assertEqual(error.exception.code, "invalid_png")
                action.assert_not_called()
                self.assertIsNone(service.state.read()["pending"])

    def test_private_output_rejects_link_or_windows_junction(self):
        base = REPOSITORY / "local" / "device-data"
        base.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=base) as directory, TemporaryDirectory(dir=base.parent) as target:
            link = Path(directory) / "alias"
            if os.name == "nt":
                created = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), target],
                                         capture_output=True, timeout=10)
                self.assertEqual(created.returncode, 0, (created.stdout, created.stderr))
            else:
                link.symlink_to(target, target_is_directory=True)
            with self.assertRaisesRegex(StudioError, "再解析ポイント"):
                private_output(link / "out.png")


if __name__ == "__main__":
    unittest.main()
