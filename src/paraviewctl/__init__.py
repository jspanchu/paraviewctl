"""Drive a running ParaView GUI from outside with JSON over HTTP.

The server half (server.py, ops_*.py) runs inside ParaView and needs PySide6;
this module and the clients (client.py, cli.py) use only the standard library.
"""
import os
import sys
from pathlib import Path

__version__ = "0.1.0"


def config_dir():
    """Return ParaView's per-user configuration directory.

    Returns
    -------
    pathlib.Path
        ``%APPDATA%/ParaView`` on Windows, ``~/.config/ParaView`` elsewhere.
    """
    if sys.platform == "win32":
        return Path(os.environ["APPDATA"]) / "ParaView"
    return Path("~/.config/ParaView").expanduser()
