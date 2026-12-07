"""画面遷移の成功・異常停止を実機なしで検証する。"""
import importlib.util
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
import subprocess
import tempfile
import unittest

from PIL import Image
from studio_safety import Operations, SafetyState

spec = importlib.util.spec_from_file_location("workflow", Path(__file__).with_name("studio-workflow.py"))
flow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flow)


def frame(colour):
    data = BytesIO()
    Image.new("RGB", (640, 480), colour).save(data, format="PNG")
    return data.getvalue()


class Device:
    validate_press = staticmethod(flow.studio.Studio.validate_press)

    def __init__(self, change="picker", disconnect=False):
        self.state = "home"
        self.frames = {"home": frame("#151515"), "picker": frame("#333333"),
                       "done": frame("#555555"), "other": frame("#0000ff")}
        self.change = change
        self.disconnect = disconnect
        self.inputs = []
        self.path = "MONO"

    def time_budget(self, _deadline):
        return nullcontext()

    def identify(self):
        return "mock"

    def screenshot(self):
        if self.disconnect and self.inputs:
            raise subprocess.TimeoutExpired("mock adb", 1)
        return self.frames[self.state]

    def read(self, path):
        return self.path.encode() if path == flow.studio.ACTIVE else b"unchanged"

    def themes(self):
        return ["MONO", "RETRO"]

    def picker(self):
        self.inputs.append(("standard-picker", 0))
        self.state = self.change

    def press(self, keys, hold):
        self.inputs.append((keys, hold))
        if self.state == "home":
            self.state = self.change
        else:
            self.state, self.path = "done", "RETRO"


def profile(device):
    rect = [0, 40, 640, 430]
    return {"region": rect, "states": {
        name: {"hashes": [flow.image_hash(device.frames[name], rect)]} for name in ("home", "picker", "done")
    }, "themes": {"RETRO": {"start": "home", "steps": [
        {"from": "home", "to": "picker", "keys": ["down"]},
        {"from": "picker", "to": "done", "keys": ["a", "x"], "hold_ms": 600},
    ]}}}


def workflow(device, plan):
    operations = Operations(device, SafetyState(), authorised=True, simulated=True)
    return flow.Flow(device, plan, operations)


class WorkflowTest(unittest.TestCase):
    def test_switch_and_evidence(self):
        device = Device()
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "result"
            workflow(device, profile(device)).select("RETRO", out)
            self.assertEqual(device.inputs, [(["down"], 120), (["a", "x"], 600)])
            self.assertTrue((out / "after.json").exists())
            self.assertEqual(len(list(out.glob("*.png"))), 4)

    def test_standard_picker_route_and_metrics(self):
        device = Device()
        plan = profile(device)
        plan["themes"]["RETRO"]["steps"][0] = {"from": "home", "to": "picker", "action": "open-picker"}
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "result"
            workflow(device, plan).select("RETRO", out)
            self.assertEqual(device.inputs[0], ("standard-picker", 0))
            result = flow.metrics(out / "before.png", (0, 0, 40, 40), (21, 21, 21))
            self.assertEqual(result["rightmost_matching_x"], 39)

    def test_missing_or_unknown_screen_never_sends_second_key(self):
        for device in (Device("other"), Device(disconnect=True)):
            with tempfile.TemporaryDirectory() as d:
                out = Path(d) / "result"
                with self.assertRaises((RuntimeError, subprocess.TimeoutExpired)):
                    workflow(device, profile(device)).select("RETRO", out)
                self.assertEqual(len(device.inputs), 1)
                self.assertTrue((out / "stopped.json").exists())

    def test_wrong_initial_screen(self):
        with tempfile.TemporaryDirectory() as d:
            device = Device()
            device.state = "other"
            with self.assertRaises(RuntimeError):
                workflow(device, profile(device)).select("RETRO", Path(d) / "result")
            self.assertEqual(device.inputs, [])

    def test_expired_transition_does_not_start_input(self):
        with tempfile.TemporaryDirectory() as d:
            device = Device("home")
            plan = profile(device)
            with self.assertRaises(RuntimeError):
                workflow(device, plan).transition(plan["themes"]["RETRO"]["steps"][0], Path(d), 1, timeout=0)
            self.assertEqual(device.inputs, [])

    def test_ambiguous_signature_and_invalid_hold(self):
        device = Device()
        plan = profile(device)
        plan["states"]["picker"]["hashes"] = plan["states"]["home"]["hashes"]
        with self.assertRaises(ValueError):
            workflow(device, plan)
        for keys, hold in ((["a", "a"], 120), (["a"], 4000), (["power"], 100)):
            with self.assertRaises(ValueError):
                device.validate_press(keys, hold)

    def test_capture_series_preserves_partial_result(self):
        device = Device()
        with tempfile.TemporaryDirectory() as d:
            flow.burst(device, Path(d) / "frames", 2, 0.25)
            self.assertEqual(len(list((Path(d) / "frames").glob("*.png"))), 2)


if __name__ == "__main__":
    unittest.main()
