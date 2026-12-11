"""Operations on ParaView's engine: pipeline, properties, views, color, time,
state, screenshots, and arbitrary Python.

Proxies are named by their registration name (as the Pipeline Browser shows
it) or by their global id.  An omitted source or view means the active one.
"""

import ast
import base64
import contextlib
import io
import itertools
import struct
import tempfile
from pathlib import Path

from paraview import servermanager as sm
from paraview import simple, smstate, smtrace
from PySide6 import QtCore

_shots = itertools.count(1)
_namespace = {}  # globals shared by every exec call


# --- lookups ------------------------------------------------------------------
def _group(group):
    """Return {(name, id): proxy} for a proxy group."""
    return sm.ProxyManager().GetProxiesInGroup(group)


def _find(ref, group, kind):
    """Return the proxy in *group* whose name or global id is *ref*."""
    for (name, gid), proxy in _group(group).items():
        if str(ref) in (name, str(gid)):
            return proxy
    names = sorted(name for name, _ in _group(group))
    raise LookupError(f"no {kind} {ref!r}; have {names}")


def _name(proxy, group):
    """Return the registration name of *proxy* in *group*, or None."""
    if proxy is None:
        return None
    gid = proxy.GetGlobalIDAsString()
    for (name, pid), p in _group(group).items():
        if str(pid) == gid:
            return name
    return None


def _source(p, key="source"):
    ref = p.get(key)
    proxy = simple.GetActiveSource() if ref is None else _find(ref, "sources", "source")
    if proxy is None:
        raise ValueError(f"no {key} given and no active source")
    return proxy


def _view(p, key="view"):
    ref = p.get(key)
    view = simple.GetActiveView() if ref is None else _find(ref, "views", "view")
    if view is None:
        raise ValueError(f"no {key} given and no active view")
    return view


def _layout(ref):
    """Return the layout named *ref*, or the active view's layout for None."""
    if ref is not None:
        return _find(ref, "layouts", "layout")
    view = simple.GetActiveView()
    layout = simple.GetLayout(view) if view is not None else None
    if layout is None:
        raise ValueError("no layout given, and no active view in a layout")
    return layout


def _inputs(proxy):
    """Return the names (with :port when not 0) of a filter's inputs."""
    prop = proxy.SMProxy.GetProperty("Input")
    if prop is None or not hasattr(prop, "GetNumberOfProxies"):
        return []
    out = []
    for i in range(prop.GetNumberOfProxies()):
        src = sm._getPyProxy(prop.GetProxy(i))
        port = prop.GetOutputPortForConnection(i)
        name = _name(src, "sources")
        out.append(name if not port else f"{name}:{port}")
    return out


def _target(p):
    """Return the proxy a properties operation is about.

    One of: source, display (a source's representation in view), view,
    layout, lut (array name), opacity (array name), settings (e.g.
    "GeneralSettings"), animation (true), timekeeper (true).
    """
    if "display" in p:
        rep = sm.GetRepresentation(_source(p, "display"), _view(p))
        if rep is None:
            raise ValueError(
                f"{p['display']!r} has no representation in that view; show it first"
            )
        return rep
    if "lut" in p:
        return simple.GetColorTransferFunction(p["lut"])
    if "opacity" in p:
        return simple.GetOpacityTransferFunction(p["opacity"])
    if "settings" in p:
        return simple.GetSettingsProxy(p["settings"])
    if p.get("animation"):
        return simple.GetAnimationScene()
    if p.get("timekeeper"):
        return simple.GetTimeKeeper()
    if "layout" in p:
        return _layout(p["layout"])
    if "view" in p and "source" not in p:
        return _view(p)
    return _source(p)


def _value(v):
    """Convert a property value to JSON data; proxies become their names."""
    if isinstance(v, sm.Property):  # e.g. enumeration values
        v = v.GetData()
    if isinstance(v, sm.Proxy):
        out = {"proxy": v.GetXMLName()}
        name = _name(v, "sources") or _name(v, "views")
        if name:
            out["name"] = name
        if getattr(v, "Port", 0):
            out["port"] = v.Port
        return out
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    if hasattr(v, "__iter__"):
        return [_value(x) for x in v]
    return str(v)


