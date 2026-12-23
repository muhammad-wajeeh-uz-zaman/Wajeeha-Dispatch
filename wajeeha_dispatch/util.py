from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import tempfile
import time
import unicodedata

_RESERVED = {"con", "prn", "aux", "nul", *{f"com{i}" for i in range(1, 10)}, *{f"lpt{i}" for i in range(1, 10)}}


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def new_job_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + _secrets.token_hex(2)


def safe_name(name: str, default: str = "file", maxlen: int = 120) -> str:
    """Make an attacker-supplied file name safe on Windows, macOS and Linux (no paths, no odd characters)."""
    name = unicodedata.normalize("NFC", str(name or ""))
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]", "_", name).strip(" .")
    if not name:
        name = default
    stem, ext = os.path.splitext(name)
    if len(ext) > 16:
        stem, ext = name[:100], ""
    if stem.lower() in _RESERVED:
        stem = "_" + stem
    stem = stem[: max(1, maxlen - len(ext))].rstrip(" .") or default
    return stem + ext


def unique_path(folder: str, name: str) -> str:
    stem, ext = os.path.splitext(name)
    candidate = os.path.join(folder, name)
    counter = 1
    while os.path.exists(candidate):
        candidate = os.path.join(folder, f"{stem}_{counter}{ext}")
        counter += 1
    return candidate


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"


def atomic_write_text(path: str, text: str) -> None:
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def ext_of(name: str) -> str:
    """Lower-case extension including the dot; understands .tar.gz style double extensions."""
    low = name.lower()
    for double in (".tar.gz", ".tar.bz2", ".tar.xz"):
        if low.endswith(double):
            return double
    return os.path.splitext(low)[1]


def truncate(text: str, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"
