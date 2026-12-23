from __future__ import annotations

import argparse
import os
import signal
import sys
import time

from . import APP_NAME, __version__


def _check(engine) -> int:
    import importlib
    print(f"{APP_NAME} {__version__}")
    print(f"python {sys.version.split()[0]} on {sys.platform}; app folder: {engine.paths.home}")
    for mod, why in (("PIL", "image tools"), ("pypdf", "PDF text extraction (optional)"), ("keyring", "password storage (optional)"),
                     ("py7zr", "7z archives (optional)"), ("tkinter", "the window")):
        try:
            importlib.import_module(mod)
            print(f"  ok       {mod:8} {why}")
        except Exception:  # noqa: BLE001
            print(f"  missing  {mod:8} {why}")
    ai = engine.settings.data["ai"]
    if not ai.get("enabled"):
        print("  AI       : SWITCHED OFF - the AI chooses the tool for every job (AI tab -> Enable AI)")
    else:
        try:
            models = engine.llm.list_models()
            print(f"  AI       : reachable at {ai.get('base_url')} - {len(models)} model(s): {', '.join(models[:4])}")
        except Exception as exc:  # noqa: BLE001
            print(f"  AI       : NOT reachable at {ai.get('base_url')} - {exc}")
    print(f"  secrets  : {engine.secrets.backend}")
    engine.registry.load_all()
    print(f"  tools    : {len(engine.registry.tools)} loaded: {', '.join(engine.registry.tools)}")
    for fname, msg in engine.registry.errors:
        print(f"    PROBLEM {fname}: {msg}")
    mail = engine.settings.data["mail"]
    print(f"  email    : {'on' if mail['enabled'] else 'off'}, {len(mail['allowed_senders'])} allowed sender(s), provider {mail['provider']}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="wajeeha-dispatch", description=f"{APP_NAME}: email-driven tool caller")
    ap.add_argument("--home", help="app folder (default: next to the program, or ~/WajeehaDispatch)")
    ap.add_argument("--headless", action="store_true", help="run without a window (servers, Raspberry Pi)")
    ap.add_argument("--once", action="store_true", help="check mail once, process everything queued, then exit")
    ap.add_argument("--add-job", metavar="TEXT", help="add a job to the queue and exit (with --file for attachments)")
    ap.add_argument("--file", action="append", default=[], help="file for --add-job / --dry-run (repeatable)")
    ap.add_argument("--dry-run", metavar="TEXT", help="show which tool would be chosen for this request, then exit")
    ap.add_argument("--check", action="store_true", help="print a diagnostic report and exit")
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args(argv)
    if args.version:
        print(f"{APP_NAME} {__version__}")
        return 0

    from .engine import Engine
    headless = args.headless or args.once or args.add_job or args.dry_run or args.check
    engine = Engine(home=args.home, console=bool(headless))

    if args.check:
        return _check(engine)
    if args.dry_run:
        import json
        res = engine.decide(args.dry_run, [os.path.basename(p) for p in args.file])
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["tool"] else 1
    if args.add_job:
        job = engine.add_manual_job(args.add_job, args.file)
        print(f"queued job {job['id']}")
        return 0
    if args.once:
        if engine._mail_ready():
            engine.poll_mail_once()
        while engine.dispatch_once():
            pass
        return 0
    if args.headless:
        engine.start()
        stop = {"flag": False}

        def handler(*_a):
            stop["flag"] = True
        signal.signal(signal.SIGINT, handler)
        try:
            signal.signal(signal.SIGTERM, handler)
        except (ValueError, AttributeError):
            pass
        print(f"{APP_NAME} running (Ctrl+C to stop). App folder: {engine.paths.home}")
        while not stop["flag"]:
            time.sleep(0.5)
        engine.stop()
        return 0

    try:
        from .gui import run_gui
    except Exception as exc:  # noqa: BLE001 - tkinter missing
        print(f"The window could not be opened ({exc}). Use --headless, or install tkinter.", file=sys.stderr)
        return 2
    run_gui(engine)
    return 0


if __name__ == "__main__":
    sys.exit(main())
