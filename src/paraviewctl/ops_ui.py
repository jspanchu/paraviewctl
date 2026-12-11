"""Operations on ParaView's Qt user interface, through PySide6.

An object path is "/"-joined keys from a top-level widget down, as ui.tree
prints them.  A key is the object's objectName, or its class name when it
has none, with "[k]" appended when siblings share the key (k counts from 0).
A path with no "/" that is not a top-level key is looked up by objectName
anywhere.  An omitted path means the main window.
"""

import itertools

import shiboken6
from PySide6 import QtCore, QtGui, QtOpenGLWidgets, QtWidgets
from PySide6.QtTest import QTest

from .ops_engine import image_reply, shot_path
from .server import Poll, find_main_window, jsonable

BUTTONS = {"left": QtCore.Qt.LeftButton, "right": QtCore.Qt.RightButton,
           "middle": QtCore.Qt.MiddleButton}
MODIFIERS = {"shift": QtCore.Qt.ShiftModifier, "ctrl": QtCore.Qt.ControlModifier,
             "alt": QtCore.Qt.AltModifier, "meta": QtCore.Qt.MetaModifier}


# --- paths ----------------------------------------------------------------------
def _app():
    return QtWidgets.QApplication.instance()


def _key(obj):
    return obj.objectName() or obj.metaObject().className()


# When each parentless window was first seen, by C++ address.
# topLevelWidgets() iterates a hash set whose order changes as widgets come
# and go; ordering by first sight instead keeps "[k]" stable, with new
# windows last, as children() does for child objects.
_seen = {}
_seen_order = itertools.count()


def _top_levels():
    # Parentless windows only: a parented dialog is reached through its parent.
    live = {shiboken6.getCppPointer(w)[0]: w
            for w in _app().topLevelWidgets() if w.parent() is None}
    for addr in [a for a in _seen if a not in live]:
        del _seen[addr]  # its address may be reused by a new window
    for addr in sorted(live):
        if addr not in _seen:
            _seen[addr] = next(_seen_order)
    return [live[a] for a in sorted(live, key=_seen.get)]


def _siblings(obj):
    parent = obj.parent()
    if parent is not None:
        return parent.children()
    tops = _top_levels()
    # A parentless object that is not a window has no siblings to count.
    return tops if obj in tops else [obj]


def _segment(obj, siblings):
    same = [s for s in siblings if _key(s) == _key(obj)]
    return _key(obj) if len(same) == 1 else f"{_key(obj)}[{same.index(obj)}]"


def path_of(obj):
    """Return the object path of *obj*.

    Parameters
    ----------
    obj : QtCore.QObject
        Any object in the application.

    Returns
    -------
    str
        The path that ``find`` resolves back to *obj*.
    """
    parts = []
    while obj is not None:
        parts.append(_segment(obj, _siblings(obj)))
        obj = obj.parent()
    return "/".join(reversed(parts))


def _child(candidates, segment):
    key, _, index = segment.partition("[")
    same = [c for c in candidates if _key(c) == key]
    k = int(index.rstrip("]")) if index else 0
    return same[k] if k < len(same) else None


def find(path):
    """Return the object at *path*.

    Parameters
    ----------
    path : str or None
        An object path; None or "" means the main window.

    Returns
    -------
    QtCore.QObject
        The object.

    Raises
    ------
    LookupError
        No object has that path.
    """
    if not path:
        return find_main_window()
    parts = path.strip("/").split("/")
    obj = _child(_top_levels(), parts[0])
    if obj is None and len(parts) == 1:
        for top in _top_levels():
            obj = top.findChild(QtCore.QObject, parts[0])
            if obj is not None:
                break
    for part in parts[1:]:
        if obj is None:
            break
        obj = _child(obj.children(), part)
    if obj is None:
        raise LookupError(f"no object at {path!r}; see ui.tree / ui.windows")
    return obj


def _widget(path):
    obj = find(path)
    if not isinstance(obj, QtWidgets.QWidget):
        raise ValueError(f"{path!r} is a {obj.metaObject().className()}, not a widget")
    return obj


