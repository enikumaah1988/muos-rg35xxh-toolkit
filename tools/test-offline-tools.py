import base64
import importlib.util
import json
from io import BytesIO
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest

from PIL import Image


def load(file):
    path = Path(__file__).with_name(file + ".py")
    spec = importlib.util.spec_from_file_location(file, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


studio = load("device-studio")
catalogue = load("catalogue-preview")


class MockAdb:
    def __init__(self, devices=b"unit\tdevice usb:1-1 transport_id:1\r\nemulator-1\tdevice transport_id:2\r\n"):
        self.devices = devices
        self.commands = []
        self.payload = None

    def __call__(self, argv, **kwargs):
        self.commands.append(argv)
        if argv[-2:] == ["devices", "-l"]:
            output = self.devices
        elif argv[-1] == "get-serialno":
            output = b"unit\n"
        else:
            command = argv[-1]
            if self.payload is not None:
                output = self.payload
            elif "board/name" in command:
                output = b"rg35xx-h"
            elif "version.txt" in command:
                output = b"MONO\r\nRETRO\r\n"
            elif "base64" in command:
                output = base64.b64encode(b"baseline")
            else:
                output = b""
            output += b"\r\n__DEVICE_STUDIO_OK__\r\n"
        return CompletedProcess(argv, 0, output, b"")


class SyntheticStudio(studio.Studio):
    physical_backend = False


def mock_operations(device):
    return studio.Operations(device, studio.SafetyState(), authorised=True, simulated=True)


class StudioTest(unittest.TestCase):
    def test_identify_and_list(self):
        mock = MockAdb()
        device = studio.Studio(runner=mock)
        self.assertEqual(device.identify(), "rg35xx-h")
        self.assertEqual(device.themes(), ["MONO", "RETRO"])
        self.assertEqual(mock.commands[-1][1:4], ["-t", "1", "shell"])

    def test_ambiguous_or_missing(self):
        for rows in (b"", b"a\tdevice usb:1-1\nb\tdevice usb:1-2\n", b"unit\toffline\n", b"192.0.2.1:5555\tdevice\n", b"unit\tdevice\n"):
            with self.assertRaises(RuntimeError):
                studio.Studio(runner=MockAdb(rows))

    def test_session_releases_lock(self):
        with studio.device_session("mock-test-unit"):
            with self.assertRaisesRegex(studio.StudioError, "使用中"):
                with studio.device_session("mock-test-unit"):
                    self.fail("同じロックを取得しました")
        with studio.device_session("mock-test-unit"):
            pass

    def test_uncertain_input_is_never_retried(self):
        calls = []

        def failing(command):
            calls.append(command)
            raise studio.subprocess.TimeoutExpired("mock", 1)

        device = SyntheticStudio(runner=MockAdb())
        device.shell = failing
        with self.assertRaises(studio.StudioError) as error:
            device.press(["a", "x"], 600)
        self.assertEqual(error.exception.code, "input_uncertain")
        self.assertEqual(len(calls), 1)
        self.assertIn("a 1\nx 1", calls[0])
        self.assertIn("a 0\nx 0", calls[0])

    def test_board_mismatch(self):
        mock = MockAdb()
        mock.payload = b"rg-other"
        with self.assertRaises(RuntimeError):
            studio.Studio(runner=mock).identify()

    def test_png_geometry(self):
        mock = MockAdb()
        device = studio.Studio(runner=mock)
        for width in (640, 320):
            frame = BytesIO()
            Image.new("RGB", (width, 480)).save(frame, format="PNG")
            png = frame.getvalue()
            mock.payload = base64.b64encode(png)
            if width == 640:
                self.assertEqual(device.screenshot(), png)
            else:
                with self.assertRaises(RuntimeError):
                    device.screenshot()

    def test_standard_commands_and_key_allowlist(self):
        mock = MockAdb()
        device = SyntheticStudio(runner=mock)
        device.picker()
        self.assertIn("FRONTEND restart muxtheme", mock.commands[-1][-1])
        device.key("b")
        self.assertIn("--send 'b 1'", mock.commands[-1][-1])
        self.assertIn("release='b 0'", mock.commands[-1][-1])
        with self.assertRaises(ValueError):
            device.key("reboot")

    def test_backup_hashes_and_no_overwrite(self):
        device = SyntheticStudio(runner=MockAdb())
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "snapshot"
            device.snapshot(out)
            m = json.loads((out / "manifest.json").read_text())
            self.assertEqual(set(m), {studio.ACTIVE, *studio.BOOT})
            self.assertTrue(all(h == studio.digest(b"baseline") for h in m.values()))
            with self.assertRaises(FileExistsError):
                device.snapshot(out)
            with self.assertRaises(ValueError):
                device.restore_boot(out, ["0" * 64, "0" * 64], mock_operations(device))

    def test_restore_writes_fixed_bmp_paths_and_checks_output(self):
        device = SyntheticStudio(runner=MockAdb())
        bmp = BytesIO()
        Image.new("RGB", (640, 480)).save(bmp, format="BMP")
        baseline = bmp.getvalue()
        old = baseline + b"old"
        state = {studio.ACTIVE: b"MONO", **dict.fromkeys(studio.BOOT, old)}
        operation_commands = []
        device.read = state.__getitem__
        def transfer(*args):
            self.assertEqual(args[:3], ("-t", "1", "push"))
            state[args[-1]] = Path(args[-2]).read_bytes()
        def execute(command):
            operation_commands.append(command)
            if command.startswith("if test"):
                return b"no"
            for i, path in enumerate(studio.BOOT):
                if f"mv -f {path}.device-studio-tmp {path}" in command:
                    staged = next(name for name in state if name.endswith(f"/{i}.bmp"))
                    state[path] = state[staged]
            return b""
        device.identify = lambda: "rg35xx-h"
        device.require_connection = lambda: None
        device.run, device.shell = transfer, execute
        with tempfile.TemporaryDirectory() as d:
            source = Path(d)
            for path in studio.BOOT:
                (source / Path(path).name).write_bytes(baseline)
            records = {studio.ACTIVE: studio.digest(b"MONO"), **dict.fromkeys(studio.BOOT, studio.digest(baseline))}
            (source / "manifest.json").write_text(json.dumps(records))
            (source / "active").write_bytes(b"MONO")
            device.restore_boot(source, [studio.digest(old)] * 2, mock_operations(device))
            self.assertEqual([state[key] for key in studio.BOOT], [baseline] * 2)
            self.assertEqual(sum("mv -f" in command for command in operation_commands), 2)
            self.assertEqual(state[studio.ACTIVE], b"MONO")


class CatalogueTest(unittest.TestCase):
    def test_japanese_priority_and_storage(self):
        calls = []
        def backend(system, stem):
            calls.append((system, stem))
            return {"synopsis": {"en": "English", "ja": "日本語の紹介"}}
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "rendered"
            catalogue.preview(backend, "Test System", "架空ゲーム", out)
            self.assertEqual((out / "catalogue/Test System/text/架空ゲーム.txt").read_bytes(), "日本語の紹介".encode())
            self.assertEqual(calls, [("Test System", "架空ゲーム")])
            with self.assertRaises(FileExistsError):
                catalogue.preview(backend, "Test System", "架空ゲーム", out)

    def test_fallback_missing_failure_and_invalid_name(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "rendered"
            for provider in (lambda *_: {}, lambda *_: {"synopsis": {"ja": "  "}}):
                self.assertEqual(catalogue.preview(provider, "Test", "Dummy", out), [])
            with self.assertRaises(ValueError):
                catalogue.preview(lambda *_: {}, "..", "Dummy", out)
            with self.assertRaises(ValueError):
                catalogue.preview(lambda *_: {"png": b"bad"}, "Test", "Dummy", out)
            with self.assertRaises(TimeoutError):
                def unavailable(*_):
                    raise TimeoutError
                catalogue.preview(unavailable, "Test", "Dummy", out)
            self.assertFalse(out.exists())
            catalogue.preview(lambda *_: {"synopsis": {"en": "English"}}, "Test", "Dummy", out)
            self.assertEqual((out / "catalogue/Test/text/Dummy.txt").read_text(), "English")


if __name__ == "__main__":
    unittest.main()
