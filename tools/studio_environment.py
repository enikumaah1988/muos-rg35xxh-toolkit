"""Phase 1 で照合した環境情報を読み取り専用で取得する。"""
import re
import shlex

from studio_safety import StudioError, digest

BOOT_SOURCE = "/dev/mmcblk0p2"
SYSTEM = "/opt/muos/config/system"
SETTINGS = "/opt/muos/config/settings"
LANGUAGE = f"{SETTINGS}/general/language"
DISPLAY = {
    "font": (f"{SETTINGS}/advanced/font", r"[0-9]+"),
    "footer-glyph": (f"{SETTINGS}/theme/glyph_size_footer", r"-?[0-9]+"),
    "footer-height": (f"{SETTINGS}/theme/footer_height", r"-?[0-9]+"),
    "orientation": (f"{SETTINGS}/general/orientation", r"[0-9]+"),
    "theme-resolution": (f"{SETTINGS}/general/theme_resolution", r"[0-9]+"),
    "theme-scaling": (f"{SETTINGS}/general/theme_scaling", r"[0-9]+"),
    "brightness": (f"{SETTINGS}/general/brightness", r"[0-9]+"),
    "colour-mode": (f"{SETTINGS}/colour/schedule_mode", r"[0-9]+"),
    "colour-sunrise": (f"{SETTINGS}/colour/sunrise_temp", r"[0-9]+"),
    "colour-sunset": (f"{SETTINGS}/colour/sunset_temp", r"[0-9]+"),
    "colour-sunrise-time": (f"{SETTINGS}/colour/sunrise_time", r"[0-9]+"),
    "colour-sunset-time": (f"{SETTINGS}/colour/sunset_time", r"[0-9]+"),
    "colour-temperature": ("/sys/class/disp/disp/attr/color_temperature", r"-?[0-9]+"),
}


def required_text(device, path):
    try:
        value = device.read(path).decode("utf-8", errors="strict").strip()
    except UnicodeError as error:
        raise StudioError("environment_invalid", "環境情報の UTF-8 が不正です") from error
    except StudioError as error:
        if error.code == "remote_failed":
            raise StudioError("environment_unknown", "環境情報の取得元を読み取れません") from error
        raise
    if not value or "\x00" in value:
        raise StudioError("environment_unknown", "環境情報が空です")
    return value


def release_fields(contents):
    required = {"ID", "VERSION_ID", "BUILD_ID"}
    result = {}
    for line in contents.splitlines():
        key, sep, value = line.partition("=")
        if not sep or key not in required:
            continue
        values = shlex.split(value)
        if key in result or len(values) != 1 or not values[0]:
            raise ValueError("os-release の必須項目が不正です")
        result[key] = values[0]
    if result.keys() != required:
        raise ValueError("os-release の必須項目がありません")
    return result


def boot_identity(device):
    records = [line.split() for line in required_text(device, "/proc/mounts").splitlines()]
    mounts = [fields for fields in records if len(fields) >= 2 and fields[1] == "/mnt/boot"]
    if len(mounts) != 1 or mounts[0][:3] != [BOOT_SOURCE, "/mnt/boot", "vfat"]:
        raise ValueError("復元対象のブートマウントが一意に一致しません")
    parent = re.fullmatch(r"/dev/(mmcblk[0-9]+)p[0-9]+", mounts[0][0])[1]
    cid = required_text(device, f"/sys/block/{parent}/device/cid").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", cid) or cid in ("0" * 32, "f" * 32):
        raise ValueError("SD の CID が不正です")
    return "sd-cid-sha256:" + digest(bytes.fromhex(cid))


def optional_condition(device, path, pattern):
    try:
        value = required_text(device, path)
    except StudioError as error:
        if error.code in ("environment_unknown", "environment_invalid"):
            return None
        raise
    return value if re.fullmatch(pattern, value) else None


def read_environment(device, *, include_storage=True):
    board = device.identify()
    try:
        release = release_fields(required_text(device, "/etc/os-release"))
        version = re.fullmatch(r"([0-9]+\.[0-9]+)[_ ]([A-Za-z]+)",
                               required_text(device, f"{SYSTEM}/version"))
        build = required_text(device, f"{SYSTEM}/build").lower()
        if (release["ID"].casefold() != "muos" or version is None
                or version[1] != release["VERSION_ID"]
                or not re.fullmatch(r"[0-9a-f]{8}", build) or build != release["BUILD_ID"].lower()):
            raise ValueError("OS またはビルドの取得元が一致しません")
        if (version[1], version[2].casefold(), build) != ("2606.0", "andromeda", "db2a3bd0"):
            raise ValueError("対象ビルドを確認できません")
        storage = boot_identity(device) if include_storage else None
    except ValueError as error:
        raise StudioError("environment_invalid", "OS・ビルド・ブート媒体を確認できません") from error
    result = {"board": board, "os": f"{release['ID'].casefold()} {version[1]} {version[2].casefold()}",
              "build": build}
    if storage is not None:
        result["storage"] = storage
    language = optional_condition(device, LANGUAGE, r"[^\r\n\x00-\x1f]+")
    display = {name: optional_condition(device, path, pattern)
               for name, (path, pattern) in DISPLAY.items()}
    if language is not None:
        result["language"] = language
    if all(value is not None for value in display.values()):
        result["display"] = display
    return result
