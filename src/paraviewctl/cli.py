"""The paraviewctl-setup and paraviewctl-launch commands.

Run them from the venv paraviewctl is installed in: that venv is the one
ParaView loads with --venv, so its Python must match ParaView's.
"""
import argparse
import ctypes
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent / "_plugin"
# Remembers the ParaView chosen at setup, so launch needs no --paraview.
SETTINGS = Path(sys.prefix) / "paraviewctl-setup.json"
PARAVIEW_HELP = ("ParaView .app bundle, install folder or executable (default: the one setup used, "
                 "else paraview on PATH, else the newest /Applications/ParaView*.app)")


def _natural_key(path):
    """Return a sort key that orders ParaView-6.10 after ParaView-6.9.

    Parameters
    ----------
    path : pathlib.Path
        A path whose name may contain version numbers.

    Returns
    -------
    list
        The name split into text and integer parts.
    """
    return [int(s) if s.isdigit() else s for s in re.split(r"(\d+)", path.name)]


def paraview_root(given=None):
    """Return the root of the ParaView install to use.

    Parameters
    ----------
    given : str or None
        A ParaView .app bundle, install prefix or executable.  If None: the
        one saved by setup, else ``paraview`` on PATH, else the newest
        /Applications/ParaView*.app on macOS.

    Returns
    -------
    pathlib.Path
        The .app bundle on macOS, the install prefix elsewhere.
    """
    if given is None and SETTINGS.exists():
        given = json.loads(SETTINGS.read_text()).get("paraview")
    if given is None:
        given = shutil.which("paraview")
    if given is None and sys.platform == "darwin":
        apps = sorted(Path("/Applications").glob("ParaView*.app"), key=_natural_key)
        given = apps[-1] if apps else None
    if given is None:
        sys.exit("paraviewctl: no ParaView found; pass --paraview PATH")
    path = Path(given).expanduser().resolve()
    if not path.exists():
        sys.exit(f"paraviewctl: {path} does not exist")
    if path.is_file():  # .../bin/paraview or .../Contents/MacOS/paraview
        path = path.parent.parent
        if path.name == "Contents":
            path = path.parent
    return path


def paraview_exe(root):
    """Return the paraview GUI executable of an install.

    Parameters
    ----------
    root : pathlib.Path
        The install, as paraview_root() returns it.

    Returns
    -------
    pathlib.Path
        The executable.
    """
    name = "paraview.exe" if sys.platform == "win32" else "paraview"
    for exe in (root / "Contents" / "MacOS" / name, root / "bin" / name):
        if exe.is_file():
            return exe
    sys.exit(f"paraviewctl: no {name} in {root}")


def _find_file(root, pattern):
    """Return the first file under *root* that matches *pattern*, or None.

    Parameters
    ----------
    root : pathlib.Path
        Folder to search recursively.
    pattern : str
        Glob pattern, relative to any folder under *root*.

    Returns
    -------
    pathlib.Path or None
        The match that sorts first.
    """
    return next((p for p in sorted(root.rglob(pattern)) if p.is_file()), None)


def python_version(root):
    """Return the Python version a ParaView install embeds.

    Parameters
    ----------
    root : pathlib.Path
        The install.

    Returns
    -------
    str or None
        For example ``"3.12"``; None if no Python library was found.
    """
    lib = _find_file(root, "python3*.dll" if sys.platform == "win32" else "libpython3.*")
    m = re.search(r"python3\.?(\d+)", lib.name) if lib else None
    return f"3.{m.group(1)}" if m else None


def qt_version(root):
    """Return the Qt version a ParaView install uses, from QtCore's qVersion().

    Parameters
    ----------
    root : pathlib.Path
        The install.

    Returns
    -------
    str
        For example ``"6.9.0"``.
    """
    pattern = {"darwin": "QtCore.framework/Versions/A/QtCore", "win32": "Qt6Core.dll"}
    lib = _find_file(root, pattern.get(sys.platform, "libQt6Core.so.6"))
    if lib is None:
        sys.exit(f"paraviewctl: no QtCore library in {root}; pass --pyside-version")
    if sys.platform == "win32":
        os.add_dll_directory(str(lib.parent))
    qt = ctypes.CDLL(str(lib))
    qt.qVersion.restype = ctypes.c_char_p
    return qt.qVersion().decode()


