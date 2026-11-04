"""Channel negotiation and independent native buses without vendor binaries."""

import ctypes as C
import threading

import numpy as np
import pytest

from pyaudiohost import AudioHostError, MidiNote, Plugin, PluginChain, PluginDescription
from pyaudiohost._channels import adapt_channels, audio_array, bus_config, channel_count
from pyaudiohost.backends import vst3
from pyaudiohost.backends._com import ParameterChanges
from pyaudiohost.backends._com import call as event_call
from pyaudiohost.backends._common import F
from pyaudiohost.backends._vst3_events import Event


class VST3Model:
    """Native ABI model: mutable bus arrangements and independently filled buses."""

    def __init__(self, monkeypatch, inputs=(6,), outputs=(6,), *, fixed=True, lie=False):
        masks = {1: 1 << 19, 2: 3, 3: 7, 4: 0x33, 6: 0x3F, 8: 0x63F, 64: (1 << 64) - 1}
        self.masks = {0: [masks[n] for n in inputs], 1: [masks[n] for n in outputs]}
        self.fixed, self.lie = fixed, lie
        self.negotiations, self.active, self.blocks = [], {}, []
        self.level = 0
        backend = vst3.VST3Backend.__new__(vst3.VST3Backend)
        backend.component, backend.processor, backend.controller = 100, 200, None
        backend.description = {"is_instrument": not inputs}
        backend.prepared = backend.active = False
        backend.pending, backend.restart_flags = {}, 0
        backend.inputs, backend.outputs = ParameterChanges(), ParameterChanges()
        self.backend = backend
        monkeypatch.setattr(vst3, "call", self.invoke)

    def invoke(self, pointer, slot, restype=None, types=(), values=()):
        if pointer == 100 and slot == 7:
            media, direction = values
            return (
                len(self.masks[direction])
                if media == 0
                else int(not self.masks[0] and direction == 0)
            )
        if pointer == 100 and slot == 8:
            media, direction, index, output = values
            info = C.cast(output, C.POINTER(vst3.BusInfo)).contents
            info.channels = self.masks[direction][index].bit_count()
            info.type = int(index != 0)
            return 0
        if pointer == 100 and slot == 10:
            media, direction, index, active = values
            self.active[media, direction, index] = bool(active)
            return 0
        if pointer == 200 and slot == 4:
            direction, index, output = values
            C.cast(output, C.POINTER(C.c_uint64))[0] = self.masks[direction][index]
            return 0
        if pointer == 200 and slot == 3:
            requested = {
                direction: list(
                    C.cast(values[direction * 2], C.POINTER(C.c_uint64))[
                        : values[direction * 2 + 1]
                    ]
                )
                for direction in (0, 1)
            }
            self.negotiations.append(requested)
            if not self.fixed:
                self.masks = requested
                return 0
            return 0 if self.lie or requested == self.masks else 1
        if pointer == 200 and slot == 9:
            data = C.cast(values[0], C.POINTER(vst3.ProcessData)).contents
            self.blocks.append(data.samples)
            events = []
            if data.input_events:
                for index in range(event_call(data.input_events, 3)):
                    event = Event()
                    assert (
                        event_call(
                            data.input_events,
                            4,
                            types=(C.c_int32, C.POINTER(Event)),
                            values=(index, C.byref(event)),
                        )
                        == 0
                    )
                    events.append(event)
            for frame in range(data.samples):
                for event in events:
                    if event.offset == frame:
                        self.level = event.payload.note_on.velocity if event.type == 0 else 0
                for index in range(data.num_outputs):
                    output = data.outputs[index]
                    pointers = C.cast(output.buffers, C.POINTER(C.POINTER(F)))
                    for channel in range(output.channels):
                        value = self.level * (index + 1)
                        if index < data.num_inputs and channel < data.inputs[index].channels:
                            inputs = C.cast(data.inputs[index].buffers, C.POINTER(C.POINTER(F)))
                            value = inputs[channel][frame]
                        pointers[channel][frame] = value
            return 0
        return 0


class LocalWorker:
    closed = False

    def __init__(self, backend):
        self.backend = backend

    def request(self, operation, *args, **kwargs):
        result = getattr(self.backend, operation)(*args, **kwargs)
        if operation == "prepare":
            return {**result, "buses": self.backend.audio_buses()}
        if operation in ("process", "process_buses"):
            return {"audio": result, "timing": self.backend.timing()}
        return result


