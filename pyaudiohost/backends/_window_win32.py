"""Native Win32 editor containers managed by pywin32."""

from __future__ import annotations

import win32api
import win32con as W
import win32gui as gui


class NativeWindow:
    platform_type = b"HWND"
    style = W.WS_OVERLAPPEDWINDOW

    def __init__(self, title, width, height, on_resize=None):
        self.on_resize = on_resize
        self.open = True
        self.handle = None
        self._ready = False
        self._size = width, height
        self._instance = win32api.GetModuleHandle(None)
        self._class_name = f"PyAudioHostEditor_{id(self):x}"
        window_class = gui.WNDCLASS()
        window_class.style = W.CS_HREDRAW | W.CS_VREDRAW
        window_class.lpfnWndProc = self._dispatch
        window_class.hInstance = self._instance
        window_class.hCursor = gui.LoadCursor(0, W.IDC_ARROW)
        window_class.hbrBackground = W.COLOR_WINDOW + 1
        window_class.lpszClassName = self._class_name
        gui.RegisterClass(window_class)
        try:
            self.handle = gui.CreateWindowEx(
                0,
                self._class_name,
                title,
                self.style,
                W.CW_USEDEFAULT,
                W.CW_USEDEFAULT,
                width,
                height,
                0,
                0,
                self._instance,
                None,
            )
        except BaseException:
            gui.UnregisterClass(self._class_name, self._instance)
            raise
        self.parent = self.handle
        self.resize(width, height)
        self._ready = True
        gui.ShowWindow(self.handle, W.SW_SHOW)
        gui.UpdateWindow(self.handle)

    def _dispatch(self, handle, message, wparam, lparam):
        try:
            if message == W.WM_CLOSE:
                # The backend detaches the plugin view before destroying its parent.
                self.open = False
                gui.ShowWindow(handle, W.SW_HIDE)
                return 0
            if message == W.WM_DESTROY:
                self.open = False
                return 0
            if message == W.WM_SIZE and wparam != W.SIZE_MINIMIZED:
                size = lparam & 0xFFFF, (lparam >> 16) & 0xFFFF
                if min(size) > 0 and size != self._size:
                    self._size = size
                    if self._ready and self.on_resize:
                        self.on_resize(*size)
                return 0
        except Exception:  # noqa: BLE001 -- exceptions must not escape a window callback.
            return 0
        return gui.DefWindowProc(handle, message, wparam, lparam)

    def resize(self, width, height):
        if not self.handle or not (0 < width < 16384 and 0 < height < 16384):
            return
        _, _, current_width, current_height = gui.GetClientRect(self.handle)
        if (current_width, current_height) == (width, height):
            return
        left, top, right, bottom = gui.GetWindowRect(self.handle)
        outer_width = width + (right - left - current_width)
        outer_height = height + (bottom - top - current_height)
        gui.SetWindowPos(
            self.handle,
            0,
            0,
            0,
            outer_width,
            outer_height,
            W.SWP_NOMOVE | W.SWP_NOZORDER | W.SWP_NOACTIVATE,
        )

    def pump(self):
        gui.PumpWaitingMessages()

    def close(self):
        self.open = False
        if self.handle:
            gui.DestroyWindow(self.handle)
            self.handle = None
            gui.UnregisterClass(self._class_name, self._instance)
