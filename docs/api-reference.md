# Public API reference

Import public names from `pyaudiohost`. Backend modules and `_worker` are internal.
`AudioHost` and `Host` are aliases of `PluginChain` and expose the same array API.

All public exports have English docstrings in their defining Python modules.
Class documentation covers constructor arguments and data fields; method and
property docstrings describe return values, validation, ownership, and lifecycle.
The imported names retain this documentation for IDE tooltips and Python help:

```python
import pyaudiohost

help(pyaudiohost.Plugin)
help(pyaudiohost.Plugin.prepare)
help(pyaudiohost.PluginChain.render)
help(pyaudiohost.scan_plugins)
```

`Plugin`, `PluginChain`, and their aliases support `with` statements. Leaving a
context closes its owned workers without suppressing exceptions. Metadata classes
`PluginDescription` and `ScanResult` use the dataclass-generated constructors.

## Loading and descriptions

```text
Plugin(path, *, plugin_id=None, timeout=30.0)
load_plugin(path, *, plugin_id=None, timeout=30.0)
```

`path` is a string, `Path`, or `PluginDescription`. Passing a description selects
its native class ID. A handle owns an isolated worker and should be used as a
context manager or closed explicitly. `timeout` is the default request timeout
in seconds. AAX loading is rejected; use `probe_aax()` instead.

`PluginDescription` is an immutable dataclass:

| Field | Type | Default |
| --- | --- | --- |
| `id` | `str` | Required native class ID |
| `name` | `str` | Required display name |
| `path` | `str` | Required resolved path or AU registry ID |
| `format` | `str` | Required format code |
| `vendor` | `str` | `""` |
| `version` | `str` | `""` |
| `is_instrument` | `bool` | `False` |

`description.to_dict()` returns a serializable dictionary.

## Plugin methods

| Method | Behavior |
| --- | --- |
| `prepare(sample_rate=48000, block_size=1024, channels=2, *, offline=False, input_buses=None, output_buses=None)` | Negotiate channels and enabled buses; returns the handle |
| `audio_buses()` | Query current native bus indices, widths, speaker masks, and activation |
| `process(audio, sample_rate=None, *, position=0, playing=True, tempo=120.0, midi=())` | Return `(channels, frames)` float32 audio; optionally deliver `MidiNote` events |
| `process_buses(audio=None, *, frames=None, position=0, playing=True, tempo=120.0, midi=())` | Process independent inputs and return `{output_bus: array}` |
| `render(duration_seconds, *, midi=(), ...)` | Render an instrument's settings into an independent, latency-compensated audio array |
| `render_buses(duration_seconds, **kwargs)` | Render every enabled instrument output together; accepts `render()` options except `output_bus` |
| `parameters()` | Return parameter metadata/value dictionaries |
| `set_parameter(parameter_id, value)` | Set a normalized finite value in `[0, 1]` |
| `save_state()` | Return native state as bytes |
| `load_state(state)` | Restore bytes into the same native class |
| `snapshot()` | Return description, instance ID, bypass, and base64 state |
| `clone(*, sample_rate=None, block_size=None, channels=None, offline=True, input_buses=None, output_buses=None)` | Return an independent handle with copied settings and inherited or overridden bus configuration |
| `reset()` | Reset processing history while preserving plugin settings |
| `open_editor()` | Open/activate the worker's native plugin view |
| `close_editor()` | Close only the native view |
| `close()` | Close editor and plugin worker; safe to repeat |

Properties: `name`, `description`, `id` (instance UUID string), `bypassed` (mutable),
`closed`, `latency_samples`, `tail_samples`, and `editor_is_open`. Timing properties
report the worker's latest native timing information. They may briefly lag a GUI
change until the main thread refreshes/reconfigures the processor.

Audio arrays have 1 through 64 channels. Bus maps select native indices, for
example `input_buses={0: 6, 1: 2}` and `output_buses={0: 6}`. Values can also be
`{"channels": 6, "arrangement": 0x3f}` for an explicit VST3 speaker mask. Each
direction permits up to 64 enabled channels in total; indices range from 0 to 31.
`process()` uses the main bus, while `process_buses()` preserves each bus's native
width. Omitted input arrays receive silence; supply `frames` when no arrays are
given. See [multichannel audio](multichannel.md) for negotiation and format limits.

`MidiNote(note, velocity=1.0, channel=0, sample_offset=0)` is an immutable event.
Pitches are integers 0–127; channels are zero-based 0–15; velocity is normalized
to 0–1, with zero meaning note-off. Offsets are nonnegative integers smaller than
the current process array's frame count. In `render()`, note-offs may also be at
the score's final frame boundary. Events are sorted stably and translated into
their native processing blocks. See [instruments](instruments.md).

