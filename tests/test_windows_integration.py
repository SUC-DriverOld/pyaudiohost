"""Installed Windows plugins exercising offline instruments and native audio buses."""

import sys
import threading
from pathlib import Path

import numpy as np
import pytest

from pyaudiohost import AudioHostError, MidiNote, Plugin, PluginChain

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Installed Windows VST plugins")
EQ = Path(r"C:\Program Files\Common Files\VST3\FabFilter\FabFilter Pro-Q 4.vst3")
SYNTHS = [
    Path(r"C:\Program Files\Common Files\VST3\FabFilter\FabFilter One.vst3"),
    Path(r"C:\Program Files\VstPlugins\FabFilter\FabFilter One.dll"),
]


def require_plugin(path):
    if not path.exists():
        pytest.skip(f"Install {path.name} in {path.parent}")
    return path


def source_audio(channels, frames):
    return np.stack(
        [0.01 * np.sin(np.arange(frames) * (channel + 1) * 0.013) for channel in range(channels)]
    ).astype(np.float32)


@pytest.mark.parametrize("channels", [6, 8])
def test_windows_vst3_surround_stream_render_and_chain_restore(channels):
    source = source_audio(channels, 1501)
    with PluginChain([require_plugin(EQ)], channels=channels, block_size=127) as chain:
        plugin = chain.plugins[0]
        assert plugin.audio_buses()["outputs"][0]["channels"] == channels
        np.testing.assert_allclose(chain.process(source), source, atol=1e-6, rtol=0)
        progress = []
        np.testing.assert_allclose(
            chain.render(source, progress=progress.append), source, atol=1e-6, rtol=0
        )
        assert progress[0] == 0 and progress[-1] == 1 and progress == sorted(progress)
        state = chain.save_state()
        chain.load_state(state)
        assert chain.channels == channels
        np.testing.assert_allclose(chain.render(source), source, atol=1e-6, rtol=0)


@pytest.mark.parametrize("channels", [2, 6])
def test_windows_vst3_independent_sidechain_preserves_main_bus(channels):
    source = source_audio(channels, 513)
    with Plugin(require_plugin(EQ)) as plugin:
        plugin.prepare(
            48000, 127, channels, input_buses={0: channels, 1: channels}, output_buses={0: channels}
        )
        assert [bus["active"] for bus in plugin.audio_buses()["inputs"]] == [True, True]
        outputs = plugin.process_buses({0: source, 1: np.full_like(source, 0.125)})
        assert outputs.keys() == {0}
        np.testing.assert_allclose(outputs[0], source, atol=1e-6, rtol=0)
        plugin.prepare(48000, 127, channels)
        assert [bus["active"] for bus in plugin.audio_buses()["inputs"]] == [True, False]
        np.testing.assert_allclose(plugin.process(source), source, atol=1e-6, rtol=0)


@pytest.mark.parametrize("path", SYNTHS, ids=lambda path: path.suffix)
def test_windows_instrument_render_progress_cancellation_and_live_voice(path):
    with Plugin(require_plugin(path)) as plugin:
        plugin.prepare(48000, 127, 2)
        live = plugin.process(np.zeros((2, 512), np.float32), midi=[MidiNote(60, 0.5)])
        assert np.isfinite(live).all() and np.max(np.abs(live)) > 1e-5
        score = [MidiNote(67, 0.5, sample_offset=173), MidiNote(67, 0, sample_offset=4001)]
        progress = []
        output = plugin.render(0.1, midi=score, tail_seconds=0.05, progress=progress.append)
        assert output.shape == (2, 7200) and np.isfinite(output).all()
        assert np.max(np.abs(output)) > 1e-5
        assert progress[0] == 0 and progress[-1] == 1 and progress == sorted(progress)
        buses = plugin.render_buses(0.1, midi=score, tail_seconds=0)
        assert buses.keys() == {0} and buses[0].shape == (2, 4800)
        assert np.isfinite(buses[0]).all() and np.max(np.abs(buses[0])) > 1e-5
        cancel = threading.Event()

        def cancel_after_block(value):
            if 0 < value < 1:
                cancel.set()

        with pytest.raises(AudioHostError, match="cancelled"):
            plugin.render(
                0.1, midi=score, tail_seconds=0, progress=cancel_after_block, cancel=cancel
            )
        retry = plugin.render(0.02, midi=[MidiNote(62, 0.5)], tail_seconds=0)
        assert retry.shape == (2, 960) and np.isfinite(retry).all()
        assert np.max(np.abs(retry)) > 1e-5
        live = plugin.process(np.zeros((2, 512), np.float32), position=512)
        assert np.isfinite(live).all() and np.max(np.abs(live)) > 1e-5
        plugin.process(np.zeros((2, 127), np.float32), midi=[MidiNote(60, 0)])
        assert not plugin.closed
