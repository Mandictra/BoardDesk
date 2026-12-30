"""Where BoardDesk keeps its settings and looks for bundled tools.

When run as the packaged .exe from a writable folder (e.g. a flash drive), settings live in
`BoardDesk.json` next to the exe and external tools are looked up in a `tools` folder beside it,
so the whole thing travels together. Otherwise settings go to %APPDATA%\\BoardDesk.
"""
from __future__ import annotations

import os
import sys

APPDATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "BoardDesk")
APPDATA_CONFIG = os.path.join(APPDATA_DIR, "config.json")


def app_dir() -> str:
    """Folder holding BoardDesk.exe (frozen) or the project folder (from source)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _writable(folder: str) -> bool:
    probe = os.path.join(folder, ".boarddesk_write_test")
    try:
        with open(probe, "w") as f:
            f.write("x")
        os.remove(probe)
        return True
    except OSError:
        return False


def config_path() -> str:
    """Portable config next to the exe when possible, else %APPDATA%."""
    if getattr(sys, "frozen", False):
        portable = os.path.join(app_dir(), "BoardDesk.json")
        if os.path.exists(portable) or _writable(app_dir()):
            return portable
    return APPDATA_CONFIG


def portable_tools_dir() -> str | None:
    d = os.path.join(app_dir(), "tools")
    return d if os.path.isdir(d) else None
