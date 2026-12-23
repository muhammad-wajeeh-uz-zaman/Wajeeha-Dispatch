"""Build a standalone Wajeeha Dispatch folder with PyInstaller. Run it ON each OS you want a binary for.

    python build.py                  # window app (Windows/macOS: no console; Linux: normal)
    python build.py --console        # keep a console window (see --headless output on Windows)
    python build.py --onefile        # single file (slower start; the folder build is recommended)

Result: dist/WajeehaDispatch/  and  dist/WajeehaDispatch-<os>-<arch>.zip
"""
import argparse
import importlib.util
import os
import platform
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
NAME = "WajeehaDispatch"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--console", action="store_true")
    ap.add_argument("--onefile", action="store_true")
    args = ap.parse_args()
    os.chdir(ROOT)
    if importlib.util.find_spec("PyInstaller") is None:
        print("PyInstaller is missing: pip install pyinstaller")
        return 1
    if importlib.util.find_spec("tkinter") is None:
        print("tkinter is missing (Linux: sudo apt install python3-tk)")
        return 1
    sep = os.pathsep
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--name", NAME,
           "--collect-submodules", "wajeeha_dispatch"]
    if args.onefile:
        cmd.append("--onefile")
    if not args.console and sys.platform in ("win32", "darwin"):
        cmd.append("--windowed")
    for folder in ("configs", "prompts", "tools"):
        if os.path.isdir(folder):
            cmd += ["--add-data", f"{folder}{sep}{folder}"]
    if importlib.util.find_spec("keyring") is not None:
        cmd += ["--collect-submodules", "keyring.backends"]
    cmd.append("run_wajeeha_dispatch.py")
    print(" ".join(cmd))
    rc = subprocess.call(cmd)
    if rc != 0:
        return rc
    tag = f"{sys.platform}-{platform.machine().lower()}"
    out = os.path.join(ROOT, "dist")
    folder = os.path.join(out, NAME)
    if os.path.isdir(folder):
        archive = shutil.make_archive(os.path.join(out, f"{NAME}-{tag}"), "zip", out, NAME)
        print(f"\nBuilt: {folder}\nZip:   {archive}")
    else:
        print(f"\nBuilt: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
