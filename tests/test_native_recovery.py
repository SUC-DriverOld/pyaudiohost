import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from pyaudiohost import _native
from pyaudiohost.errors import AudioHostError, HostTimeoutError


class Backend:
    description: ClassVar[dict] = {}
    window = None

    def __init__(self, _format, _path, _plugin_id):
        pass

    def timing(self):
        return {}

    def idle(self):
        pass

    def close(self):
        pass

    def ping(self):
        return threading.get_ident()


@pytest.fixture
def blocked_worker(monkeypatch):
    if _native._MAC:
        pytest.skip("The Cocoa owner runs on the test main thread")
    entered = threading.Event()
    release = threading.Event()
    marked = threading.Event()

    class BlockingBackend(Backend):
        def hold(self):
            entered.set()
            if not release.wait(10):
                raise AssertionError("Native call was never released")
            return "released"

        def mark(self):
            marked.set()

        def process(self):
            marked.set()

    monkeypatch.setattr(_native, "_backend", BlockingBackend)
    worker = _native.NativeWorker("test", "recovery", timeout=5)
    try:
        yield worker, entered, release, marked
    finally:
        release.set()
        worker.close()


def test_queued_timeout_preserves_sibling(blocked_worker):
    worker, entered, release, marked = blocked_worker
    sibling = _native.NativeWorker("test", "sibling", timeout=5)
    try:
        with ThreadPoolExecutor(max_workers=1) as caller:
            holding = caller.submit(worker.request, "hold")
            try:
                assert entered.wait(3)
                with pytest.raises(HostTimeoutError):
                    sibling.request("mark", timeout=0.05)
                assert not sibling.closed
            finally:
                release.set()
            assert holding.result(timeout=3) == "released"
        sibling.request("ping")
        assert not marked.is_set()
    finally:
        sibling.close()


def test_running_timeout_closes_worker(blocked_worker):
    worker, entered, release, _ = blocked_worker
    with ThreadPoolExecutor(max_workers=1) as caller:
        holding = caller.submit(worker.request, "hold", timeout=0.75)
        try:
            assert entered.wait(3)
            with pytest.raises(HostTimeoutError):
                holding.result(timeout=3)
            assert worker.closed
        finally:
            release.set()


def test_dsp_timeout_waiting_for_instance_lock_leaves_worker_usable(blocked_worker):
    worker, entered, release, processed = blocked_worker
    with ThreadPoolExecutor(max_workers=1) as caller:
        holding = caller.submit(worker.request, "hold")
        try:
            assert entered.wait(3)
            with pytest.raises(HostTimeoutError):
                worker.request("process", timeout=0.1)
        finally:
            release.set()
        assert holding.result(timeout=3) == "released"
    assert not worker.closed
    worker.request("timing")  # Drain the audio queue before checking for a late DSP call.
    assert not processed.is_set()


def test_owner_request_can_expire_while_audio_holds_lock(monkeypatch):
    entered, release, marked = threading.Event(), threading.Event(), threading.Event()

    class Effect(Backend):
        def process(self):
            entered.set()
            assert release.wait(5)

        def mark(self):
            marked.set()

        def call_on_owner(self):
            target.request("mark", timeout=0.1)

    monkeypatch.setattr(_native, "_backend", Effect)
    target = _native.NativeWorker("test", "target", timeout=5)
    try:
        owner = _native.NativeWorker("test", "owner", timeout=5)
        try:
            with ThreadPoolExecutor(max_workers=1) as caller:
                processing = caller.submit(target.request, "process")
                try:
                    assert entered.wait(3)
                    with pytest.raises(HostTimeoutError, match="mark"):
                        owner.request("call_on_owner")
                    assert not processing.done()
                finally:
                    release.set()
                processing.result(timeout=3)
            target.request("ping")
            owner.request("ping")
            assert not marked.is_set()
        finally:
            owner.close()
    finally:
        target.close()


@pytest.fixture
def advance_clock(monkeypatch):
    # Keep normal thread scheduling and advance only this module's deadline clock.
    offset = 0.0

    def advance(seconds):
        nonlocal offset
        offset += seconds

    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + offset, sleep=time.sleep)
    monkeypatch.setattr(_native, "time", clock)
    return advance


