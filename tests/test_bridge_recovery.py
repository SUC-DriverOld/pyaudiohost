"""Bridge startup and recovery with a controllably blocked DSP thread."""

import os
from pathlib import Path
import subprocess
import sys
import time
import threading

import pytest

from pyaudiohost import AudioHostError, HostCrashedError, HostTimeoutError, _bridge, _shared


def test_shared_bridge_boots_from_imported_package_after_chdir(tmp_path, monkeypatch):
    (tmp_path / "pyaudiohost.py").write_text("raise ImportError('shadow module')")
    monkeypatch.chdir(tmp_path)
    process, control = _bridge.launch_bridge(None, 10)
    try:
        control.send((0, 0, "stop", None))
        assert process.wait(timeout=10) == 0
    finally:
        control.close()
        if process.poll() is None:
            process.kill()
            process.wait()


class NotificationBackend:
    window = None

    def __init__(self, *_):
        import win32api
        import win32con
        import win32gui

        self.delivered = threading.Event()

        def dispatch(hwnd, msg, wparam, lparam):
            if msg == win32con.WM_APP + 19:
                self.delivered.set()
                return 0
            return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

        cls = win32gui.WNDCLASS()
        self.module = cls.hInstance = win32api.GetModuleHandle(None)
        cls.lpszClassName = f"PyAudioHostNotification{id(self):x}"
        cls.lpfnWndProc = dispatch
        self.atom = win32gui.RegisterClass(cls)
        self.handle = win32gui.CreateWindowEx(
            0, cls.lpszClassName, "", 0, 0, 0, 0, 0, -3, 0, self.module, None
        )
        self.description = {"hwnd": self.handle}

    def timing(self):
        return {}

    def process(self):
        return self.delivered.wait(2)

    def idle(self):
        pass

    def close(self):
        import win32gui

        win32gui.DestroyWindow(self.handle)
        win32gui.UnregisterClass(self.atom, self.module)


class BlockingInstance:
    def __init__(self, _format, path, _plugin_id):
        self.gate = Path(path)
        self.initial = {}

    def invoke(self, operation, args, kwargs):
        if operation == "process":
            self.gate.with_suffix(".entered").touch()
            while not self.gate.exists():
                time.sleep(0.005)
        return None

    def service(self):
        pass

    def close(self):
        if self.gate.name == "crash-on-close":
            os._exit(17)
        if self.gate.name == "blocked-close":
            self.gate.with_suffix(".closing").touch()
            while not self.gate.exists():
                time.sleep(0.005)
        self.gate.with_suffix(".closed").touch()
        if self.gate.name == "bad-close":
            raise RuntimeError("backend close failed")


@pytest.fixture
def shared_child(monkeypatch):
    # The child uses the production protocol and session queues with a mock DSP.
    popen = subprocess.Popen

    def start_child(command, **kwargs):
        script = Path(__file__).resolve()
        bootstrap = (
            "import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "import runpy; runpy.run_path(sys.argv.pop(1), run_name='__main__')"
        )
        return popen(
            [sys.executable, "-c", bootstrap, str(script.parents[1]), str(script), command[-1]],
            **kwargs,
        )

    monkeypatch.setattr(_bridge.subprocess, "Popen", start_child)


@pytest.mark.skipif(sys.platform != "win32", reason="Requires a Win32 message queue")
@pytest.mark.parametrize("mode", ["native", "separate"])
def test_hidden_window_receives_messages_without_editor(monkeypatch, shared_child, mode):
    import win32con
    import win32gui
    from pyaudiohost import _native

    if mode == "native":
        monkeypatch.setattr(_native, "_backend", NotificationBackend)
        worker = _native.NativeWorker("test", "hidden", timeout=5)
    else:
        monkeypatch.setenv("PYAUDIOHOST_TEST_HIDDEN_WINDOW", "1")
        worker = _shared.SharedWorker("test", "hidden", timeout=5)
    try:
        win32gui.PostMessage(worker.initial["hwnd"], win32con.WM_APP + 19, 0, 0)
        assert worker.request("process")["audio"]
    finally:
        worker.close()


