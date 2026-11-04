"""Host audio effects and instruments with NumPy arrays and native editors.

Use Plugin or load_plugin() for one effect, or PluginChain for ordered
effects, streaming processing, and offline rendering. AudioHost and Host
are aliases of PluginChain. Discovery functions inspect installed plugins
in isolated workers; AAX is available only through probe_aax().
Pass MidiNote events to Plugin.process() to play an instrument into an array.

Audio uses channel-first arrays with 1 through 64 channels. Plugin supports
independent native buses; chains route main buses. File I/O, audio devices,
and playback are handled by the calling application. Close plugin
handles and chains explicitly or use their context managers. Protect code
that creates workers with an ``if __name__ == "__main__":`` guard because
workers use multiprocessing spawn.

Public classes and functions are re-exported here. Their docstrings describe
arguments, return values, ownership, and operation-specific failures.
"""

from .discovery import (
    PluginDescription,
    ScanResult,
    capabilities,
    default_search_paths,
    find_plugin_paths,
    inspect_plugin,
    probe_aax,
    scan_plugins,
)
from .errors import AudioHostError, HostCrashedError, HostTimeoutError, UnsupportedFormatError
from .host import AudioHost, Host, PluginChain
from .midi import MidiNote
from .plugin import Plugin, load_plugin

__version__ = "0.1.0"
__all__ = [
    "AudioHost",
    "AudioHostError",
    "Host",
    "HostCrashedError",
    "HostTimeoutError",
    "MidiNote",
    "Plugin",
    "PluginChain",
    "PluginDescription",
    "ScanResult",
    "UnsupportedFormatError",
    "capabilities",
    "default_search_paths",
    "find_plugin_paths",
    "inspect_plugin",
    "load_plugin",
    "probe_aax",
    "scan_plugins",
]
