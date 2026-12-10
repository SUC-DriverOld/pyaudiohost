"""Shared bridge control descriptors are owned by their creating process."""

import os
import signal
import threading
import traceback

import pytest

from pyaudiohost import HostCrashedError, _shared


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_fork_child_releases_control_and_ignores_parent_locks():
    bridge = _shared._Bridge(None, None, 15)
    worker = _shared.SharedWorker.__new__(_shared.SharedWorker)
    worker._bridge = bridge
    worker._lock = threading.Lock()
    try:
        with worker._lock, _shared._pool_lock:
            pid = os.fork()
            if pid == 0:
                try:
                    signal.alarm(8)
                    assert bridge.connection.closed
                    assert not _shared._pool
                    assert _shared._pool_lock.acquire(blocking=False)
                    _shared._pool_lock.release()
                    worker.close()
                    with pytest.raises(HostCrashedError):
                        worker.request("timing")
                except BaseException:
                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert bridge.running
    finally:
        bridge.shutdown(10)
    assert bridge.process.returncode == 0
