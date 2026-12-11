# paraviewctl

Control a running ParaView GUI externally with curl and JSON either from
your terminal, or let an agent take your ParaView for a spin.

```sh
paraviewctl create '{"type": "Wavelet"}'
paraviewctl color '{"array": "RTData", "preset": "Viridis", "scalar_bar": true}'
paraviewctl screenshot '{"resolution": [800, 600]}'
```

## Install

Two versions **must** match, or ParaView will fail to load the plugin:
1. The Python version of the virtual environment and ParaView's embedded Python.
2. The Qt version of PySide6 and the one shipped in ParaView.

`paraviewctl-setup` handles the second part for you, and fails if the Python
version doesn't match.

First, install this package into a virtual environment. Then, run the
`paraviewctl-setup` command that installs a matching PySide6 into the venv.

```sh
uv venv -p 3.12 ./pv-venv                     # use the Python version your ParaView embeds
uv pip install --python ./pv-venv paraviewctl # or, from a checkout: uv pip install --python ./pv-venv -e .
./pv-venv/bin/paraviewctl-setup               # installs the PySide6 that matches ParaView's Qt
```

### Choosing a ParaView installation

`paraviewctl-setup` reads the Qt version from ParaView's QtCore and installs the matching PySide6.
It finds ParaView on `PATH`, or as the newest `/Applications/ParaView*.app` on macOS.
Pass `--paraview PATH` to choose one.

### Client only

The client needs only the standard library. To drive ParaView from another environment, install
`paraviewctl` there as well, or with `pipx install paraviewctl`, and skip `paraviewctl-setup`.

## Launch ParaView

Start ParaView with the `paraviewctl-launch` command.

```sh
./pv-venv/bin/paraviewctl-launch              # starts ParaView with the plugin loaded
```

`paraviewctl-launch` reuses the path to the ParaView executable if one was provided to `paraviewctl-setup`.
Arguments after `--` go to ParaView: `paraviewctl-launch -- --data=file.vtu`.

### Launching ParaView yourself

Point the `PV_PLUGIN_PATH` env var to the path that `paraviewctl-setup --plugin-path` prints,
or load the `paraviewctl_plugin.py` file once in Tools > Manage Plugins and tick Auto Load. Either way, ParaView
still needs `--venv=./pv-venv` during launch.

## Use

The examples below run `paraviewctl` directly. Activate the venv first
(`source ./pv-venv/bin/activate`), or call `./pv-venv/bin/paraviewctl`.

### CLI

```sh
paraviewctl help                                   # every operation, one line each
paraviewctl help '{"op": "color"}'                 # one operation in full
paraviewctl create '{"type": "Wavelet"}'
paraviewctl create '{"type": "Contour", "input": "Wavelet1", "properties": {"Isosurfaces": [120, 180]}}'
paraviewctl color '{"array": "RTData", "preset": "Viridis", "scalar_bar": true}'
paraviewctl screenshot '{"resolution": [800, 600]}'          # the render view -> PNG path
paraviewctl ui.grab                                          # the whole window, panels included
paraviewctl ui.trigger '{"menu": "Filters/Alphabetical/Clip"}'
paraviewctl exec '{"code": "len(GetSources())"}'            # anything paraview.simple can do
```

`paraviewctl` exits with 1 when an operation fails.

### Python

```python
from paraviewctl.client import call
status, reply = call("create", {"type": "Wavelet"})
```

### curl

```sh
curl -s --unix-socket ~/.config/ParaView/paraviewctl.sock -X POST localhost/state -d '{}'
```

With curl, give file paths as absolute paths: ParaView resolves relative ones against its own working
directory. The `paraviewctl` client does that for you.

On Windows the server listens on 127.0.0.1. Its port and bearer token are in `%APPDATA%/ParaView/paraviewctl.json`.

### Errors

A failed operation returns a 400 with a message for bad input, and a 500 with a traceback for failures.

## Operations

Run `paraviewctl help` for the full list, and `paraviewctl help '{"op": NAME}'` for one operation's arguments.
Operations fall into these groups:

- **Engine:** `state`, `catalog`, `proxy.get`/`proxy.set`, `create`, `open`, `delete`, `show`/`hide`, `color`,
  `data_info`, `view`, `layout`, `camera`, `time`, `screenshot`, `state_file`, `save_data`, `trace`, `exec`.
- **UI:** `ui.windows`, `ui.tree`, `ui.actions`, `ui.trigger`, `ui.get`/`ui.set`, `ui.invoke`, `ui.items`,
  `ui.click`/`ui.type`/`ui.key`, `ui.grab`, `ui.wait`, `quit`.

## Using with an agent

The repository ships an agent skill in `.agents/skills/paraviewctl/SKILL.md` (linked from
`.claude/skills/` for Claude Code). It tells the agent how to discover operations, which ones to prefer,
how to check results, and how to operate dialogs. Start ParaView with `paraviewctl-launch` and
make sure `paraviewctl` is on the agent's `PATH`.

## UI automation notes

- Actions and clicks run after the reply is sent (`"deferred": true`), because they may open a modal dialog.
  The server keeps answering while a dialog is open. Use `ui.windows` to find the dialog, then `ui.tree` and `ui.click` inside it.
- `trace` records what is done in the GUI. It does not record what paraviewctl itself does.
- The Pipeline Browser is ParaView's own `pqFlatTreeView`, not a Qt item view, so `ui.items` can't read it.
  Use the engine operations to select, show or hide sources instead.
- Screenshots go to `$TMPDIR/paraviewctl/` unless you pass `"file"`.

## How it works

A Python plugin serves HTTP on a Unix socket (Windows: 127.0.0.1 plus a token)
from Qt's event loop. Every operation therefore runs on ParaView's main thread.

`exec` runs arbitrary Python inside ParaView, so anyone who can reach the server can run code as you.
On macOS and Linux only your user can open the socket. On Windows, requests need the bearer token
from `%APPDATA%/ParaView/paraviewctl.json`.

## License

Apache License 2.0. See [LICENSE](LICENSE).
