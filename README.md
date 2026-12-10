# pyaudiohost

A Python audio effect and instrument host with NumPy input/output and native plugin
editors. Plugin interfaces use `ctypes`; plugins run in the application or in bridge processes, with audio processing independent of the editor event loop.

- VST2 and VST3 effects on Windows, macOS, and Linux.
- Audio Unit v2/v3 effects on macOS.
- VST2/VST3 and macOS AU instruments with MIDI note-on/off input.
- Multichannel audio and independent plugin buses, with layout negotiation.
- Native editors for live adjustment, normalized parameters, and state snapshots.
  Linux supports X11/XWayland and an [optional Wayland component for VST3](docs/installation.md#optional-wayland-editor-component).
- Streaming processing and offline rendering with latency compensation,
  progress callbacks, and cancellation.
- AAX module probing is reserved; AAX audio processing and editors are unavailable.

The library handles plugins and arrays. Your application handles audio files,
playback devices, and saving. Runtime dependencies are NumPy plus native platform
bridges: pywin32 on Windows, python-xlib on Linux, and PyObjC/Rubicon ObjC on macOS.
The library installs without compiling a project extension. Playback and file I/O
dependencies belong to the application.

## Install from source

Python 3.10 or newer is required. In this checkout:

```sh
uv sync --dev
```

To use the checkout from another uv project:

```sh
uv add /path/to/pyaudiohost
```

See [installation](docs/installation.md) for platform requirements and packaging.

## Process an array

```python
import numpy as np
from pyaudiohost import PluginChain

if __name__ == "__main__":
    # Replace this path with a compatible effect installed on your machine.
    plugin_path = "/path/to/effect.vst3"
    audio = np.zeros((2, 48000), dtype=np.float32)  # channels, frames
    audio[:, 0] = 0.1

    with PluginChain([plugin_path], sample_rate=48000) as chain:
        processed = chain.render(
            audio,
            progress=lambda value: print(f"Rendering: {value:.0%}"),
        )
        assert processed.shape == audio.shape
```

For a plugin bundle, pass the outer bundle directory (such as `Effect.vst3`),
not a binary inside its `Contents/` directory. Single-file plugins accept the file
path directly.

Keep the `__main__` guard when using discovery or dedicated workers.
[Array processing](docs/array-processing.md) covers continuous audio blocks;
[rendering](docs/rendering.md) covers progress, tails, cancellation, and background
GUI integration.

## Plugin loading modes

`Plugin`, `load_plugin` and `PluginChain` default to `mode="native"`. To retain the previous per-instance process isolation, use `mode="dedicated"`.

| Mode | Execution and failure scope |
| --- | --- |
| `native` | Runs in the application's Python process. A fatal plugin crash can terminate the application. |
| `separate` | Shares a bridge with other instances using the same interpreter, including across chains. Closing one instance releases only that instance. A bridge crash invalidates all its handles. |
| `dedicated` | Starts one worker per instance. A worker crash affects that instance. |
| `automatic` | Selects native for a compatible binary and a shared bridge for a supported foreign architecture. |

```python
with PluginChain(mode="separate") as chain:
    eq = chain.add_plugin(eq_path)
    limiter = chain.add_plugin(limiter_path)
    synth = chain.add_plugin(synth_path, mode="dedicated")
    print(eq.mode, eq.effective_mode)
```

Loading fixes the instance's mode. To change it, save its state, create a new instance and restore the state. A chain borrows an existing handle in its original mode. Clones and offline renders preserve each instance's requested mode. Chain snapshots store the requested mode. Restoring into the same chain reuses each matching instance's configured bridge interpreter. For another chain, pass trusted overrides as `chain.load_state(state, bridge_pythons={instance_id: python_path})`; other instances use the chain default. Interpreter paths are never taken from the snapshot. Older snapshots inherit that chain's mode.

On Windows, x64 Python can load an x86 VST2 or VST3 plugin using a 32-bit Python interpreter with the same version of `pyaudiohost` and its dependencies installed. Pass its executable as `bridge_python` on a plugin, chain or individual addition, or set `PYAUDIOHOST_BRIDGE_PYTHON`. An explicit argument takes precedence.

```python
with Plugin(plugin_path, mode="automatic", bridge_python=r"C:\Python32\python.exe") as effect:
    print(effect.effective_mode)  # separate for an x86 binary
```

On macOS, in-process editors use the application's main thread. Run the Cocoa event loop while the editor is open or background threads are requesting lifecycle operations. Discovery uses isolated scanner processes. Pass the same bridge interpreter to `inspect_plugin` or `scan_plugins` to inspect x86 candidates.

## Try the standalone player

```sh
uv run --script examples/player.py
```

Open an audio file, add effects, open their native editors, adjust settings during
playback, and render to WAV. The example declares its own playback/file dependencies
and is not included in the installed library. See the [player guide](docs/examples.md).

For a single instrument with an on-screen piano keyboard:

```sh
uv run --script examples/instrument.py
```

Load an instrument, open its native editor to select a sound, and hold or drag the
piano keys to play through the default output device. See [instruments](docs/instruments.md)
for the array/MIDI API and tested scope.

## Documentation

Start with the [documentation index](docs/README.md) for the API reference, plugin
discovery, editors, parameters/state, platform support, and troubleshooting.
See [multichannel audio](docs/multichannel.md) for surround layouts, sidechains,
and instruments with multiple output buses.

See [platform support](docs/platform-support.md) for native plugin verification
and the remaining platform/format coverage.

License: Apache-2.0. See [LICENSE](LICENSE) and
[third-party notices](THIRD_PARTY_NOTICES.md).
