"""Minimal portable VST3 COM ABI: owned vtables, streams and parameter queues.

Interface identifiers/signatures follow Steinberg's public VST3 SDK. This is not
Windows COM automation; the same ABI is used by VST3 on macOS and Linux.
"""

from __future__ import annotations

import ctypes as C
import io
import os
import threading
import uuid

from ._common import FUN, D, I, P, U

# Steinberg tresult values use HRESULTs on Windows and enum values elsewhere.
NOT_IMPLEMENTED = C.c_int32(0x80004001).value if os.name == "nt" else 3


def iid(value):
    value = uuid.UUID(value)
    return value.bytes_le if os.name == "nt" else value.bytes


IDS = {
    name: iid(value)
    for name, value in {
        "unknown": "00000000-0000-0000-c000-000000000046",
        "host": "58e595cc-db2d-4969-8b6a-af8c36a664e5",
        "handler": "93a0bea3-0bd0-45db-8e89-0b0cc1e46ac6",
        "component": "e831ff31-f2d5-4301-928e-bbee25697802",
        "processor": "42043f99-b7da-453c-a569-e79d9aaec33d",
        "controller": "dcd7bbe3-7742-448d-a874-aacc979c759e",
        "connection": "70a4156f-6e6e-4026-9891-48bfaa60d8d1",
        "factory2": "0007b650-f24b-4c0b-a464-edb9f00b2abb",
        "factory3": "4555a2ab-c123-4e57-9b12-291036878931",
        "wayland_host": "5e9582ee-8659-4652-b213-678e7f1a705e",
        "wayland_frame": "809faec6-231c-4ffa-98ed-046c6e9e2003",
        "frame": "367faf01-afa9-4693-8d4d-a2a0ed0882a3",
        "stream": "c3bf6ea2-3099-4752-9b6b-f9901ee33e9b",
        "changes": "a4779663-0bb6-4a56-b443-84a8466feb9d",
        "queue": "01263a18-ed07-4f6f-98c9-d3564686f9ba",
        "event_list": "3a2c4214-3463-49fe-b2c4-f397b9695a44",
        "message": "936f033b-c6c0-47db-bb08-82f813c1e613",
        "attributes": "1e5f0aeb-cc7f-4533-a254-401138ad5ee4",
        "runloop": "18c35366-9776-4f1a-9c5b-83857a871389",
    }.items()
}


def call(pointer, slot, result=I, types=(), values=()):
    if not pointer:
        raise RuntimeError("Null VST3 interface")
    vtable = C.cast(pointer, C.POINTER(C.POINTER(P))).contents
    function = FUN(result, P, *types)(vtable[slot])
    return function(pointer, *values)


def query(pointer, name):
    output = P()
    code = call(pointer, 0, I, (P, C.POINTER(P)), (C.c_char_p(IDS[name]), C.byref(output)))
    return output.value if code == 0 else None


def release(pointer):
    if pointer:
        call(pointer, 2, U)


class Interface:
    """Own every callback and vtable until all plugin references have been released."""

    def __init__(self, name, methods, owner=None):
        self.name = name
        self.owner = owner or self
        if not hasattr(self.owner, "interfaces"):
            self.owner.interfaces = {}
        self.refs = 1
        self.on_zero = None
        if not hasattr(self.owner, "identity"):
            self.owner.identity = self
        self.callbacks = []
        signatures = [
            (I, (P, C.POINTER(P)), self._query),
            (U, (), self._addref),
            (U, (), self._release),
            *methods,
        ]
        for result, types, function in signatures:

            def wrapper(this, *args, _function=function, _result=result):
                try:
                    return _function(*args)
                except Exception:  # noqa: BLE001 -- exceptions must never escape a C ABI callback.
                    return None if _result is None else (-1 if _result == I else 0)

            self.callbacks.append(FUN(result, P, *types)(wrapper))
        self.vtable = (P * len(self.callbacks))(*(C.cast(cb, P).value for cb in self.callbacks))
        self.object = P(C.addressof(self.vtable))
        self.pointer = C.addressof(self.object)
        self.owner.interfaces[IDS[name]] = self

    def _query(self, requested, output):
        output[0] = None
        key = C.string_at(requested, 16)
        target = self.owner.identity if key == IDS["unknown"] else self.owner.interfaces.get(key)
        if target is None:
            return C.c_int32(0x80004002).value if os.name == "nt" else -1
        output[0] = target.pointer
        target._addref()
        return 0

    def _addref(self):
        self.refs += 1
        return self.refs

    def _release(self):
        previous = self.refs
        self.refs = max(0, self.refs - 1)
        if previous == 1 and self.on_zero:
            self.on_zero()
        return self.refs