@pytest.mark.parametrize("backend_fails", [False, True])
def test_local_request_that_completes_late_reports_timeout(
    monkeypatch, advance_clock, backend_fails
):
    class Effect(Backend):
        def late(self):
            advance_clock(2)
            if backend_fails:
                raise ValueError("backend failure")
            return "done"

        def run_on_owner(self):
            return worker.request("late", timeout=1)

    monkeypatch.setattr(_native, "_backend", Effect)
    worker = _native.NativeWorker("test", "owner", timeout=10)
    try:
        with pytest.raises(HostTimeoutError, match="late") as error:
            worker.request("run_on_owner")
        if backend_fails:
            assert isinstance(error.value.__cause__, ValueError)
        assert worker.closed
    finally:
        worker.close()


@pytest.mark.parametrize("backend_fails", [False, True])
def test_inline_startup_includes_time_spent_loading(monkeypatch, advance_clock, backend_fails):
    disposed = Future()

    class Effect(Backend):
        def __init__(self, _format, path, _plugin_id):
            self.path = path

        def timing(self):
            if self.path == "slow":
                advance_clock(2)
                if backend_fails:
                    raise ValueError("startup failure")
            return {}

        def load_on_owner(self):
            nested = _native.NativeWorker("test", "slow", timeout=1)
            nested.close()

        def close(self):
            if self.path == "slow":
                disposed.set_result(True)

    monkeypatch.setattr(_native, "_backend", Effect)
    worker = _native.NativeWorker("test", "owner", timeout=10)
    try:
        with pytest.raises(HostTimeoutError, match="load") as error:
            worker.request("load_on_owner")
        if backend_fails:
            assert isinstance(error.value.__cause__, ValueError)
        assert not worker.closed
        worker.request("ping")
    finally:
        worker.close()
    # On Cocoa, teardown queued by the audio thread must run on the main loop.
    assert worker._wait(disposed, time.monotonic() + 3, "dispose")


def test_inherited_workers_fail_before_handle_state_is_touched(monkeypatch):
    monkeypatch.setattr(_native, "_native_pid", os.getpid() + 1, raising=False)
    inherited = object.__new__(_native.NativeWorker)
    assert inherited.closed
    inherited._begin_close()
    with pytest.raises(AudioHostError, match="spawn.*exec"):
        inherited.request("ping")
    with pytest.raises(AudioHostError, match="spawn.*exec"):
        inherited.close()
    with pytest.raises(AudioHostError, match="spawn.*exec"):
        _native.NativeWorker("test", "forked", timeout=0.1)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Requires Linux fork")
def test_fork_with_active_native_worker(monkeypatch):
    monkeypatch.setattr(_native, "_backend", Backend)
    worker = _native.NativeWorker("test", "parent", timeout=3)
    try:
        with worker._state:
            pid = os.fork()
            if pid == 0:
                signal.alarm(6)
                try:
                    assert worker.closed
                    worker._begin_close()
                    with pytest.raises(AudioHostError, match="spawn.*exec"):
                        worker.request("ping")
                    with pytest.raises(AudioHostError, match="spawn.*exec"):
                        _native.NativeWorker("test", "child", timeout=1)
                except BaseException:  # noqa: BLE001 -- relay failures from the worker thread.
                    import traceback

                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
            _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert worker.request("ping")
    finally:
        worker.close()


_EXIT_SCRIPT = """
import sys, time
from pyaudiohost import Plugin, _native

class Backend:
    description = {"id": "vst2:01", "name": "Effect", "path": "x", "format": "vst2"}
    window = None
    def timing(self): return {}
    def idle(self): pass
    def close(self):
        time.sleep(0.2)
        open(sys.argv[1], "w").close()

_native._backend = lambda *args: Backend()
plugin = Plugin.__new__(Plugin)
Plugin.__init__.__globals__["resolve_mode"] = lambda *args: ("native", None)
Plugin.__init__(plugin, "effect.vst3")
"""


@pytest.mark.skipif(_native._MAC, reason="The Cocoa owner requires a running main loop")
def test_unclosed_native_plugin_is_closed_at_exit(tmp_path):
    marker = tmp_path / "closed"
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "-c", _EXIT_SCRIPT, str(marker)], check=True, timeout=20, cwd=root
    )
    assert marker.exists()