def _output(ref, port=0):
    """Return the source named *ref*, or one of its output ports.

    A *ref* of "NAME:PORT", as state lists inputs, names port PORT of a
    source that is not itself registered under that name."""
    name, sep, tail = str(ref).rpartition(":")
    if sep and tail.isdigit() and not any(n == str(ref) for n, _ in _group("sources")):
        ref, port = name, int(tail)
    proxy = _find(ref, "sources", "source")
    if not port:
        return proxy
    count = proxy.SMProxy.GetNumberOfOutputPorts()
    if not 0 <= port < count:
        raise LookupError(f"{ref!r} has output ports 0-{count - 1}, not {port}")
    return sm.OutputPort(proxy, port)


def _resolve(v):
    """Turn {"source": NAME, "port": N} in a JSON value into that source
    (or its output port N)."""
    if isinstance(v, dict) and "source" in v and set(v) <= {"source", "port"}:
        return _output(v["source"], int(v.get("port", 0)))
    if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
        return [_resolve(x) for x in v]
    return v


def _set(proxy, props):
    unknown = sorted(set(props) - set(proxy.ListProperties()))
    if unknown:
        raise LookupError(f"{proxy.GetXMLName()} has no properties {unknown}")
    for name, value in props.items():
        setattr(proxy, name, _resolve(value))


def _render(view=None):
    if view is None:
        simple.RenderAllViews()
    else:
        simple.Render(view)


def _describe(proxy, name):
    """Return a property's value, documentation and domain."""
    prop = proxy.GetProperty(name)
    smprop = prop.SMProperty if hasattr(prop, "SMProperty") else None
    out = {"value": _value(proxy.GetPropertyValue(name))}
    if smprop is None:
        return out
    out["xml_name"] = smprop.GetXMLName()
    out["panel"] = smprop.GetPanelVisibility() or "default"
    doc = smprop.GetDocumentation()
    if doc is not None and doc.GetDescription():
        out["doc"] = " ".join(doc.GetDescription().split())
    try:
        available = prop.Available
    except Exception:
        available = None
    if available:
        out["available"] = _value(available)
    it = smprop.NewDomainIterator()
    it.Begin()
    while not it.IsAtEnd():
        domain = it.GetDomain()
        if hasattr(domain, "GetMinimumExists") and domain.GetMinimumExists(0):
            out.setdefault("range", [None, None])[0] = domain.GetMinimum(0)
        if hasattr(domain, "GetMaximumExists") and domain.GetMaximumExists(0):
            out.setdefault("range", [None, None])[1] = domain.GetMaximum(0)
        it.Next()
    return out


def _png_size(path):
    with open(path, "rb") as f:
        head = f.read(24)
    return (
        list(struct.unpack(">II", head[16:24]))
        if head[:8] == b"\x89PNG\r\n\x1a\n"
        else None
    )


def image_reply(path, inline):
    """Return the answer for a written image: its path, size, and its bytes
    base64-encoded when *inline* is true."""
    out = {"file": str(path), "size": _png_size(path)}
    if inline:
        out["png_base64"] = base64.b64encode(Path(path).read_bytes()).decode()
    return out


def shot_path(prefix, given=None):
    """Return *given*, or a new numbered PNG path in the temp directory."""
    if given:
        return Path(given).expanduser()
    folder = Path(tempfile.gettempdir()) / "paraviewctl"
    folder.mkdir(exist_ok=True)
    # The count restarts with ParaView; skip files an earlier session wrote.
    while True:
        path = folder / f"{prefix}-{next(_shots):03d}.png"
        if not path.exists():
            return path


