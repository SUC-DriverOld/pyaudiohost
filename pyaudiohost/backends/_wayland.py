"""Optional native Wayland editor container and VST3 connection interfaces."""

import ctypes as C
import os
import sys
import threading

from .. import _worker
from ..errors import AudioHostError
from ._com import IDS, Interface, InterfaceView
from ._common import I, P
from ._window import Rect

_library_lock = threading.Lock()
_library = None


def bridge_needs_display():
    return _worker._wayland_socket_only and not os.environ.get("WAYLAND_DISPLAY")


def session_available():
    if bridge_needs_display():
        return False
    return bool(
        os.environ.get("WAYLAND_DISPLAY")
        or os.environ.get("WAYLAND_SOCKET")
        or os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
        or (_library is not None and _library.pah_wl_has_inherited_session())
    )


def library():
    global _library
    with _library_lock:
        if _library is None:
            name = "libpyaudiohost-wayland.so.1"
            out = C.POINTER(I)
            try:
                lib = C.CDLL(name, use_errno=True)
                for symbol, args, result in (
                    ("has_inherited_session", [], I),
                    ("create", [C.c_char_p, I, I], P),
                    ("poll", [P, out, out], I),
                    ("resize", [P, I, I], None),
                    ("destroy", [P], None),
                    ("connect", [], P),
                    ("disconnect", [P], I),
                    ("proxy", [P, P, I], P),
                ):
                    func = getattr(lib, "pah_wl_" + symbol)
                    func.argtypes, func.restype = args, result
            except (OSError, AttributeError) as error:
                raise AudioHostError(f"Wayland editor component unavailable: {error}") from error
            _library = lib
        return _library


class HostApplication(Interface):
    def _query(self, requested, output):
        if C.string_at(requested, 16) == IDS["wayland_host"]:
            if not host_available():
                output[0] = None
                return -1
            with _library_lock:
                if IDS["wayland_host"] not in self.owner.interfaces:
                    expose_host(self.owner)
        return super()._query(requested, output)


def host_available():
    if not sys.platform.startswith("linux") or not session_available():
        return False
    try:
        library()
    except AudioHostError:
        return False
    return True


def query_host(requested, output):
    output[0] = None
    return host._query(requested, output) if host_available() else -1


class NativeWindow:
    platform_type = b"WaylandSurfaceID"
    # The plug-in obtains the parent on its own display through IWaylandFrame.
    parent = None

    def __init__(self, title, width, height, on_resize=None):
        self._lib = library()
        self.handle = self._lib.pah_wl_create(title.encode("utf-8"), width, height)
        if not self.handle:
            raise AudioHostError("Cannot create a Wayland editor window on the session compositor")
        self.size = (width, height)
        self.on_resize = on_resize
        self.open = True

    def resize(self, width, height):
        if self.open and 0 < width < 16384 and 0 < height < 16384 and (width, height) != self.size:
            self._lib.pah_wl_resize(self.handle, width, height)
            self.size = width, height

    def pump(self):
        if not self.open:
            return
        width, height = I(), I()
        self.open = bool(self._lib.pah_wl_poll(self.handle, C.byref(width), C.byref(height)))
        size = width.value, height.value
        if self.open and self.size != size and min(size) > 0:
            self.size = size
            if self.on_resize:
                self.on_resize(*size)

    def close(self):
        self.open = False
        if self.handle:
            self._lib.pah_wl_destroy(self.handle)
            self.handle = None

    def proxy(self, display, kind):
        if self.handle and display:
            return self._lib.pah_wl_proxy(self.handle, display, kind)
        return None

    def parent_surface(self, rect, display):
        proxy = self.proxy(display, 1)
        if proxy and rect:
            rect[0] = Rect(0, 0, *self.size)
        return proxy

    def add_frame_interface(self, frame):
        InterfaceView(
            "wayland_frame",
            [
                (P, (P,), lambda display: self.proxy(display, 0)),
                (P, (C.POINTER(Rect), P), self.parent_surface),
                (P, (P,), lambda display: self.proxy(display, 2)),
            ],
            frame.owner,
        )


# Each querying frame/context has its own COM identity; all use the same display service.
_host_methods = [
    (P, (), lambda: library().pah_wl_connect()),
    (I, (P,), lambda display: library().pah_wl_disconnect(display)),
]


def expose_host(owner):
    InterfaceView("wayland_host", _host_methods, owner)


host = Interface("wayland_host", _host_methods)
