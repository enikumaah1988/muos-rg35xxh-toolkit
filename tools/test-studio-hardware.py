"""Phase 2 の通信・環境・PNG 契約を合成データで確認する。"""
import base64
import json
from io import BytesIO
from subprocess import CalledProcessError, CompletedProcess, TimeoutExpired
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from PIL import Image

from studio_device import MARK, Studio, device_session
from studio_environment import DISPLAY, LANGUAGE, read_environment
from studio_io import Deadline
from studio_flow import image_hash
from studio_safety import Operations, SafetyState, StudioError, digest, drawing_conditions, fingerprint, restoration_identity
from studio_service import Input, Read, ReadKind, Recovery, RecoveryKind, Scenario, Stop, StudioService, Tap, Theme


class Adb:
    def __init__(self):
        self.rows = b"unit device product:dummy transport_id:41\n"
        self.serial = b"unit"
        self.pinned = b"unit"
        self.calls = []
        self.payload = b"rg35xx-h"
        self.marker = True

    def __call__(self, args, **options):
        self.calls.append(args[1:])
        if args[1:] == ["devices", "-l"]:
            output = self.rows
        elif args[1:] == ["-d", "get-serialno"]:
            if self.serial is None:
                raise CalledProcessError(1, args)
            output = self.serial
        elif args[-1] == "get-serialno":
            output = self.pinned
        else:
            output = self.payload
            if self.marker:
                output += b"\r\n" + MARK.encode() + b"\r\n"
        return CompletedProcess(args, 0, output)


class Fixture:
    def __init__(self):
        self.files = {path: b"10\n" for path, _ in DISPLAY.values()}
        self.files.update({"/etc/os-release": b'ID=muos\nVERSION_ID="2606.0"\nBUILD_ID=db2a3bd0\n',
                           "/opt/muos/config/system/version": b"2606.0_ANDROMEDA\n",
                           "/opt/muos/config/system/build": b"db2a3bd0\n",
                           "/proc/mounts": b"/dev/mmcblk0p2 /mnt/boot vfat rw 0 0\n",
                           "/sys/block/mmcblk0/device/cid": b"0123456789abcdef0123456789abcdef\n",
                           LANGUAGE: b"Japanese\n"})

    def identify(self):
        return "rg35xx-h"

    def read(self, path):
        if path not in self.files:
            raise StudioError("remote_failed", "合成欠損")
        return self.files[path]


def png(mode="RGBA", size=(640, 480)):
    data = BytesIO()
    Image.new(mode, size).save(data, "PNG")
    return data.getvalue()