# --- operations -----------------------------------------------------------------
def op_state(p):
    """Pipeline, views, layouts, active objects and time.

    Each source lists its xml type, inputs, and visibility per view."""
    views = _group("views")
    sources = []
    for (name, gid), proxy in sorted(
        _group("sources").items(), key=lambda kv: int(kv[0][1])
    ):
        visible = {}
        for (vname, _), view in views.items():
            rep = sm.GetRepresentation(proxy, view)
            if rep is not None and "Visibility" in rep.ListProperties():
                visible[vname] = bool(rep.Visibility)
        sources.append(
            {
                "name": name,
                "id": int(gid),
                "type": proxy.GetXMLName(),
                "label": proxy.GetXMLLabel(),
                "inputs": _inputs(proxy),
                "visible": visible,
            }
        )
    view_list = []
    for (vname, gid), view in views.items():
        entry = {"name": vname, "id": int(gid), "type": view.GetXMLName()}
        if "ViewSize" in view.ListProperties():
            entry["size"] = list(view.ViewSize)
        layout = simple.GetLayout(view)
        if layout is not None:
            entry["layout"] = _name(layout, "layouts")
            entry["location"] = layout.GetViewLocation(view)
        view_list.append(entry)
    layouts = [
        {
            "name": name,
            "views": [_name(v, "views") for v in simple.GetViewsInLayout(lay)],
        }
        for (name, _), lay in _group("layouts").items()
    ]
    tk = simple.GetTimeKeeper()
    return {
        "sources": sources,
        "views": view_list,
        "layouts": layouts,
        "active": {
            "source": _name(simple.GetActiveSource(), "sources"),
            "view": _name(simple.GetActiveView(), "views"),
        },
        "time": {"current": tk.Time, "timesteps": list(tk.TimestepValues)},
    }


def op_catalog(p):
    """Available sources, filters, readers and writers.

    {"match": TEXT} keeps entries whose label or name contains TEXT (case
    ignored); {"group": "sources"|"filters"|"writers"} keeps one group.
    "python" is the paraview.simple function that creates it, for create."""
    pdm = sm.ProxyManager().GetProxyDefinitionManager()
    match = (p.get("match") or "").lower()
    out = []
    for group in [p["group"]] if p.get("group") else ["sources", "filters", "writers"]:
        for item in sm.ProxyDefinitionIterator(
            pdm.NewSingleGroupIterator(group, pdm.ALL_DEFINITIONS)
        ):
            xml = item["xml"]
            label = xml.GetAttribute("label") or item["key"]
            if (
                match
                and match not in label.lower()
                and match not in item["key"].lower()
            ):
                continue
            entry = {
                "group": group,
                "xml": item["key"],
                "label": label,
                "python": sm._make_name_valid(label),
            }
            hints = xml.FindNestedElementByName("Hints")
            reader = hints.FindNestedElementByName("ReaderFactory") if hints else None
            if reader is not None:
                entry["reader_extensions"] = reader.GetAttribute("extensions")
            out.append(entry)
    return out


def op_proxy_get(p):
    """Read properties of one proxy.

    Target (one of): source, display + view, view, layout, lut (array),
    opacity (array), settings (e.g. "GeneralSettings"), animation: true,
    timekeeper: true.  Options: properties [names] (default all),
    details: true for documentation, panel visibility, available values and
    ranges; advanced: false leaves out, when listing all properties, those
    the GUI shows only as advanced or never shows."""
    proxy = _target(p)
    known = proxy.ListProperties()
    names = p.get("properties")
    if names:
        unknown = sorted(set(names) - set(known))
        if unknown:
            raise LookupError(f"{proxy.GetXMLName()} has no properties {unknown}")
    else:
        names = known
        if p.get("advanced", True) is False:
            names = [
                n
                for n in names
                if not hasattr(proxy.GetProperty(n), "SMProperty")
                or proxy.GetProperty(n).SMProperty.GetPanelVisibility()
                not in ("advanced", "never")
            ]
    out = {}
    for name in names:
        out[name] = (
            _describe(proxy, name)
            if p.get("details")
            else _value(proxy.GetPropertyValue(name))
        )
    return {"proxy": proxy.GetXMLName(), "properties": out}


def op_proxy_set(p):
    """Set properties of one proxy: the target as for proxy.get, plus
    properties {NAME: VALUE}.  {"source": NAME, "port": N} as a value means
    that source (port defaults to 0).  Re-renders and returns the new values."""
    proxy = _target(p)
    _set(proxy, p.get("properties") or {})
    _render()
    return op_proxy_get({**p, "properties": list(p.get("properties") or {})})


