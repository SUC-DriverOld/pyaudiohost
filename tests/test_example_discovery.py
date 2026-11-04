"""Named shell choices in the standalone player, without audio/UI dependencies."""

import importlib.util
from pathlib import Path

import pytest

from pyaudiohost import AudioHostError, PluginDescription

_spec = importlib.util.spec_from_file_location(
    "player_plugin_catalog", Path(__file__).resolve().parents[1] / "examples/_plugin_catalog.py"
)
catalog = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(catalog)


@pytest.fixture(autouse=True)
def windows_catalog(monkeypatch):
    monkeypatch.setattr(catalog.sys, "platform", "win32")


def description(path, identifier, name, *, instrument=False):
    return PluginDescription(identifier, name, str(path), "vst3", "Waves", is_instrument=instrument)


def test_discovery_expands_shell_and_preserves_exact_class_ids(monkeypatch):
    shell = Path("/plugins/WaveShell1-VST3 16.0_x64.vst3")
    ordinary = Path("/plugins/Equalizer.vst3")
    aax = Path("/plugins/WaveShell.aaxplugin")
    effects = [
        description(shell, "mono", "Compressor Mono"),
        description(shell, "stereo", "Compressor Stereo"),
    ]
    instruments = [description(shell, "instrument", "Synth", instrument=True)]
    inspected = []

    def inspect(path):
        inspected.append(path)
        return effects + instruments

    monkeypatch.setattr(catalog, "find_plugin_paths", lambda: [shell, ordinary, aax])
    monkeypatch.setattr(catalog, "inspect_plugin", inspect)
    choices, errors = catalog.discover_plugin_choices()
    assert inspected == [shell]
    assert not errors
    assert set(choices.values()) == {str(ordinary), *effects}
    assert any("Compressor Stereo" in label and "Waves" in label for label in choices)
    target = next(
        item
        for item in choices.values()
        if isinstance(item, PluginDescription) and "Stereo" in item.name
    )
    assert target.id == "stereo" and target.path == str(shell)


def test_failed_shell_stays_selectable_and_does_not_hide_other_paths(monkeypatch):
    shell, ordinary = Path("WaveShell.vst3"), Path("Other.vst3")
    monkeypatch.setattr(catalog, "find_plugin_paths", lambda: [shell, ordinary])

    def failed(path):
        raise AudioHostError("shell inspection timed out")

    monkeypatch.setattr(catalog, "inspect_plugin", failed)
    choices, errors = catalog.discover_plugin_choices()
    assert set(choices.values()) == {str(shell), str(ordinary)}
    assert errors == {str(shell): "shell inspection timed out"}


def test_duplicate_display_names_keep_distinct_native_classes():
    first = description("Shell.vst3", "first", "Effect")
    second = description("Shell.vst3", "second", "Effect")
    choices = catalog.choice_labels([first, second, first])
    assert len(choices) == 2
    assert set(choices.values()) == {first, second}
    assert all("Effect" in label for label in choices)


def test_arbitrary_module_inspection_keeps_multiple_effects(monkeypatch):
    path = Path("Factory.vst3")
    effects = [description(path, "one", "First"), description(path, "two", "Second")]
    monkeypatch.setattr(catalog, "inspect_plugin", lambda candidate: effects)
    assert catalog.inspect_effects(path) == effects


def test_instrument_only_module_reports_no_supported_effects(monkeypatch):
    instrument = description("Synth.vst3", "synth", "Synth", instrument=True)
    monkeypatch.setattr(catalog, "inspect_plugin", lambda path: [instrument])
    with pytest.raises(AudioHostError, match="No audio effect classes"):
        catalog.inspect_effects("Synth.vst3")


def test_registered_audio_units_use_named_descriptions(monkeypatch):
    effect = PluginDescription("au:aufx:dely:appl", "Delay", "au:aufx:dely:appl", "au")
    monkeypatch.setattr(catalog.sys, "platform", "darwin")
    monkeypatch.setattr(catalog, "find_plugin_paths", list)
    monkeypatch.setattr(
        catalog, "inspect_plugin", lambda path: [effect] if path == "au:system" else []
    )
    choices, errors = catalog.discover_plugin_choices()
    assert list(choices.values()) == [effect] and not errors
    assert next(iter(choices)).startswith("Delay (AU)")


def test_instrument_discovery_filters_effects_and_keeps_exact_native_classes(monkeypatch):
    path = Path("Synth.vst3")
    effect = description(path, "effect", "Effect")
    synth = description(path, "synth", "Synth", instrument=True)
    monkeypatch.setattr(catalog, "find_plugin_paths", lambda: [path, Path("Probe.aaxplugin")])
    monkeypatch.setattr(catalog, "inspect_plugin", lambda path: [effect, synth])
    choices, errors = catalog.discover_instrument_choices()
    assert list(choices.values()) == [synth] and not errors
    assert catalog.inspect_instruments(path) == [synth]


def test_instrument_picker_excludes_au_file_generators(monkeypatch):
    synth = PluginDescription(
        "au:aumu:dls :appl", "Piano", "au:aumu:dls :appl", "au", is_instrument=True
    )
    generator = PluginDescription(
        "au:augn:afpl:appl", "File Player", "au:augn:afpl:appl", "au", is_instrument=True
    )
    monkeypatch.setattr(catalog, "inspect_plugin", lambda path: [synth, generator])
    assert catalog.inspect_instruments("au:system") == [synth]