def _install_command(root, requirement):
    """Return the command that installs *requirement* into this environment.

    Parameters
    ----------
    root : pathlib.Path
        The ParaView install, whose bundled uv is used if none is on PATH.
    requirement : str
        A pip requirement, e.g. ``"PySide6-Essentials==6.9.0"``.

    Returns
    -------
    list of str
        uv if available (uv venvs have no pip), else this Python's pip.
    """
    uv = shutil.which("uv") or _find_file(root, "uv.exe" if sys.platform == "win32" else "bin/uv")
    if uv:
        return [str(uv), "pip", "install", "--python", sys.executable, requirement]
    return [sys.executable, "-m", "pip", "install", requirement]


def setup_main(argv=None):
    """Run paraviewctl-setup: install the PySide6 that matches ParaView's Qt
    into this venv, and remember which ParaView to launch.

    Parameters
    ----------
    argv : list of str, optional
        Arguments without the program name; defaults to ``sys.argv[1:]``.

    Returns
    -------
    int
        Exit status.
    """
    parser = argparse.ArgumentParser(
        prog="paraviewctl-setup",
        description="Install the PySide6 that matches ParaView's Qt into this venv.")
    parser.add_argument("--paraview", help=PARAVIEW_HELP)
    parser.add_argument("--pyside-version", help="override the PySide6 version (default: ParaView's Qt version)")
    parser.add_argument("--plugin-path", action="store_true",
                        help="only print the folder to put on PV_PLUGIN_PATH")
    args = parser.parse_args(argv)
    if args.plugin_path:
        print(PLUGIN_DIR)
        return 0
    if sys.prefix == sys.base_prefix:
        sys.exit("paraviewctl: install paraviewctl in a venv: ParaView loads it with --venv")
    root = paraview_root(args.paraview)
    exe = paraview_exe(root)
    print(f"ParaView: {exe}")
    ours = f"{sys.version_info.major}.{sys.version_info.minor}"
    theirs = python_version(root)
    if theirs is None:
        print(f"warning: could not find ParaView's Python version; this venv has {ours}", file=sys.stderr)
    elif theirs != ours:
        sys.exit(f"paraviewctl: ParaView embeds Python {theirs}, but this venv has {ours}.\n"
                 f"Make a venv with Python {theirs} and install paraviewctl there, e.g.\n"
                 f"  uv venv -p {theirs} VENV && uv pip install --python VENV paraviewctl")
    version = args.pyside_version
    if version is None:
        version = qt_version(root)
        print(f"ParaView's Qt: {version}")
    sys.stdout.flush()  # keep our lines before the installer's when piped
    # The exact version: PySide uses Qt private API, so a newer patch release
    # can need symbols ParaView's Qt does not have.
    subprocess.run(_install_command(root, f"PySide6-Essentials=={version}"), check=True)
    SETTINGS.write_text(json.dumps({"paraview": str(exe)}))
    print(f"\nDone. Start ParaView with:\n  paraviewctl-launch\n"
          f"or by hand:\n  PV_PLUGIN_PATH={PLUGIN_DIR} {exe} --venv={sys.prefix}")
    return 0


def launch_main(argv=None):
    """Run paraviewctl-launch: start ParaView with the plugin on
    PV_PLUGIN_PATH and this venv loaded.

    Parameters
    ----------
    argv : list of str, optional
        Arguments without the program name; defaults to ``sys.argv[1:]``.

    Returns
    -------
    int
        ParaView's exit status.
    """
    parser = argparse.ArgumentParser(
        prog="paraviewctl-launch",
        description="Start ParaView with the paraviewctl plugin loaded.")
    parser.add_argument("--paraview", help=PARAVIEW_HELP)
    parser.add_argument("paraview_args", nargs=argparse.REMAINDER, help="arguments for ParaView, after --")
    args = parser.parse_args(argv)
    if importlib.util.find_spec("PySide6") is None:
        print("warning: PySide6 is not installed here, so the plugin will be disabled; "
              "run `paraviewctl-setup` first", file=sys.stderr)
    exe = paraview_exe(paraview_root(args.paraview))
    extra = args.paraview_args[1:] if args.paraview_args[:1] == ["--"] else args.paraview_args
    env = dict(os.environ)
    env["PV_PLUGIN_PATH"] = os.pathsep.join(filter(None, [str(PLUGIN_DIR), env.get("PV_PLUGIN_PATH")]))
    return subprocess.call([str(exe), f"--venv={sys.prefix}", *extra], env=env)