def op_create(p):
    """Create a source or filter: {"type": catalog's python name or label,
    "input": NAME or [NAMES] (NAME:PORT for an output port other than 0), "name": registration name, "properties": {},
    "show": true, "view": NAME}.  Returns its name and properties."""
    # Only names of source or filter proxies: paraview.simple also holds
    # functions such as Delete that must not run here.
    ns = sm.ActiveConnection.ProxiesNS
    name = next(
        (
            n
            for n in (p["type"], sm._make_name_valid(p["type"]))
            if hasattr(ns.sources, n) or hasattr(ns.filters, n)
        ),
        None,
    )
    fn = getattr(simple, name, None) if name else None
    if not callable(fn):
        raise LookupError(f"no source or filter {p['type']!r}; see catalog")
    kwargs = {}
    if "input" in p:
        refs = p["input"] if isinstance(p["input"], list) else [p["input"]]
        inputs = [_output(r) for r in refs]
        kwargs["Input"] = inputs if len(inputs) > 1 else inputs[0]
    if p.get("name"):
        kwargs["registrationName"] = p["name"]
    proxy = fn(**kwargs)
    try:
        _set(proxy, p.get("properties") or {})
    except Exception:
        # Do not leave a half-made filter behind for a request that failed.
        simple.Delete(proxy)
        raise
    return _after_create(proxy, p)


def _after_create(proxy, p):
    simple.SetActiveSource(proxy)
    if p.get("show", True):
        view = _view(p) if p.get("view") else simple.GetActiveViewOrCreate("RenderView")
        first = not any(
            sm.GetRepresentation(s, view) is not None
            and sm.GetRepresentation(s, view).Visibility
            for s in simple.GetSources().values()
            if s is not proxy
        )
        simple.Show(proxy, view)
        if first:
            simple.ResetCamera(view)
        _render(view)
    return {
        "name": _name(proxy, "sources"),
        "id": int(proxy.GetGlobalIDAsString()),
        "type": proxy.GetXMLName(),
    }


def op_open(p):
    """Open a data file: {"file": PATH (or a list for a file series),
    "name", "show": true, "view"}."""
    files = p["file"]
    files = (
        [str(Path(f).expanduser()) for f in files]
        if isinstance(files, list)
        else str(Path(files).expanduser())
    )
    kwargs = {"registrationName": p["name"]} if p.get("name") else {}
    proxy = simple.OpenDataFile(files, **kwargs)
    if proxy is None:
        raise ValueError(f"no reader for {files!r}")
    return _after_create(proxy, p)


def op_delete(p):
    """Delete a source: {"source": NAME, "recursive": false}.  Recursive
    also deletes everything downstream; otherwise a source with consumers
    is an error."""
    proxy = _source(p)
    name = _name(proxy, "sources")
    consumers = {
        n: s
        for (n, _), s in _group("sources").items()
        if any(i.split(":")[0] == name for i in _inputs(s))
    }
    if consumers and not p.get("recursive"):
        raise ValueError(f"{name!r} feeds {sorted(consumers)}; pass recursive: true")
    deleted = []
    for cname in consumers:
        # A consumer that also feeds on another consumer is already gone.
        if any(n == cname for n, _ in _group("sources")):
            deleted += op_delete({"source": cname, "recursive": True})["deleted"]
    simple.Delete(proxy)
    _render()
    return {"deleted": deleted + [name]}


def op_show(p):
    """Show a source in a view: {"source", "view", "representation":
    e.g. "Surface", "Surface With Edges", "Wireframe", "Volume", "Points"}."""
    source, view = (
        _source(p),
        _view(p) if p.get("view") else simple.GetActiveViewOrCreate("RenderView"),
    )
    rep = simple.Show(source, view)
    if p.get("representation"):
        rep.SetRepresentationType(p["representation"])
    _render(view)
    return {
        "source": _name(source, "sources"),
        "view": _name(view, "views"),
        "representation": _value(rep.GetPropertyValue("Representation"))
        if "Representation" in rep.ListProperties()
        else None,
    }


