"""VST3 optional results, bus fallbacks, strict failures, and module lifetime."""

import ctypes as C
import os
from types import SimpleNamespace

import numpy as np
import pytest

from pyaudiohost import AudioHostError
from pyaudiohost.backends import vst3
from pyaudiohost.backends._com import NOT_IMPLEMENTED, ParameterChanges


@pytest.mark.parametrize("result", [0, 1, NOT_IMPLEMENTED])
def test_optional_processing_notification_still_activates_audio(result, monkeypatch):
    backend = vst3.VST3Backend.__new__(vst3.VST3Backend)
    backend.component = 100
    backend.processor = 200
    backend.prepared = backend.active = False
    bus = vst3.BusInfo()
    bus.channels = 2
    backend._bus_info = lambda direction: [bus]
    calls = []

    def invoke(pointer, slot, restype=None, types=(), values=()):
        calls.append((pointer, slot, values))
        if pointer == backend.component and slot == 7:
            return 0  # no event buses
        if pointer == backend.processor:
            if slot == 8:
                return result
            if slot == 6:
                return 37
            if slot == 10:
                return 11
        return 0

    monkeypatch.setattr(vst3, "call", invoke)
    assert backend.prepare(48000, 256) == {"latency": 37, "tail": 11}
    assert backend.active and backend.prepared
    assert any(pointer == 200 and slot == 7 for pointer, slot, _ in calls)  # setup
    assert any(pointer == 100 and slot == 11 and values == (1,) for pointer, slot, values in calls)
    backend._deactivate()
    assert not backend.active and not backend.prepared


def test_real_start_failure_is_not_silently_accepted(monkeypatch):
    backend = vst3.VST3Backend.__new__(vst3.VST3Backend)
    backend.component = 100
    backend.processor = 200
    backend.prepared = backend.active = False
    bus = vst3.BusInfo()
    bus.channels = 2
    backend._bus_info = lambda direction: [bus]

    def invoke(pointer, slot, restype=None, types=(), values=()):
        if pointer == 100 and slot == 7:
            return 0
        return -12345 if pointer == 200 and slot == 8 else 0

    monkeypatch.setattr(vst3, "call", invoke)
    with pytest.raises(AudioHostError, match="setProcessing"):
        backend.prepare(48000, 256)
    backend._deactivate()
    assert not backend.active


def test_module_unloads_once_after_releasing_factory_and_exit_hook(monkeypatch):
    events = []
    module = vst3.Module.__new__(vst3.Module)
    module.factory = 100
    module.bundle = None
    module.library = SimpleNamespace(_handle=200)

    def exit_hook():
        events.append("exit")

    module.exit = exit_hook
    monkeypatch.setattr(
        vst3, "release", lambda pointer: events.append("release") if pointer else None
    )
    if os.name == "nt":
        import win32api

        monkeypatch.setattr(
            win32api, "FreeLibrary", lambda handle: events.append(("unload", handle))
        )
    else:
        import _ctypes

        monkeypatch.setattr(_ctypes, "dlclose", lambda handle: events.append(("unload", handle)))
    module.close()
    module.close()
    assert events == ["release", "exit", ("unload", 200)]
    assert module.library is None and module.factory is None


