"""In-process plugin execution and thread-affine backend dispatch."""

import os
import queue
import sys
import threading
import time
from concurrent.futures import CancelledError, Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import ExitStack

from ._worker import _backend, _platform_init
from .errors import AudioHostError, HostCrashedError, HostTimeoutError

AUDIO_OPERATIONS = frozenset(("process", "process_buses", "timing", "editor_status", "editor_hwnd"))
_MAC = sys.platform == "darwin"
_PERIOD = 0.01
_native_pid = None


def _inherited_native_state():
    return _native_pid is not None and _native_pid != os.getpid()


def _check_native_process():
    if _inherited_native_state():
        raise AudioHostError(
            "Native hosting was initialized before fork. Use the multiprocessing "
            "'spawn' start method or exec a fresh process."
        )


def finalize_worker(worker):
    """Close an unreferenced handle and wait for teardown, including at interpreter exit."""
    if not _inherited_native_state():
        worker.close()


def _error(exc):
    return (
        exc if isinstance(exc, AudioHostError) else AudioHostError(f"{type(exc).__name__}: {exc}")
    )


def _timeout_error(operation, cause=None):
    error = HostTimeoutError(f"Timed out waiting for native plugin operation {operation!r}")
    error.__cause__ = cause
    return error


def pump_windows_messages():
    if sys.platform == "win32":
        # Plug-ins can own hidden windows on the lifecycle thread without an open editor.
        import win32gui

        win32gui.PumpWaitingMessages()


class Instance:
    """One backend. The owner calls service and close on the UI thread."""

    def __init__(self, format, path, plugin_id=None):
        self.processing_lock = threading.RLock()
        self._plugin = _backend(format, path, plugin_id)
        try:
            self.initial = self._plugin.description
            self._timing = dict(self._plugin.timing())
            self._next_timing = time.monotonic() + 0.05
        except BaseException:
            self._plugin.close()
            raise

    def invoke(self, operation, args, kwargs):
        with self.processing_lock:
            return self.invoke_locked(operation, args, kwargs)

    def invoke_locked(self, operation, args, kwargs):
        """Dispatch with processing_lock held by the calling thread."""
        plugin = self._plugin
        if operation == "editor_status":
            return bool(plugin.window and plugin.window.open)
        if operation == "editor_hwnd":
            window = plugin.window
            return int(window.handle or 0) if window and window.open else 0
        if operation == "timing":
            return dict(self._timing)
        result = getattr(plugin, operation)(*args, **kwargs)
        if operation in ("process", "process_buses"):
            return {"audio": result, "timing": dict(self._timing)}
        if operation == "prepare" and hasattr(plugin, "audio_buses"):
            result = {**result, "buses": plugin.audio_buses()}
        if operation in ("prepare", "reset", "load_state", "save_state", "set_parameter"):
            self._timing = dict(plugin.timing())
        return result

    def service(self):
        plugin = self._plugin
        if self.processing_lock.acquire(blocking=False):
            try:
                callback = getattr(plugin, "service_main", None)
                if callback is not None:
                    callback()
                if time.monotonic() >= self._next_timing:
                    self._timing = dict(plugin.timing())
                    self._next_timing = time.monotonic() + 0.05
            finally:
                self.processing_lock.release()
        plugin.idle()
        if _MAC and plugin.window is None:
            from .backends._window_cocoa import pump_events

            pump_events()

    def close(self):
        with self.processing_lock:
            self._plugin.close()


class _NativeUiDispatcher:
    """Own the native UI thread while one or more workers need it."""

    def __init__(self):
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._pending = []
        self._thread = None

    def register(self, worker):
        with self._lock:
            on_owner = threading.current_thread() is self._thread
            if self._thread is None:
                thread = threading.Thread(
                    target=self._run, name="pyaudiohost native UI", daemon=True
                )
                thread.start()
                self._thread = thread
            self._pending.append((worker, on_owner))
            self._wake.set()

        # A native callback can construct a worker and wait for its startup.
        if on_owner:
            worker._start_ui()

    def wake(self):
        self._wake.set()

    def _run(self):
        active = []
        while True:
            with self._lock:
                self._wake.clear()
                pending, self._pending = self._pending, []
                if not active and not pending:
                    self._thread = None
                    return

            deadline = time.monotonic() + _PERIOD
            for worker, started_inline in pending:
                if not started_inline:
                    worker._start_ui()
                active.append(worker)
            pump_windows_messages()
            for worker in active:
                if not worker._finished.done():
                    worker._turn()
            active = [worker for worker in active if not worker._finished.done()]
            if active and all(worker._ui_queue.empty() for worker in active):
                self._wake.wait(max(0.0, deadline - time.monotonic()))


