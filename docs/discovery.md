# Discovery and inspection

## Filesystem discovery

```python
from pyaudiohost import default_search_paths, find_plugin_paths

paths = find_plugin_paths()  # Discover candidates without loading plugin code.
custom = find_plugin_paths(["/my/plugins", "/another/location"])
print(default_search_paths())
```

`find_plugin_paths()` accepts one path, a list/iterable of paths, or `None` for
platform defaults. It returns a sorted list of resolved `Path` objects, deduplicates
visited paths, and stops descending when it reaches a recognized bundle. Traversal
is bounded to depth 8, 100,000 visited entries, and 4,096 candidates.

Typical default roots include:

| Platform | Roots |
| --- | --- |
| Windows | Common Files/VST3, Common Files/VST2, Program Files/VstPlugins, Program Files/Steinberg/VstPlugins, Common Files/Avid/Audio/Plug-Ins |
| macOS | User/system Library/Audio/Plug-Ins/VST3, VST, Components, and the system Avid plug-in directory |
| Linux | User `.vst3`/`.vst`, `/usr/lib`, `/usr/local/lib`, and `/usr/lib64` VST directories |

`VST_PATH` and `VST3_PATH` append search roots. Separate multiple values with
`os.pathsep` (`;` on Windows, `:` on POSIX). The host does not read every vendor's
installer registry entries or custom DAW configuration.

## Reading metadata and selecting a class

```python
from pyaudiohost import inspect_plugin, load_plugin, scan_plugins

if __name__ == "__main__":
    descriptions = inspect_plugin("/path/to/effect.vst3", timeout=20)
    for item in descriptions:
        print(item.id, item.name, item.vendor, item.is_instrument)
    with load_plugin(descriptions[0]) as effect:
        effect.prepare()

    result = scan_plugins(["/my/plugins"])
    print(result.plugins)
    print(result.errors)
```

Inspection loads native code in a disposable worker. A bundle can expose multiple
classes: pass a `PluginDescription` or `plugin_id=` to choose a particular class.
VST2 shell children and VST3 class IDs are preserved in descriptions. Class IDs
are format-specific and should be treated as opaque strings.

`scan_plugins()` excludes instruments by default. `include_instruments=True`
includes their metadata, but the host remains an audio-effect host without MIDI
input. `ScanResult` has `plugins`, `errors` keyed by candidate path, and
`aax_reports` when requested. A failing candidate does not stop the entire scan.

## Audio Units

On macOS:

```python
if __name__ == "__main__":
    units = inspect_plugin("au:system")
    with load_plugin("au:aufx:dely:appl") as delay:
        delay.prepare()
```

`au:` identifies a registered AUv2 component and `au3:` identifies AUv3. The rest
of the ID contains type, subtype, and manufacturer four-character codes. Bundle
paths ending in `.component` can also be inspected. System scanning enumerates
registered components, including units that are not found by filesystem traversal.

## Reserved AAX probing

```python
from pyaudiohost import probe_aax, scan_plugins

if __name__ == "__main__":
    report = probe_aax("/path/to/effect.aaxplugin")
    print(report["found_exports"], report["sdk_version"])
    assert report["audio_processing_available"] is False
    result = scan_plugins(probe_aax_plugins=True)
```

AAX probing is available on Windows/macOS. It resolves the bundle binary, attempts
to load the module, checks ACF exports, and reports SDK-version information when
available. It does not instantiate an AAX audio processor or open an AAX editor.
Ordinary `load_plugin()`/`inspect_plugin()` calls reject AAX with an explanation.
An export report is not evidence that the module supports standalone audio hosting.

`capabilities()` reports implemented host formats and default roots. It does not
mean that matching plugins are installed, licensed, or verified on the machine.
