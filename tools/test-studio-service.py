"""共通操作、停止、収録証跡の合成データ試験。"""
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import runpy
import subprocess
import sys
from threading import Event, Timer
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from studio_device import Studio, run_cancellable
from studio_flow import capture_frames
from studio_io import REPOSITORY
from studio_mock import MockDevice
from studio_safety import Operations, SafetyState, StudioError, digest
from studio_service import CaptureSeries, Input, Read, ReadKind, Stop, StudioService


def usb_runner(args, **kwargs):
    if args[-2:] == ["devices", "-l"]:
        output = b"unit device usb:1-1 transport_id:1\n"
    elif args[-1] == "get-serialno":
        output = b"unit\n"
    elif "board/name" in args[-1]:
        output = b"rg35xx-h\n__DEVICE_STUDIO_OK__\n"
    else:
        output = b""
    return subprocess.CompletedProcess(args, 0, output)


class ServiceTest(unittest.TestCase):
    def test_cli_and_gui_input_share_request_and_result(self):
        cli = runpy.run_path(str(Path(__file__).with_name("device-studio.py")))
        device = MockDevice()
        service = StudioService(device, simulated=True)
        frame = service.execute(Read(ReadKind.SCREEN))
        self.assertTrue(frame.ok)
        screen = digest(frame.frame)
        request = cli["to_request"](Namespace(command="key", key="down", screen_sha256=screen))
        self.assertEqual(request, Input(("down",), screen))
        result = service.execute(request)
        self.assertTrue(result.ok)
        self.assertEqual(result.confirmed_steps, 1)
        self.assertEqual(device.cursor, 1)
        self.assertNotIn("frame", result.evidence())
        self.assertEqual(result.image_sha256, [digest(result.frame)])
        self.assertNotEqual(frame.run_id, result.run_id)

    def test_long_and_simultaneous_input_use_only_typed_backend_call(self):
        device = MockDevice()
        service = StudioService(device, simulated=True)
        request = Input(("a", "x"), digest(device.screenshot()), 600)
        with patch.object(device, "press", wraps=device.press) as press:
            self.assertTrue(service.execute(request).ok)
            press.assert_called_once_with(("a", "x"), 600)
            self.assertEqual(service.execute(Input(("reboot",), request.screen_sha256)).code, "invalid_data")

    def test_device_backend_cannot_attach_with_simulated_permissions(self):
        runner = Mock(side_effect=usb_runner)
        real = Studio(runner=runner)
        with self.assertRaises(ValueError):
            StudioService(real, simulated=True)
        with self.assertRaises(ValueError):
            StudioService(real)
        with self.assertRaises(StudioError) as error:
            real.environment()
        self.assertEqual(error.exception.code, "environment_unknown")
        self.assertEqual(runner.call_count, 11)

    def test_stop_latches_and_busy_calls_do_not_queue(self):
        device = MockDevice()
        service = StudioService(device, simulated=True)
        entered, release = Event(), Event()
        screen = digest(device.screenshot())
        original = device.tap

        def slow(key):
            original(key)
            entered.set()
            release.wait(3)

        with ThreadPoolExecutor(max_workers=1) as executor, patch.object(device, "tap", side_effect=slow) as tap:
            future = executor.submit(service.execute, Input(("down",), screen))
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(service.execute(Read(ReadKind.SCREEN)).code, "device_busy")
                self.assertEqual(service.execute(Stop()).code, "stop_requested")
                self.assertEqual(service.execute(Stop(resume=True)).code, "device_busy")
            finally:
                release.set()
            result = future.result(2)
            self.assertEqual(result.code, "cancelled")
            self.assertEqual(result.safety, "state_unknown")
            self.assertEqual(service.execute(Input(("a",), screen)).code, "cancelled")
            self.assertEqual(service.execute(Stop(resume=True)).safety, "state_unknown")
            self.assertEqual(service.execute(Input(("a",), screen)).code, "state_unknown")
            tap.assert_called_once_with("down")

    def test_stop_kills_only_host_process_without_waiting_for_natural_exit(self):
        cancelled = Event()
        timer = Timer(0.2, cancelled.set)
        timer.start()
        before = time.monotonic()
        try:
            with self.assertRaises(StudioError) as error:
                run_cancellable([sys.executable, "-c", "import time; time.sleep(8)"], 10, cancelled.is_set)
        finally:
            timer.cancel()
        self.assertEqual(error.exception.code, "cancelled")
        self.assertLess(time.monotonic() - before, 2)

    def test_capture_schedule_records_missed_slots_and_processing_time(self):
        device = Mock()
        clock = [10.0]

        def grab():
            clock[0] += 0.9
            return b"synthetic frame"

        with patch("studio_flow.time.monotonic", side_effect=lambda: clock[0]), patch(
            "studio_flow.time.sleep", side_effect=lambda amount: clock.__setitem__(0, clock[0] + amount)
        ):
            device.screenshot.side_effect = grab
            records = [record for record, _ in capture_frames(device, 4, 0.25)]
        self.assertEqual([record["status"] for record in records], ["captured", "missed", "missed", "delayed"])
        self.assertEqual(records[0]["duration_ms"], 900)
        self.assertEqual(records[-1]["scheduled_ms"], 750)
        self.assertEqual(device.screenshot.call_count, 2)

    def test_evidence_uses_private_directory_and_audits_frame(self):
        service = StudioService(MockDevice(), simulated=True)
        parent = REPOSITORY / "local" / "device-data"
        parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=parent) as temporary:
            output = Path(temporary) / "evidence"
            result = service.execute(Read(ReadKind.EVIDENCE, output))
            self.assertTrue(result.ok, result.code)
            report = json.loads((output / "operation.json").read_bytes())
            self.assertEqual(report["run_id"], result.run_id)
            self.assertEqual(report["target"]["mode"], "mock")
            self.assertEqual(report["image_sha256"], [digest((output / "screen.png").read_bytes())])
        rejected = service.execute(Read(ReadKind.EVIDENCE, REPOSITORY / "docs" / "forbidden"))
        self.assertEqual(rejected.code, "unsafe_output")


    def test_binding_rejects_foreign_object_and_ledger_before_transport(self):
        runner = Mock(side_effect=usb_runner)
        first, second = Studio(runner=runner), Studio(runner=runner)
        own = SafetyState.for_device(first.serial)
        foreign = SafetyState.for_device("other")
        for operations in (Operations(second, own, authorised=False),
                           Operations(first, foreign, authorised=False),
                           Operations(first, SafetyState(own.path.with_name("wrong.json"),
                                                         repository=own.repository, serial=first.serial),
                                      authorised=False)):
            with self.assertRaisesRegex(StudioError, "一致"):
                StudioService(first, operations)
        service = StudioService(first, Operations(first, own, authorised=False))
        first.serial = "changed"
        self.assertEqual(service.execute(Read(ReadKind.IDENTIFY)).code, "binding_mismatch")
        self.assertEqual(runner.call_count, 6)

    def test_connection_loss_retains_journal_and_audit_links_recovery(self):
        device = MockDevice()
        service = StudioService(device, simulated=True, connected=False)
        request = Input(("down",), digest(device.screenshot()))
        self.assertEqual(service.execute(request).code, "disconnected")
        self.assertTrue(service.connect().ok)
        self.assertEqual(service.disconnect().safety, "disconnected")
        self.assertTrue(service.connect().ok)
        with patch.object(device, "press", side_effect=ConnectionError):
            interrupted = service.execute(request)
        self.assertFalse(service.connected)
        pending = service.operations.state.read()["pending"]
        self.assertEqual(pending["run_id"], interrupted.run_id)
        self.assertEqual(interrupted.operation_ids, [pending["id"]])
        self.assertEqual(service.connect().safety, "state_unknown")
        self.assertEqual(service.execute(request).code, "state_unknown")
        ids = []
        with service.operations.trace("recovery-run", ids):
            observed = service.operations.inspect(device.observe_recovery)
            token = observed["confirmation"]
            record = {"confirmation": token, "keys_released": True, "processing_stopped": True,
                      "method": "合成確認"}
            service.operations.acknowledge(token, device.observe_recovery, input_record=record)
        self.assertEqual(ids, interrupted.operation_ids)
        self.assertEqual(service.operations.state.read()["last_recovery"]["origin_run_id"], interrupted.run_id)

    def test_audit_failure_does_not_report_failed_device_operation(self):
        device = MockDevice()
        service = StudioService(device, simulated=True, audit=True)
        with patch("studio_service.backend.write_json", side_effect=PermissionError):
            result = service.execute(Input(("down",), digest(device.screenshot())))
        self.assertTrue(result.ok)
        self.assertEqual(result.evidence_code, "evidence_write_failed")
        self.assertEqual(device.cursor, 1)
        self.assertEqual(len(result.operation_ids), 1)


if __name__ == "__main__":
    unittest.main()
