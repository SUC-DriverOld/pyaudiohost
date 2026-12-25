import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pyaudiohost.backends import _window_cocoa
from pyaudiohost.backends.au import AUBackend
from pyaudiohost.backends.vst2 import VST2Backend
from pyaudiohost.backends.vst3 import VST3Backend

_spec = importlib.util.spec_from_file_location(
    "smoke_plugins", Path(__file__).resolve().parents[1] / "examples/smoke_plugins.py"
)
smoke_plugins = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke_plugins)


@pytest.mark.parametrize("backend", [VST2Backend, VST3Backend, AUBackend])
@pytest.mark.parametrize("reopen", [False, True])
def test_window_pump_can_close_or_replace_editor(backend, reopen):
    old = SimpleNamespace(open=True)
    replacement = SimpleNamespace(open=False) if reopen else None
    host = SimpleNamespace(window=old, runloop=None, dispatch=Mock(), close_editor=Mock())

    def pump():
        old.open = False
        host.window = replacement

    old.pump = pump
    backend.idle(host)
    assert host.window is replacement
    host.close_editor.assert_not_called()
    host.dispatch.assert_not_called()


def test_vst2_can_close_editor_during_edit_idle():
    window = SimpleNamespace(open=True, pump=Mock())
    host = SimpleNamespace(window=window, close_editor=Mock())
    host.dispatch = Mock(side_effect=lambda opcode: setattr(host, "window", None))
    VST2Backend.idle(host)
    host.dispatch.assert_called_once_with(19)
    host.close_editor.assert_not_called()


def test_cocoa_close_during_event_dispatch(monkeypatch):
    native = Mock()
    window = SimpleNamespace(open=True, _window=native)
    monkeypatch.setattr(_window_cocoa, "pump_events", lambda: setattr(window, "open", False))
    _window_cocoa.NativeWindow.pump(window)
    native.isVisible.assert_not_called()


def test_drag_targets_instance_even_when_editors_share_a_thread():
    user = Mock()
    user.GetWindowThreadProcessId.return_value = 32
    for hwnd in (0x20002, 0x10001):
        worker = Mock()
        worker.request.return_value = hwnd
        assert smoke_plugins._drag_target(SimpleNamespace(_worker=worker), user) == (hwnd, 32)
        worker.request.assert_called_once_with("editor_hwnd")
        assert user.GetWindowThreadProcessId.call_args.args[0] == hwnd