def op_hide(p):
    """Hide a source in a view: {"source", "view"}."""
    source, view = _source(p), _view(p)
    simple.Hide(source, view)
    _render(view)
    return {
        "source": _name(source, "sources"),
        "view": _name(view, "views"),
        "visible": False,
    }


def op_color(p):
    """Color a source's display.  {"source", "view", "array": NAME or null
    for solid color, "association": "POINTS"|"CELLS" (found if omitted),
    "component": "Magnitude"|"X"|INDEX, "preset": NAME, "range": [MIN, MAX]
    or "data", "scalar_bar": BOOL, "opacity_mapping": BOOL, "solid_color":
    [R, G, B]}.  {"list_presets": true} lists preset names instead."""
    if p.get("list_presets"):
        return {"presets": simple.ListColorPresetNames()}
    source, view = _source(p), _view(p)
    rep = sm.GetRepresentation(source, view) or simple.Show(source, view)
    if "array" in p:
        array = p["array"]
        if array is None:
            simple.ColorBy(rep, None)
        else:
            assoc = p.get("association")
            if assoc is None:
                assoc = (
                    "POINTS"
                    if array in source.PointData.keys()
                    else "CELLS"
                    if array in source.CellData.keys()
                    else None
                )
                if assoc is None:
                    raise LookupError(
                        f"no point or cell array {array!r}; see data_info"
                    )
            value = (
                (assoc, array)
                if p.get("component") is None
                else (assoc, array, p["component"])
            )
            simple.ColorBy(rep, value)
    if "solid_color" in p:
        rep.AmbientColor = rep.DiffuseColor = p["solid_color"]
    array = rep.ColorArrayName[1] if rep.ColorArrayName else ""
    out = {"array": array or None}
    if array:
        lut = simple.GetColorTransferFunction(array, rep)
        if p.get("preset"):
            try:
                applied = lut.ApplyPreset(p["preset"], True)
            except RuntimeError:
                applied = False
            if not applied:
                raise LookupError(f"no preset {p['preset']!r}; see list_presets")
        if p.get("range") == "data":
            rep.RescaleTransferFunctionToDataRange(False, True)
        elif p.get("range"):
            lut.RescaleTransferFunction(*p["range"])
            simple.GetOpacityTransferFunction(array).RescaleTransferFunction(
                *p["range"]
            )
        if "opacity_mapping" in p:
            lut.EnableOpacityMapping = int(bool(p["opacity_mapping"]))
        if "scalar_bar" in p:
            rep.SetScalarBarVisibility(view, bool(p["scalar_bar"]))
        points = list(lut.RGBPoints)
        out.update(
            range=[points[0], points[-4]] if points else None,
            # GetScalarBar would create a visible bar with the default
            # "Name"/"Component" title when none exists yet.
            scalar_bar=bool(rep.IsScalarBarVisible(view)),
        )
    _render(view)
    return out


def op_data_info(p):
    """Describe a source's output: {"source", "port": 0}.  Data type,
    point/cell counts, bounds, memory, time steps, and arrays with their
    component counts and ranges (range -1 is the magnitude)."""
    source = _source(p)
    source.UpdatePipeline()
    port = source[int(p.get("port", 0))]
    info = port.GetDataInformation()
    out = {
        "type": info.GetDataSetTypeAsString(),
        "points": info.GetNumberOfPoints(),
        "cells": info.GetNumberOfCells(),
        "bounds": list(info.GetBounds()),
        "memory_kb": info.GetMemorySize(),
    }
    if "TimestepValues" in source.ListProperties():
        out["timesteps"] = _value(source.TimestepValues)
    arrays = {}
    for assoc, data in (
        ("point", port.PointData),
        ("cell", port.CellData),
        ("field", port.FieldData),
    ):
        arrays[assoc] = [
            {
                "name": name,
                "components": a.GetNumberOfComponents(),
                "range": [list(a.GetRange(c)) for c in range(a.GetNumberOfComponents())]
                + ([list(a.GetRange(-1))] if a.GetNumberOfComponents() > 1 else []),
            }
            for name, a in data.items()
        ]
    out["arrays"] = arrays
    return out