def public_plugin(backend):
    plugin = Plugin.__new__(Plugin)
    plugin._worker = LocalWorker(backend)
    plugin._setup, plugin._audio_layout = None, None
    plugin._bus_config = (None, None)
    plugin._render_lock = threading.Lock()
    plugin.bypassed = False
    plugin.description = PluginDescription(
        "test", "Test", "test", "test", is_instrument=backend.description["is_instrument"]
    )
    return plugin


@pytest.mark.parametrize("channels", [1, 2, 3, 4, 6, 8, 32, 64])
def test_public_arrays_and_empty_effect_render_preserve_all_channels(channels):
    data = np.arange(channels * 37, dtype=np.float32).reshape(channels, 37)
    np.testing.assert_array_equal(audio_array(data), data)
    with PluginChain(channels=channels, block_size=17) as chain:
        np.testing.assert_array_equal(chain.process(data), data)
        progress = []
        np.testing.assert_array_equal(chain.render(data, progress=progress.append), data)
        assert progress[0] == 0 and progress[-1] == 1


@pytest.mark.parametrize("channels", [0, 65, True, 2.5])
def test_invalid_channel_counts_fail_before_native_calls(channels):
    with pytest.raises(ValueError):
        channel_count(channels)
    with pytest.raises(ValueError):
        PluginChain(channels=channels)


def test_channel_conversion_never_truncates_surround_audio():
    with pytest.raises(AudioHostError, match="Cannot convert"):
        adapt_channels(np.zeros((6, 4), np.float32), 2)
    np.testing.assert_array_equal(
        adapt_channels(np.array([[1, 2], [3, 4]], np.float32), 1), [[2, 3]]
    )


def test_bus_configuration_rejects_ambiguous_or_excessive_layouts():
    for config in [
        {-1: 2},
        {32: 2},
        {True: 2},
        {0: 65},
        {0: 64, 1: 2},
        {0: {"channels": 6, "arrangement": 3}},
        {0: {"channels": 2, "arrangement": 1 << 64}},
    ]:
        with pytest.raises(ValueError):
            bus_config(config)
    with pytest.raises(ValueError):
        bus_config({}, output=True)
    assert bus_config({2: 4, 0: {"channels": 6, "arrangement": 63}})[0] == {
        "channels": 6,
        "arrangement": 63,
    }


@pytest.mark.parametrize("channels", [6, 8, 64])
def test_vst3_main_bus_preserves_every_channel(monkeypatch, channels):
    model = VST3Model(monkeypatch, (channels,), (channels,))
    plugin = public_plugin(model.backend)
    before = plugin.audio_buses()
    assert before["outputs"][0]["channels"] == channels
    assert before["outputs"][0]["active"] is None
    plugin.prepare(48000, 17, channels)
    data = np.arange(channels * 37, dtype=np.float32).reshape(channels, 37)
    np.testing.assert_array_equal(plugin.process(data), data)
    assert plugin.audio_buses()["outputs"][0]["active"]
    assert model.blocks == [17, 17, 3]


def test_vst3_configurable_bus_is_read_back_after_negotiation(monkeypatch):
    model = VST3Model(monkeypatch, (2,), (2,), fixed=False)
    model.backend.prepare(48000, 64, 6)
    assert model.negotiations[-1] == {0: [63], 1: [63]}
    assert model.backend.audio_buses()["outputs"][0]["channels"] == 6


def test_vst3_metadata_omits_speaker_mask_inconsistent_with_channel_count(monkeypatch):
    model = VST3Model(monkeypatch, (2,), (2,))
    monkeypatch.setattr(model.backend, "_arrangement", lambda direction, index: 63)
    layout = model.backend.audio_buses()
    assert layout["outputs"][0]["channels"] == 2
    assert layout["outputs"][0]["arrangement"] is None


@pytest.mark.parametrize("lie", [False, True])
def test_vst3_rejected_or_falsely_accepted_surround_layout_fails(monkeypatch, lie):
    model = VST3Model(monkeypatch, (2,), (2,), lie=lie)
    with pytest.raises(AudioHostError, match="layout"):
        model.backend.prepare(48000, 64, 6)
    assert not model.backend.prepared


