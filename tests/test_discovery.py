import sys

import pytest

from pyaudiohost import UnsupportedFormatError, find_plugin_paths, load_plugin
from pyaudiohost.discovery import inspect_plugin, plugin_format, scan_plugins


@pytest.mark.parametrize(
    "path,format",
    [
        ("effect.vst3", "vst3"),
        ("effect.dll", "vst2"),
        ("effect.so", "vst2"),
        ("effect.vst", "vst2"),
        ("effect.component", "au"),
        ("au:aufx:dely:appl", "au"),
        ("effect.aaxplugin", "aax"),
    ],
)
def test_format(path, format):
    assert plugin_format(path) == format


def test_bundle_discovery_stops_at_bundle_and_deduplicates(tmp_path):
    bundle = tmp_path / "Effect.vst3"
    binary = bundle / "Contents" / "x86_64-win" / "Effect.vst3"
    binary.parent.mkdir(parents=True)
    binary.touch()
    (tmp_path / "Effect.aaxplugin").mkdir()
    vst2 = tmp_path / (
        "Effect.dll"
        if sys.platform == "win32"
        else "Effect.vst"
        if sys.platform == "darwin"
        else "Effect.so"
    )
    vst2.touch()
    found = find_plugin_paths([tmp_path, tmp_path, bundle])
    assert set(found) == {bundle, tmp_path / "Effect.aaxplugin", vst2}
    assert binary not in found


def test_aax_is_explicitly_probe_only(tmp_path):
    path = tmp_path / "Effect.aaxplugin"
    path.mkdir()
    with pytest.raises(UnsupportedFormatError, match="reserved"):
        load_plugin(path)
    with pytest.raises(UnsupportedFormatError, match="probe_aax"):
        inspect_plugin(path)
    result = scan_plugins(tmp_path)
    assert result.plugins == [] and result.errors == {} and result.aax_reports == {}


def test_scan_reports_errors_without_stopping(tmp_path, monkeypatch):
    from pyaudiohost import AudioHostError, PluginDescription, discovery

    first = tmp_path / "bad.vst3"
    second = tmp_path / "good.vst3"
    first.mkdir()
    second.mkdir()

    def inspect(path, **kwargs):
        if path == first:
            raise AudioHostError("bad native module")
        return [PluginDescription("vst3:0", "Good", str(path), "vst3")]

    monkeypatch.setattr(discovery, "inspect_plugin", inspect)
    result = scan_plugins(tmp_path)
    assert len(result.plugins) == 1 and result.plugins[0].name == "Good"
    assert str(first) in result.errors


def test_scan_keeps_all_effect_classes_from_one_shell(tmp_path, monkeypatch):
    from pyaudiohost import PluginDescription, discovery

    shell = tmp_path / "WaveShell.vst3"
    shell.touch()
    effects = [
        PluginDescription("vst3:mono", "Effect Mono", str(shell), "vst3"),
        PluginDescription("vst3:stereo", "Effect Stereo", str(shell), "vst3"),
    ]
    instrument = PluginDescription("vst3:synth", "Synth", str(shell), "vst3", is_instrument=True)
    monkeypatch.setattr(discovery, "inspect_plugin", lambda path, **kwargs: effects + [instrument])
    result = scan_plugins(shell)
    assert result.plugins == effects and not result.errors
    assert scan_plugins(shell, include_instruments=True).plugins == effects + [instrument]