def op_view(p):
    """Create, split, close or activate views.

    {"create": XML type e.g. "RenderView", "SpreadSheetView",
    "XYChartView"; "split": "horizontal"|"vertical", "of": VIEW,
    "fraction": 0.5; "name"} creates a view, beside VIEW when split.
    {"close": VIEW} closes one.  {"activate": VIEW} makes it active.
    {"preview": [W, H]} sets the layout's preview size ([0, 0] ends it),
    for {"layout": NAME} or the active view's layout."""
    out = {}
    if p.get("create"):
        kwargs = {"registrationName": p["name"]} if p.get("name") else {}
        # Before CreateView, which makes the new view active.
        if p.get("split") and p["split"] not in ("horizontal", "vertical"):
            raise ValueError(
                f"split must be 'horizontal' or 'vertical', not {p['split']!r}"
            )
        of = _view(p, "of") if p.get("split") else None
        view = simple.CreateView(p["create"], **kwargs)
        if p.get("split"):
            layout = simple.GetLayout(of)
            split = (
                layout.SplitViewHorizontal
                if p["split"] == "horizontal"
                else layout.SplitViewVertical
            )
            first = split(of, float(p.get("fraction", 0.5)))
            layout.AssignView(first + 1, view)
        else:
            simple.AssignViewToLayout(view)
        simple.SetActiveView(view)
        out["created"] = _name(view, "views")
    if p.get("close"):
        view = _view(p, "close")
        layout = simple.GetLayout(view)
        # Take the view out of its frame and collapse the frame, as the GUI's
        # close button does; Delete alone leaves the frame in the layout.
        # The root frame (0) cannot be collapsed.
        location = layout.RemoveView(view) if layout is not None else -1
        simple.Delete(view)
        if location > 0:
            layout.Collapse(location)
        out["closed"] = p["close"]
    if p.get("activate"):
        simple.SetActiveView(_view(p, "activate"))
    if "preview" in p:
        layout = _layout(p.get("layout") or None)
        layout.PreviewMode = list(p["preview"])
    _render()
    out["state"] = op_state({})["views"]
    return out


def _split_evenly(layout, cell, count, horizontal):
    """Split a layout cell into equal parts side by side.

    Parameters
    ----------
    layout : paraview.servermanager.Proxy
        Layout whose cell is split.
    cell : int
        Location of the cell to split.
    count : int
        Number of parts to make.
    horizontal : bool
        True for parts left to right, False for parts top to bottom.

    Returns
    -------
    list of int
        The parts' locations, left to right or top to bottom.
    """
    split = layout.SplitHorizontal if horizontal else layout.SplitVertical
    cells = []
    # Each split peels off one part and leaves the rest in the second child,
    # so a fraction of 1/remaining keeps all parts equal.
    for remaining in range(count, 1, -1):
        first = split(cell, 1.0 / remaining)
        cells.append(first)
        cell = first + 1
    cells.append(cell)
    return cells


def op_layout(p):
    """Create a layout holding a grid of new views.

    {"grid": [ROWS, COLS], "name": layout name, "type": view XML type
    (default "RenderView")}.  Returns the layout's name and its views' names,
    row by row from the top left."""
    grid = p.get("grid")
    if (
        not isinstance(grid, list)
        or len(grid) != 2
        or not all(isinstance(n, int) and n > 0 for n in grid)
    ):
        raise ValueError(f"grid must be [ROWS, COLS] of positive integers, not {grid!r}")
    rows, cols = grid
    # A new layout, because moving views around an occupied one can leave the
    # GUI's layout widget broken.
    layout = simple.CreateLayout(p.get("name"))
    columns = _split_evenly(layout, 0, cols, horizontal=True)
    cells = [_split_evenly(layout, c, rows, horizontal=False) for c in columns]
    views, first = [], None
    for r in range(rows):
        row = []
        for c in range(cols):
            view = simple.CreateView(p.get("type", "RenderView"))
            simple.AssignViewToLayout(view=view, layout=layout, hint=cells[c][r])
            row.append(_name(view, "views"))
            first = first or view
        views.append(row)
    simple.SetActiveView(first)
    _render()
    return {"layout": _name(layout, "layouts"), "views": views}


