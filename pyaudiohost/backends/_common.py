"""Shared native helpers. Platform-specific module and channel utilities."""

from __future__ import annotations

import ctypes as C
import os
import plistlib
import sys
from pathlib import Path

import numpy as np

from ..errors import AudioHostError

P = C.c_void_p
I = C.c_int32  # noqa: E741 -- signed 32-bit VST ABI type
U = C.c_uint32
F = C.c_float
D = C.c_double
FUN = C.WINFUNCTYPE if os.name == "nt" else C.CFUNCTYPE
FLOAT_P = C.POINTER(F)


def check(code: int, operation: str, *, allowed: tuple[int, ...] = ()) -> None:
    """Require native success except for results explicitly allowed by this caller."""
    if code != 0 and code not in allowed:
        raise AudioHostError(f"{operation} failed (native result {code:#x})")


def text(data: bytes) -> str:
    return data.split(b"\0", 1)[0].decode("utf-8", errors="replace")


def utf16(array) -> str:
    return bytes(array).decode("utf-16-le", errors="replace").split("\0", 1)[0]


def bundle_binary(path: str | Path, format: str) -> Path:
    path = Path(path).resolve()
    if path.is_file():
        return path
    if not path.is_dir():
        raise FileNotFoundError(path)
    if sys.platform == "darwin":
        with (path / "Contents/Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
        executable = info.get("CFBundleExecutable", "")
        if not executable or Path(executable).name != executable:
            raise AudioHostError("Invalid bundle executable name")
        result = path / "Contents/MacOS" / executable
    elif sys.platform == "win32":
        from .._modes import windows_bundle_folder

        folder = windows_bundle_folder(path, format)
        candidates = list(folder.glob("*." + ("aaxplugin" if format == "aax" else "vst3")))
        if len(candidates) != 1:
            raise AudioHostError(f"Expected one {format} binary in {folder}")
        result = candidates[0]
    else:
        from .._modes import linux_bundle_binary

        result = linux_bundle_binary(path)
    if not result.is_file():
        raise AudioHostError(f"Plugin binary is missing: {result}")
    return result


def unload_library(library):
    """Release a ctypes module handle after all of its live instances have closed."""
    if os.name == "nt":
        import win32api

        win32api.FreeLibrary(library._handle)
    else:
        from _ctypes import dlclose

        dlclose(library._handle)


def channel_pointers(audio: np.ndarray):
    return (FLOAT_P * len(audio))(*(channel.ctypes.data_as(FLOAT_P) for channel in audio))


def stereo(audio: np.ndarray) -> np.ndarray:
    if audio.shape[0] == 1:
        return np.repeat(audio, 2, axis=0)
    return np.ascontiguousarray(audio[:2], dtype=np.float32)
