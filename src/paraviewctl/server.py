"""Serve paraviewctl operations from inside the ParaView GUI process.

A request names an operation in its path and carries JSON parameters in its
body; the answer is JSON.  The server lives on Qt's event loop (PySide6), so
every operation runs on the main thread, where the server manager and the
widgets belong; there is no worker thread and no queue.

macOS/Linux: HTTP over a Unix socket that only this user can open:
    curl -s --unix-socket ~/.config/ParaView/paraviewctl.sock \
         -X POST localhost/state -d '{}'
Windows: HTTP on 127.0.0.1 at the port written to
%APPDATA%/ParaView/paraviewctl.json, with its token as a bearer token.
"""
import base64
import enum
import hmac
import json
import os
import secrets
import sys
import time
import traceback
from pathlib import Path

import shiboken6
from PySide6 import QtCore, QtNetwork, QtWidgets

from . import config_dir

IS_WINDOWS = sys.platform == "win32"
MAX_BODY = 64 * 1024 * 1024


def jsonable(value):
    """Convert *value* to something ``json.dumps`` accepts.

    Parameters
    ----------
    value : object
        Any value an operation returns: plain Python data, Qt value types,
        ParaView proxies, numpy scalars.

    Returns
    -------
    object
        JSON-serializable data; values with no natural form become strings.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, (QtCore.QRect, QtCore.QRectF)):
        return [value.x(), value.y(), value.width(), value.height()]
    if isinstance(value, (QtCore.QSize, QtCore.QSizeF)):
        return [value.width(), value.height()]
    if isinstance(value, (QtCore.QPoint, QtCore.QPointF)):
        return [value.x(), value.y()]
    if isinstance(value, enum.Enum):  # Qt enums and flags
        return value.name
    if hasattr(value, "rgba"):  # QColor
        return value.name()
    if hasattr(value, "item") and callable(value.item):  # numpy scalar
        return value.item()
    if hasattr(value, "tolist"):
        return value.tolist()
    return str(value)


class Poll:
    """An answer that an operation gives later, without blocking the event
    loop: return one from an operation to have the server call *check*
    every *interval* ms until it returns an answer other than None.

    Parameters
    ----------
    check : callable() -> object or None
        Returns the answer once there is one, else None.  An exception it
        raises becomes the error answer, as from an operation.
    timeout : float
        Milliseconds to wait for an answer.
    default : object
        The answer when *timeout* passes first.
    interval : int
        Milliseconds between calls of *check*.
    """

    def __init__(self, check, timeout, default, interval=20):
        self.check, self.timeout, self.default, self.interval = check, timeout, default, interval


class _Connection(QtCore.QObject):
    """One HTTP exchange: read a request, answer it, close."""

    def __init__(self, server, socket):
        super().__init__(server)
        self.server, self.socket = server, socket
        self.buffer = b""
        self.answered = self.continued = False
        self.timer = None
        socket.readyRead.connect(self._read)
        socket.disconnected.connect(self._closed)
        self._read()

    def _read(self):
        if self.answered:
            return
        self.buffer += bytes(self.socket.readAll())
        head, sep, body = self.buffer.partition(b"\r\n\r\n")
        if not sep:
            if len(self.buffer) > 65536:
                self._send(431, {"error": "request header too large"})
            return
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, _ = lines[0].split(" ", 2)
        except ValueError:
            return self._send(400, {"error": "bad request line"})
        headers = {}
        for line in lines[1:]:
            key, _, val = line.partition(":")
            headers[key.strip().lower()] = val.strip()
        length = int(headers.get("content-length") or 0)
        if length > MAX_BODY:
            return self._send(413, {"error": "request body too large"})
        if len(body) < length:
            if headers.get("expect", "").lower() == "100-continue" and not self.continued:
                self.continued = True
                self.socket.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            return
        self.answered = True
        code, reply = self.server.handle(method, target, headers, body[:length])
        if isinstance(reply, Poll):
            self._poll(reply)
        else:
            self._send(code, reply)

    def _poll(self, poll):
        # A timer rather than a processEvents loop, so that a modal dialog
        # opened meanwhile does not hold the answer: timers also fire in the
        # dialog's own event loop.
        deadline = time.monotonic() + poll.timeout / 1000

        def tick():
            code, reply = self.server.call(poll.check)
            if code == 200 and reply is None:
                if time.monotonic() < deadline:
                    return
                reply = poll.default
            self.timer.stop()
            self._send(code, reply)

        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(poll.interval)
        self.timer.timeout.connect(tick)
        self.timer.start()
        tick()

    def _send(self, code, obj):
        self.answered = True
        data = json.dumps(jsonable(obj), indent=1).encode()
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
                  413: "Payload Too Large", 431: "Request Header Fields Too Large",
                  500: "Internal Server Error"}.get(code, "")
        head = (f"HTTP/1.1 {code} {reason}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n").encode()
        self.socket.write(head + data)
        self.socket.flush()
        if IS_WINDOWS:
            self.socket.disconnectFromHost()
        else:
            self.socket.disconnectFromServer()

    def _closed(self):
        if self.timer is not None:
            self.timer.stop()
        self.server.connections.discard(self)
        self.socket.deleteLater()
        self.deleteLater()


class ControlServer(QtCore.QObject):
    """Accept HTTP requests and run the named operations on the main thread.

    Parameters
    ----------
    ops : dict
        Operation name -> callable(params: dict) -> JSON-serializable result.
        A ``ValueError`` or ``LookupError`` it raises becomes a 400 answer with
        its message; any other exception a 500 answer with the traceback.
    """

    def __init__(self, ops, parent=None):
        super().__init__(parent)
        self.ops = dict(ops)
        self.ops["help"] = self.op_help
        self.connections = set()
        self.listener = None
        self.token = None
        self.address = None

    def start(self):
        """Listen on the platform's transport.

        Returns
        -------
        str
            The socket path, or ``127.0.0.1:PORT`` on Windows.
        """
        config_dir().mkdir(parents=True, exist_ok=True)
        if IS_WINDOWS:
            self.listener = QtNetwork.QTcpServer(self)
            if not self.listener.listen(QtNetwork.QHostAddress.LocalHost, 0):
                raise RuntimeError(self.listener.errorString())
            self.token = secrets.token_urlsafe(32)
            port = self.listener.serverPort()
            info = config_dir() / "paraviewctl.json"
            info.write_text(json.dumps({"port": port, "token": self.token, "pid": os.getpid()}))
            self.address = f"127.0.0.1:{port}"
        else:
            path = os.environ.get("PARAVIEWCTL_SOCKET") or str(config_dir() / "paraviewctl.sock")
            QtNetwork.QLocalServer.removeServer(path)
            self.listener = QtNetwork.QLocalServer(self)
            self.listener.setSocketOptions(QtNetwork.QLocalServer.UserAccessOption)
            if not self.listener.listen(path):
                raise RuntimeError(f"{path}: {self.listener.errorString()}")
            self.address = path
        self.listener.newConnection.connect(self._accept)
        return self.address

    def stop(self):
        """Stop listening, remove the socket or port file, and free the listener."""
        if self.listener is None:
            return
        self.listener.close()
        if IS_WINDOWS:
            (config_dir() / "paraviewctl.json").unlink(missing_ok=True)
        else:
            QtNetwork.QLocalServer.removeServer(self.address)
        # Free it now, while Python runs.  Left to Qt, it dies with the
        # QApplication after ParaView has finalized Python, and its PySide
        # wrapper then calls into the dead interpreter and segfaults.
        shiboken6.delete(self.listener)
        self.listener = None

    def _accept(self):
        while self.listener is not None and self.listener.hasPendingConnections():
            self.connections.add(_Connection(self, self.listener.nextPendingConnection()))

    def handle(self, method, target, headers, body):
        """Run one request.

        Parameters
        ----------
        method : str
            HTTP method; GET and POST are treated alike.
        target : str
            Request path, e.g. ``/state``; the operation name is its path.
        headers : dict of str to str
            Request headers, lower-case names.
        body : bytes
            JSON object of parameters, or empty.

        Returns
        -------
        tuple of (int, object)
            HTTP status and the JSON answer.
        """
        if self.token is not None:
            auth = headers.get("authorization", "")
            if not hmac.compare_digest(auth, f"Bearer {self.token}"):
                return 401, {"error": "missing or wrong token (see paraviewctl.json)"}
        op = target.split("?")[0].strip("/") or "help"
        try:
            params = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError as e:
            return 400, {"error": f"bad JSON: {e}"}
        if not isinstance(params, dict):
            return 400, {"error": "the body must be a JSON object"}
        if op not in self.ops:
            return 404, {"error": f"unknown op {op!r}", "ops": sorted(self.ops)}
        return self.call(self.ops[op], params)

    def call(self, fn, *args):
        """Call an operation, or a ``Poll``'s check, and map its exceptions
        to error answers.

        Parameters
        ----------
        fn : callable
            The function to call.
        *args
            Its arguments.

        Returns
        -------
        tuple of (int, object)
            200 and what *fn* returned; 400 and the message of a
            ``ValueError`` or ``LookupError``; 500 and the traceback of any
            other exception.
        """
        try:
            return 200, fn(*args)
        except (ValueError, LookupError) as e:
            notes = "".join(f"\n{n}" for n in getattr(e, "__notes__", ()))
            return 400, {"error": f"{type(e).__name__}: {e}{notes}"}
        except Exception:
            return 500, {"error": traceback.format_exc(limit=-6)}

    def op_help(self, params):
        """List operations with the first line of their documentation, or
        {"op": NAME} for one operation's full documentation."""
        if params.get("op"):
            fn = self.ops[params["op"]]
            return {"op": params["op"], "doc": " ".join((fn.__doc__ or "").split())}
        return {name: " ".join((fn.__doc__ or "").strip().split("\n\n")[0].split())
                for name, fn in sorted(self.ops.items())}


