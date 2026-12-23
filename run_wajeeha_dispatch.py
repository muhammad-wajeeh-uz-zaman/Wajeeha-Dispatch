"""Entry point used by PyInstaller (and handy from source: python run_wajeeha_dispatch.py)."""
import sys

from wajeeha_dispatch.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