class InterfaceView(Interface):
    """Expose an interface with the controlling object's identity and reference count."""

    def _addref(self):
        return self.owner.identity._addref()

    def _release(self):
        return self.owner.identity._release()


class MemoryStream(Interface):
    LIMIT = 32 * 1024 * 1024

    def __init__(self, data=b""):
        self.data = io.BytesIO(data)
        super().__init__(
            "stream",
            [
                (I, (P, I, C.POINTER(I)), self.read),
                (I, (P, I, C.POINTER(I)), self.write),
                (I, (C.c_int64, I, C.POINTER(C.c_int64)), self.seek),
                (I, (C.POINTER(C.c_int64),), self.tell),
            ],
        )

    def read(self, target, count, read):
        if count < 0 or count > self.LIMIT:
            return -1
        value = self.data.read(count)
        if value:
            C.memmove(target, value, len(value))
        if read:
            read[0] = len(value)
        return 0 if value or count == 0 else 1

    def write(self, source, count, written):
        if count < 0 or self.data.tell() + count > self.LIMIT:
            return -1
        self.data.write(C.string_at(source, count))
        if written:
            written[0] = count
        return 0

    def seek(self, position, mode, output):
        if mode not in (0, 1, 2):
            return -1
        current = self.data.tell()
        end = len(self.data.getbuffer())
        target = (0 if mode == 0 else current if mode == 1 else end) + position
        if not 0 <= target <= self.LIMIT:
            return -1
        self.data.seek(target)
        if output:
            output[0] = target
        return 0

    def tell(self, output):
        if output:
            output[0] = self.data.tell()
        return 0


class ParameterQueue(Interface):
    def __init__(self, parameter):
        self.parameter = parameter
        self.points = []
        super().__init__(
            "queue",
            [
                (U, (), lambda: self.parameter),
                (I, (), lambda: len(self.points)),
                (I, (I, C.POINTER(I), C.POINTER(D)), self.get),
                (I, (I, D, C.POINTER(I)), self.add),
            ],
        )

    def get(self, index, offset, value):
        if not 0 <= index < len(self.points):
            return -1
        offset[0], value[0] = self.points[index]
        return 0

    def add(self, offset, value, index):
        if len(self.points) >= 4096:
            return -1
        if index:
            index[0] = len(self.points)
        self.points.append((offset, value))
        return 0


class ParameterChanges(Interface):
    def __init__(self):
        self.queues = []
        self.cache = {}
        super().__init__(
            "changes",
            [
                (I, (), lambda: len(self.queues)),
                (
                    P,
                    (I,),
                    lambda index: (
                        self.queues[index].pointer if 0 <= index < len(self.queues) else None
                    ),
                ),
                (P, (C.POINTER(U), C.POINTER(I)), self.add),
            ],
        )

    def clear(self):
        for queue in self.queues:
            queue.points.clear()
        self.queues.clear()

    def add(self, parameter, index):
        parameter = parameter[0]
        queue = self.cache.get(parameter)
        if queue is None:
            if len(self.cache) >= 4096:
                return None
            queue = self.cache[parameter] = ParameterQueue(parameter)
        if queue not in self.queues:
            self.queues.append(queue)
        if index:
            index[0] = self.queues.index(queue)
        return queue.pointer

    def set(self, values):
        self.clear()
        for parameter, value in values.items():
            parameter_id = U(parameter)
            self.add(C.pointer(parameter_id), None)
            self.cache[parameter].points.append((0, value))