@pytest.fixture
def native_effect(monkeypatch):
    """A native-call model that copies actual channel buffers through process()."""
    backend = vst3.VST3Backend.__new__(vst3.VST3Backend)
    backend.component, backend.processor, backend.controller = 100, 200, None
    backend.prepared = backend.active = False
    backend.pending = {}
    backend.inputs, backend.outputs = ParameterChanges(), ParameterChanges()
    buses = {0: [vst3.BusInfo(channels=2)], 1: [vst3.BusInfo(channels=2)]}
    backend._bus_info = lambda direction: buses[direction]
    results, calls = {}, []

    def invoke(pointer, slot, restype=None, types=(), values=()):
        calls.append((pointer, slot, values))
        result = results.get((pointer, slot))
        if result is not None:
            return result(values) if callable(result) else result
        if pointer == backend.processor:
            if slot == 6:
                return 37
            if slot == 10:
                return 11
            if slot == 9:
                data = C.cast(values[0], C.POINTER(vst3.ProcessData)).contents
                inputs = C.cast(data.inputs[0].buffers, C.POINTER(C.POINTER(C.c_float)))
                outputs = C.cast(data.outputs[0].buffers, C.POINTER(C.POINTER(C.c_float)))
                for channel in range(data.outputs[0].channels):
                    source = inputs[min(channel, data.inputs[0].channels - 1)]
                    C.memmove(outputs[channel], source, data.samples * C.sizeof(C.c_float))
        return 0

    monkeypatch.setattr(vst3, "call", invoke)
    return SimpleNamespace(backend=backend, buses=buses, results=results, calls=calls)


def test_declined_layout_keeps_usable_stereo_without_forcing_mono(native_effect):
    backend = native_effect.backend
    native_effect.results[(200, 3)] = 1
    native_effect.results[(200, 8)] = NOT_IMPLEMENTED
    backend.prepare(48000, 16, 2)
    source = np.arange(14, dtype=np.float32).reshape(2, 7) / 16
    np.testing.assert_array_equal(backend.process(source), source)
    assert sum(pointer == 200 and slot == 3 for pointer, slot, _ in native_effect.calls) == 1


def test_declined_layout_adapts_to_fixed_mono_and_preserves_frames(native_effect):
    backend = native_effect.backend
    for buses in native_effect.buses.values():
        buses[0].channels = 1
    native_effect.results[(200, 3)] = 1
    backend.prepare(48000, 16, 2)
    source = np.arange(14, dtype=np.float32).reshape(2, 7) / 16
    expected = np.repeat(source.mean(axis=0, keepdims=True), 2, axis=0)
    np.testing.assert_array_equal(backend.process(source), expected)
    assert sum(pointer == 200 and slot == 3 for pointer, slot, _ in native_effect.calls) == 2


@pytest.mark.parametrize(
    "inputs, outputs, expected",
    [(1, 2, [[2, 4], [2, 4]]), (2, 1, [[1, 3], [1, 3]])],
)
def test_declined_layout_preserves_asymmetric_mono_stereo_adaptation(
    native_effect, inputs, outputs, expected
):
    backend = native_effect.backend
    native_effect.buses[0][0].channels = inputs
    native_effect.buses[1][0].channels = outputs
    native_effect.results[(200, 3)] = 1
    backend.prepare(48000, 16, 2)
    source = np.array([[1, 3], [3, 5]], np.float32)
    np.testing.assert_array_equal(backend.process(source), expected)
    # Explicit maps must still match every requested bus exactly.
    with pytest.raises(AudioHostError, match="layout"):
        backend.prepare(48000, 16, 2, input_buses={0: 2}, output_buses={0: 2})
    assert not backend.prepared


def test_layout_retry_reads_updated_bus_counts(native_effect):
    arrangements = []

    def negotiate(values):
        arrangements.append((values[1], values[3]))
        if len(arrangements) == 1:
            for buses in native_effect.buses.values():
                buses[0].channels = 1
            native_effect.buses[0].append(vst3.BusInfo(channels=1))
            return 1
        return 0

    native_effect.results[(200, 3)] = negotiate
    backend = native_effect.backend
    backend.prepare(48000, 16, 2)
    assert arrangements == [(1, 1), (2, 1)]
    assert len(backend._in_info) == 2
    source = np.ones((2, 7), np.float32)
    np.testing.assert_array_equal(backend.process(source), source)


@pytest.mark.parametrize("inputs, outputs", [(0, 2), (2, 0), (6, 2), (2, 6), (6, 6)])
def test_declined_layout_with_incompatible_main_buses_still_fails(native_effect, inputs, outputs):
    native_effect.buses[0][0].channels = inputs
    native_effect.buses[1][0].channels = outputs
    native_effect.results[(200, 3)] = 1
    with pytest.raises(AudioHostError, match="mono/stereo main bus"):
        native_effect.backend.prepare(48000, 16, 2)
    assert not native_effect.backend.prepared