def _text(w):
    """Return the text-like state a widget shows: text, value, items..."""
    out = {}
    if isinstance(w, (QtWidgets.QAbstractButton, QtWidgets.QLabel, QtWidgets.QLineEdit)):
        if w.text():
            out["text"] = w.text()
    if isinstance(w, QtWidgets.QAbstractButton) and w.isCheckable():
        out["checked"] = w.isChecked()
    if isinstance(w, QtWidgets.QComboBox):
        out["text"] = w.currentText()
        out["items"] = [w.itemText(i) for i in range(w.count())]
    if isinstance(w, QtWidgets.QAbstractSpinBox):
        out["text"] = w.text()
    if isinstance(w, QtWidgets.QAbstractSlider):
        out["value"] = w.value()
    if isinstance(w, (QtWidgets.QTextEdit, QtWidgets.QPlainTextEdit)):
        out["text"] = w.toPlainText()[:2000]
    if isinstance(w, QtWidgets.QGroupBox) and w.title():
        out["title"] = w.title()
    if isinstance(w, QtWidgets.QTabWidget):
        out["tabs"] = [w.tabText(i) for i in range(w.count())]
        out["current"] = w.currentIndex()
    if isinstance(w, QtWidgets.QAbstractItemView) and w.model() is not None:
        out["rows"] = w.model().rowCount(w.rootIndex())
    if w.isWindow() and w.windowTitle():
        out["title"] = w.windowTitle()
    if isinstance(w, QtWidgets.QDockWidget):
        out["title"] = w.windowTitle()
    if w.toolTip():
        out["tooltip"] = w.toolTip()[:200]
    return out


def _describe(w, path):
    g = w.geometry()
    return {"path": path, "class": w.metaObject().className(), "visible": w.isVisible(),
            "enabled": w.isEnabled(), "geometry": [g.x(), g.y(), g.width(), g.height()],
            **_text(w)}


# --- operations -----------------------------------------------------------------
def op_windows(p):
    """Top-level windows and dialogs that are visible, the modal widget
    (a dialog waiting for input), and the widget with keyboard focus."""
    app = _app()
    wins = [_describe(w, path_of(w)) for w in app.topLevelWidgets()
            if w.isVisible() and not isinstance(w, QtWidgets.QMenu)]
    modal, focus = app.activeModalWidget(), app.focusWidget()
    return {"windows": wins, "modal": path_of(modal) if modal else None,
            "focus": path_of(focus) if focus else None}


def op_tree(p):
    """The widget tree under {"path"} (default the main window), {"depth":
    3} levels deep.  Hidden widgets are left out unless {"hidden": true}.
    Each node: path, class, visible, enabled, geometry, and what it shows
    (text, checked, items, value, title, tabs, rows)."""
    root = _widget(p.get("path"))
    depth, hidden = int(p.get("depth", 3)), bool(p.get("hidden"))

    def walk(w, path, level):
        node = _describe(w, path)
        if level < depth:
            kids = [c for c in w.children() if isinstance(c, QtWidgets.QWidget)
                    and (hidden or c.isVisible())]
            if kids:
                siblings = w.children()
                node["children"] = [walk(c, f"{path}/{_segment(c, siblings)}", level + 1)
                                    for c in kids]
        elif any(isinstance(c, QtWidgets.QWidget) for c in w.children()):
            node["more"] = True
        return node

    return walk(root, path_of(root), 0)


# Shiboken invalidates the wrappers of an object's children when the
# object's own wrapper is collected, so the menus walked last are kept
# alive here until the next walk.
_keepalive = []


def _menu_actions(menu, prefix):
    _keepalive.append(menu)
    for action in menu.actions():
        if action.isSeparator():
            continue
        path = f"{prefix}/{action.text().replace('&', '')}" if prefix else action.text().replace("&", "")
        yield path, action
        if action.menu() is not None:
            yield from _menu_actions(action.menu(), path)


