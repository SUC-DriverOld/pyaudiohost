import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from typing import ClassVar

import pytest

from pyaudiohost import _native


@pytest.mark.skipif(sys.platform == "darwin", reason="Cocoa uses the application main thread")
def test_native_workers_share_ui_through_concurrent_and_reentrant_loads(monkeypatch):
    closed_on = {}

    class Backend:
        description: ClassVar[dict] = {}
        window = None

        def __init__(self, _format, path, _plugin_id):
            self.path = path
            self.owner = threading.current_thread()

        def timing(self):
            return {}

        def idle(self):
            pass

        def check_ui(self):
            assert threading.current_thread() is self.owner
            return self.owner

        def load_nested(self):
            return _native.NativeWorker("test", "nested", timeout=5)

        def close(self):
            closed_on[self.path] = self.check_ui()

    monkeypatch.setattr(_native, "_backend", Backend)
    with ExitStack() as cleanup:
        with ThreadPoolExecutor(max_workers=2) as pool:
            barrier = threading.Barrier(2)

            def open_worker(name):
                barrier.wait(timeout=5)
                return _native.NativeWorker("test", name, timeout=5)

            workers = [pool.submit(open_worker, name) for name in ("first", "second")]
            first, second = [job.result(timeout=10) for job in workers]
        cleanup.callback(first.close)
        cleanup.callback(second.close)
        owner = first.request("check_ui")
        assert owner is second.request("check_ui")
        nested = first.request("load_nested")
        cleanup.callback(nested.close)
        first.close()
        assert closed_on["first"] is owner
        assert nested.request("check_ui") is second.request("check_ui") is owner
    owner.join(timeout=5)
    assert not owner.is_alive()
    assert all(thread is owner for thread in closed_on.values())
