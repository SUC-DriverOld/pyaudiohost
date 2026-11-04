import multiprocessing as mp
import os
import sys
import threading
from types import SimpleNamespace
from typing import ClassVar

import pytest

import pyaudiohost._worker as workers
from pyaudiohost import AudioHostError, HostCrashedError, HostTimeoutError


def unresponsive(connection, *args):
    connection.send({"ok": True, "result": {}})
    connection.recv()
    threading.Event().wait(10)


def crashes(connection, *args):
    connection.send({"ok": True, "result": {}})
    connection.recv()
    os._exit(17)


def test_startup_failure_reaps_process():
    before = {process.pid for process in mp.active_children()}
    with pytest.raises(AudioHostError, match="Unsupported"):
        workers.Worker("invalid", "unused")
    assert {process.pid for process in mp.active_children()} == before


def test_timeout_terminates_worker_and_future_requests_fail(monkeypatch):
    monkeypatch.setattr(workers, "_entry", unresponsive)
    worker = workers.Worker("test", "unused")
    try:
        with pytest.raises(HostTimeoutError):
            worker.request("hang", timeout=0.1)
        assert worker.closed and not worker._process.is_alive()
        with pytest.raises(HostCrashedError):
            worker.request("again")
    finally:
        worker.close()


def test_crash_does_not_hang_caller(monkeypatch):
    monkeypatch.setattr(workers, "_entry", crashes)
    worker = workers.Worker("test", "unused")
    try:
        with pytest.raises(HostCrashedError):
            worker.request("crash", timeout=3)
    finally:
        worker.close()
    assert not worker._process.is_alive()


class ModalEffect:
    description: ClassVar[dict] = {"name": "simulated native window"}
    window = None

    def __init__(self):
        self.block = False

    def timing(self):
        return {"latency": 0, "tail": 0}

    def open_editor(self):
        self.window = SimpleNamespace(open=True)

    def block_gui(self):
        self.block = True

    def process(self, audio, **kwargs):
        return audio * 2

    def process_buses(self, audio, frames, **kwargs):
        return {index: data * 2 for index, data in audio.items()}

    def idle(self):
        if self.block:
            self.block = False
            threading.Event().wait(1)

    def close(self):
        pass


def modal_entry(connection, *args):
    # Installed inside the spawned child, so this does not depend on fork.
    workers._backend = lambda *unused: ModalEffect()
    workers._entry(connection, *args)


@pytest.mark.parametrize("editor_open", [False, True])
def test_audio_timing_and_editor_status_continue_during_modal_loop(monkeypatch, editor_open):
    import time

    import numpy as np

    monkeypatch.setattr(workers, "_entry", modal_entry)
    worker = workers.Worker("test", "unused")
    try:
        if editor_open:
            worker.request("open_editor")
        worker.request("block_gui")
        start = time.monotonic()
        for _ in range(8):
            assert worker.request("editor_status", timeout=0.4) is editor_open
            assert worker.request("timing", timeout=0.4)["latency"] == 0
            result = worker.request("process", np.ones((2, 64), np.float32), timeout=0.4)
            np.testing.assert_array_equal(result["audio"], 2)
            result = worker.request(
                "process_buses", {0: np.ones((2, 64), np.float32)}, 64, timeout=0.4
            )
            np.testing.assert_array_equal(result["audio"][0], 2)
        assert time.monotonic() - start < 0.8
    finally:
        worker.close()


class CocoaEffect(ModalEffect):
    def __init__(self):
        super().__init__()
        from Foundation import NSTimer

        self.ticks = 0
        self.timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.01, True, self.tick)

    def tick(self, timer):
        self.ticks += 1

    def cocoa_status(self):
        from AppKit import NSApplication

        return int(NSApplication.sharedApplication().activationPolicy()), self.ticks

    def close(self):
        self.timer.invalidate()


def cocoa_entry(connection, *args):
    workers._backend = lambda *unused: CocoaEffect()
    workers._run_worker(connection, *args)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Cocoa event loop")
def test_worker_services_cocoa_timers_without_an_editor_or_dock_icon(monkeypatch):
    import time

    monkeypatch.setattr(workers, "_entry", cocoa_entry)
    worker = workers.Worker("test", "unused")
    try:
        policy, before = worker.request("cocoa_status")
        assert policy == 1  # NSApplicationActivationPolicyAccessory
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            time.sleep(0.02)
            policy, ticks = worker.request("cocoa_status")
            if ticks > before:
                break
        assert policy == 1 and ticks > before
    finally:
        worker.close()