The instrument rendering signature is:

```text
Plugin.render(duration_seconds, *, midi=(), sample_rate=None, block_size=None,
              channels=None, tail_seconds=None, max_tail_seconds=30.0,
              progress=None, cancel=None, tempo=120.0, input_buses=None,
              output_buses=None, output_bus=0)
```

The body contains `round(duration_seconds * sample_rate)` frames. It releases held
notes at the end and preserves the source instance's processing history. Omitted
audio configuration uses the source's prepared values or 48000 Hz / 1024 frames /
stereo. Explicit tails range from 0 to 30 seconds; `None` renders the entire
`max_tail_seconds` window and trims trailing silence without shortening the body.
Both render methods share the float progress callback (`0` through `1`, in the
calling thread), cancellation event, and cleanup contracts. See
[instrument rendering](instruments.md#high-level-offline-rendering).

`output_bus` selects an enabled output. `None` returns a dictionary containing all
enabled buses with native widths and aligned frame counts, as does `render_buses()`.
Bus maps default to the live handle's routing. They affect only the offline copy.
All outputs share one progress/cancellation stream and common tail trimming.

## PluginChain

```text
PluginChain(plugins=(), *, sample_rate=48000, block_size=1024, channels=2)
```

`plugins` is an iterable of paths, descriptions, or existing handles. Paths and
descriptions create owned handles; existing handles are borrowed.

| Method/property | Behavior |
| --- | --- |
| `prepare(sample_rate=48000, block_size=1024, channels=2)` | Reconfigure the chain; returns the chain |
| `plugins` | Ordered tuple of handles |
| `add_plugin(path, *, plugin_id=None)` | Prepare/add a handle and return it |
| `remove_plugin(plugin)` | Remove; close if owned; return the handle |
| `move_plugin(plugin, index)` | Change order using a Python list insertion index |
| `latency_samples` | Sum latency of enabled handles |
| `process(audio, *, reset=False, position=None, tempo=120.0)` | Process a streaming block and retain DSP history/latency |
| `render(audio, *, tail_seconds=0.0, progress=None, cancel=None, tempo=120.0)` | Render a snapshot with latency compensation and return an array |
| `reset()` | Reset native DSP history and chain position |
| `snapshot()` | Return a serializable chain dictionary |
| `save_state()` | Return UTF-8 JSON bytes |
| `load_state(state)` | Transactionally replace the chain from bytes or a dictionary |
| `close()` | Close owned handles and detach borrowed handles |

Configuration attributes: `sample_rate`, `block_size`, and `channels`. Use
`prepare()` to change them rather than assigning them directly. The chain supports
context management.

The chain supports 1 through 64 channels on its main path. It does not route
sidechains or independent auxiliary outputs; use individual `Plugin` bus methods
for those connections.

`progress` is a synchronous callable receiving a fraction from 0 through 1;
`cancel` is a `threading.Event`. See [rendering](rendering.md) for their full
contracts and examples. File names, file objects, and output device arguments are
not accepted by processing methods.

## Discovery functions

| Function | Result |
| --- | --- |
| `default_search_paths()` | Platform-default `Path` list including environment additions |
| `find_plugin_paths(paths=None)` | Sorted, deduplicated candidate paths without native inspection |
| `inspect_plugin(path, *, timeout=20.0)` | List of descriptions from one path/registry query |
| `scan_plugins(paths=None, *, timeout=20.0, include_instruments=False, probe_aax_plugins=False)` | `ScanResult` |
| `probe_aax(path, *, timeout=20.0)` | Module/export/version dictionary; processing unavailable |
| `capabilities()` | Implemented formats, probe-only formats, and default search paths |

`ScanResult.plugins` is a list of descriptions. `errors` maps candidate paths to
error strings; `aax_reports` maps AAX candidate paths to probe dictionaries.
See [discovery](discovery.md) for search semantics and AU identifiers.

## Errors

| Exception | Meaning |
| --- | --- |
| `AudioHostError` | Base host/native-operation failure |
| `HostCrashedError` | Worker exited or communication failed |
| `HostTimeoutError` | Operation exceeded its deadline; worker terminated |
| `UnsupportedFormatError` | Unsupported format, platform, or reserved AAX processing |
| `ValueError` | Invalid array/configuration, parameter value, or public input |

`HostTimeoutError` also subclasses Python's `TimeoutError`. After a timeout/crash,
discard the closed handle and load a fresh instance. Native error messages arrive
as `AudioHostError` with the original error type/message included in the text.
