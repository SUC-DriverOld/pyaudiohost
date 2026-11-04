"""VST2 fixed pin layouts, wide audio and independent synth output pins."""

import ctypes as C

import numpy as np
import pytest

from pyaudiohost import AudioHostError
from pyaudiohost.backends import vst2


def backend_with_pins(inputs, outputs):
    calls = []

    @vst2.CALLBACK
    def dispatch(effect, opcode, index, value, pointer, option):
        calls.append((opcode, value))
        return 0

    @vst2.PROCESS
    def process(effect, source, target, frames):
        for channel in range(outputs):
            for frame in range(frames):
                target[channel][frame] = source[channel][frame] if channel < inputs else channel + 1

    effect = vst2.AEffect(
        inputs=inputs, outputs=outputs, dispatcher=dispatch, process_replacing=process
    )
    backend = vst2.VST2Backend.__new__(vst2.VST2Backend)
    backend.effect, backend.time = C.pointer(effect), vst2.TimeInfo()
    backend.description = {"is_instrument": not inputs}
    backend.prepared = False
    return backend, effect, calls


@pytest.mark.parametrize("channels", [6, 8, 32, 64])
def test_vst2_fixed_multichannel_pins_preserve_all_samples(channels):
    backend, _effect, _calls = backend_with_pins(channels, channels)
    backend.prepare(48000, 64, channels)
    data = np.arange(channels * 37, dtype=np.float32).reshape(channels, 37)
    np.testing.assert_array_equal(backend.process(data), data)
    assert backend.audio_buses()["outputs"][0]["channels"] == channels


def test_vst2_rejects_incompatible_width_or_fake_bus_without_starting_dsp():
    backend, _effect, calls = backend_with_pins(2, 2)
    for options in [{"channels": 6}, {"channels": 2, "output_buses": {1: 2}}]:
        with pytest.raises(AudioHostError):
            backend.prepare(48000, 64, **options)
        assert not backend.prepared and (12, 1) not in calls


def test_vst2_synth_multi_output_pins_are_preserved_in_one_raw_bus():
    backend, _effect, _calls = backend_with_pins(0, 16)
    backend.prepare(48000, 64, 16)
    output = backend.process_buses({}, 32)
    assert output.keys() == {0}
    for channel in range(16):
        np.testing.assert_array_equal(output[0][channel], channel + 1)


def test_vst2_detects_pin_count_changes_before_native_processing():
    backend, effect, _calls = backend_with_pins(6, 6)
    backend.prepare(48000, 64, 6)
    effect.outputs = 8
    with pytest.raises(AudioHostError, match="layout changed"):
        backend.process(np.zeros((6, 32), np.float32))