def _all_actions():
    main = find_main_window()
    _keepalive[:] = [main]
    # By C++ address, with every menu path: ParaView puts one action in
    # several menus (e.g. Filters/Recent and Filters/Alphabetical).
    seen = {}
    for path, action in _menu_actions(main.menuBar(), ""):
        seen.setdefault(shiboken6.getCppPointer(action)[0], ([], action))[0].append(path)
    for action in main.findChildren(QtGui.QAction):
        seen.setdefault(shiboken6.getCppPointer(action)[0], ([], action))
    return list(seen.values())


def op_actions(p):
    """Every QAction in the menus and toolbars: its menu paths (e.g.
    ["Filters/Recent/Clip", "Filters/Alphabetical/Clip"]), object path, text, enabled, checked,
    shortcut.  {"match": TEXT} keeps those whose menu paths, text or
    objectName contains TEXT (case ignored)."""
    match = (p.get("match") or "").lower()
    out = []
    for menus, a in _all_actions():
        if a.isSeparator():
            continue
        hay = f"{' '.join(menus)} {a.text()} {a.objectName()}".lower()
        if match and match not in hay:
            continue
        entry = {"menus": menus, "path": path_of(a), "text": a.text().replace("&", ""),
                 "enabled": a.isEnabled()}
        if a.isCheckable():
            entry["checked"] = a.isChecked()
        if a.shortcut().toString():
            entry["shortcut"] = a.shortcut().toString()
        if a.menu() is not None:
            entry["submenu"] = True
        out.append(entry)
    return out


def _find_action(p):
    if p.get("menu"):
        for menus, a in _all_actions():
            if p["menu"] in menus:
                return a
        raise LookupError(f"no menu item {p['menu']!r}; see ui.actions")
    obj = find(p["path"])
    if not isinstance(obj, QtGui.QAction):
        raise ValueError(f"{p['path']!r} is not an action")
    return obj


def _maybe_defer(p, fn, default=True):
    if p.get("defer", default):
        QtCore.QTimer.singleShot(0, fn)
        return {"deferred": True}
    return {"result": jsonable(fn())}


def op_trigger(p):
    """Trigger an action: {"menu": "Filters/Alphabetical/Clip"} or
    {"path": action path}; {"checked": BOOL} sets a checkable action
    instead.  Runs after the answer is sent unless {"defer": false}, since
    an action may open a modal dialog; follow with ui.windows."""
    action = _find_action(p)
    if not action.isEnabled():
        raise ValueError(f"{action.text()!r} is disabled")
    if "checked" in p:
        # Trigger rather than setChecked: many actions (e.g. a dock's toggle
        # view action) react only to triggered, not to toggled.
        def check():
            if action.isChecked() != bool(p["checked"]):
                action.trigger()

        return _maybe_defer(p, check)
    return _maybe_defer(p, action.trigger)


def op_get(p):
    """Read Qt properties of an object: {"path", "property": NAME} or
    {"properties": [NAMES]}; neither lists every property."""
    obj = find(p.get("path"))
    names = p.get("properties") or ([p["property"]] if p.get("property") else None)
    if names is None:
        meta = obj.metaObject()
        names = [meta.property(i).name() for i in range(meta.propertyCount())]
    return {"path": path_of(obj), "class": obj.metaObject().className(),
            "properties": {n: jsonable(obj.property(n)) for n in names}}


def op_set(p):
    """Write a Qt property: {"path", "property": NAME, "value": VALUE}.
    Widgets often react only to user edits; use ui.type or ui.invoke when
    setting a property does not take effect."""
    obj = find(p.get("path"))
    name, cls = p["property"], obj.metaObject().className()
    # setProperty of an undeclared name adds a dynamic property and returns
    # false; refuse it rather than leave one behind.  An existing dynamic
    # property is set, though setProperty returns false for it too.
    if obj.metaObject().indexOfProperty(name) >= 0:
        if not obj.setProperty(name, p["value"]):
            raise ValueError(f"could not set {name!r} on {cls} to {p['value']!r}")
    elif name.encode() in [bytes(n) for n in obj.dynamicPropertyNames()]:
        obj.setProperty(name, p["value"])
    else:
        raise LookupError(f"{cls} has no property {name!r}; see ui.get")
    return op_get({"path": p.get("path"), "property": p["property"]})


