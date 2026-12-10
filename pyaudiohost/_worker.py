"""Isolated plugins: lifecycle/UI on the main thread, audio on a dedicated thread."""

from __future__ import annotations

import multiprocessing as mp
import os
import queue
import sys
import threading
import time
import weakref

from .errors import AudioHostError, HostCrashedError, HostTimeoutError


if sys.platform == "win32":
    import ctypes

    _ole32 = ctypes.WinDLL("ole32")
    _ole32.CoInitializeEx.restype = ctypes.HRESULT
    _ole32.CoInitializeEx.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
    _ole32.CoUninitialize.argtypes = ()
    _ole32.CoUninitialize.restype = None


_wayland_socket_only = False


def _prepare_bridge_environment():
    # WAYLAND_SOCKET names an already-connected FD in the parent process.
    global _wayland_socket_only
    if sys.platform.startswith("linux") and os.environ.pop("WAYLAND_SOCKET", None) is not None:
        _wayland_socket_only = not os.environ.get("WAYLAND_DISPLAY")


def _platform_init(audio=False):
    if sys.platform == "win32":
        # Establish the required apartment before pythoncom can use sys.coinit_flags.
        apartment = 0 if audio else 2  # COINIT_MULTITHREADED / COINIT_APARTMENTTHREADED
        _ole32.CoInitializeEx(None, apartment)
        return _ole32
    if sys.platform == "darwin" and not audio:
        from .backends._window_cocoa import application

        application()
    return None


def _backend(format, path, plugin_id):
    if format == "vst2":
        from .backends.vst2 import VST2Backend

        return VST2Backend(path, plugin_id)
    if format == "vst3":
        from .backends.vst3 import VST3Backend

        return VST3Backend(path, plugin_id)
    if format == "au":
        from .backends.au import AUBackend

        return AUBackend(path, plugin_id)
    raise AudioHostError(f"Unsupported processing format: {format}")


def _scan(format, path):
    if format == "aax":
        from .backends.aax import probe

        return probe(path)
    if format == "vst3":
        from .backends.vst3 import Module

        module = Module(path)
        try:
            return module.scan()
        finally:
            module.close()
    if format == "au":
        from .backends.au import scan

        return scan(path)
    instance = _backend(format, path, None)
    try:
        return instance.scan()
    finally:
        instance.close()


def _entry(connection, format, path, plugin_id, inspection):
    _prepare_bridge_environment()
    _run_worker(connection, format, path, plugin_id, inspection)
    if sys.platform == "win32":
        import win32api

        # SDK teardown and pipe closure have completed. Avoid a second round of
        # DLL/global destructors after Python services have started shutting down.
        # Ozone's GUI runtime otherwise aborts in ZeroMQ/Winsock during DLL detach.
        win32api.TerminateProcess(win32api.GetCurrentProcess(), 0)


