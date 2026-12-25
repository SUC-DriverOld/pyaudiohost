"""Native tests run only when compatible effect binaries are installed."""

import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from pyaudiohost import PluginChain, find_plugin_paths, inspect_plugin, load_plugin, scan_plugins


def available(names):
    configured = os.environ.get("PYAUDIOHOST_TEST_PLUGINS", "")
    paths = configured.split(os.pathsep) if configured else find_plugin_paths()
    return [path for path in paths if any(name in str(path).lower() for name in names)]


EQ_PATHS = available(["fabfilter pro-q 4."])
LIMITERS = available(["fabfilter pro-l 2."])
OZONE_PATHS = available(["ozone 12"])
WAVE_SHELLS = [path for path in available(["waveshell"]) if Path(path).suffix.lower() == ".vst3"]


def audio(frames=4099):
    time = np.arange(frames) / 48000
    return np.stack(
        (0.02 * np.sin(2 * np.pi * 220 * time + 0.4), 0.03 * np.sin(2 * np.pi * 337 * time + 0.7))
    ).astype(np.float32)


@pytest.mark.parametrize("path", EQ_PATHS or [None], ids=str)
def test_native_eq_parameters_state_and_array_render(path):
    if path is None:
        pytest.skip("Install FabFilter Pro-Q 4 or set PYAUDIOHOST_TEST_PLUGINS")
    descriptions = inspect_plugin(path)
    assert descriptions and not descriptions[0].is_instrument
    source = audio()
    with load_plugin(descriptions[0]) as plugin:
        plugin.prepare(48000, 256, 2)
        state = plugin.save_state()
        baseline = plugin.process(source)
        np.testing.assert_allclose(baseline, source, rtol=0, atol=1e-6)
        output_level = next(
            item for item in plugin.parameters() if item["name"].lower() == "output level"
        )
        plugin.set_parameter(output_level["id"], 0.25)
        changed = plugin.process(source)
        assert np.max(np.abs(changed - baseline)) > 0.001
        plugin.load_state(state)
        restored = plugin.process(source)
        np.testing.assert_allclose(restored, baseline, rtol=0, atol=1e-6)
        with PluginChain([plugin], block_size=256) as chain:
            progress = []
            rendered = chain.render(source, progress=progress.append)
            np.testing.assert_allclose(rendered, source, rtol=0, atol=1e-6)
            assert progress[0] == 0 and progress[-1] == 1
        assert not plugin.closed


@pytest.mark.parametrize("path", LIMITERS or [None], ids=str)
def test_native_delayed_render_preserves_length_and_last_frames(path):
    if path is None:
        pytest.skip("Install FabFilter Pro-L 2 or set PYAUDIOHOST_TEST_PLUGINS")
    source = audio()
    with PluginChain([path], block_size=256) as chain:
        assert chain.latency_samples > 256
        result = chain.render(source)
        assert result.shape == source.shape and np.isfinite(result).all()
        assert np.max(np.abs(result[:, -32:])) > 0.001
        assert np.max(np.abs(result[:, :32])) > 0.001
        np.testing.assert_allclose(result, source, rtol=0, atol=3e-4)


@pytest.mark.parametrize("path", OZONE_PATHS or [None], ids=str)
def test_native_ozone_prepare_process_state_and_render(path):
    # Ozone uses the SDK default setProcessing(), which returns kNotImplemented.
    if path is None:
        pytest.skip("Install Ozone 12 or set PYAUDIOHOST_TEST_PLUGINS")
    source = audio(8197)
    with PluginChain([path], block_size=256, mode="dedicated") as chain:
        plugin = chain.plugins[0]
        worker_process = plugin._worker._process
        assert plugin.parameters()
        state = plugin.save_state()
        assert state
        plugin.load_state(state)
        streamed = chain.process(source)
        assert streamed.shape == source.shape and np.isfinite(streamed).all()
        progress = []
        rendered = chain.render(source, progress=progress.append)
        assert rendered.shape == source.shape and np.isfinite(rendered).all()
        assert np.max(np.abs(rendered)) > 1e-6
        assert progress[0] == 0 and progress[-1] == 1
    assert worker_process.exitcode == 0


@pytest.mark.hardware
@pytest.mark.skipif(sys.platform != "win32", reason="Windows GUI shutdown regression")
@pytest.mark.parametrize(
    "path",
    [p for p in OZONE_PATHS if Path(p).name.lower() in ("ozone 12.vst3", "ozone 12 maximizer.vst3")]
    or [None],
    ids=str,
)
def test_native_ozone_editor_reopens_and_worker_exits_cleanly(path):
    if path is None:
        pytest.skip("Install Ozone 12 or set PYAUDIOHOST_TEST_PLUGINS")
    with PluginChain([path], mode="dedicated") as chain:
        plugin = chain.plugins[0]
        worker_process = plugin._worker._process
        plugin.open_editor()
        assert plugin.editor_is_open
        time.sleep(0.1)
        plugin.close_editor()
        assert not plugin.editor_is_open
        plugin.open_editor()
        assert plugin.editor_is_open
        result = chain.process(audio())
        assert np.isfinite(result).all()
    assert worker_process.exitcode == 0


@pytest.fixture(scope="module")
def waves_descriptions():
    if not WAVE_SHELLS:
        pytest.skip("Install a Waves VST3 WaveShell or set PYAUDIOHOST_TEST_PLUGINS")
    return [item for path in WAVE_SHELLS for item in inspect_plugin(path)]


def test_native_waves_shell_scan_lists_individual_effects(waves_descriptions):
    assert len(waves_descriptions) > 1
    result = scan_plugins(WAVE_SHELLS)
    expected = [item for item in waves_descriptions if not item.is_instrument]
    assert result.plugins == expected and not result.errors
    assert len({(item.path, item.id) for item in expected}) == len(expected)


@pytest.mark.parametrize("name", ["CLA-76 Mono", "CLA-76 Stereo", "API-2500 Stereo", "NS1 Stereo"])
def test_native_waves_selected_class_state_and_render(waves_descriptions, name):
    description = next((item for item in waves_descriptions if item.name == name), None)
    if description is None:
        pytest.skip(f"Install Waves {name}")
    source = audio(2049)
    with PluginChain([description], block_size=256, mode="dedicated") as chain:
        plugin = chain.plugins[0]
        process = plugin._worker._process
        assert plugin.description.id == description.id
        assert plugin.name == name
        assert plugin.parameters()
        state = plugin.save_state()
        assert state
        plugin.load_state(state)
        streamed = chain.process(source)
        assert streamed.shape == source.shape and np.isfinite(streamed).all()
        progress = []
        rendered = chain.render(source, progress=progress.append)
        assert rendered.shape == source.shape and np.isfinite(rendered).all()
        assert np.max(np.abs(rendered)) > 1e-6
        assert progress[0] == 0 and progress[-1] == 1
    assert process.exitcode == 0