_NATIVE_UI = _NativeUiDispatcher()


class NativeWorker:
    """Run one plugin in this process, using separate UI and audio threads."""

    def __init__(self, format, path, plugin_id=None, *, timeout=30.0):
        global _native_pid
        self._startup_deadline = time.monotonic() + timeout
        _check_native_process()
        _native_pid = os.getpid()
        self.timeout = timeout
        self._spec = (format, path, plugin_id)
        self._state = threading.Lock()
        self._stopping = threading.Event()
        self._audio_done = threading.Event()
        self._audio_queue = queue.Queue()
        self._ui_queue = queue.Queue()
        self._ready = Future()
        self._audio_ready = Future()
        self._finished = Future()
        self._failure = None
        self._instance = None
        self._ui_com = None
        self._ui_ident = None
        self._ui_depth = 0
        self._disposing = False
        self._timer = None
        self._main_queue = None
        if _MAC:
            from Foundation import NSOperationQueue, NSThread

            self._main_queue = NSOperationQueue.mainQueue()
        self._audio = threading.Thread(
            target=self._audio_loop, name="pyaudiohost native audio", daemon=True
        )
        self._audio.start()
        try:
            if _MAC:
                if NSThread.isMainThread():
                    self._start_ui()
                else:
                    self._main_queue.addOperationWithBlock_(self._start_ui)
            else:
                _NATIVE_UI.register(self)
            self.initial = self._wait(self._ready, self._startup_deadline, "load")
            self._wait(self._audio_ready, self._startup_deadline, "initialize audio")
        except BaseException:
            self._begin_close()
            raise

    @property
    def closed(self):
        return _inherited_native_state() or self._stopping.is_set()

    def _unavailable(self):
        return (
            HostCrashedError(f"Native plugin host closed after {self._failure}")
            if self._failure
            else HostCrashedError("Native plugin host is closed")
        )

    def _begin_close(self, error=None):
        if _inherited_native_state():
            return
        with self._state:
            if error is not None and self._failure is None:
                self._failure = _error(error)
            if not self.closed:
                self._stopping.set()
                self._audio_queue.put(None)
                self._post_ui(None)

    def _fail_startup(self, ready, operation, exc):
        error = _error(exc)
        # An owner-thread load has no other waiter to report its deadline.
        if time.monotonic() >= self._startup_deadline and not isinstance(exc, HostTimeoutError):
            error = _timeout_error(operation, exc)
        self._begin_close(error)
        ready.set_exception(error)

    def _start_ui(self):
        if _inherited_native_state():
            return
        self._ui_ident = threading.get_ident()
        self._ui_depth += 1
        try:
            # A caller that timed out has already closed this worker.
            if self.closed:
                raise self._failure or self._unavailable()
            if _MAC:
                from .backends._window_cocoa import application

                application(in_process=True)
            self._ui_com = _platform_init()
            self._instance = Instance(*self._spec)
            if _MAC:
                from Foundation import NSRunLoop, NSRunLoopCommonModes, NSTimer

                self._timer = NSTimer.timerWithTimeInterval_repeats_block_(
                    _PERIOD, True, lambda timer: self._turn()
                )
                NSRunLoop.mainRunLoop().addTimer_forMode_(self._timer, NSRunLoopCommonModes)
            if time.monotonic() >= self._startup_deadline:
                raise _timeout_error("load")
            self._ready.set_result(self._instance.initial)
        except BaseException as exc:  # noqa: BLE001 -- report UI-thread startup failures to the caller.
            self._fail_startup(self._ready, "load", exc)
        finally:
            self._ui_depth -= 1
        if _MAC and self.closed:
            self._turn()

    def _audio_loop(self):
        com = None
        try:
            com = _platform_init(audio=True)
            self._audio_ready.set_result(None)
            while True:
                call = self._audio_queue.get()
                if call is None:
                    break
                self._execute(call)
        except BaseException as exc:  # noqa: BLE001 -- report audio-thread failures to the caller.
            if self._audio_ready.done():
                self._begin_close(exc)
            else:
                self._fail_startup(self._audio_ready, "initialize audio", exc)
        finally:
            try:
                if com is not None:
                    com.CoUninitialize()
            finally:
                self._reject_pending(self._audio_queue)
                self._audio_done.set()
                self._post_ui(None)
                if self._main_queue is not None:
                    self._main_queue.addOperationWithBlock_(self._turn)

    def _execute(self, call):
        future, operation, args, kwargs, deadline = call
        if future.cancelled():
            return
        instance = self._instance
        remaining = max(0.0, deadline - time.monotonic())
        if not instance.processing_lock.acquire(timeout=remaining):
            future.cancel()
            return
        error = None
        try:
            # The caller can cancel until this thread is ready to enter the backend.
            if time.monotonic() >= deadline:
                future.cancel()
                return
            if not future.set_running_or_notify_cancel():
                return
            try:
                if self.closed:
                    raise self._unavailable()
                value = instance.invoke_locked(operation, args, kwargs)
            except BaseException as exc:  # noqa: BLE001 -- return backend errors through the request future.
                error = exc
            if time.monotonic() >= deadline:
                self._begin_close()
                error = _timeout_error(operation, error)
        finally:
            instance.processing_lock.release()
        if error is None:
            future.set_result(value)
        else:
            future.set_exception(_error(error))

    def _reject_pending(self, commands):
        while True:
            try:
                call = commands.get_nowait()
            except queue.Empty:
                return
            if call is not None and call[0].set_running_or_notify_cancel():
                call[0].set_exception(self._unavailable())

    def _post_ui(self, item):
        self._ui_queue.put(item)
        if not _MAC:
            _NATIVE_UI.wake()

    def _turn(self, first=None):
        if _inherited_native_state() or self._ui_depth or self._disposing:
            return
        self._ui_depth += 1
        try:
            call = first
            for _ in range(32):
                if call is None:
                    try:
                        call = self._ui_queue.get_nowait()
                    except queue.Empty:
                        break
                if call is not None:
                    self._execute(call)
                call = None
            if self._instance is not None and not self.closed:
                self._instance.service()
        except BaseException as exc:  # noqa: BLE001 -- a UI turn failure closes this instance only.
            self._begin_close(exc)
        finally:
            self._ui_depth -= 1
        if self.closed and self._audio_done.is_set():
            self._dispose()

    def _dispose(self):
        self._disposing = True
        self._reject_pending(self._ui_queue)
        try:
            with ExitStack() as cleanup:
                if self._ui_com is not None:
                    cleanup.callback(self._ui_com.CoUninitialize)
                    self._ui_com = None
                if self._instance is not None:
                    cleanup.callback(self._instance.close)
                    self._instance = None
                if self._timer is not None:
                    cleanup.callback(self._timer.invalidate)
                    self._timer = None
        except BaseException as exc:  # noqa: BLE001 -- report disposal failures to close().
            self._finished.set_exception(_error(exc))
        else:
            self._finished.set_result(None)

    def _wait(self, future, deadline, operation):
        if _MAC:
            from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop, NSThread

            if NSThread.isMainThread():
                loop = NSRunLoop.mainRunLoop()
                while not future.done():
                    delay = min(_PERIOD, deadline - time.monotonic())
                    if delay <= 0:
                        break
                    until = NSDate.dateWithTimeIntervalSinceNow_(delay)
                    if not loop.runMode_beforeDate_(NSDefaultRunLoopMode, until):
                        time.sleep(delay)
        try:
            return future.result(max(0, deadline - time.monotonic()))
        except FutureTimeout:
            if future.done():
                return future.result()
            raise _timeout_error(operation) from None

    def request(self, operation, *args, timeout=None, **kwargs):
        _check_native_process()
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        audio = operation in AUDIO_OPERATIONS
        local = (
            threading.current_thread() is self._audio
            if audio
            else threading.get_ident() == self._ui_ident
        )
        future = Future()
        call = future, operation, args, kwargs, deadline
        with self._state:
            if self.closed:
                raise self._unavailable()
            if not local:
                if audio:
                    self._audio_queue.put(call)
                else:
                    self._post_ui(call)
        if local:
            self._ui_depth += int(not audio)
            try:
                self._execute(call)
            finally:
                self._ui_depth -= int(not audio)
        try:
            return self._wait(future, deadline, operation)
        except CancelledError:
            raise _timeout_error(operation) from None
        except HostTimeoutError:
            if not future.cancel() and future.running():
                self._begin_close()
            raise

    def close(self):
        _check_native_process()
        self._begin_close()
        if self._finished.done():
            return self._finished.result()
        if threading.current_thread() is self._audio:
            return
        if threading.get_ident() == self._ui_ident:
            if self._ui_depth or self._disposing or not _MAC:
                return
            self._turn()
        self._wait(self._finished, time.monotonic() + self.timeout, "close")
