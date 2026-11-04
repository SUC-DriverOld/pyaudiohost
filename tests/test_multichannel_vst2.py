"""VST2 fixed pin layouts, wide audio and independent synth output pins."""

import ctypes as C

import numpy as np
import pytest

from pyaudiohost import AudioHostError
from pyaudiohost.backends import vst2


def backend_with_pins(inputs, outputs, captured=None):
    calls = []

    @vst2.CALLBACK
    def dispatch(effect, opcode, index, value, pointer, option):
        calls.append((opcode, value))
        return 0

    @vst2.PROCESS
    def process(effect, source, target, frames):
        if captured is not None:
            captured.append(
                np.stack(
                    [
                        np.ctypeslib.as_array(source[i], shape=(frames,)).copy()
                        for i in range(inputs)
                    ]
                )
            )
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


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("inputs", [4, 6])
def test_vst2_legacy_mono_stereo_silences_extra_input_pins(channels, inputs):
    captured = []
    backend, _effect, _calls = backend_with_pins(inputs, 2, captured)
    backend.prepare(48000, 64, channels)
    source = np.arange(channels * 37, dtype=np.float32).reshape(channels, 37) / 100
    np.testing.assert_array_equal(backend.process(source), source)
    expected = np.zeros((inputs, 37), np.float32)
    expected[:2] = np.repeat(source, 2, axis=0) if channels == 1 else source
    np.testing.assert_array_equal(captured[0], expected)
    assert backend.audio_buses()["inputs"][0]["channels"] == inputs


def test_vst2_explicit_raw_input_pins_remain_exact_and_preserve_sidechain_data():
    captured = []
    backend, _effect, _calls = backend_with_pins(4, 2, captured)
    with pytest.raises(AudioHostError, match="layout"):
        backend.prepare(48000, 64, 2, input_buses={0: 2})
    backend.prepare(48000, 64, 2, input_buses={0: 4}, output_buses={0: 2})
    source = np.arange(4 * 37, dtype=np.float32).reshape(4, 37) / 100
    output = backend.process_buses({0: source}, 37)
    np.testing.assert_array_equal(captured[0], source)
    np.testing.assert_array_equal(output[0], source[:2])


@pytest.mark.parametrize("inputs, outputs, channels", [(6, 6, 2), (8, 6, 6), (2, 6, 2)])
def test_vst2_legacy_input_padding_does_not_truncate_surround_layouts(inputs, outputs, channels):
    backend, _effect, _calls = backend_with_pins(inputs, outputs)
    with pytest.raises(AudioHostError, match="layout"):
        backend.prepare(48000, 64, channels)
