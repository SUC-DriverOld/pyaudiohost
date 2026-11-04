"""Optional installed AU and compiled VST3 multichannel/multi-output checks."""

import os
import sys
from pathlib import Path

import numpy as np
import pytest

from pyaudiohost import AudioHostError, MidiNote, Plugin, PluginChain, inspect_plugin


@pytest.mark.skipif(sys.platform != "darwin", reason="Installed macOS AU effect")
@pytest.mark.parametrize("channels", [6, 8, 16])
def test_native_au_eq_preserves_each_surround_channel_and_chain_state(channels):
    path = Path("/Library/Audio/Plug-Ins/Components/FabFilter Pro-Q 4.component")
    if not path.exists():
        pytest.skip("Install FabFilter Pro-Q 4 AU")
    frames = 1091
    source = np.stack(
        [0.01 * np.sin(np.arange(frames) * (channel + 1) * 0.007) for channel in range(channels)]
    ).astype(np.float32)
    with PluginChain([path], channels=channels, block_size=256) as chain:
        plugin = chain.plugins[0]
        assert plugin.audio_buses()["outputs"][0]["channels"] == channels
        np.testing.assert_allclose(chain.render(source), source, atol=1e-6, rtol=0)
        state = chain.save_state()
        chain.load_state(state)
        assert chain.channels == channels
        np.testing.assert_allclose(chain.render(source), source, atol=1e-6, rtol=0)


@pytest.fixture
def multibus_description():
    path = os.environ.get("PYAUDIOHOST_TEST_MULTICHANNEL_VST3")
    if not path:
        pytest.skip("Set PYAUDIOHOST_TEST_MULTICHANNEL_VST3 to the multibus VST3 fixture")
    return next(item for item in inspect_plugin(path) if item.is_instrument)


def test_native_vst3_multibus_notes_and_offline_render_preserve_output_identity(
    multibus_description,
):
    with Plugin(multibus_description) as plugin:
        info = plugin.audio_buses()
        assert [item["channels"] for item in info["outputs"]] == [6, 2, 4]
        plugin.prepare(48000, 32, 6, output_buses={0: 6, 1: 2, 2: 4})
        notes = [MidiNote(60, 0.5, sample_offset=10), MidiNote(60, 0, sample_offset=85)]
        output = plugin.process_buses(frames=96, midi=notes)
        for index, channels in [(0, 6), (1, 2), (2, 4)]:
            expected = np.zeros((channels, 96), np.float32)
            expected[:, 10:85] = 0.5 * (index + 1)
            np.testing.assert_array_equal(output[index], expected)
        progress = []
        output = plugin.render_buses(
            96 / 48000, midi=notes, tail_seconds=0, progress=progress.append
        )
        assert progress[0] == 0 and progress[-1] == 1 and progress == sorted(progress)
        for index, channels in [(0, 6), (1, 2), (2, 4)]:
            expected = np.zeros((channels, 96), np.float32)
            expected[:, 10:85] = 0.5 * (index + 1)
            np.testing.assert_array_equal(output[index], expected)
        selected = plugin.render(96 / 48000, midi=notes, tail_seconds=0, output_bus=2)
        np.testing.assert_array_equal(selected, output[2])
        assert not plugin.closed


def test_native_vst3_surround_main_and_explicit_bus_activation(multibus_description):
    with Plugin(multibus_description) as plugin:
        with pytest.raises(AudioHostError, match="layout"):
            plugin.prepare(48000, 32, 2)
        plugin.prepare(48000, 32, 6)
        assert [item["active"] for item in plugin.audio_buses()["outputs"]] == [True, False, False]
        data = plugin.process(np.zeros((6, 64), np.float32), midi=[MidiNote(60, 0.25)])
        np.testing.assert_array_equal(data, 0.25)
        plugin.prepare(48000, 32, 6, output_buses={1: 2, 2: 4})
        assert [item["active"] for item in plugin.audio_buses()["outputs"]] == [False, True, True]
        assert plugin.process_buses(frames=32).keys() == {1, 2}
        with pytest.raises(AudioHostError, match="disabled"):
            plugin.process(np.zeros((6, 32), np.float32))
