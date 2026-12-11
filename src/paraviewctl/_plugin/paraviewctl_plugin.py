"""ParaView plugin that lets other programs drive this ParaView GUI.

`paraviewctl-launch` starts ParaView with this plugin loaded.  To load it by
hand, put this folder (`paraviewctl-setup --plugin-path`) on PV_PLUGIN_PATH or load
this file in Tools > Manage Plugins, and run ParaView with --venv=VENV, where
VENV is the venv paraviewctl is installed in and `paraviewctl-setup` has run.
This folder must hold only this file: ParaView loads every plugin in it.
"""
import sys

try:
    import paraviewctl
except ImportError:  # ParaView runs without the venv; _start() says so
    paraviewctl = None

paraview_plugin_name = "paraviewctl"
paraview_plugin_version = getattr(paraviewctl, "__version__", "unknown")


class _Registration:
    """ParaView registers a Python plugin only if it defines proxy XML; this
    empty group adds nothing to the GUI but makes Manage Plugins list it."""

    _pvsm_proxy_xml = '<ServerManagerConfiguration><ProxyGroup name="paraviewctl"/></ServerManagerConfiguration>'


from paraview.modules.vtkRemotingCore import vtkProcessModule


def _warn(message):
    """Print why paraviewctl is disabled, once per process.

    Parameters
    ----------
    message : str
        The reason and how to fix it.
    """
    if not getattr(sys, "_paraviewctl_warned", False):
        sys._paraviewctl_warned = True
        print(f"paraviewctl: disabled ({message})", file=sys.stderr)


def _start():
    if paraviewctl is None:
        return _warn("the paraviewctl package is not importable. Run ParaView with --venv=VENV, "
                     "where VENV is the venv paraviewctl is installed in, or use `paraviewctl-launch`")
    try:
        from paraviewctl import server
    except ImportError as e:
        _warn(f"{e}. Run `paraviewctl-setup` in the venv ParaView uses, to install the PySide6 "
              f"that matches ParaView's Qt")
    else:
        server.start()


# Servers and pvbatch have no GUI to drive.
if vtkProcessModule.GetProcessType() == vtkProcessModule.PROCESS_CLIENT:
    _start()