class Message:
    def __init__(self):
        self.interfaces = {}
        self.values = {}
        self.buffers = {}
        self.identifier = C.create_string_buffer(b"")
        self.attributes = Interface(
            "attributes",
            [
                (I, (C.c_char_p, C.c_int64), lambda key, value: self._set(key, "int", value)),
                (
                    I,
                    (C.c_char_p, C.POINTER(C.c_int64)),
                    lambda key, out: self._get(key, "int", out),
                ),
                (I, (C.c_char_p, D), lambda key, value: self._set(key, "float", value)),
                (I, (C.c_char_p, C.POINTER(D)), lambda key, out: self._get(key, "float", out)),
                (I, (C.c_char_p, P), self.set_string),
                (I, (C.c_char_p, P, U), self.get_string),
                (I, (C.c_char_p, P, U), self.set_binary),
                (I, (C.c_char_p, C.POINTER(P), C.POINTER(U)), self.get_binary),
            ],
            self,
        )
        self.message = Interface(
            "message",
            [
                (P, (), lambda: C.addressof(self.identifier)),
                (None, (C.c_char_p,), self.set_id),
                (P, (), lambda: self.attributes.pointer),
            ],
            self,
        )
        self.message.on_zero = self.attributes._release

    def set_id(self, value):
        self.identifier = C.create_string_buffer(value or b"")

    def _set(self, key, kind, value):
        self.values[key] = (kind, value)
        return 0

    def _get(self, key, kind, out):
        value = self.values.get(key)
        if value is None or value[0] != kind or not out:
            return -1
        out[0] = value[1]
        return 0

    def set_string(self, key, source):
        data = bytearray()
        for index in range(32768):
            word = C.string_at(source + index * 2, 2)
            if word == b"\0\0":
                return self._set(key, "string", bytes(data) + b"\0\0")
            data.extend(word)
        return -1

    def get_string(self, key, target, size):
        value = self.values.get(key)
        if value is None or value[0] != "string" or size < 2:
            return -1
        data = value[1][: size - 2] + b"\0\0"
        C.memmove(target, data, len(data))
        return 0

    def set_binary(self, key, source, size):
        if size > 32 * 1024 * 1024:
            return -1
        self.buffers[key] = C.create_string_buffer(C.string_at(source, size))
        return self._set(key, "binary", size)

    def get_binary(self, key, target, size):
        value = self.values.get(key)
        if value is None or value[0] != "binary":
            return -1
        target[0] = C.addressof(self.buffers[key])
        size[0] = value[1]
        return 0


class RunLoop(Interface):
    """The VST3 Linux run-loop interface, backed by select() and monotonic timers."""

    def __init__(self, owner=None):
        self.events = {}
        self.timers = {}
        self._lock = threading.RLock()
        super().__init__("runloop", self._methods(), owner)

    def _methods(self):
        return [
            (I, (P, I), self.register_event),
            (I, (P,), self.unregister_event),
            (I, (P, C.c_uint64), self.register_timer),
            (I, (P,), self.unregister_timer),
        ]

    def expose_to(self, owner):
        InterfaceView("runloop", self._methods(), owner)

    def register_event(self, handler, fd):
        if not handler or fd < 0:
            return -1
        return self._register(self.events, handler, fd)

    def unregister_event(self, handler):
        return self._unregister(self.events, handler)

    def register_timer(self, handler, milliseconds):
        import time

        if not handler or not 0 < milliseconds <= 3600000:
            return -1
        interval = milliseconds / 1000
        return self._register(self.timers, handler, (interval, time.monotonic() + interval))

    def unregister_timer(self, handler):
        return self._unregister(self.timers, handler)

    def _register(self, handlers, handler, value):
        with self._lock:
            if handler not in handlers:
                if len(handlers) >= 256:
                    return -1
                call(handler, 1, U)
            handlers[handler] = value
        return 0

    def _unregister(self, handlers, handler):
        with self._lock:
            removed = handlers.pop(handler, None)
        if removed is not None:
            release(handler)
        return 0

    def pump(self):
        import select
        import time

        with self._lock:
            entries = list(self.events.items())
            timers = list(self.timers.items())
        if entries:
            poller = select.poll()
            for fd in {fd for _, fd in entries}:
                poller.register(fd, select.POLLIN)
            ready = {
                fd
                for fd, flags in poller.poll(0)
                if flags & (select.POLLIN | select.POLLHUP | select.POLLERR)
            }
            for handler, fd in entries:
                if fd not in ready:
                    continue
                with self._lock:
                    if self.events.get(handler) != fd:
                        continue
                    call(handler, 1, U)
                try:
                    call(handler, 3, None, (I,), (fd,))
                finally:
                    release(handler)
        now = time.monotonic()
        for handler, (interval, due) in timers:
            if now < due:
                continue
            with self._lock:
                if self.timers.get(handler) != (interval, due):
                    continue
                self.timers[handler] = (interval, now + interval)
                call(handler, 1, U)
            try:
                call(handler, 3, None)
            finally:
                release(handler)

    def close(self):
        with self._lock:
            handlers = [*self.events, *self.timers]
            self.events.clear()
            self.timers.clear()
        for handler in handlers:
            release(handler)