def _camera_state(view):
    return {
        "position": list(view.CameraPosition),
        "focal_point": list(view.CameraFocalPoint),
        "view_up": list(view.CameraViewUp),
        "view_angle": view.CameraViewAngle,
        "parallel_projection": bool(view.CameraParallelProjection),
        "parallel_scale": view.CameraParallelScale,
    }


def op_camera(p):
    """Move a render view's camera: {"view", "reset": true, "direction":
    "+X"|"-X"|"+Y"|"-Y"|"+Z"|"-Z" (look from that side, then reset),
    "position", "focal_point", "view_up", "view_angle", "parallel_projection",
    "parallel_scale", "azimuth", "elevation", "roll", "zoom", "dolly"
    (degrees and factors, applied in that order), "also": [VIEWS] (copy the
    resulting camera to these views)}.  Returns the camera."""
    view = _view(p)
    # Resolve them first so a bad name fails before the camera moves.
    others = [_find(ref, "views", "view") for ref in p.get("also", [])]
    direction = p.get("direction")
    if direction and direction not in [s + a for s in "+-" for a in "XYZxyz"]:
        raise ValueError(
            f"direction must be one of +X, -X, +Y, -Y, +Z, -Z, not {direction!r}"
        )
    if direction:
        sign = "Positive" if direction[0] == "+" else "Negative"
        getattr(view, f"ResetActiveCameraTo{sign}{direction[1].upper()}")()
    if p.get("reset") or direction:
        simple.ResetCamera(view)
    for key, prop in (
        ("position", "CameraPosition"),
        ("focal_point", "CameraFocalPoint"),
        ("view_up", "CameraViewUp"),
        ("view_angle", "CameraViewAngle"),
        ("parallel_projection", "CameraParallelProjection"),
        ("parallel_scale", "CameraParallelScale"),
    ):
        if key in p:
            setattr(view, prop, p[key])
    cam = view.GetActiveCamera()
    for key in ("azimuth", "elevation", "roll", "zoom", "dolly"):
        if key in p:
            getattr(cam, key.capitalize())(float(p[key]))
    if any(k in p for k in ("elevation", "roll")):
        cam.OrthogonalizeViewUp()
    # Camera links only propagate GUI interaction, not changes made here, so
    # views that should follow get the camera copied explicitly.
    for other in others:
        for prop in (
            "CameraPosition",
            "CameraFocalPoint",
            "CameraViewUp",
            "CameraViewAngle",
            "CameraParallelProjection",
            "CameraParallelScale",
        ):
            setattr(other, prop, getattr(view, prop))
        _render(other)
    _render(view)
    return _camera_state(view)


def op_time(p):
    """Set or play animation time: {"time": T} or {"index": I} (a time
    step), {"step": "first"|"next"|"previous"|"last"}, {"play": true}
    (returns at once), {"stop": true}.  Returns the time and the steps."""
    # The scene follows the time keeper's steps by itself; updating it from
    # the data here would reset the user's play mode and time range.
    scene, tk = simple.GetAnimationScene(), simple.GetTimeKeeper()
    steps = list(tk.TimestepValues)
    if "time" in p:
        scene.AnimationTime = float(p["time"])
    if "index" in p:
        scene.AnimationTime = steps[int(p["index"])]
    step = p.get("step")
    if step:
        {
            "first": scene.GoToFirst,
            "next": scene.GoToNext,
            "previous": scene.GoToPrevious,
            "last": scene.GoToLast,
        }[step]()
    if p.get("stop"):
        scene.Stop()
    if p.get("play"):
        QtCore.QTimer.singleShot(0, scene.Play)  # Play() blocks until the end
    _render()
    # Play starts after this answer, and Stop ends it at the next frame.
    playing = scene.GetClientSideObject().GetInPlay() and not p.get("stop")
    # The scene's AnimationTime property is not updated by GoTo*; the time
    # keeper's Time is.
    return {
        "time": tk.Time,
        "timesteps": steps,
        "playing": bool(p.get("play") or playing),
    }


