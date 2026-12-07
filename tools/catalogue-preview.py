"""架空のバックエンドを使うCatalogueプレビュー用の変換器。"""
from pathlib import Path
import struct


def segment(value):
    if not value or value in (".", "..") or any(ch in value for ch in '/\\:\0'):
        raise ValueError("Catalogue名または項目名が不正です")
    return value


def preview(provider, system, stem, output, languages=("ja-JP", "ja", "jp", "en")):
    system, stem = segment(system), segment(stem)
    result = provider(system, stem)
    texts = result.get("synopsis", {})
    text = next((texts[key] for key in languages if key in texts
                 and isinstance(texts[key], str) and texts[key].strip()), None)
    image = result.get("png")
    if image is not None:
        if not isinstance(image, bytes) or len(image) < 24 or image[:8] != b"\x89PNG\r\n\x1a\n" or image[12:16] != b"IHDR" or min(struct.unpack("!II", image[16:24])) < 1:
            raise ValueError("PNGヘッダーが不正です")
    files = {}
    if text is not None:
        files[Path("catalogue") / system / "text" / f"{stem}.txt"] = text.encode("utf-8")
    if image is not None:
        files[Path("catalogue") / system / "box" / f"{stem}.png"] = image
    if files:
        output.mkdir()
        for name, data in files.items():
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)
    return list(files)