def test_vst3_keeps_native_custom_speaker_positions_and_validates_explicit_mask(monkeypatch):
    model = VST3Model(monkeypatch, (), (6,))
    custom = 0x1F | (1 << 11)
    model.masks[1][0] = custom
    model.backend.prepare(48000, 64, 6)
    assert model.backend.audio_buses()["outputs"][0]["arrangement"] == custom
    with pytest.raises(AudioHostError, match="layout"):
        model.backend.prepare(48000, 64, 6, output_buses={0: {"channels": 6, "arrangement": 63}})


def test_vst3_independent_inputs_outputs_and_disabled_buses(monkeypatch):
    model = VST3Model(monkeypatch, (6, 2), (6, 2, 4))
    plugin = public_plugin(model.backend)
    plugin.prepare(48000, 17, 6, input_buses={0: 6, 1: 2}, output_buses={0: 6, 1: 2})
    main = np.arange(6 * 37, dtype=np.float32).reshape(6, 37)
    side = np.full((2, 37), 0.25, np.float32)
    output = plugin.process_buses({0: main, 1: side})
    np.testing.assert_array_equal(output[0], main)
    np.testing.assert_array_equal(output[1], side)
    assert output.keys() == {0, 1}
    assert model.active[0, 0, 1] and not model.active[0, 1, 2]
    output = plugin.process_buses({0: main})
    np.testing.assert_array_equal(output[1], 0)
    plugin.prepare(48000, 17, 6, input_buses={0: 6}, output_buses={0: 6})
    assert not model.active[0, 0, 1]


def test_vst3_multibus_instrument_schedules_notes_once_across_blocks(monkeypatch):
    model = VST3Model(monkeypatch, (), (6, 2, 4))
    plugin = public_plugin(model.backend)
    plugin.prepare(48000, 17, 6, output_buses={0: 6, 1: 2, 2: 4})
    output = plugin.process_buses(
        frames=51, midi=[MidiNote(60, 0.5, sample_offset=10), MidiNote(60, 0, sample_offset=40)]
    )
    for index, channels in ((0, 6), (1, 2), (2, 4)):
        expected = np.zeros((channels, 51), np.float32)
        expected[:, 10:40] = 0.5 * (index + 1)
        np.testing.assert_array_equal(output[index], expected)
    assert model.blocks == [17, 17, 17]


def test_public_bus_shapes_indices_and_lengths_are_checked(monkeypatch):
    model = VST3Model(monkeypatch, (6, 2), (6, 2))
    plugin = public_plugin(model.backend)
    plugin.prepare(48000, 17, 6, input_buses={0: 6, 1: 2}, output_buses={0: 6, 1: 2})
    for data, frames in [
        ({1: np.zeros((1, 4))}, None),
        ({3: np.zeros((2, 4))}, None),
        ({0: np.zeros((6, 4)), 1: np.zeros((2, 5))}, None),
        ({}, None),
    ]:
        with pytest.raises(ValueError):
            plugin.process_buses(data, frames=frames)
    empty = plugin.process_buses(frames=0)
    assert empty[0].shape == (6, 0) and empty[1].shape == (2, 0)
    assert not model.blocks


def test_reconfiguration_preserves_enabled_auxiliary_buses_and_query_results_are_copies(
    monkeypatch,
):
    model = VST3Model(monkeypatch, (6,), (6, 2))
    plugin = public_plugin(model.backend)
    plugin.prepare(48000, 17, 6, output_buses={0: 6, 1: 2})
    layout = plugin.audio_buses()
    layout["outputs"][0]["channels"] = 1
    assert plugin.process_buses(frames=0)[0].shape == (6, 0)
    plugin.process(np.zeros((6, 20), np.float32), sample_rate=44100)
    assert plugin._setup[0] == 44100
    assert plugin.process_buses(frames=0).keys() == {0, 1}


def test_implicit_main_width_change_retains_auxiliary_bus_and_replaces_old_speaker_mask(
    monkeypatch,
):
    model = VST3Model(monkeypatch, (6,), (6, 2), fixed=False)
    plugin = public_plugin(model.backend)
    plugin.prepare(48000, 17, 6, output_buses={0: {"channels": 6, "arrangement": 63}, 1: 2})
    source = np.arange(8 * 20, dtype=np.float32).reshape(8, 20)
    np.testing.assert_array_equal(plugin.process(source), source)
    assert plugin.process_buses(frames=0).keys() == {0, 1}
    assert plugin.audio_buses()["outputs"][0]["arrangement"] == 0x63F
