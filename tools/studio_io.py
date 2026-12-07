"""画面の完全性、通信期限、機密ファイルの出力先を検査する。"""
from dataclasses import dataclass
from io import BytesIO
import os
from pathlib import Path
import subprocess
import time

from PIL import Image

from studio_safety import StudioError, reject_redirects


NO_CONSOLE = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass
class Deadline:
    until: float
    cancelled: object = None

    @classmethod
    def start(cls, seconds, cancelled=None):
        return cls(time.monotonic() + seconds, cancelled)

    def remaining(self):
        if self.cancelled is not None and self.cancelled():
            raise StudioError("cancelled", "操作がキャンセルされました")
        remaining = self.until - time.monotonic()
        if remaining <= 0:
            raise StudioError("deadline_exceeded", "操作の期限を超過しました")
        return remaining


def decode_screen(data):
    try:
        if not data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
            raise ValueError("PNG の終端がありません")
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("PNG のシグネチャが不正です")
        offset = 8
        while offset + 12 <= len(data):
            size = int.from_bytes(data[offset:offset+4], "big")
            kind = data[offset+4:offset+8]
            offset += 12 + size
            if kind == b"IEND":
                if size != 0 or offset != len(data):
                    raise ValueError("PNG 終端後に余分なデータがあります")
                break
        else:
            raise ValueError("PNG のチャンクが不完全です")
        with Image.open(BytesIO(data), formats=["PNG"]) as image:
            if image.size != (640, 480):
                raise ValueError("原寸640×480のPNGが必要です")
            image.verify()
        with Image.open(BytesIO(data), formats=["PNG"]) as image:
            image.load()
            return image.convert("RGB")
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        raise StudioError("invalid_png", "原寸640×480の完全なPNGを取得できません") from error


REPOSITORY = Path(__file__).resolve().parent.parent
PRIVATE_DIRECTORY = Path("local/device-data")


def private_output(path, repository=REPOSITORY):
    path = Path(path).absolute()
    base = repository / PRIVATE_DIRECTORY
    if not path.is_relative_to(base) or path == base:
        raise StudioError("unsafe_output", "出力先は local/device-data 以下に指定してください")
    relative = path.relative_to(repository)
    is_reserved = getattr(os.path, "isreserved", lambda part: Path(part).is_reserved())
    if any(part in (".", "..") or part.endswith((" ", ".")) or ":" in part
           or is_reserved(part) for part in relative.parts):
        raise StudioError("unsafe_output", "出力先に使用できないパス要素があります")

    reject_redirects(repository, path)

    tracked = subprocess.run(["git", "ls-files", "-z", "--", relative.as_posix()],
                             cwd=repository, capture_output=True, check=True,
                             creationflags=NO_CONSOLE)
    ignored = subprocess.run(["git", "check-ignore", "-q", "--", relative.as_posix()],
                             cwd=repository, capture_output=True, creationflags=NO_CONSOLE)
    if tracked.stdout or ignored.returncode != 0:
        raise StudioError("unsafe_output", "Git の管理対象外であることを確認できません")
    if path.exists():
        raise FileExistsError(path)
    base.mkdir(parents=True, exist_ok=True)
    return path
