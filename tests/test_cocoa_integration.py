"""Real macOS editor close/reopen, minimization, and worker Dock policy."""

import sys
import time

import pytest

import pyaudiohost._worker as workers
from pyaudiohost import PluginChain, find_plugin_paths

PATHS = [
    path
    for path in find_plugin_paths()
    if path.name.lower()
    in {
        "fabfilter pro-c 2.component",
        "fabfilter pro-q 4.component",
        "fabfilter pro-l 2.component",
        "izozone12auhook.component",
    }
]


class CocoaEditorBackend:
    def __init__(self, backend):
        self.backend = backend

    def __getattr__(self, name):
        return getattr(self.backend, name)

    def window_action(self, action=None):
        from AppKit import NSApplication

        window = self.backend.window
        if action == "minimize":
            window._window.miniaturize_(None)
        elif action == "restore":
            window._window.deminiaturize_(None)
        elif action == "titlebar_close":
            window._window.performClose_(None)
        return {
            "policy": int(NSApplication.sharedApplication().activationPolicy()),
            "open": bool(window and window.open),
            "visible": bool(window and window._window.isVisible()),
            "minimized": bool(window and window._window.isMiniaturized()),
        }


def cocoa_editor_entry(connection, *args):
    backend = workers._backend
    workers._backend = lambda *args: CocoaEditorBackend(backend(*args))
    workers._run_worker(connection, *args)


def wait_for_window(plugin, key, expected):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        status = plugin._worker.request("window_action")
        assert status["policy"] == 1  # NSApplicationActivationPolicyAccessory
        if status[key] == expected:
            return
        time.sleep(0.02)
    pytest.fail(f"Editor did not reach {key}={expected}: {status}")


@pytest.mark.hardware
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Cocoa editors")
@pytest.mark.parametrize("path", PATHS or [None], ids=str)
def test_native_cocoa_closed_editors_allow_reopen_add_and_remove(path, monkeypatch):
    if path is None:
        pytest.skip("Install FabFilter Pro-C 2/Pro-Q 4/Pro-L 2 or Ozone 12 AU")
    monkeypatch.setattr(workers, "_entry", cocoa_editor_entry)
    with PluginChain(mode="dedicated") as chain:
        plugin = chain.add_plugin(path)
        process = plugin._worker._process
        wait_for_window(plugin, "open", False)
        for _ in range(3):
            plugin.open_editor()
            wait_for_window(plugin, "visible", True)
            plugin._worker.request("window_action", "minimize")
            wait_for_window(plugin, "minimized", True)
            assert plugin.editor_is_open
            plugin._worker.request("window_action", "restore")
            wait_for_window(plugin, "visible", True)
            plugin._worker.request("window_action", "titlebar_close")
            wait_for_window(plugin, "open", False)
            # No playback: exercise operations after closing the native view.
            assert plugin.parameters()
            plugin.open_editor()
            assert plugin.editor_is_open
            plugin.close_editor()
            wait_for_window(plugin, "open", False)
            extra = chain.add_plugin(path)
            extra_process = extra._worker._process
            chain.move_plugin(extra, 0)
            chain.remove_plugin(extra)
            assert extra_process.exitcode == 0
        start = time.monotonic()
        chain.remove_plugin(plugin)
        assert time.monotonic() - start < 3
    assert process.exitcode == 0