def op_invoke(p):
    """Call a method of an object: {"path", "method": NAME, "args": [],
    "defer": false}.  Returns what it returns, e.g. {"method": "itemText",
    "args": [2]}.  Pass defer: true for methods that open a modal dialog
    (e.g. a button's click)."""
    obj = find(p.get("path"))
    method = getattr(obj, p["method"], None)
    if not callable(method):
        raise LookupError(f"{obj.metaObject().className()} has no method {p['method']!r}")
    return _maybe_defer(p, lambda: method(*p.get("args", [])), default=False)


def _item_index(view, rows):
    """Return the model index reached by following *rows* from the root;
    a row is an int or [row, column]."""
    model, index = view.model(), view.rootIndex()
    for r in rows:
        row, col = (r, 0) if isinstance(r, int) else r
        child = model.index(row, col, index)
        if not child.isValid():
            raise LookupError(f"no item {rows!r}")
        index = child
    return index


def op_items(p):
    """Items of an item view (tree, list, table, file
    dialog): {"path", "depth": 2, "limit": 100 (rows per level)}.  Returns
    count (the number of top rows) and items.  Each item: rows (pass to
    ui.click's item), text per column, checked state, and for an item with
    children, their count and the children."""
    view = _widget(p["path"])
    if not isinstance(view, QtWidgets.QAbstractItemView):
        raise ValueError(f"{p['path']!r} is not an item view")
    model, depth, limit = view.model(), int(p.get("depth", 2)), int(p.get("limit", 100))

    def walk(parent, rows, level):
        out = []
        # PySide makes a list model's columnCount private (it has one column),
        # and hasChildren private on list and table models (they are flat).
        columns = 1 if isinstance(model, QtCore.QAbstractListModel) else model.columnCount(parent)
        flat = isinstance(model, (QtCore.QAbstractListModel, QtCore.QAbstractTableModel))
        for r in range(min(model.rowCount(parent), limit)):
            idx = model.index(r, 0, parent)
            item = {"rows": rows + [r],
                    "text": [model.index(r, c, parent).data() for c in range(columns)]}
            check = idx.data(QtCore.Qt.CheckStateRole)
            if check is not None:
                item["checked"] = jsonable(check)
            if not flat and model.hasChildren(idx):
                item["count"] = model.rowCount(idx)
                if level < depth:
                    item["children"] = walk(idx, rows + [r], level + 1)
                else:
                    item["more"] = True
            out.append(item)
        return out

    root = view.rootIndex()
    return {"count": model.rowCount(root), "items": walk(root, [], 1)}


def op_click(p):
    """Click a widget with a synthetic mouse event: {"path", "pos": [X, Y]
    (widget coordinates, default the center), "item": rows from ui.items
    (clicks that item of an item view; "column" picks its column),
    "button": "left"|"right"|"middle", "double": false, "modifiers":
    ["ctrl", "shift", "alt", "meta"], "defer": true}."""
    w = _widget(p["path"])
    target, pos = w, None
    if "item" in p:
        index = _item_index(w, p["item"])
        if p.get("column"):
            index = index.siblingAtColumn(int(p["column"]))
        w.scrollTo(index)
        target, pos = w.viewport(), w.visualRect(index).center()
    if p.get("pos"):
        pos = QtCore.QPoint(*p["pos"])
    button = BUTTONS[p.get("button", "left")]
    mods = QtCore.Qt.KeyboardModifier(0)
    for m in p.get("modifiers", []):
        mods |= MODIFIERS[m]
    pos = pos if pos is not None else target.rect().center()

    def click():
        if p.get("double"):
            QTest.mouseDClick(target, button, mods, pos)
        else:
            QTest.mouseClick(target, button, mods, pos)

    return _maybe_defer(p, click)


