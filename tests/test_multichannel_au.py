"""Audio Unit bus formats, independent input callbacks, and wide buffer lists."""

import ctypes as C
from types import SimpleNamespace

import numpy as np
import pytest

from pyaudiohost import AudioHostError, MidiNote
from pyaudiohost.backends import au


class AUModel:
    def __init__(self, inputs=(6,), outputs=(6,), *, fixed=True):
        self.widths = {1: list(inputs), 2: list(outputs)}
        self.fixed = fixed
        self.renders, self.midi = [], []
        backend = au.AUBackend.__new__(au.AUBackend)
        backend.description = {"is_instrument": not inputs}
        backend.unit, backend.prepared = None, False
        backend._get, backend._set = self.get, self.set
        backend.timing = lambda: {"latency": 0, "tail": 0}
        backend._input_callback = au.RENDER(backend._render_input)
        backend.au = SimpleNamespace(
            AudioUnitInitialize=lambda unit: 0,
            AudioUnitUninitialize=lambda unit: 0,
            AudioUnitRender=self.render,
            MusicDeviceMIDIEvent=lambda unit, *args: self.midi.append(args) or 0,
        )
        self.backend = backend

    def get(self, prop, ctype, scope=0, element=0):
        if prop == 11:
            return au.U(len(self.widths[scope]))
        if prop == 8:
            return au.StreamFormat(
                48000, au.fourcc("lpcm"), 41, 4, 1, 4, self.widths[scope][element], 32, 0
            )
        raise AssertionError(prop)

    def set(self, prop, value, scope=0, element=0, required=True):
        if prop == 11:
            if required and value.value > len(self.widths[scope]):
                raise AudioHostError("Bus count is fixed")
            return 0
        if prop == 8:
            if self.fixed and value.channels != self.widths[scope][element]:
                raise AudioHostError("Unsupported channel layout")
            self.widths[scope][element] = value.channels
        return 0

    def render(self, unit, flags, timestamp, bus, frames, buffers):
        self.renders.append((bus, C.cast(timestamp, C.POINTER(au.Timestamp)).contents.sample_time))
        inputs = {}
        for index, channels in enumerate(self.widths[1]):
            audio = np.zeros((channels, frames), np.float32)
            source = au.BufferList()
            source.count = channels
            for channel in range(channels):
                source.buffers[channel] = au.Buffer(1, frames * 4, audio[channel].ctypes.data)
            assert (
                self.backend._render_input(None, flags, timestamp, index, frames, C.pointer(source))
                == 0
            )
            inputs[index] = audio
        output = C.cast(buffers, C.POINTER(au.BufferList)).contents
        for channel in range(output.count):
            data = np.ctypeslib.as_array(
                C.cast(output.buffers[channel].data, C.POINTER(C.c_float)), shape=(frames,)
            )
            data[:] = (
                inputs[bus][channel] if bus in inputs and channel < len(inputs[bus]) else bus + 1
            )
        return 0


@pytest.mark.parametrize("channels", [6, 8, 16, 64])
def test_au_wide_main_bus_preserves_all_samples(channels):
    model = AUModel((channels,), (channels,))
    model.backend.prepare(48000, 64, channels)
    audio = np.arange(channels * 37, dtype=np.float32).reshape(channels, 37)
    np.testing.assert_array_equal(model.backend.process(audio), audio)
    assert model.backend.audio_buses()["outputs"][0]["channels"] == channels


def test_au_independent_inputs_and_outputs_share_timestamp_and_do_not_cross_mix():
    model = AUModel((6, 2), (6, 2, 4))
    backend = model.backend
    backend.prepare(48000, 64, 6, input_buses={0: 6, 1: 2}, output_buses={0: 6, 1: 2})
    inputs = {0: np.full((6, 32), 0.25, np.float32), 1: np.full((2, 32), 0.75, np.float32)}
    output = backend.process_buses(inputs, 32, position=123)
    np.testing.assert_array_equal(output[0], inputs[0])
    np.testing.assert_array_equal(output[1], inputs[1])
    assert model.renders == [(0, 123), (1, 123)]
    assert not backend.audio_buses()["outputs"][2]["active"]
    output = backend.process_buses({0: inputs[0]}, 32)
    np.testing.assert_array_equal(output[1], 0)


def test_au_notes_are_sent_once_before_rendering_multiple_outputs():
    model = AUModel((), (2, 4))
    model.backend.prepare(48000, 64, 2, output_buses={0: 2, 1: 4})
    output = model.backend.process_buses({}, 32, midi=[MidiNote(60, 0.5, sample_offset=10)])
    assert model.midi == [(0x90, 60, 64, 10)]
    assert output[0].shape == (2, 32) and output[1].shape == (4, 32)


def test_au_rejects_an_unsupported_multichannel_request_without_stereo_fallback():
    model = AUModel((2,), (2,))
    with pytest.raises(AudioHostError, match="layout"):
        model.backend.prepare(48000, 64, 6)
    assert not model.backend.prepared


def test_au_input_callback_checks_wide_buffer_bounds():
    model = AUModel((6,), (6,))
    model.backend.prepare(48000, 64, 6)
    model.backend._bus_audio = {0: np.zeros((6, 64), np.float32)}
    buffers = au.BufferList()
    buffers.count = 7
    assert model.backend._render_input(None, None, None, 0, 32, C.pointer(buffers)) == -50
    buffers.count = 1
    buffers.buffers[0].channels = 2
    assert model.backend._render_input(None, None, None, 0, 32, C.pointer(buffers)) == -50
    assert model.backend._render_input(None, None, None, 0, 65, C.pointer(buffers)) == -50
