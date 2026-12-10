"""Select a plugin runtime from the process ABI and the plugin binary headers."""

from __future__ import annotations

import os
import platform
import plistlib
import shutil
import struct
import sys
from pathlib import Path
from xml.parsers.expat import ExpatError

from .errors import AudioHostError

_MODES = ("native", "separate", "dedicated", "automatic")
_PE = {
    0x14C: "x86",
    0x8664: "x86_64",
    0x1C4: "arm",
    0xAA64: "arm64",
    0xA641: "arm64ec",
    0xA64E: "arm64x",
}
_MACH = {
    7: "x86",
    0x01000007: "x86_64",
    12: "arm",
    0x0100000C: "arm64",
    18: "ppc",
    0x01000012: "ppc64",
}
_THIN = {
    bytes.fromhex(m): order
    for m, order in [
        ("feedface", "big"),
        ("feedfacf", "big"),
        ("cefaedfe", "little"),
        ("cffaedfe", "little"),
    ]
}
_FAT = {
    bytes.fromhex(m): (order, size)
    for m, order, size in [
        ("cafebabe", "big", 20),
        ("bebafeca", "little", 20),
        ("cafebabf", "big", 32),
        ("bfbafeca", "little", 32),
    ]
}


def validate_mode(mode):
    if isinstance(mode, str) and mode.strip().lower() in _MODES:
        return mode.strip().lower()
    raise ValueError(f"Unknown plugin mode {mode!r}. Expected one of {', '.join(_MODES)}.")


def _binary_arches(path):
    with path.open("rb") as stream:
        header = stream.read(64)
        magic = header[:4]
        if len(header) == 64 and header.startswith(b"MZ"):
            stream.seek(int.from_bytes(header[60:64], "little"))
            coff = stream.read(6)
            if len(coff) == 6 and coff.startswith(b"PE\0\0"):
                machine = int.from_bytes(coff[4:], "little")
                return {_PE.get(machine, f"pe-{machine:#x}")}
        elif magic == b"\x7fELF" and len(header) >= 20 and header[5] in (1, 2):
            order = "little" if header[5] == 1 else "big"
            cpu = int.from_bytes(header[18:20], order)
            arches = {
                3: "x86",
                62: "x86_64" if header[4] == 2 else "x32",
                40: "arm",
                183: "arm64",
                20: "ppc",
                21: "ppc64le" if order == "little" else "ppc64",
                243: "riscv64" if header[4] == 2 else "riscv32",
            }
            return {arches.get(cpu, f"elf-{cpu:#x}")}
        elif magic in _THIN and len(header) >= 8:
            cpu = int.from_bytes(header[4:8], _THIN[magic])
            return {_MACH.get(cpu, f"macho-{cpu:#x}")}
        elif magic in _FAT and len(header) >= 8:
            order, size = _FAT[magic]
            count = int.from_bytes(header[4:8], order)
            if 0 < count <= 256:
                stream.seek(8)
                table = stream.read(count * size)
                if len(table) == count * size:
                    cpus = (
                        int.from_bytes(table[i : i + 4], order) for i in range(0, len(table), size)
                    )
                    return {_MACH.get(cpu, f"macho-{cpu:#x}") for cpu in cpus}
    return set()


def _host_arch():
    if sys.executable and Path(sys.executable).is_file():
        arches = _binary_arches(Path(sys.executable))
        if len(arches) == 1 and "arm64x" not in arches:
            return next(iter(arches))
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "i386": "x86", "i686": "x86", "aarch64": "arm64"}.get(
        machine, machine
    )
    if struct.calcsize("P") == 4:
        return {"x86_64": "x86", "arm64": "arm"}.get(arch, arch)
    return arch


def windows_bundle_folder(path, format):
    host = _host_arch()
    if format == "aax":
        return path / "Contents" / {"x86": "Win32", "arm64": "ARM64"}.get(host, "x64")
    folders = {
        "x86": ("x86-win",),
        "x86_64": ("x86_64-win",),
        "arm64": ("arm64-win", "arm64ec-win"),
        "arm64ec": ("arm64ec-win", "x86_64-win"),
    }.get(host)
    if not folders:
        raise AudioHostError(f"No VST3 bundle directory for Windows {host}")
    paths = [path / "Contents" / name for name in folders]
    return next((folder for folder in paths if folder.is_dir()), paths[0])


def linux_bundle_binary(path):
    """Select the bundle member that can run in this Python process."""
    host = _host_arch()
    matches = [
        binary
        for binary in sorted((path / "Contents").glob("*-linux/*.so"))
        if binary.is_file() and host in _binary_arches(binary)
    ]
    if len(matches) != 1:
        raise AudioHostError(
            f"Expected one Linux binary for {host} in {path}, found {len(matches)}"
        )
    return matches[0]


def _plugin_arches(format, path):
    if os.fspath(path).lower().startswith(("au:", "au3:")):
        return set()
    path = Path(path).expanduser()
    if path.is_file():
        return _binary_arches(path)
    if not path.is_dir():
        return set()
    contents = path / "Contents"
    if sys.platform == "darwin":
        with (contents / "Info.plist").open("rb") as stream:
            name = plistlib.load(stream).get("CFBundleExecutable")
        if not name or Path(name).name != name:
            raise AudioHostError("Invalid bundle executable name")
        return _binary_arches(contents / "MacOS" / name)
    if sys.platform.startswith("linux"):
        return _binary_arches(linux_bundle_binary(path))
    pattern = "*-win/*.vst3"
    arches = set()
    for binary in contents.glob(pattern):
        if binary.is_file():
            arches.update(_binary_arches(binary))
    return arches


def interpreter_path(configured):
    path = Path(configured).expanduser()
    if not path.is_file():
        path = Path(shutil.which(os.fspath(configured)) or path)
    return path.resolve()


def _bridge_executable(bridge_python):
    configured = (
        os.environ.get("PYAUDIOHOST_BRIDGE_PYTHON")
        if bridge_python is None
        else os.fspath(bridge_python)
    )
    if not configured:
        raise AudioHostError(
            "A 32-bit Python interpreter is required. Set bridge_python or PYAUDIOHOST_BRIDGE_PYTHON."
        )
    path = interpreter_path(configured)
    if not path.is_file():
        raise AudioHostError(f"Bridge interpreter not found: {configured!r}")
    if _binary_arches(path) != {"x86"}:
        raise AudioHostError(f"Expected a Windows x86 bridge interpreter at {path}")
    return str(path)


def resolve_mode(mode, format, path, bridge_python=None):
    mode = validate_mode(mode)
    try:
        arches = _plugin_arches(format, path)
    except (OSError, ValueError, ExpatError, plistlib.InvalidFileException) as error:
        raise AudioHostError(f"Cannot inspect plugin architecture for {path}: {error}") from error
    host = _host_arch()
    compatible = host in arches or (
        sys.platform == "win32"
        and (
            (host in ("arm64", "arm64ec") and "arm64x" in arches)
            or (host == "arm64ec" and "x86_64" in arches)
        )
    )
    if not arches or compatible:
        return ("native" if mode == "automatic" else mode), None
    if mode != "native" and sys.platform == "win32" and host == "x86_64" and "x86" in arches:
        return ("separate" if mode == "automatic" else mode), _bridge_executable(bridge_python)
    raise AudioHostError(
        f"Cannot load {path!s} ({', '.join(sorted(arches))}) in {mode} mode on {sys.platform} {host}"
    )
