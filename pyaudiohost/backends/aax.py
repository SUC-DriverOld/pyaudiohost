"""Reserved AAX module/version probe. No audio or editor hosting is claimed."""

import ctypes as C
import sys

from ..errors import UnsupportedFormatError
from ._common import bundle_binary

EXPORTS = (
    "ACFRegisterPlugin",
    "ACFRegisterComponent",
    "ACFGetClassFactory",
    "ACFCanUnloadNow",
    "ACFStartup",
    "ACFShutdown",
    "ACFGetSDKVersion",
)


def probe(path):
    if sys.platform not in ("win32", "darwin"):
        raise UnsupportedFormatError("AAX probing is available only on Windows and macOS")
    binary = bundle_binary(path, "aax")
    library = (C.WinDLL if sys.platform == "win32" else C.CDLL)(str(binary))
    found = [name for name in EXPORTS if hasattr(library, name)]
    version = C.c_uint64()
    result = None
    if "ACFGetSDKVersion" in found:
        function = library.ACFGetSDKVersion
        function.argtypes = [C.POINTER(C.c_uint64)]
        function.restype = C.c_int32
        result = function(C.byref(version))
    valid = result is not None and result >= 0 and bool(version.value)
    return {
        "binary_path": str(binary),
        "module_loaded": True,
        "found_exports": found,
        "missing_exports": [name for name in EXPORTS if name not in found],
        "sdk_version": f"0x{version.value:016X}" if valid else None,
        "sdk_version_result": f"0x{result & 0xFFFFFFFF:08X}" if result is not None else None,
        "sdk_version_valid": valid,
        "audio_processing_available": False,
    }
