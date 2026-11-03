"""Native OS containers for plugin editors. No GUI toolkit is required."""

from __future__ import annotations

import ctypes as C
import sys

from ._common import I


class Rect(C.Structure):
    _fields_ = [(name, I) for name in ("left", "top", "right", "bottom")]


if sys.platform == "win32":
    from ._window_win32 import NativeWindow
elif sys.platform == "darwin":
    from ._window_cocoa import NativeWindow
else:
    from ._window_x11 import NativeWindow

__all__ = ["NativeWindow", "Rect"]
