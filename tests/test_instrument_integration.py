"""Native instrument output; optional VST3 fixture from the reference Rust host."""

import os
import sys

import numpy as np
import pytest

from pyaudiohost import MidiNote, Plugin, inspect_plugin


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS system AU instrument")
def test_system_au_instrument_generates_audio_and_releases_a_note():
    descriptions = inspect_plugin("au:aumu:dls :appl")
    if not descriptions:
        pytest.skip("DLSMusicDevice is not registered")
    with Plugin(descriptions[0]) as plugin:
        assert plugin.description.is_instrument
        plugin.prepare(48000, 256, 2)
        source = np.zeros((2, 24000), np.float32)
        output = plugin.process(source, midi=[MidiNote(60, 0.8, sample_offset=256)])
        assert output.shape == source.shape and np.isfinite(output).all()
        np.testing.assert_allclose(output[:, :256], 0, atol=1e-7)
        peak = np.max(np.abs(output))
        assert peak > 1e-4
        released = plugin.process(
            np.zeros((2, 96000), np.float32), position=24000, midi=[MidiNote(60, 0)]
        )
        assert np.max(np.abs(released[:, -2048:])) < peak * 0.01


def test_vst3_fixture_zero_inputs_stereo_notes_and_native_block_offsets():
    path = os.environ.get("PYAUDIOHOST_TEST_INSTRUMENT_VST3")
    if not path:
        pytest.skip("Set PYAUDIOHOST_TEST_INSTRUMENT_VST3 to the reference Fixture.vst3")
    description = next(item for item in inspect_plugin(path) if item.name == "Fixture Synth")
    with Plugin(description) as plugin:
        plugin.prepare(48000, 32, 2)
        source = np.full((2, 96), 9, np.float32)
        result = plugin.process(
            source, midi=[MidiNote(60, 0.75, sample_offset=50), MidiNote(60, 0, sample_offset=85)]
        )
        expected = np.zeros_like(source)
        expected[:, 50:85] = 0.75
        np.testing.assert_array_equal(result, expected)
        # Events are consumed once; a held note persists into subsequent calls.
        held = plugin.process(source, midi=[MidiNote(62, 0.5, sample_offset=10)])
        np.testing.assert_array_equal(held[:, :10], 0)
        np.testing.assert_array_equal(held[:, 10:], 0.5)
        np.testing.assert_array_equal(plugin.process(source), 0.5)
        np.testing.assert_array_equal(plugin.process(source, midi=[MidiNote(62, 0)]), 0)
    assert plugin._worker._process.exitcode == 0
