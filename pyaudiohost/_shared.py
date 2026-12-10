"""Multiplex plugin instances over an authenticated local bridge."""

import io
import itertools
import math
import pickle
import os
import queue
import subprocess
import threading
import time
import weakref
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import nullcontext

import numpy as np

from .errors import AudioHostError, HostCrashedError, HostTimeoutError

_pool = {}
_pool_lock = threading.Lock()
_fork_bridges = weakref.WeakSet()
_fork_lock = threading.Lock() if hasattr(os, "register_at_fork") else nullcontext()


def _after_fork_child():
    global _pool, _pool_lock, _fork_bridges
    for bridge in _fork_bridges:
        # Only close this process's descriptor. Socket shutdown also affects the parent.
        bridge.connection.close()
    _pool = {}
    _pool_lock = threading.Lock()
    _fork_bridges = weakref.WeakSet()
    _fork_lock.release()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_fork_lock.acquire,
        after_in_parent=_fork_lock.release,
        after_in_child=_after_fork_child,
    )


def _restore_array(dtype, shape, data, scalar):
    array = np.frombuffer(data, dtype=np.dtype(dtype)).reshape(shape)
    return array[()] if scalar else array.copy(order="C")


class _ControlPickler(pickle.Pickler):
    def reducer_override(self, value):
        if isinstance(value, (np.ndarray, np.generic)):
            if value.dtype.kind not in "biufc":
                raise TypeError(f"Unsupported numeric bridge dtype {value.dtype!r}")
            return _restore_array, (
                value.dtype.str,
                value.shape,
                value.tobytes(order="C"),
                isinstance(value, np.generic),
            )
        return NotImplemented


def _send_control(control, message):
    # Use stable numeric dtypes and bytes across independent NumPy installations.
    buffer = io.BytesIO()
    _ControlPickler(buffer, protocol=4).dump(message)
    control.send_bytes(buffer.getvalue())


class _Bridge:
    def __init__(self, key, executable, timeout):
        from ._bridge import launch_bridge

        self.key = key
        self.owner = os.getpid()
        self.members = set()
        self.instances = itertools.count(1)
        self.serials = itertools.count(1)
        self.lock = threading.Lock()
        self.reap_lock = threading.Lock()
        self.dead = threading.Event()
        self.stopping = threading.Event()
        self.pending = {}
        self.outgoing = queue.Queue()
        # Keep partially initialized handshake sockets out of concurrent fork children.
        with _fork_lock:
            self.process, self.connection = launch_bridge(executable, timeout)
            if hasattr(os, "register_at_fork"):
                _fork_bridges.add(self)
        try:
            threading.Thread(target=self._receive, daemon=True).start()
            threading.Thread(target=self._send, daemon=True).start()
        except BaseException:
            self.abort("Could not start bridge communication threads")
            raise

    @property
    def running(self):
        return self.owner == os.getpid() and not self.dead.is_set() and self.process.poll() is None

    def _disconnect(self, reason):
        with self.lock:
            if self.dead.is_set():
                return
            self.dead.set()
            pending, self.pending = self.pending, {}
            self.outgoing.put(None)
        for future in pending.values():
            future.set_exception(HostCrashedError(reason))
        with _fork_lock:
            self.connection.close()

    def _reply(self, serial, ok, value):
        with self.lock:
            future = self.pending.pop(serial, None)
        if future is not None:
            future.set_result((ok, value))

    def _receive(self):
        try:
            while not self.dead.is_set():
                self._reply(*self.connection.recv())
        except Exception as exc:
            self._lost(exc)

    def _send(self):
        try:
            while not self.dead.is_set():
                frame = self.outgoing.get()
                if frame is None:
                    return
                serial = frame[0]
                with self.lock:
                    if serial and serial not in self.pending:
                        continue
                try:
                    _send_control(self.connection, frame)
                except (EOFError, OSError):
                    raise
                except Exception as exc:
                    self._reply(serial, False, str(exc))
        except Exception as exc:
            self._lost(exc)

    def _lost(self, exc):
        reason = f"Plugin bridge {self.process.pid} disconnected ({type(exc).__name__}: {exc})"
        self._disconnect(reason)
        if not self.stopping.is_set():
            self.abort(reason)

    def call(self, ident, action, payload, timeout):
        with self.lock:
            if not self.running:
                raise HostCrashedError("The plugin bridge has exited")
            serial = next(self.serials)
            future = self.pending[serial] = Future()
            self.outgoing.put((serial, ident, action, payload))
        try:
            ok, value = future.result(timeout)
        except FutureTimeout as exc:
            operation = payload[0] if action == "call" else action
            raise HostTimeoutError(f"Plugin bridge timed out during {operation}") from exc
        finally:
            with self.lock:
                self.pending.pop(serial, None)
        if not ok:
            raise AudioHostError(value)
        return value

    def notify(self, ident, action):
        with self.lock:
            if self.running:
                self.outgoing.put((0, ident, action, None))

    def abort(self, reason):
        self.stopping.set()
        self._disconnect(reason)
        with self.reap_lock:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()

    def shutdown(self, timeout):
        self.stopping.set()
        try:
            self.notify(0, "stop")
            self.process.wait(timeout=max(0.0, timeout))
        except subprocess.TimeoutExpired:
            self.abort("The plugin bridge did not shut down in time")
        finally:
            self._disconnect("The plugin bridge has shut down")


