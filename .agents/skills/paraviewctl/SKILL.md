---
name: paraviewctl
description: Drive a running ParaView GUI with the paraviewctl command (JSON over a local socket). Use when the user wants something done in, read from, or shown by their open ParaView session, such as loading data, building a pipeline, coloring, setting the camera, taking screenshots, or operating menus and dialogs.
---

# Driving ParaView with paraviewctl

`paraviewctl OP '{JSON}'` runs one operation on ParaView's main thread and prints a JSON reply. It exits 1 when the
operation fails or ParaView can't be reached. The session belongs to the user: it is their open GUI, so don't
delete their sources, load a state file over their work or `quit` unless they explicitly ask, and confirm with them
before doing any of those. Carry out everything else they ask for without asking for confirmation.

The user can change the GUI at any time (resize the window, rotate the camera, close dialogs). Rerun `state` instead
of trusting earlier replies. If they say they resized the window, a `camera` reset is usually what they want.

## Start here

1. Before any other operation, run `paraviewctl state` to check that ParaView is reachable. If `paraviewctl` is not
   on PATH, look for it (and `paraviewctl-launch`) in the `bin` folder of the project's virtual environment,
   whatever that folder is named (e.g. `.venv` or `pv-venv`), and put that folder first on PATH. If it reports that it
   cannot reach ParaView, start it yourself:
   - Run `paraviewctl-launch` as a background task. It blocks until ParaView exits, so never run it in the
     foreground. Use your harness's background-task feature (in Claude Code, Bash with `run_in_background: true`)
     so the task can be tracked and stopped. If it has none, run
     `nohup paraviewctl-launch [-- --data=FILE] > LOG 2>&1 &` as a command on its own, not chained after `&&`, and
     note the PID it prints so you can stop it later. If the user named a data file, pass it through:
     `paraviewctl-launch -- --data=FILE`. That opens the file, so check `state` before calling `open` on it.
   - Rerun `paraviewctl state` every few seconds until it succeeds, using an until-loop or monitor rather than
     foreground `sleep`. ParaView can take up to a minute to start.
   - If it still can't connect after about a minute, or `paraviewctl-launch` exits early, stop and show the user
     the launch output. A warning about PySide6 means `paraviewctl-setup` hasn't been run in that venv.
   Then carry on with what the user asked.
2. Run `paraviewctl help` once to see the operations. Its listing shows only the first line of each one's
   documentation, so run `paraviewctl help '{"op": NAME}'` before using an operation whose arguments you haven't seen.
   Don't guess argument names, and read the keys a reply actually contains rather than assuming them.
3. Look things up instead of assuming: `catalog` for filter and reader names, `proxy.get` for property names and
   values, `data_info` for arrays and ranges, `color '{"list_presets": true}'` for presets. These names are
   case-sensitive (the preset is `Jet`, not `jet`), so don't type them from memory.

## Choosing an operation

Prefer them in this order:

1. **Engine operations** (`create`, `open`, `color`, `camera`, `proxy.set`, and so on) cover most work and return
   the resulting state.
2. **`exec`** runs `paraview.simple` code when no engine operation fits. Its globals persist between calls.
   If you don't know the Python for something, `trace` start, have the GUI do it (or ask the user to), then
   `trace` peek.
   - Keep each call small and safe to rerun. A call that raises stops at that line and keeps everything before it,
     so a long script can leave a half-built scene. After a failure, run `state` to see what exists before retrying.
   - Don't call `GetDisplayProperties(source, view)` or `GetRepresentation(source, view)` to inspect a view: they
     create a representation when there is none, which can make a source appear in views where it shouldn't be.
     Read visibility from `state` instead.
   - Interactive widgets (the plane of a Slice or Clip, a sphere, a line, ...) show in the views while their source
     is active. Hide them with `HideInteractiveWidgets(proxy=FindSource("Slice1"))` (ParaView 5.11+), passing the
     filter itself, not its `SliceType` or `ClipType`. `Hide3DWidgets` no longer exists.
3. **`ui.*` operations** are only for what exists solely in the GUI: panels, dialogs, menu actions without a Python
   equivalent, or when the user asks to see the GUI operated.

Proxies are named by their registration name, as `state` lists them (e.g. `Wavelet1`).

## Checking results

- After anything visual, take a `screenshot` (the view) or `ui.grab` (the whole window) and open the PNG at the
  `file` path it returns with your image/file reading tool. Leave out `file` to get a new temp path each time, and
  leave out `inline`: don't decode base64 in the shell. Don't report a visual result you haven't looked at.
- If a `screenshot` looks wrong (noise, a blank view, widgets or data in the wrong view), take a `ui.grab` of the
  window before debugging the scene. `screenshot` re-renders the views with `SaveScreenshot` instead of
  capturing the window, so it can disagree with what the GUI shows, for example when the layout widget is broken.
- After a filter, use `data_info` to confirm it produced data (point and cell counts, arrays) before building on it.
- A 400 reply means bad input: reread `help` for that operation. A 500 carries a traceback from ParaView.

## Recipes

- Volume render: `show` with `"representation": "Volume"`, then `color` with the array and
  `"opacity_mapping": true, "scalar_bar": true`, then `camera` with `{"reset": true}`.
- Grid of views (e.g. 2x2): `layout '{"grid": [2, 2]}'` makes a new layout of equal cells and returns the new
  views' names row by row from the top left. Use it instead of splitting or rearranging views yourself: moving or
  removing views in a layout that already holds them can break the GUI's layout widget.
- Color ranges: color with the `color` operation after `show`, not with `RescaleTransferFunctionToDataRange` in
  `exec`. Rescaling a display that hasn't updated yet can give a meaningless range (e.g. 0 to 1e-38). When several
  sources share an array's color map, pass an explicit `"range"` (from `data_info`) so they all agree.
- Linked cameras: camera links (`AddCameraLink`) only sync on mouse interaction in the GUI. Camera changes made by
  `camera` or `exec` don't reach linked views. Pass the other views as `"also"` to `camera`, or in `exec` copy the
  moved view's `CameraPosition`, `CameraFocalPoint`, `CameraViewUp` and `CameraParallelScale` to them, then render.

## Menus and dialogs

`ui.trigger`, `ui.click` and deferred `ui.invoke` return before the action runs, because the action may open a modal
dialog. Then:

1. `ui.windows` shows the dialog and the modal widget, or `ui.wait` until a path appears.
2. `ui.tree` on the dialog's path finds its widgets; `ui.items` reads Qt item views such as file lists.
3. `ui.click`, `ui.type` and `ui.key` operate it. Confirm with `ui.windows` that it closed.

## Limits

- The Pipeline Browser is not a Qt item view, so `ui.items` can't read it. Use `state` and the engine operations
  to inspect, select, show or hide sources.
- `trace` records what is done in the GUI, not what paraviewctl does.