@pytest.mark.parametrize("result", [NOT_IMPLEMENTED, -12345])
def test_unexpected_bus_negotiation_error_still_fails(native_effect, result):
    native_effect.results[(200, 3)] = result
    with pytest.raises(AudioHostError, match="setBusArrangements"):
        native_effect.backend.prepare(48000, 16, 2)
    assert not native_effect.backend.prepared


@pytest.mark.parametrize(
    "pointer, slot, operation",
    [(200, 5, "float32 processing"), (200, 7, "setupProcessing"), (100, 11, "setActive")],
)
@pytest.mark.parametrize("result", [1, NOT_IMPLEMENTED, -12345])
def test_optional_results_do_not_relax_required_setup_calls(
    native_effect, pointer, slot, operation, result
):
    native_effect.results[(pointer, slot)] = result
    with pytest.raises(AudioHostError, match=operation):
        native_effect.backend.prepare(48000, 16, 2)
    assert not native_effect.backend.prepared


@pytest.mark.parametrize(
    "operation, pointer, slot, message",
    [
        ("process", 200, 9, "VST3 process"),
        ("save_state", 100, 13, "getState"),
        ("load_state", 100, 12, "setState"),
    ],
)
@pytest.mark.parametrize("result", [1, NOT_IMPLEMENTED, -12345])
def test_optional_results_do_not_hide_audio_or_state_failures(
    native_effect, operation, pointer, slot, message, result
):
    backend = native_effect.backend
    backend.prepare(48000, 16, 2)
    native_effect.results[(pointer, slot)] = result
    args = {
        "process": (np.ones((2, 7), np.float32),),
        "save_state": (),
        "load_state": (b"PYV3" + bytes(8),),
    }
    with pytest.raises(AudioHostError, match=message):
        getattr(backend, operation)(*args[operation])


def test_factory_runloop_survives_original_backend(monkeypatch, tmp_path):
    from pyaudiohost.backends._com import Interface, RunLoop, call, query, release
    from pyaudiohost.backends._common import I, P

    contexts = []
    closed = []

    def set_context(pointer):
        contexts.append(pointer)
        return 0

    factory = Interface("factory3", [(I, (), lambda: 0)] * 6 + [(I, (P,), set_context)])
    module = SimpleNamespace(factory=factory.pointer, close=lambda: closed.append(True))
    monkeypatch.setattr(vst3.sys, "platform", "linux")
    monkeypatch.setattr(vst3, "Module", lambda _: module)
    monkeypatch.setattr(vst3, "bundle_binary", lambda path, _: path)

    def attach():
        backend = vst3.VST3Backend.__new__(vst3.VST3Backend)
        backend._module_entry = vst3._retain_module(tmp_path)
        backend._component_initialized = False
        backend.runloop = RunLoop()
        backend.window = None
        backend._module_entry.set_factory_host(backend)
        return backend

    first, second = attach(), attach()
    assert len(contexts) == 1
    factory_loop = first._module_entry.factory_loop
    loop_pointer = query(contexts[0], "runloop")
    assert loop_pointer == factory_loop.pointer
    calls = []

    def tick():
        calls.append(1)
        if len(calls) == 1:
            factory_loop.timers[timer.pointer] = (0.02, 0)
            second.idle()

    timer = Interface("unknown", [(None, (), tick)])
    assert call(loop_pointer, 5, I, (P, C.c_uint64), (timer.pointer, 20)) == 0
    release(loop_pointer)
    factory_loop.timers[timer.pointer] = (0.02, 0)
    second.idle()
    assert not calls
    first._release_interfaces()
    assert timer.refs == 2 and not closed
    second.idle()
    assert calls == [1]
    second._release_interfaces()
    assert timer.refs == 1 and closed == [True]
