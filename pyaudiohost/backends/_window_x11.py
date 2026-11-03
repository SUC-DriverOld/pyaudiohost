"""Native X11/XWayland editor containers managed by python-xlib."""

from __future__ import annotations

from Xlib import X, display, error

from ..errors import AudioHostError


class NativeWindow:
    platform_type = b"X11EmbedWindowID"

    def __init__(self, title, width, height, on_resize=None):
        try:
            self._display = display.Display()
        except error.DisplayError as exc:
            raise AudioHostError(
                "Native plugin editors require an X11 or XWayland display (DISPLAY)"
            ) from exc
        self.on_resize = on_resize
        self.open = True
        self._size = width, height
        self._destroyed = False
        screen = self._display.screen()
        self._window = screen.root.create_window(
            0,
            0,
            width,
            height,
            0,
            X.CopyFromParent,
            X.InputOutput,
            X.CopyFromParent,
            background_pixel=screen.black_pixel,
            event_mask=X.StructureNotifyMask | X.ExposureMask,
        )
        self.handle = self.parent = self._window.id
        self._window.set_wm_name(title.encode("latin-1", errors="replace"))
        self._window.set_wm_class("pyaudiohost", "PyAudioHost")
        utf8 = self._display.intern_atom("UTF8_STRING")
        name = self._display.intern_atom("_NET_WM_NAME")
        self._window.change_property(name, utf8, 8, title.encode("utf-8"))
        self._delete = self._display.intern_atom("WM_DELETE_WINDOW")
        self._protocols = self._display.intern_atom("WM_PROTOCOLS")
        self._window.set_wm_protocols([self._delete])
        self._window.map()
        self._display.flush()

    def resize(self, width, height):
        if 0 < width < 16384 and 0 < height < 16384 and (width, height) != self._size:
            self._size = width, height
            self._window.configure(width=width, height=height)
            self._display.flush()

    def pump(self):
        for _ in range(1000):
            if not self._display or not self._display.pending_events():
                break
            event = self._display.next_event()
            if (
                event.type == X.ClientMessage
                and event.client_type == self._protocols
                and event.data[0] == 32
                and event.data[1][0] == self._delete
            ):
                self.open = False
                self._window.unmap()
                self._display.flush()
            elif event.type == X.DestroyNotify:
                self.open = False
                self._destroyed = True
            elif event.type == X.ConfigureNotify:
                size = event.width, event.height
                if min(size) > 0 and size != self._size:
                    self._size = size
                    if self.on_resize:
                        self.on_resize(*size)

    def close(self):
        self.open = False
        if self._display:
            if not self._destroyed:
                self._window.destroy()
            self._display.close()
            self._display = None