@pytest.mark.parametrize(
    ("recovers", "close_fails"),
    [(True, False), (True, True), (False, False)],
    ids=["resumes", "close-fails", "stays-blocked"],
)
def test_shared_timeout_confirms_instance_close(
    tmp_path, monkeypatch, shared_child, recovers, close_fails
):
    gate = tmp_path / ("bad-close" if close_fails else "dsp")
    stalled = _shared.SharedWorker("test", str(gate), timeout=10)
    try:
        sibling = _shared.SharedWorker("test", str(tmp_path / "other"), timeout=10)
        try:
            assert sibling._process.pid == stalled._process.pid
            call = stalled._bridge.call

            def on_call(ident, action, payload, timeout):
                if ident == stalled._ident and action == "close" and recovers:
                    gate.touch()
                return call(ident, action, payload, timeout)

            monkeypatch.setattr(stalled._bridge, "call", on_call)
            with pytest.raises(HostTimeoutError):
                stalled.request("process", timeout=0.25)
            assert gate.with_suffix(".entered").is_file()
            if recovers:
                assert gate.with_suffix(".closed").is_file()
                sibling.request("timing")
                assert not sibling.closed
            else:
                assert stalled._process.poll() is not None
                with pytest.raises(HostCrashedError):
                    sibling.request("timing")
        finally:
            gate.touch()
            sibling.close()
    finally:
        stalled.close()


def test_shared_crash_during_close_reports_group_failure(tmp_path, shared_child):
    worker = _shared.SharedWorker("test", str(tmp_path / "crash-on-close"), timeout=10)
    try:
        sibling = _shared.SharedWorker("test", str(tmp_path / "other"), timeout=10)
        try:
            with pytest.raises(HostCrashedError):
                worker.close()
            assert sibling.closed
        finally:
            sibling.close()
    finally:
        worker.close()


def test_shared_close_error_preserves_sibling(tmp_path, shared_child):
    gate = tmp_path / "bad-close"
    failing = _shared.SharedWorker("test", str(gate), timeout=10)
    try:
        sibling = _shared.SharedWorker("test", str(tmp_path / "other"), timeout=10)
        try:
            assert failing._process.pid == sibling._process.pid
            with pytest.raises(AudioHostError, match="backend close failed"):
                failing.close()
            assert gate.with_suffix(".closed").is_file()
            assert failing.closed
            failing.close()
            sibling.request("timing")
        finally:
            sibling.close()
    finally:
        failing.close()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_shared_open_reports_audio_init_failure(tmp_path, monkeypatch, shared_child, cleanup_fails):
    monkeypatch.setenv("PYAUDIOHOST_TEST_AUDIO_INIT", "1")
    gate = tmp_path / ("bad-close" if cleanup_fails else "bad-init")
    sibling = _shared.SharedWorker("test", str(tmp_path / "other"), timeout=10)
    try:
        with pytest.raises(AudioHostError, match="audio initialization failed") as error:
            _shared.SharedWorker("test", str(gate), timeout=10)
        if cleanup_fails:
            assert "backend close failed" in str(error.value)
        assert gate.with_suffix(".closed").is_file()
        sibling.request("timing")
    finally:
        sibling.close()


def test_shared_explicit_close_timeout_aborts_group(tmp_path, shared_child):
    gate = tmp_path / "blocked-close"
    blocked = _shared.SharedWorker("test", str(gate), timeout=10)
    try:
        sibling = _shared.SharedWorker("test", str(tmp_path / "other"), timeout=10)
        try:
            blocked.timeout = 0.5
            with pytest.raises(HostTimeoutError, match="could not confirm instance shutdown"):
                blocked.close()
            assert gate.with_suffix(".closing").is_file()
            assert blocked._process.poll() is not None
            with pytest.raises(HostCrashedError):
                sibling.request("timing")
        finally:
            gate.touch()
            sibling.close()
    finally:
        blocked.close()


if __name__ == "__main__":
    from pyaudiohost import _native, _worker

    if os.environ.get("PYAUDIOHOST_TEST_HIDDEN_WINDOW"):
        _native._backend = NotificationBackend
    else:
        _native.Instance = BlockingInstance
    from itertools import count

    audio_starts = count()

    def init_platform(audio=False):
        if audio and os.environ.get("PYAUDIOHOST_TEST_AUDIO_INIT") and next(audio_starts) == 1:
            raise RuntimeError("audio initialization failed")

    _worker._platform_init = init_platform
    _bridge._main()