def op_screenshot(p):
    """Save a PNG of a view, or of a whole layout: {"view", "layout": NAME
    or true (the active view's layout), "resolution": [W, H],
    "transparent": false, "file": PATH, "inline": false}.  Returns its file
    and size, and its bytes base64-encoded when inline."""
    if p.get("layout"):
        target = _layout(None if p["layout"] is True else p["layout"])
    else:
        target = _view(p)
    path = shot_path("layout" if p.get("layout") else "view", p.get("file"))
    kwargs = {}
    if p.get("resolution"):
        kwargs["ImageResolution"] = list(p["resolution"])
    if "transparent" in p:
        kwargs["TransparentBackground"] = int(bool(p["transparent"]))
    simple.SaveScreenshot(str(path), target, **kwargs)
    return image_reply(path, p.get("inline"))


def op_state_file(p):
    """Save or load a state file: {"save": PATH} (.pvsm, or .py for a
    Python state) or {"load": PATH (.pvsm), "data_directory": DIR}."""
    if p.get("save"):
        path = Path(p["save"]).expanduser()
        if path.suffix == ".py":
            path.write_text(smstate.get_state())
        else:
            simple.SaveState(str(path))
        return {"saved": str(path)}
    if p.get("load"):
        kwargs = (
            {"data_directory": p["data_directory"]} if p.get("data_directory") else {}
        )
        simple.LoadState(str(Path(p["load"]).expanduser()), **kwargs)
        _render()
        return {"loaded": p["load"], "state": op_state({})}
    raise ValueError("give save or load")


def op_save_data(p):
    """Write a source's output to a file: {"source", "file": PATH,
    "properties": writer properties}."""
    path = str(Path(p["file"]).expanduser())
    simple.SaveData(path, _source(p), **(p.get("properties") or {}))
    return {"saved": path}


def op_trace(p):
    """Python trace of what happens in ParaView: {"start": true} begins
    (or continues) tracing, {"peek": true} returns the code so far,
    {"stop": true} ends it and returns the code.  Use it to learn the
    Python equivalent of something done in the GUI."""
    if p.get("start"):
        smtrace.start_trace()
        return {"tracing": True}
    if p.get("peek"):
        return {"code": smtrace.get_current_trace_output()}
    if p.get("stop"):
        return {"code": smtrace.stop_trace()}
    raise ValueError("give start, peek or stop")


def op_exec(p):
    """Run Python in ParaView's interpreter: {"code": SOURCE, "defer":
    false}.  paraview.simple is imported (from paraview.simple import *);
    globals persist between calls.  Returns printed output and the value of
    the last expression, or of a variable named result.  With defer the
    code runs after the answer is sent, for code that blocks (e.g. opens a
    modal dialog)."""
    if not _namespace:
        exec("from paraview.simple import *", _namespace)
    tree = ast.parse(p["code"], "<paraviewctl>", "exec")
    last = (
        tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
    )

    def run():
        _namespace.pop("result", None)
        exec(compile(tree, "<paraviewctl>", "exec"), _namespace)
        if last is not None:
            return eval(
                compile(ast.Expression(last.value), "<paraviewctl>", "eval"), _namespace
            )
        return _namespace.get("result")

    if p.get("defer"):
        QtCore.QTimer.singleShot(0, run)
        return {"deferred": True}
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            value = run()
        except Exception as e:
            if out.getvalue():
                e.add_note(f"output before the error:\n{out.getvalue()}")
            raise
    return {
        "stdout": out.getvalue(),
        "result": _value(value) if isinstance(value, sm.Proxy) else value,
    }


OPS = {
    "camera": op_camera,
    "catalog": op_catalog,
    "color": op_color,
    "create": op_create,
    "data_info": op_data_info,
    "delete": op_delete,
    "exec": op_exec,
    "hide": op_hide,
    "layout": op_layout,
    "open": op_open,
    "proxy.get": op_proxy_get,
    "proxy.set": op_proxy_set,
    "save_data": op_save_data,
    "screenshot": op_screenshot,
    "show": op_show,
    "state_file": op_state_file,
    "state": op_state,
    "time": op_time,
    "trace": op_trace,
    "view": op_view,
}
