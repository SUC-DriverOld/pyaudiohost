"""Demo-only plugin choices that preserve native class IDs inside shell modules."""

from __future__ import annotations

import sys
from pathlib import Path

from pyaudiohost import AudioHostError, PluginDescription, find_plugin_paths, inspect_plugin


def inspect_effects(path: str | Path) -> list[PluginDescription]:
    """Inspect all effect classes in a module without selecting an arbitrary child."""
    effects = [item for item in inspect_plugin(path) if not item.is_instrument]
    if not effects:
        raise AudioHostError(f"No audio effect classes were found in {path}")
    return effects


def inspect_instruments(path: str | Path) -> list[PluginDescription]:
    """Select instrument classes that accept notes, excluding AU file generators."""
    instruments = [
        item
        for item in inspect_plugin(path)
        if item.is_instrument and not item.id.startswith(("au:augn:", "au3:augn:"))
    ]
    if not instruments:
        raise AudioHostError(f"No MIDI instrument classes were found in {path}")
    return instruments


def discover_instrument_choices(cancel=None):
    """Enumerate registered AU instruments and inspect VST candidates off the UI thread."""
    items, errors = [], {}
    if sys.platform == "darwin":
        try:
            items.extend(inspect_instruments("au:system"))
        except AudioHostError as error:
            errors["au:system"] = str(error)
    for path in find_plugin_paths():
        if cancel is not None and cancel.is_set():
            break
        if path.suffix.lower() not in (".vst", ".vst3", ".dll", ".so"):
            continue
        try:
            # Effects are expected during discovery; they are simply omitted.
            items.extend(item for item in inspect_plugin(path) if item.is_instrument)
        except AudioHostError as error:
            errors[str(path)] = str(error)
    items.sort(key=lambda item: (item.name != "DLSMusicDevice", item.name.casefold()))
    return choice_labels(items), errors


def choice_labels(items: list[str | PluginDescription]) -> dict[str, str | PluginDescription]:
    """Map readable, unique labels back to paths or exact native descriptions."""
    choices = {}
    for item in items:
        if isinstance(item, PluginDescription):
            vendor = f" · {item.vendor}" if item.vendor else ""
            label = f"{item.name} ({item.format.upper()}){vendor} — {item.path}"
        else:
            label = item
        unique, index = label, 2
        while unique in choices:
            if choices[unique] == item:
                break
            unique = f"{label} [{index}]"
            index += 1
        choices[unique] = item
    return choices


def discover_plugin_choices() -> tuple[dict[str, str | PluginDescription], dict[str, str]]:
    """List candidates quickly and expand WaveShell classes in isolated workers.

    Ordinary candidates remain paths until requested. WaveShell modules expose
    many effects in one file, so enumerate their native descriptions up front.
    A failed shell remains selectable by path and its error is returned for display.
    Registered macOS Audio Units are also included by name.
    """
    paths = find_plugin_paths()
    paths.sort(
        key=lambda item: (
            "fabfilter" not in str(item).lower(),
            "pro-q 4" not in str(item).lower(),
            item.suffix.lower() != ".vst3",
            str(item),
        )
    )
    items, errors = [], {}
    for path in paths:
        if path.suffix.lower() == ".aaxplugin":
            continue
        if "waveshell" in path.name.lower():
            try:
                items.extend(inspect_effects(path))
                continue
            except AudioHostError as error:
                errors[str(path)] = str(error)
        items.append(str(path))
    if sys.platform == "darwin":
        try:
            items.extend(inspect_effects("au:system"))
        except AudioHostError as error:
            errors["au:system"] = str(error)
    return choice_labels(items), errors