def _reserve(bridge):
    ident = next(bridge.instances)
    bridge.members.add(ident)
    return bridge, ident


def _acquire(executable, dedicated, timeout):
    if dedicated:
        return _reserve(_Bridge(None, executable, timeout))
    path = None if executable is None else os.path.normcase(os.path.realpath(executable))
    key = (os.getpid(), path)
    deadline = time.monotonic() + timeout
    while True:
        with _pool_lock:
            entry = _pool.get(key)
            if isinstance(entry, _Bridge) and entry.running:
                return _reserve(entry)
            if not isinstance(entry, Future):
                startup = _pool[key] = Future()
                break
        try:
            entry.result(timeout=max(0.0, deadline - time.monotonic()))
        except FutureTimeout as exc:
            raise HostTimeoutError("Timed out waiting for the shared plugin bridge") from exc
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HostTimeoutError("Timed out starting the shared plugin bridge")
        bridge = _Bridge(key, executable, remaining)
    except BaseException as exc:
        with _pool_lock:
            _pool.pop(key, None)
        startup.set_exception(exc)
        raise
    with _pool_lock:
        _pool[key] = bridge
        lease = _reserve(bridge)
    startup.set_result(None)
    return lease


def _release(bridge, ident, timeout, wait=False, timed_out=False):
    if bridge.owner != os.getpid():
        return
    # A timeout can occur while the DSP thread is still inside native code.
    # Only a reply to this instance's close confirms that thread made progress.
    deadline = time.monotonic() + timeout
    try:
        if not bridge.running:
            return
        if wait or timed_out:
            grace = min(timeout, 1.0) if timed_out else timeout
            try:
                bridge.call(ident, "close", None, grace)
            except HostTimeoutError as exc:
                reason = "The plugin bridge could not confirm instance shutdown"
                bridge.abort(reason)
                if wait:
                    raise HostTimeoutError(f"{reason}. The bridge was terminated.") from exc
            except AudioHostError:
                # Surface a close failure to an explicit caller. During recovery the
                # caller is already handling the original request timeout.
                if wait:
                    raise
        else:
            bridge.notify(ident, "close")
    finally:
        with _pool_lock:
            bridge.members.discard(ident)
            last = not bridge.members
            if last and _pool.get(bridge.key) is bridge:
                del _pool[bridge.key]
        if last and bridge.running:
            if wait or timed_out:
                bridge.shutdown(deadline - time.monotonic())
            else:
                bridge.abort("The plugin bridge has no remaining instances")


def inspect_bridge(format, path, executable, timeout):
    deadline = time.monotonic() + timeout
    bridge = _Bridge(None, executable, timeout)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HostTimeoutError("Plugin inspection bridge startup timed out")
        result = bridge.call(0, "scan", (format, path), remaining)
        bridge.shutdown(max(0.0, deadline - time.monotonic()))
        return result
    except BaseException:
        bridge.abort("Isolated plugin inspection ended before completion")
        raise


class SharedWorker:
    def __init__(
        self, format, path, plugin_id=None, *, timeout=30.0, executable=None, dedicated=False
    ):
        self.timeout = float(timeout)
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("Bridge timeout must be finite and positive")
        self._lock = threading.Lock()
        self._bridge, self._ident = _acquire(executable, dedicated, self.timeout)
        self._process = self._bridge.process
        self._finalizer = weakref.finalize(self, _release, self._bridge, self._ident, self.timeout)
        try:
            self.initial = self._bridge.call(
                self._ident, "open", (format, path, plugin_id), self.timeout
            )
        except BaseException as exc:
            self._finish(timed_out=isinstance(exc, HostTimeoutError))
            raise

    @property
    def closed(self):
        return not self._finalizer.alive or not self._bridge.running

    def _finish(self, *, wait=False, timed_out=False):
        if self._finalizer.detach() is not None:
            _release(self._bridge, self._ident, self.timeout, wait, timed_out)

    def request(self, operation, *args, timeout=None, **kwargs):
        if self._bridge.owner != os.getpid():
            raise HostCrashedError("Plugin belongs to another process")
        with self._lock:
            if self.closed:
                raise HostCrashedError("The plugin bridge instance is closed")
            try:
                return self._bridge.call(
                    self._ident,
                    "call",
                    (operation, args, kwargs),
                    self.timeout if timeout is None else timeout,
                )
            except HostTimeoutError:
                self._finish(timed_out=True)
                raise

    def close(self):
        if self._bridge.owner == os.getpid():
            with self._lock:
                self._finish(wait=True)


