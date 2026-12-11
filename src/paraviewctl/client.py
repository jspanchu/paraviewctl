"""Send operations to a ParaView running the paraviewctl plugin.

Command line:
    paraviewctl OP [JSON]     e.g. paraviewctl state;  paraviewctl create '{"type": "Wavelet"}'
    paraviewctl help;  paraviewctl help '{"op": "color"}'
From Python:
    from paraviewctl.client import call
    status, reply = call("create", {"type": "Wavelet"})
"""
import http.client
import json
import os
import socket
import sys
from pathlib import Path

from . import config_dir

# Generous, because ui.wait, large readers and slow renders can block for long.
TIMEOUT = 130

# File path parameters, per operation.  ParaView resolves a relative path
# against its own working directory, so the client makes them absolute.
PATH_PARAMS = {
    "open": ("file",),
    "save_data": ("file",),
    "screenshot": ("file",),
    "state_file": ("save", "load", "data_directory"),
    "ui.grab": ("file",),
}


class _UnixHTTPConnection(http.client.HTTPConnection):
    """An HTTP connection over a Unix socket."""

    def __init__(self, socket_path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def _connect(timeout):
    """Open a connection to the server and return it with its extra headers.

    Parameters
    ----------
    timeout : float
        Socket timeout in seconds.

    Returns
    -------
    tuple of (http.client.HTTPConnection, dict of str to str)
        The connection, and the Authorization header on Windows.

    Raises
    ------
    FileNotFoundError
        On Windows, ParaView has not written paraviewctl.json.
    """
    if sys.platform == "win32":
        info = json.loads((config_dir() / "paraviewctl.json").read_text())
        conn = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=timeout)
        return conn, {"Authorization": f"Bearer {info['token']}"}
    path = os.environ.get("PARAVIEWCTL_SOCKET") or str(config_dir() / "paraviewctl.sock")
    return _UnixHTTPConnection(path, timeout), {}


def call(op, params=None, timeout=TIMEOUT):
    """Run one operation in ParaView.

    Parameters
    ----------
    op : str
        Operation name, e.g. ``"state"`` or ``"ui.grab"``.
    params : dict, optional
        The operation's parameters.  Relative file paths in them are made
        absolute against this process's working directory.
    timeout : float, optional
        Seconds to wait for the answer.

    Returns
    -------
    tuple of (int, object)
        HTTP status (200, or 4xx/5xx with an ``"error"`` key) and the
        decoded JSON answer.

    Raises
    ------
    OSError
        ParaView is not running with the plugin, or did not answer in time.
    """
    params = dict(params or {})
    for key in PATH_PARAMS.get(op, ()):
        value = params.get(key)
        if isinstance(value, str):
            params[key] = str(Path(value).expanduser().absolute())
        elif isinstance(value, list):
            params[key] = [str(Path(v).expanduser().absolute()) for v in value]
    conn, headers = _connect(timeout)
    try:
        conn.request("POST", f"/{op}", body=json.dumps(params),
                     headers={"Content-Type": "application/json", **headers})
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())
    finally:
        conn.close()


def main(argv=None):
    """Run the paraviewctl command.

    Parameters
    ----------
    argv : list of str, optional
        Arguments without the program name; defaults to ``sys.argv[1:]``.

    Returns
    -------
    int
        Exit status: 0 on success, 1 if the operation failed or ParaView
        could not be reached, 2 for bad usage.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) > 2 or args[:1] in (["-h"], ["--help"]):
        print(__doc__.split("From Python:")[0].strip())
        return 0 if len(args) <= 2 else 2
    op = args[0] if args else "help"
    try:
        params = json.loads(args[1]) if len(args) > 1 else {}
    except json.JSONDecodeError as e:
        print(f"paraviewctl: bad JSON: {e}", file=sys.stderr)
        return 2
    try:
        status, reply = call(op, params)
    except TimeoutError:
        print(f"paraviewctl: ParaView did not answer within {TIMEOUT} s", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"paraviewctl: cannot reach ParaView ({e}). Is it running with the paraviewctl plugin? "
              f"`paraviewctl-launch` starts it that way.", file=sys.stderr)
        return 1
    print(json.dumps(reply, indent=1))
    return 0 if status < 400 else 1


if __name__ == "__main__":
    sys.exit(main())
