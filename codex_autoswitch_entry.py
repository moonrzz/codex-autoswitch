"""PyInstaller entrypoint for Codex AutoSwitch Desktop App & CLI."""

from __future__ import annotations

import multiprocessing
import os
import sys
from pathlib import Path


def main() -> int:
    multiprocessing.freeze_support()

    # In frozen mode, anchor relative paths (config.json, data/) next to the executable.
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        try:
            os.chdir(exe_dir)
        except OSError:
            pass

    from codex_autoswitch.__main__ import main as cli_main

    argv = sys.argv[1:]
    # Double-clicking the .exe with no arguments opens the Desktop GUI directly.
    if not argv:
        argv = ["gui"]
    return int(cli_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