class _Session:
    def __init__(self, instance, main, reply):
        self.instance = instance
        self.main = main
        self.reply = reply
        self.commands = queue.Queue()
        self.fault = None
        self._ready = Future()
        threading.Thread(target=self._run, daemon=True).start()
        self._ready.result()

    def execute(self, frame):
        serial, _, action, payload = frame
        try:
            if action == "close":
                self.instance.close()
                value = None
            elif self.fault is not None:
                raise AudioHostError(self.fault)
            else:
                value = self.instance.invoke(*payload)
        except Exception as exc:
            self.reply(serial, False, f"{type(exc).__name__}: {exc}")
        else:
            self.reply(serial, True, value)

    def _run(self):
        try:
            from ._native import AUDIO_OPERATIONS
            from ._worker import _platform_init

            com = _platform_init(audio=True)
        except BaseException as exc:
            self._ready.set_exception(
                AudioHostError(f"Audio thread initialization failed: {type(exc).__name__}: {exc}")
            )
            return
        self._ready.set_result(None)
        try:
            while True:
                frame = self.commands.get()
                _, _, action, payload = frame
                if action == "call" and payload[0] in AUDIO_OPERATIONS:
                    self.execute(frame)
                else:
                    done = threading.Event()
                    self.main.put(("main", (self, frame, done)))
                    done.wait()
                if action == "close":
                    return
        finally:
            if com is not None:
                com.CoUninitialize()


def serve_bridge(control):
    """Serve lifecycle operations on the main thread and audio on each instance's thread."""
    from ._native import Instance, pump_windows_messages
    from ._worker import _platform_init, _scan

    main = queue.Queue()
    outgoing = queue.Queue()
    stopped = threading.Event()
    sessions = {}

    def disconnected():
        main.put(("lost", None))
        if not stopped.wait(2):
            os._exit(1)

    def receive():
        try:
            while not stopped.is_set():
                frame = control.recv()
                session = sessions.get(frame[1])
                if session is not None and frame[2] in ("call", "close"):
                    session.commands.put(frame)
                else:
                    main.put(("wire", frame))
        except (EOFError, OSError):
            disconnected()

    def send():
        try:
            while True:
                frame = outgoing.get()
                if frame is None:
                    return
                try:
                    _send_control(control, frame)
                except (OSError, EOFError):
                    raise
                except Exception as exc:
                    control.send((frame[0], False, f"Cannot serialize bridge response: {exc}"))
        except (OSError, EOFError):
            disconnected()

    def reply(serial, ok, value):
        if serial:
            outgoing.put((serial, ok, value))

    def dispatch(frame):
        serial, ident, action, payload = frame
        try:
            if action == "open":
                instance = Instance(*payload)
                try:
                    sessions[ident] = _Session(instance, main, reply)
                except BaseException as open_error:
                    try:
                        instance.close()
                    except Exception as close_error:
                        raise AudioHostError(
                            f"{open_error} (instance cleanup failed: {type(close_error).__name__}: "
                            f"{close_error})"
                        ) from open_error
                    raise
                reply(serial, True, instance.initial)
            elif action == "scan":
                reply(serial, True, _scan(*payload))
            elif action == "close" and ident not in sessions:
                reply(serial, True, None)
            elif action in ("call", "close"):
                sessions[ident].commands.put(frame)
            else:
                raise AudioHostError(f"Unknown bridge command {action!r}")
        except Exception as exc:
            reply(serial, False, f"{type(exc).__name__}: {exc}")

    com = _platform_init()
    try:
        threading.Thread(target=receive, daemon=True).start()
        threading.Thread(target=send, daemon=True).start()
        deadline = time.monotonic()
        while True:
            if time.monotonic() >= deadline:
                pump_windows_messages()
                for session in sessions.values():
                    if session.fault is None:
                        try:
                            session.instance.service()
                        except Exception as exc:
                            session.fault = f"Plugin UI service failed: {exc}"
                deadline = time.monotonic() + 0.01
            try:
                kind, item = main.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                continue
            if kind == "lost" or (kind == "wire" and item[2] == "stop"):
                break
            if kind == "wire":
                dispatch(item)
            else:
                session, frame, done = item
                try:
                    if frame[2] == "close":
                        sessions.pop(frame[1], None)
                    session.execute(frame)
                finally:
                    done.set()
    finally:
        stopped.set()
        outgoing.put(None)
        control.close()
        if com is not None:
            com.CoUninitialize()
