"""状態不明・復元ジャーナルを合成データだけで検証する。"""
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from studio_mock import MockDevice
from studio_safety import Operations, SafetyState, StudioError, digest


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


studio = load("device-studio")
workflow = load("studio-workflow")


class RestoreModel(studio.Studio):
    def __init__(self):
        self.serial = "synthetic"
        self.before = b"previous BMP"
        self.files = {studio.ACTIVE: b"MONO", **dict.fromkeys(studio.BOOT, self.before)}
        self.paths = set()
        self.stage = None
        self.interrupt = None
        self.capture = MockDevice()

    def identify(self):
        return "rg35xx-h"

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
        self.mock = MockDevice()
        self.operations = Operations(self.mock, SafetyState(self.path), authorised=True)

    def approve_mock(self):
        baseline = {"synthetic": "baseline"}
        self.operations.record_mono(baseline, "synthetic-report", lambda: baseline)

    def test_cli_manual_and_automation_refused_without_mono(self):
        with patch.object(studio, "Studio", return_value=self.mock), patch.object(
            studio.SafetyState, "for_device", return_value=self.operations.state
        ), patch.object(sys, "argv", [
            "device-studio.py", "--serial", "synthetic", "--operate", "key", "down",
            "--screen-sha256", digest(self.mock.screenshot())
        ]):
            self.mock.serial = "synthetic"
            with self.assertRaisesRegex(StudioError, "MONO"):
                studio.main()
        route = {"region": [0, 40, 640, 430], "states": {"home": {
            "hashes": [workflow.image_hash(self.mock.screenshot(), (0, 40, 640, 430))]
        }}}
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
        state["mono"]["baseline"][studio.BOOT[0]] = "0" * 64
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
        route = {"region": [0, 40, 640, 430], "states": {"home": {"hashes": ["0" * 64]}}}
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
                    service.acknowledge(inspection["confirmation"], observe)
                service.acknowledge(service.inspect(observe)["confirmation"], observe)
                service.manual(followup, digest(self.mock.screenshot()))
                followup.assert_called_once()

    def test_automatic_input_disconnect_blocks_manual_and_automatic(self):
        self.approve_mock()
        signature = workflow.image_hash(self.mock.screenshot(), (0, 40, 640, 430))
        route = {"region": [0, 40, 640, 430], "states": {"home": {"hashes": [signature]}}}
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
device = MockDevice()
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
        original = {studio.ACTIVE: b"MONO", **dict.fromkeys(studio.BOOT, bmp)}
        for path, data in original.items():
            (source / Path(path).name).write_bytes(data)
        manifest = {path: digest(data) for path, data in original.items()}
        (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        state = SafetyState(self.path)
        state.write({"version": 1, "pending": None, "mono": {"baseline": manifest}})
        return device, source, Operations(device, state, authorised=True)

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
                reopened.acknowledge(result["confirmation"], device.observe_recovery)
                device.interrupt = None
                device.restore_boot(source, [digest(device.read(p)) for p in studio.BOOT], reopened)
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


if __name__ == "__main__":
    unittest.main()