def _run_worker(connection, format, path, plugin_id, inspection):
    instance = None
    ole = None
    audio_thread = None
    stopped = threading.Event()
    processing = threading.RLock()
    jobs = queue.Queue()
    sending = threading.Lock()
    timing = {"latency": 0, "tail": 0}

    def send(message):
        with sending:
            connection.send(message)

    def invoke(operation, args, kwargs):
        try:
            with processing:
                if operation == "editor_status":
                    window = instance.window
                    result = bool(window and window.open)
                elif operation == "editor_hwnd":
                    window = instance.window
                    result = int(window.handle or 0) if window and window.open else 0
                elif operation == "timing":
                    result = dict(timing)
                else:
                    result = getattr(instance, operation)(*args, **kwargs)
                    if operation in (
                        "prepare",
                        "reset",
                        "load_state",
                        "save_state",
                        "set_parameter",
                    ):
                        timing.update(instance.timing())
                    if operation == "prepare" and hasattr(instance, "audio_buses"):
                        result = {**result, "buses": instance.audio_buses()}
                    if operation in ("process", "process_buses"):
                        result = {"audio": result, "timing": dict(timing)}
                return {"ok": True, "result": result}
        except Exception as error:  # noqa: BLE001 -- serialize native errors across IPC.
            return {"ok": False, "error": f"{type(error).__name__}: {error}"}

    def serve_audio():
        # This thread keeps receiving/processing audio even while a window manager
        # runs a modal move/resize loop inside the main thread's GUI pump.
        audio_ole = None
        try:
            audio_ole = _platform_init(audio=True)
            while not stopped.is_set():
                if not connection.poll(0.01):
                    continue
                operation, args, kwargs = connection.recv()
                if operation == "close":
                    break
                # Reading editor state must not wait for a native modal dialog.
                if operation in (
                    "process",
                    "process_buses",
                    "timing",
                    "editor_status",
                    "editor_hwnd",
                ):
                    response = invoke(operation, args, kwargs)
                else:
                    done, response = threading.Event(), []
                    jobs.put((operation, args, kwargs, done, response))
                    while not done.wait(0.05):
                        if stopped.is_set():
                            return
                    response = response[0]
                send(response)
        except (EOFError, BrokenPipeError, OSError):
            pass
        finally:
            if audio_ole:
                audio_ole.CoUninitialize()
            stopped.set()

    try:
        ole = _platform_init()
        if inspection:
            send({"ok": True, "result": _scan(format, path)})
            return
        instance = _backend(format, path, plugin_id)
        timing.update(instance.timing())
        next_timing = time.monotonic() + 0.05
        send({"ok": True, "result": instance.description})
        audio_thread = threading.Thread(target=serve_audio, name="plugin-audio", daemon=True)
        audio_thread.start()
        while not stopped.is_set():
            try:
                operation, args, kwargs, done, response = jobs.get(timeout=0.002)
            except queue.Empty:
                pass
            else:
                response.append(invoke(operation, args, kwargs))
                done.set()
            # Lifecycle changes share a lock with processing. Never hold that lock
            # across idle(): GUI dragging can keep idle() inside a modal loop.
            service = getattr(instance, "service_main", None)
            with processing:
                if service:
                    service()
                if time.monotonic() >= next_timing:
                    timing.update(instance.timing())
                    next_timing = time.monotonic() + 0.05
            instance.idle()
            if sys.platform == "darwin" and instance.window is None:
                from .backends._window_cocoa import pump_events

                pump_events()
    except (EOFError, BrokenPipeError):
        pass
    except BaseException as error:  # noqa: BLE001 -- report worker startup/UI failures.
        try:
            send({"ok": False, "error": f"{type(error).__name__}: {error}"})
        except (EOFError, BrokenPipeError, OSError):
            pass
    finally:
        stopped.set()
        if audio_thread is not None:
            audio_thread.join(1)
        try:
            with processing:
                if instance is not None:
                    instance.close()
        finally:
            if ole:
                ole.CoUninitialize()
            connection.close()


def _terminate(process, connection):
    if process.is_alive():
        process.terminate()
        process.join(2)
        if process.is_alive():
            process.kill()
            process.join(2)
    else:
        process.join()
    connection.close()


class Worker:
    def __init__(self, format, path, plugin_id=None, *, timeout=30.0, inspection=False):
        self.timeout = timeout
        self._lock = threading.RLock()
        self._closed = False
        context = mp.get_context("spawn")
        self._connection, child = context.Pipe()
        self._process = context.Process(
            target=_entry,
            args=(child, format, str(path), plugin_id, inspection),
            name="pyaudiohost-" + format,
            daemon=True,
        )
        try:
            self._process.start()
        except RuntimeError as error:
            self._connection.close()
            child.close()
            raise AudioHostError(
                "Create plugin hosts under `if __name__ == '__main__':` when using spawn."
            ) from error
        child.close()
        self._finalizer = weakref.finalize(self, _terminate, self._process, self._connection)
        try:
            self.initial = self._receive(timeout)
        except BaseException:
            self.close()
            raise
        if inspection:
            self._process.join(3)
            self.close()

    @property
    def closed(self):
        return self._closed or not self._process.is_alive()

    def _receive(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            if self._connection.poll(min(0.05, max(0, deadline - time.monotonic()))):
                try:
                    message = self._connection.recv()
                except (EOFError, OSError) as error:
                    raise HostCrashedError(
                        f"Plugin worker exited (code {self._process.exitcode})"
                    ) from error
                if not message["ok"]:
                    raise AudioHostError(message.get("error", "Plugin operation failed"))
                return message.get("result")
            if not self._process.is_alive():
                raise HostCrashedError(f"Plugin worker exited (code {self._process.exitcode})")
            if time.monotonic() >= deadline:
                self._closed = True
                self._finalizer()
                raise HostTimeoutError(
                    f"Plugin operation timed out after {timeout:g}s; worker closed"
                )

    def request(self, operation, *args, timeout=None, **kwargs):
        with self._lock:
            if self.closed:
                raise HostCrashedError("Plugin worker is closed")
            try:
                self._connection.send((operation, args, kwargs))
                return self._receive(self.timeout if timeout is None else timeout)
            except HostTimeoutError:
                raise
            except (OSError, EOFError) as error:
                raise HostCrashedError("Cannot communicate with plugin worker") from error

    def close(self):
        with self._lock:
            if not self._closed:
                if self._process.is_alive():
                    try:
                        self._connection.send(("close", (), {}))
                        self._process.join(3)
                    except (OSError, EOFError):
                        pass
                self._closed = True
            self._finalizer()
