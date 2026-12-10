import ctypes as C
import sys
import time

import pytest

from pyaudiohost.backends._com import (
    Interface,
    MemoryStream,
    Message,
    ParameterChanges,
    RunLoop,
    call,
    query,
    release,
)
from pyaudiohost.backends._common import D, I, P, U


def test_query_uses_one_canonical_identity_and_balanced_references():
    class Owner:
        pass

    owner = Owner()
    first = Interface("host", [], owner)
    second = Interface("handler", [], owner)
    identity = query(second.pointer, "unknown")
    assert identity == first.pointer and first.refs == 2
    release(identity)
    handler = query(first.pointer, "handler")
    assert handler == second.pointer and second.refs == 2
    release(handler)
    assert query(first.pointer, "stream") is None
    assert first.refs == second.refs == 1


def test_memory_stream_through_c_vtable_round_trip_and_limits():
    stream = MemoryStream()
    payload = C.create_string_buffer(b"native state")
    count = I()
    assert call(stream.pointer, 4, I, (P, I, C.POINTER(I)), (payload, 12, C.byref(count))) == 0
    assert count.value == 12
    offset = C.c_int64()
    assert (
        call(stream.pointer, 5, I, (C.c_int64, I, C.POINTER(C.c_int64)), (0, 0, C.byref(offset)))
        == 0
    )
    target = C.create_string_buffer(32)
    assert call(stream.pointer, 3, I, (P, I, C.POINTER(I)), (target, 32, C.byref(count))) == 0
    assert count.value == 12 and target.value == b"native state"
    assert stream.seek(stream.LIMIT + 1, 0, None) != 0
    assert stream.write(payload, stream.LIMIT + 1, None) != 0
    assert stream.read(target, -1, None) != 0


def test_parameter_queue_reuse_never_repeats_old_automation():
    changes = ParameterChanges()
    changes.set({7: 0.3, 18: 0.6})
    assert call(changes.pointer, 3) == 2
    pointer = call(changes.pointer, 4, P, (I,), (0,))
    assert call(pointer, 3, U) == 7
    offset, value = I(), D()
    assert (
        call(pointer, 5, I, (I, C.POINTER(I), C.POINTER(D)), (0, C.byref(offset), C.byref(value)))
        == 0
    )
    assert offset.value == 0 and value.value == 0.3
    changes.set({18: 0.9})
    assert len(changes.queues) == 1
    assert changes.queues[0].points == [(0, 0.9)]
    assert changes.cache[7].points == []


def test_message_attributes_are_typed_and_buffers_stay_alive():
    message = Message()
    pointer = message.attributes.pointer
    assert call(pointer, 3, I, (C.c_char_p, C.c_int64), (b"sequence", 42)) == 0
    value = C.c_int64()
    assert (
        call(pointer, 4, I, (C.c_char_p, C.POINTER(C.c_int64)), (b"sequence", C.byref(value))) == 0
    )
    assert value.value == 42
    wrong = D()
    assert call(pointer, 6, I, (C.c_char_p, C.POINTER(D)), (b"sequence", C.byref(wrong))) != 0
    source = C.create_string_buffer("ΔΩ".encode("utf-16-le") + b"\0\0")
    assert call(pointer, 7, I, (C.c_char_p, P), (b"name", source)) == 0
    target = C.create_string_buffer(32)
    assert call(pointer, 8, I, (C.c_char_p, P, U), (b"name", target, 32)) == 0
    assert target.raw[:4].decode("utf-16-le") == "ΔΩ"
    binary = C.create_string_buffer(b"a\0b")
    assert message.set_binary(b"data", binary, 3) == 0
    out, size = P(), U()
    assert message.get_binary(b"data", C.pointer(out), C.pointer(size)) == 0
    assert C.string_at(out, size.value) == b"a\0b"
    release(message.message.pointer)
    assert message.attributes.refs == 0


def test_runloop_timer_can_unregister_itself_during_callback():
    runloop = RunLoop()
    calls = []

    def on_timer():
        calls.append(1)
        runloop.unregister_timer(handler.pointer)

    handler = Interface("unknown", [(None, (), on_timer)])
    assert runloop.register_timer(handler.pointer, 10) == 0
    assert handler.refs == 2
    runloop.timers[handler.pointer] = (0.01, time.monotonic() - 1)
    runloop.pump()
    assert calls == [1] and handler.refs == 1
    runloop.pump()
    assert calls == [1]
    runloop.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux VST3 event loop")
def test_runloop_dispatches_low_and_high_fds_with_an_invalid_registration():
    import fcntl
    import os
    import resource
    from contextlib import ExitStack

    soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft_limit != resource.RLIM_INFINITY and soft_limit <= 1024:
        pytest.skip("Process FD limit is too low to create a high-numbered descriptor")
    received = []
    loop = RunLoop()
    with ExitStack() as stack:
        low, writer = os.pipe()
        stack.callback(os.close, low)
        stack.callback(os.close, writer)
        high = fcntl.fcntl(low, fcntl.F_DUPFD, 1024)
        stack.callback(os.close, high)
        invalid = os.dup(low)
        os.close(invalid)
        handlers = [Interface("unknown", [(None, (I,), received.append)]) for _ in range(3)]
        stack.callback(loop.close)
        for handler, fd in zip(handlers, (low, high, invalid), strict=True):
            assert loop.register_event(handler.pointer, fd) == 0
        os.write(writer, b"x")
        loop.pump()
        assert sorted(received) == [low, high]
