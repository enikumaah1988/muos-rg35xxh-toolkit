"""端末接続を持たない Device Studio のシミュレーター。"""
from io import BytesIO

from PIL import Image, ImageDraw
from studio_device import KEYS
from studio_safety import digest


class MockDevice:
    themes = ("Sample Light", "Sample Dark")
    keys = KEYS

    def __init__(self):
        self.theme = self.themes[1]
        self.cursor = 0

    def identify(self):
        return "mock"

    def tap(self, key):
        if key not in self.keys:
            raise ValueError("未対応のキー")
        if key in ("up", "down", "left", "right"):
            self.cursor = (self.cursor + (-1 if key in ("up", "left") else 1)) % 3

    def press(self, keys, hold_ms):
        for key in keys:
            self.tap(key)

    def select_theme(self, theme):
        if theme not in self.themes:
            raise ValueError("未対応のテーマ")
        self.theme = theme

    def snapshot(self):
        return self.theme, self.cursor

    def observe_recovery(self, _pending):
        return {"screen": digest(self.screenshot()), "active": digest(self.theme.encode("utf-8"))}

    def restore(self, snapshot):
        theme, cursor = snapshot
        if theme not in self.themes or type(cursor) is not int or not 0 <= cursor < 3:
            raise ValueError("保存内容が不正です")
        self.theme, self.cursor = theme, cursor

    def screenshot(self):
        light = self.theme == self.themes[0]
        bg, ink, panel = ("#EEEEEE", "#18181B", "#D4D4D8") if light else ("#18181B", "#FAFAFA", "#27272A")
        image = Image.new("RGB", (640, 480), bg)
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, 640, 74), fill="#3F3F46")
        draw.text((35, 29), "SIMULATED DEVICE / 640 x 480", fill="white")
        draw.text((36, 108), self.theme, fill=ink)
        for index, label in enumerate(("Library", "Applications", "Settings")):
            y = 150 + 78 * index
            draw.rounded_rectangle((36, y, 603, y + 60), radius=8,
                                   fill=("#A1A1AA" if light else "#52525B") if index == self.cursor else panel)
            draw.text((60, y + 23), label, fill="white" if index == self.cursor else ink)
        draw.text((36, 430), "ARROW KEYS  /  MOVE SELECTION", fill=ink)
        stream = BytesIO()
        image.save(stream, format="PNG")
        return stream.getvalue()
