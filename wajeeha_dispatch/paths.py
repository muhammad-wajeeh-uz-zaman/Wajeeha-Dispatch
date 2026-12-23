"""Where things live on disk.

Layout (all next to the executable, or in ~/WajeehaDispatch when that is not writable):

    configs/   tool definitions (*.json)         - you edit these
    prompts/   AI task prompts (*.json)          - you edit these
    tools/     external programs your configs call
    data/      settings.json, jobs.txt, state.json, history.jsonl,
               files/<job_id>/in|out, logs/
"""
from __future__ import annotations

import os
import shutil
import sys

from . import APP_SLUG


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> str:
    """Read-only resources shipped inside a PyInstaller build (or the project root when running from source)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return meipass
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _writable(folder: str) -> bool:
    try:
        os.makedirs(folder, exist_ok=True)
        probe = os.path.join(folder, ".wd_write_test")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def resolve_home(explicit: str | None = None) -> str:
    env = explicit or os.environ.get("WD_HOME")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if is_frozen():
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        in_mac_bundle = sys.platform == "darwin" and ".app/Contents/" in exe_dir.replace("\\", "/")
        if not in_mac_bundle and _writable(os.path.join(exe_dir, "data")):
            return exe_dir
        return os.path.join(os.path.expanduser("~"), APP_SLUG)
    return bundle_dir()


class Paths:
    def __init__(self, home: str | None = None):
        self.home = resolve_home(home)
        self.configs = os.path.join(self.home, "configs")
        self.prompts = os.path.join(self.home, "prompts")
        self.tools = os.path.join(self.home, "tools")
        self.data = os.path.join(self.home, "data")
        self.files = os.path.join(self.data, "files")
        self.logs = os.path.join(self.data, "logs")
        self.job_logs = os.path.join(self.logs, "jobs")
        self.settings = os.path.join(self.data, "settings.json")
        self.jobs = os.path.join(self.data, "jobs.txt")
        self.state = os.path.join(self.data, "state.json")
        self.history = os.path.join(self.data, "history.jsonl")
        self.secrets = os.path.join(self.data, "secrets.json")
        self.app_log = os.path.join(self.logs, "app.log")

    def ensure(self) -> None:
        for folder in (self.configs, self.prompts, self.tools, self.data, self.files, self.logs, self.job_logs):
            os.makedirs(folder, exist_ok=True)
        self.seed_resources()

    def seed_resources(self) -> None:
        """Copy bundled example configs/prompts/tools next to the app the first time (never overwrites)."""
        src_root = bundle_dir()
        if os.path.abspath(src_root) == os.path.abspath(self.home):
            return
        for name in ("configs", "prompts", "tools"):
            src = os.path.join(src_root, name)
            dst = os.path.join(self.home, name)
            if not os.path.isdir(src):
                continue
            os.makedirs(dst, exist_ok=True)
            for entry in os.listdir(src):
                target = os.path.join(dst, entry)
                if os.path.exists(target):
                    continue
                try:
                    if os.path.isdir(os.path.join(src, entry)):
                        shutil.copytree(os.path.join(src, entry), target)
                    else:
                        shutil.copy2(os.path.join(src, entry), target)
                except OSError:
                    pass

    def job_dir(self, job_id: str) -> str:
        return os.path.join(self.files, job_id)

    def rel(self, path: str) -> str:
        """Path relative to the data folder (stored in jobs so the app folder stays portable)."""
        return os.path.relpath(path, self.data).replace("\\", "/")

    def abs(self, rel_path: str) -> str:
        return os.path.normpath(os.path.join(self.data, rel_path))