class HardwareTest(unittest.TestCase):
    def test_tap_records_different_frames_and_does_not_retry_timed_out_input(self):
        adb = Adb()
        before, after = png("RGB"), png("RGBA")
        sent = []
        timeout = False

        def runner(args, **options):
            command = args[-1]
            if "pidof muinput" in command:
                sent.append(command)
                self.assertLessEqual(options["timeout"], 12)
                if timeout:
                    raise TimeoutExpired(args, options["timeout"])
            elif "fbgrab" in command:
                adb.payload = base64.b64encode(after if sent else before)
            elif "boot_id" in command:
                adb.payload = b"12345678-1234-5678-abcd-123456789abc"
            else:
                adb.payload = b"rg35xx-h"
            return adb(args, **options)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = SafetyState(root / "ledger.json", serial="unit")
            with (patch.object(SafetyState, "for_device", return_value=state),
                  patch("studio_service.private_output", side_effect=lambda path: path)):
                device = Studio(serial="unit", runner=runner, allow_keys=True)
                service = StudioService(device, Operations(device, state, authorised=True))
                result = service.execute(Tap("right", root / "tap"))
                self.assertTrue(result.ok)
                self.assertEqual(result.confirmed_steps, 1)
                self.assertEqual((root / "tap" / "before.png").read_bytes(), before)
                self.assertEqual((root / "tap" / "after.png").read_bytes(), after)
                self.assertEqual(result.image_sha256, [digest(before), digest(after)])
                self.assertIn("right 1", sent[0])
                self.assertIn("right 0", sent[0])
                self.assertIn("sleep 0.120", sent[0])
                self.assertEqual(service.execute(Tap("a", root / "invalid")).confirmed_steps, 0)
                self.assertEqual(len(sent), 1)

                timeout = True
                result = service.execute(Tap("right", root / "timeout"))
                self.assertEqual(result.code, "input_uncertain")
                self.assertEqual(result.confirmed_steps, 0)
                self.assertEqual(state.read()["pending"]["risk"], "limited_keys")
                self.assertEqual(len(sent), 2)
                self.assertFalse((root / "timeout" / "after.png").exists())
                reopened = StudioService(device, Operations(device, state, authorised=True))
                self.assertEqual(reopened.execute(Tap("right", root / "blocked")).code, "state_unknown")
                self.assertEqual(len(sent), 2)

    def test_usb_marker_optional_and_network_may_coexist(self):
        for marker in (b"", b" usb:1-1"):
            with self.subTest(marker=marker):
                adb = Adb()
                adb.rows = b"network:5555 device transport_id:5\nunit device" + marker + b" transport_id:41\n"
                device = Studio(runner=adb, serial="unit")
                self.assertEqual(device.identify(), "rg35xx-h")
                self.assertEqual(adb.calls[-1][:3], ["-t", "41", "shell"])

    def test_ambiguous_usb_absent_offline_or_mismatched_refused(self):
        for rows, usb, pinned, requested in (
            (b"", None, b"unit", None),
            (b"unit device transport_id:41\nother device transport_id:42", None, b"unit", None),
            (b"unit offline transport_id:41", b"unit", b"unit", None),
            (b"unit unauthorized transport_id:41", b"unit", b"unit", None),
            (b"unit device transport_id:41", b"unit", b"other", None),
            (b"unit device transport_id:41", b"unit", b"unit", "other"),
            (b"unit device", b"unit", b"unit", None),
            (b"unit device transport_id:41\nunit device transport_id:42", b"unit", b"unit", None),
        ):
            adb = Adb()
            adb.rows, adb.serial, adb.pinned = rows, usb, pinned
            with self.subTest(rows=rows), self.assertRaises(StudioError):
                Studio(runner=adb, serial=requested)
            self.assertNotIn("shell", [part for call in adb.calls for part in call])

    def test_transport_change_or_disconnect_rejects_before_shell(self):
        for rows in (b"", b"unit device transport_id:42"):
            adb = Adb()
            device = Studio(runner=adb)
            adb.rows = rows
            with self.assertRaises(StudioError) as raised:
                device.screenshot()
            self.assertEqual(raised.exception.code, "device_disconnected")
            self.assertFalse(any("shell" in call for call in adb.calls))

    def test_expected_environment_and_missing_optional_drawing(self):
        fixture = Fixture()
        fixture.files[DISPLAY["footer-height"][0]] = b"-1"
        fixture.files[DISPLAY["footer-glyph"][0]] = b"-1"
        initial = read_environment(fixture)
        self.assertEqual(initial["os"], "muos 2606.0 andromeda")
        self.assertEqual(initial["build"], "db2a3bd0")
        self.assertTrue(initial["storage"].startswith("sd-cid-sha256:"))
        self.assertEqual(set(drawing_conditions(initial)["display"]), set(DISPLAY))
        del fixture.files[LANGUAGE]
        del fixture.files[DISPLAY["font"][0]]
        observation = read_environment(fixture)
        self.assertEqual(restoration_identity(initial), restoration_identity(observation))
        with self.assertRaises(StudioError):
            drawing_conditions(observation)

    def test_bad_os_build_mount_cid_and_empty_values(self):
        for path, value in (
            ("/etc/os-release", b""),
            ("/etc/os-release", b"ID=muos\nID=muos\nVERSION_ID=2606.0\nBUILD_ID=db2a3bd0"),
            ("/opt/muos/config/system/version", b"2607.0_ANDROMEDA"),
            ("/opt/muos/config/system/build", b"deadbeef"),
            ("/opt/muos/config/system/build", b"\xff"),
            ("/proc/mounts", b"/dev/mmcblk1p2 /mnt/boot vfat rw 0 0"),
            ("/proc/mounts", b"/dev/mmcblk0p2 /mnt/boot vfat rw 0 0\n/dev/mmcblk0p2 /mnt/boot vfat rw 0 0"),
            ("/sys/block/mmcblk0/device/cid", b"0" * 32),
            ("/sys/block/mmcblk0/device/cid", None),
        ):
            fixture = Fixture()
            if value is None:
                del fixture.files[path]
            else:
                fixture.files[path] = value
            with self.subTest(path=path, value=value), self.assertRaises(StudioError):
                read_environment(fixture)

    def test_drawing_change_does_not_change_media_identity(self):
        fixture = Fixture()
        first = read_environment(fixture)
        fixture.files[LANGUAGE] = b"English"
        fixture.files[DISPLAY["brightness"][0]] = b"20"
        second = read_environment(fixture)
        self.assertEqual(restoration_identity(first), restoration_identity(second))
        self.assertNotEqual(drawing_conditions(first), drawing_conditions(second))
        fixture.files["/sys/block/mmcblk0/device/cid"] = b"22222222222222222222222222222222"
        self.assertNotEqual(restoration_identity(first), restoration_identity(read_environment(fixture)))

    def test_phase_guard_rejects_even_with_explicit_operation_permission(self):
        adb = Adb()
        device = Studio(runner=adb, environment_probe=read_environment)
        operations = Operations(device, SafetyState.for_device(device.serial), authorised=True)
        with patch.object(operations, "ready", side_effect=AssertionError("permission check should not be reached")):
            result = StudioService(device, operations).execute(Input(("a",), "0" * 64))
        self.assertEqual(result.code, "phase_read_only")
        with self.assertRaises(StudioError) as raised:
            device.press(("a",), 120)
        self.assertEqual(raised.exception.code, "phase_read_only")

    def test_limited_keys_share_lock_and_preserve_unfinished_input(self):
        adb = Adb()
        frame = png("RGB")
        boot_id = b"12345678-1234-5678-abcd-123456789abc"
        sent = []
        fail_input = False

        def runner(args, **options):
            command = args[-1]
            if "pidof muinput" in command:
                sent.append(command)
                adb.marker = not fail_input
            elif "fbgrab" in command:
                adb.payload = base64.b64encode(frame)
            elif "boot_id" in command:
                adb.payload = boot_id
            else:
                adb.payload = b"rg35xx-h"
            return adb(args, **options)

        with tempfile.TemporaryDirectory() as directory:
            state = SafetyState(Path(directory) / "ledger.json", serial="unit")
            with patch.object(SafetyState, "for_device", return_value=state):
                device = Studio(serial="unit", runner=runner, allow_keys=True)
                operations = Operations(device, state, authorised=True)
                service = StudioService(device, operations)
                request = Input(("down",), digest(frame))
                for blocked in (Theme(), Scenario(), Recovery(RecoveryKind.RESTORE)):
                    self.assertEqual(service.execute(blocked).code, "phase_read_only")
                with device_session("unit"):
                    self.assertEqual(service.execute(request).code, "device_busy")
                service.execute(Stop())
                self.assertEqual(service.execute(request).code, "cancelled")
                service.execute(Stop(resume=True))
                self.assertEqual(sent, [])
                gui_request = Input(("down",), digest(frame), use_displayed_frame=True)
                self.assertEqual(service.execute(gui_request).code, "stale_screen")
                self.assertTrue(service.execute(Read(ReadKind.SCREEN)).ok)
                capture_count = sum("fbgrab" in call[-1] for call in adb.calls)
                self.assertTrue(service.execute(gui_request).ok)
                self.assertEqual(sum("fbgrab" in call[-1] for call in adb.calls) - capture_count, 1)
                self.assertEqual(len(sent), 1)
                self.assertIn(boot_id.decode(), sent[0])
                self.assertIn("down 0", sent[0])
                self.assertIsNone(state.read()["mono"])
                self.assertIsNone(state.read()["pending"])

                fail_input = True
                self.assertEqual(service.execute(request).code, "input_uncertain")
                self.assertEqual(state.read()["pending"]["risk"], "limited_keys")
                adb.marker = True
                fail_input = False
                reconnected = Studio(serial="unit", runner=runner, allow_keys=True)
                reopened = StudioService(reconnected, Operations(reconnected, state, authorised=True))
                self.assertEqual(reopened.execute(request).code, "state_unknown")
                self.assertEqual(len(sent), 2)

    def test_single_navigation_requires_profile_and_never_resends(self):
        adb = Adb()
        frames = []
        sent = []
        active = b"Fixture Theme\n"
        env = {"board": "rg35xx-h", "os": "muos 2606.0 andromeda", "build": "db2a3bd0",
               "language": "fixture", "display": {"font": "1"}}
        images = []
        for colour in ("red", "green", "blue"):
            stream = BytesIO()
            Image.new("RGB", (640, 480), colour).save(stream, format="PNG")
            images.append(stream.getvalue())
        region = (0, 0, 320, 240)
        states = {name: {"hashes": [image_hash(frame, region)]}
                  for name, frame in zip(("from", "to"), images)}
        spec = {"profile_version": 1, "region": region, "states": states,
                "calibration": {"method": "rgb-exact", "signatures_sha256": fingerprint([region, states])},
                "applicability": {"resolution": [640, 480], "environment": env, "start_active_sha256": digest(active)}}

        def runner(args, **options):
            command = args[-1]
            if "pidof muinput" in command:
                sent.append(command)
            elif "fbgrab" in command:
                adb.payload = base64.b64encode(frames.pop(0))
            elif "boot_id" in command:
                adb.payload = b"12345678-1234-5678-abcd-123456789abc"
            elif "base64" in command:
                adb.payload = base64.b64encode(active)
            else:
                adb.payload = b"rg35xx-h"
            return adb(args, **options)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = SafetyState(root / "ledger.json", serial="unit")
            profile = root / "profile.json"
            profile.write_text(json.dumps(spec), encoding="utf-8")
            edge = {"from": "from", "to": "to", "keys": ["down"]}
            with (patch.object(SafetyState, "for_device", return_value=state),
                  patch("studio_service.private_output", side_effect=lambda path: path)):
                device = Studio(serial="unit", runner=runner, allow_keys=True,
                                environment_probe=lambda _: env)
                service = StudioService(device, Operations(device, state, authorised=True))
                self.assertEqual(service.execute(Scenario(profile=profile, evidence=root/"denied",
                                 edge={**edge, "keys": ["a"]})).code, "invalid_data")
                frames[:] = [images[2]]
                self.assertEqual(service.execute(Scenario(profile=profile, evidence=root/"wrong-source",
                                                         edge=edge)).code, "unexpected_screen")
                self.assertEqual(sent, [])
                frames[:] = [images[0]] * 2 + [images[1]] * 3
                passed = service.execute(Scenario(profile=profile, evidence=root/"ok", edge=edge))
                self.assertTrue(passed.ok, passed.code)
                self.assertEqual(passed.confirmed_steps, 1)
                self.assertTrue((root/"ok"/"step-01.png").is_file())
                frames[:] = [images[0]] * 2 + [images[2]]
                failed = service.execute(Scenario(profile=profile, evidence=root/"wrong-destination", edge=edge))
                self.assertEqual(failed.code, "transition_unconfirmed")
                self.assertEqual(service.execute(Scenario(profile=profile, evidence=root/"retry",
                                                         edge=edge)).code, "state_unknown")
                self.assertEqual(len(sent), 2)

    def test_rgb_rgba_and_read_only_capture_command(self):
        adb = Adb()
        device = Studio(runner=adb)
        for mode in ("RGB", "RGBA"):
            frame = png(mode)
            adb.payload = base64.b64encode(frame)
            self.assertEqual(device.screenshot(), frame)
            command = adb.calls[-1][-1]
            self.assertIn("set -o pipefail", command)
            self.assertIn("/dev/stdout 2>&- | base64", command)
            self.assertNotIn("mktemp", command)

    def test_no_completion_marker_even_with_complete_base64_is_refused(self):
        adb = Adb()
        device = Studio(runner=adb)
        adb.payload = base64.b64encode(png())
        adb.marker = False
        with self.assertRaises(StudioError) as raised:
            device.screenshot()
        self.assertEqual(raised.exception.code, "remote_failed")

    def test_capture_rejects_base64_truncation_trailing_and_geometry(self):
        adb = Adb()
        device = Studio(runner=adb)
        frame = png()
        for data in (b"%%%=", base64.b64encode(frame[:-14]), base64.b64encode(frame + frame[-12:]),
                     base64.b64encode(png(size=(320, 240))), base64.b64encode(frame[:-1] + b"x")):
            adb.payload = data
            with self.assertRaises(StudioError):
                device.screenshot()

    def test_capture_cancel_and_timeout_do_not_send_shell(self):
        adb = Adb()
        device = Studio(runner=adb)
        with device.cancellation_scope(lambda: True), self.assertRaises(StudioError):
            device.screenshot()
        with device.time_budget(Deadline.start(0)), self.assertRaises(StudioError):
            device.screenshot()
        self.assertFalse(any("shell" in call for call in adb.calls))


    def test_v3_approval_cannot_survive_a_changed_cid(self):
        fixture = Fixture()
        fixture.serial = "synthetic"
        fixture.environment = lambda: read_environment(fixture)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            manifest = path / "manifest.json"
            manifest.write_bytes(b"synthetic")
            files = {"synthetic": "observed"}
            baseline = {"files": files, "manifest_sha256": digest(manifest.read_bytes())}
            operations = Operations(fixture, SafetyState(path / "state.json"), authorised=True)
            with self.assertRaisesRegex(StudioError, "MONO"):
                operations.ready()
            operations.record_mono(baseline, {"environment": fixture.environment(), "theme_id": "sample",
                                              "sha256": digest(b"record")},
                                   lambda: files, manifest=manifest)
            self.assertEqual(operations.ready()["version"], 3)
            fixture.files["/sys/block/mmcblk0/device/cid"] = b"22222222222222222222222222222222"
            with self.assertRaises(StudioError) as raised:
                operations.ready()
            self.assertEqual(raised.exception.code, "mono_expired")
            self.assertIsNone(operations.state.read()["mono"])

    def test_capture_transport_timeout_does_not_retry_or_return_image(self):
        calls = []
        synthetic = Adb()
        def runner(args, **kwargs):
            if "shell" in args:
                calls.append(args)
                raise TimeoutExpired(args, kwargs["timeout"])
            return synthetic(args, **kwargs)
        device = Studio(runner=runner)
        with device.time_budget(Deadline.start(1)), self.assertRaises(TimeoutExpired):
            device.screenshot()
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
