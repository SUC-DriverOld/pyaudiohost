"""Shared native helpers. All code in this package runs in a disposable process."""

from __future__ import annotations

import ctypes as C
import os
import platform
import plistlib
import sys
from pathlib import Path

import numpy as np

from ..errors import AudioHostError

P = C.c_void_p
I = C.c_int32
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
    elif os.name == "nt":
        folder = (
            path
            / "Contents"
            / ("arm64ec-win" if platform.machine().lower() == "arm64" else "x86_64-win")
        )
        if format == "aax":
            folder = path / "Contents/x64"
        candidates = list(folder.glob("*." + ("aaxplugin" if format == "aax" else "vst3")))
        if len(candidates) != 1:
            raise AudioHostError(f"Expected one {format} binary in {folder}")
        result = candidates[0]
    else:
        machine = platform.machine().lower()
        folder = (
            path
            / "Contents"
            / ({"aarch64": "aarch64-linux", "arm64": "aarch64-linux"}.get(machine, "x86_64-linux"))
        )
        candidates = list(folder.glob("*.so"))
        if len(candidates) != 1:
            raise AudioHostError(f"Expected one plugin binary in {folder}")
        result = candidates[0]
    if not result.is_file():
        raise AudioHostError(f"Plugin binary is missing: {result}")
    return result


def channel_pointers(audio: np.ndarray):
    return (FLOAT_P * len(audio))(*(channel.ctypes.data_as(FLOAT_P) for channel in audio))


def stereo(audio: np.ndarray) -> np.ndarray:
    if audio.shape[0] == 1:
        return np.repeat(audio, 2, axis=0)
    return np.ascontiguousarray(audio[:2], dtype=np.float32)
