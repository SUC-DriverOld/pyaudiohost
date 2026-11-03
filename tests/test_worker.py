import multiprocessing as mp
import os
import threading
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

    def block_gui(self):
        self.block = True

    def process(self, audio, **kwargs):
        return audio * 2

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


def test_audio_and_timing_continue_while_gui_is_in_modal_loop(monkeypatch):
    import time

    import numpy as np

    monkeypatch.setattr(workers, "_entry", modal_entry)
    worker = workers.Worker("test", "unused")
    try:
        worker.request("block_gui")
        start = time.monotonic()
        for _ in range(8):
            assert worker.request("timing", timeout=0.4)["latency"] == 0
            result = worker.request("process", np.ones((2, 64), np.float32), timeout=0.4)
            np.testing.assert_array_equal(result["audio"], 2)
        assert time.monotonic() - start < 0.8
    finally:
        worker.close()
