"""Verify native audio COM ownership before any implicit pywin32 initialization."""

import ctypes
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest


def check_apartments(caller):
    sys.coinit_flags = 0  # Some MTA applications configure pywin32 before its first import.
    from pyaudiohost import _native, _worker

    assert "pythoncom" not in sys.modules
    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.restype = ctypes.HRESULT
    ole32.CoGetApartmentType.restype = ctypes.HRESULT
    ole32.CoUninitialize.restype = None
    ole32.OleInitialize.argtypes = (ctypes.c_void_p,)
    ole32.OleInitialize.restype = ctypes.HRESULT
    ole32.OleUninitialize.restype = None
    if caller != "unset":
        ole32.CoInitializeEx(None, {"sta": 2, "mta": 0}[caller])

    def apartment():
        kind, qualifier = ctypes.c_int(), ctypes.c_int()
        ole32.CoGetApartmentType(ctypes.byref(kind), ctypes.byref(qualifier))
        return kind.value, qualifier.value

    class Probe:
        description: ClassVar[dict] = {}
        window = None

        def timing(self):
            return {}

        def process(self):
            return apartment()

        def open_editor(self):
            # OleInitialize could itself create an STA; probe the host setup first.
            ui_apartment = apartment()
            ole32.OleInitialize(None)
            try:
                return ui_apartment
            finally:
                ole32.OleUninitialize()

        def idle(self):
            pass

        def close(self):
            pass

    _native._backend = lambda *args: Probe()
    try:
        for _ in range(2):
            worker = _native.NativeWorker("test", "unused", timeout=5)
            try:
                assert worker.request("process")["audio"] == (1, 0)  # explicit MTA
                assert worker.request("open_editor")[0] in (0, 3)  # STA or MAINSTA
                if caller != "unset":
                    assert apartment()[0] in ({"sta": (0, 3), "mta": (1,)}[caller])
            finally:
                worker.close()
        if caller == "sta":
            token = _worker._platform_init()
            token.CoUninitialize()
            assert apartment()[0] in (0, 3)
        elif caller == "mta":
            with pytest.raises(OSError) as error:
                _worker._platform_init()
            assert error.value.winerror & 0xFFFFFFFF == 0x80010106  # RPC_E_CHANGED_MODE
            assert apartment() == (1, 0)
    finally:
        if caller != "unset":
            ole32.CoUninitialize()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows COM")
@pytest.mark.parametrize("caller", ["unset", "sta", "mta"])
def test_native_threads_own_their_com_apartments(caller):
    # A separate interpreter prevents pytest plugins from pre-importing pythoncom.
    script = Path(__file__).resolve()
    subprocess.run([sys.executable, str(script), caller], check=True, timeout=20)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    check_apartments(sys.argv[1])
