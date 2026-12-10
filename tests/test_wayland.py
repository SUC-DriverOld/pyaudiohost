"""Editor negotiation, display ownership, and the optional native Wayland ABI."""

import ctypes as C
import os
import sys
from types import SimpleNamespace

import pytest

from pyaudiohost import AudioHostError
from pyaudiohost.backends import _wayland, vst3
from pyaudiohost.backends._com import IDS, call, query, release
from pyaudiohost.backends._common import I, P


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET", "XDG_SESSION_TYPE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    return monkeypatch


class XWindow:
    platform_type = b"X11EmbedWindowID"

    def __init__(self, title, width, height):
        self.size = (width, height)


@pytest.mark.parametrize(
    "wayland,x11,component,display,expected",
    [
        (True, True, True, True, "wayland"),
        (True, False, True, False, "wayland"),
        (False, True, False, True, "x11"),
        (True, True, False, True, "x11"),
        (True, False, False, True, "component"),
        (True, True, False, False, "component"),
        (False, True, True, False, "XWayland"),
        (False, False, True, True, "platform"),
    ],
)
def test_editor_selection(linux, wayland, x11, component, display, expected):
    if display:
        linux.setenv("DISPLAY", ":0")
    platforms = {
        _wayland.NativeWindow.platform_type: wayland,
        XWindow.platform_type: x11,
    }
    linux.setattr(vst3, "call", lambda *args: 0 if platforms[args[-1][0]] else 1)
    linux.setattr(vst3, "NativeWindow", XWindow)

    def library():
        if not component:
            raise AudioHostError("component unavailable")
        return SimpleNamespace(pah_wl_create=lambda *args: 100)

    linux.setattr(_wayland, "library", library)
    backend = vst3.VST3Backend.__new__(vst3.VST3Backend)
    backend.description = {"name": "Instrument"}
    if expected in ("x11", "wayland"):
        window = backend._editor_window(1, 400, 300)
        assert isinstance(window, XWindow if expected == "x11" else _wayland.NativeWindow)
    else:
        with pytest.raises(AudioHostError, match=expected):
            backend._editor_window(1, 400, 300)


def test_session_without_wayland_uses_existing_backend(linux):
    linux.delenv("WAYLAND_DISPLAY")
    linux.setattr(vst3, "NativeWindow", XWindow)
    linux.setattr(vst3, "call", lambda *args: 0)
    linux.setattr(_wayland, "library", lambda: pytest.fail("unexpected component load"))
    backend = vst3.VST3Backend.__new__(vst3.VST3Backend)
    backend.description = {"name": "Effect"}
    assert isinstance(backend._editor_window(1, 320, 200), XWindow)


def test_window_pump_and_per_display_frame_interfaces(linux):
    events = []
    sizes = iter([(1, 480, 270), (1, 480, 270), (0, 0, 0)])

    def poll(handle, width, height):
        open_, w, h = next(sizes)
        C.cast(width, C.POINTER(I))[0] = w
        C.cast(height, C.POINTER(I))[0] = h
        return open_

    lib = SimpleNamespace(
        pah_wl_connect=lambda: 17,
        pah_wl_disconnect=lambda display: 0 if display == 17 else 1,
        pah_wl_create=lambda *args: 9,
        pah_wl_poll=poll,
        pah_wl_destroy=lambda window: events.append(("close", window)),
        pah_wl_proxy=lambda window, display, kind: 100 * display + kind,
    )
    linux.setattr(_wayland, "library", lambda: lib)
    owner = _wayland.HostApplication("host", [])
    host = query(owner.pointer, "wayland_host")
    assert host and call(host, 3, P) == 17
    assert call(host, 4, I, (P,), (17,)) == 0
    release(host)

    factory_host = vst3._HostContext()
    out = P()
    key = C.c_char_p(IDS["wayland_host"])
    assert factory_host._create_message(key, key, C.pointer(out)) == 0
    assert out.value == _wayland.host.pointer
    release(out.value)

    window = _wayland.NativeWindow("Effect", 320, 240, lambda w, h: events.append((w, h)))
    frame = vst3.Interface("frame", [])
    window.add_frame_interface(frame)
    ptr = query(frame.pointer, "wayland_frame")
    assert ptr and call(ptr, 3, P, (P,), (17,)) == 1700
    assert call(ptr, 5, P, (P,), (19,)) == 1902
    window.pump()
    window.pump()
    rect = vst3.Rect()
    assert call(ptr, 4, P, (C.POINTER(vst3.Rect), P), (C.byref(rect), 17)) == 1701
    assert (rect.right, rect.bottom) == (480, 270)
    window.pump()
    assert not window.open
    window.close()
    window.close()
    assert call(ptr, 3, P, (P,), (17,)) is None
    release(ptr)
    assert events == [(480, 270), ("close", 9)]


def test_inherited_session_survives_consumed_environment(linux):
    linux.delenv("WAYLAND_DISPLAY")
    linux.setattr(_wayland, "_library", SimpleNamespace(pah_wl_has_inherited_session=lambda: 1))
    assert _wayland.session_available()
    linux.setattr(_wayland, "_library", SimpleNamespace(pah_wl_has_inherited_session=lambda: 0))
    assert not _wayland.session_available()


@pytest.mark.parametrize("named,x11", [(False, False), (False, True), (True, False)])
def test_bridge_uses_an_independent_display(linux, named, x11):
    from pyaudiohost import _worker

    linux.setattr(_worker, "_wayland_socket_only", False)
    linux.setenv("WAYLAND_SOCKET", "12")
    linux.setenv("XDG_SESSION_TYPE", "wayland")
    if not named:
        linux.delenv("WAYLAND_DISPLAY")
    if x11:
        linux.setenv("DISPLAY", ":0")
    assert _wayland.session_available()  # In-process plugins may adopt the connection.
    _worker._prepare_bridge_environment()
    assert "WAYLAND_SOCKET" not in os.environ
    assert _wayland.session_available() is named
    linux.setattr(vst3, "NativeWindow", XWindow)
    linux.setattr(vst3, "call", lambda *args: 0)
    linux.setattr(_wayland, "library", lambda: SimpleNamespace(pah_wl_create=lambda *args: 1))
    backend = vst3.VST3Backend.__new__(vst3.VST3Backend)
    backend.description = {"name": "Effect"}
    if named or x11:
        assert isinstance(
            backend._editor_window(1, 20, 20), _wayland.NativeWindow if named else XWindow
        )
    else:
        with pytest.raises(AudioHostError, match="WAYLAND_DISPLAY"):
            backend._editor_window(1, 20, 20)