def find_main_window():
    """Return ParaView's main window, if it exists yet.

    Returns
    -------
    QtWidgets.QMainWindow or None
        The top-level widget named ``pqClientMainWindow``.
    """
    app = QtWidgets.QApplication.instance()
    if app is None:
        return None
    for w in app.topLevelWidgets():
        if w.objectName() == "pqClientMainWindow":
            return w
    return None


def start(retries=200):
    """Start the server once per process, when ParaView's main window exists.

    The plugin can load before the main window is created, so this retries
    on a timer.  In processes without a QApplication (pvserver, pvbatch,
    pvpython) it does nothing.

    Parameters
    ----------
    retries : int
        How many more times to wait 100 ms for the main window.
    """
    if getattr(sys, "_paraviewctl_server", None) is not None:
        return
    app = QtWidgets.QApplication.instance()
    if not isinstance(app, QtWidgets.QApplication):
        return
    if find_main_window() is None:
        if retries > 0:
            QtCore.QTimer.singleShot(100, lambda: start(retries - 1))
        return
    from . import ops_engine, ops_ui

    server = ControlServer({**ops_engine.OPS, **ops_ui.OPS}, app)
    address = server.start()
    sys._paraviewctl_server = server
    app.aboutToQuit.connect(server.stop)
    print(f"paraviewctl: listening on {address}", flush=True)