def op_type(p):
    """Type text into a widget as keystrokes: {"path", "text", "clear":
    false (empty it first), "enter": false (press Return after), "defer":
    false}.  Returns what the widget shows; pass defer: true when Return
    may open a modal dialog."""
    w = _widget(p["path"])

    def type_():
        w.setFocus()
        if p.get("clear") and hasattr(w, "clear"):
            w.clear()
        QTest.keyClicks(w, p.get("text", ""))
        if p.get("enter"):
            QTest.keyClick(w, QtCore.Qt.Key_Return)
        return {"path": path_of(w), **_text(w)}

    if p.get("defer"):
        return _maybe_defer(p, type_)
    return type_()


def op_key(p):
    """Press a key: {"key": Qt key name without "Key_", e.g. "Return",
    "Escape", "Delete", "F5", "A"; "modifiers": ["ctrl", ...]; "path"
    (default the focused widget); "defer": false}."""
    w = _widget(p["path"]) if p.get("path") else (_app().focusWidget() or find_main_window())
    key = getattr(QtCore.Qt.Key, f"Key_{p['key']}", None)
    if key is None:
        raise LookupError(f"no key {p['key']!r}")
    mods = QtCore.Qt.KeyboardModifier(0)
    for m in p.get("modifiers", []):
        mods |= MODIFIERS[m]
    return _maybe_defer(p, lambda: QTest.keyClick(w, key, mods), default=False)


def op_grab(p):
    """Save a PNG of a widget as it appears, panels and render views
    included: {"path" (default the main window), "file": PATH, "inline":
    false}."""
    w = _widget(p.get("path"))
    path = shot_path("ui", p.get("file"))
    pixmap = w.grab()
    # grab() leaves OpenGL widgets (the render views) black: paint their
    # framebuffers over it.
    painter = QtGui.QPainter(pixmap)
    gls = w.findChildren(QtOpenGLWidgets.QOpenGLWidget)
    if isinstance(w, QtOpenGLWidgets.QOpenGLWidget):
        gls.append(w)
    for gl in gls:
        if gl.isVisible():
            painter.drawImage(QtCore.QRect(gl.mapTo(w, QtCore.QPoint(0, 0)), gl.size()),
                              gl.grabFramebuffer())
    painter.end()
    if not pixmap.save(str(path), "PNG"):
        raise RuntimeError(f"could not write {path}")
    return image_reply(path, p.get("inline"))


def op_wait(p):
    """Let the GUI run: {"ms": 200}, or wait up to {"timeout": 5000} ms
    {"until": PATH} exists and is visible, or {"gone": PATH} is gone or
    hidden.  Returns whether the condition was met."""
    def visible(path):
        try:
            obj = find(path)
        except LookupError:
            return False
        return not isinstance(obj, QtWidgets.QWidget) or obj.isVisible()

    if p.get("until"):
        return Poll(lambda: {"met": True} if visible(p["until"]) else None,
                    p.get("timeout", 5000), {"met": False})
    if p.get("gone"):
        return Poll(lambda: None if visible(p["gone"]) else {"met": True},
                    p.get("timeout", 5000), {"met": False})
    return Poll(lambda: None, p.get("ms", 200), {"met": True})


def op_quit(p):
    """Close ParaView (as File > Exit would; it may ask to save)."""
    QtCore.QTimer.singleShot(0, find_main_window().close)
    return {"quitting": True}


OPS = {"ui.windows": op_windows, "ui.tree": op_tree, "ui.actions": op_actions,
       "ui.trigger": op_trigger, "ui.get": op_get, "ui.set": op_set, "ui.invoke": op_invoke,
       "ui.items": op_items, "ui.click": op_click, "ui.type": op_type, "ui.key": op_key,
       "ui.grab": op_grab, "ui.wait": op_wait, "quit": op_quit}
