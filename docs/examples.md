# Standalone examples

The examples are applications outside the library package. Their inline script
metadata asks uv to install SoundDevice for output devices and SoundFile for
reading/writing files. The library receives and returns arrays only.

## Interactive player

From the repository root:

```sh
uv run --script examples/player.py
```

The player itself uses Tkinter; plugin editors use native OS windows. On Linux,
install Tk support for your Python distribution if the player cannot import it.
Plugin editor support does not depend on Tk.

1. Select **Open audio** and choose a supported audio file.
2. Choose a discovered plugin, **Plugin file**, or **Plugin bundle**.
3. Select **Add plugin**. If the module contains several effects, select one in
   the searchable effect list. Its native editor opens in its own process.
4. Select **Play**, then adjust controls in the plugin editor.
5. Use the chain controls to bypass, reorder, remove, reopen, or close editors.
6. Set a tail duration or `auto`, then select **Render to WAV**.

The startup list expands Waves WaveShell modules into named effects such as
**CLA-76 Mono** and **CLA-76 Stereo**. Each choice retains its native class ID,
so adding a named entry loads that exact effect. Ordinary files are listed by
path and inspected when added. Manually choosing any multi-effect module opens
a searchable class selector instead of loading its first effect automatically.
**Scan details** shows shell/AU discovery failures; a failed shell remains
available by path for retry. Discovery runs in the background.

Plugin loading, removal, editor requests, and reordering run in background tasks.
The interface reads an immutable chain membership snapshot without waiting for
native plugin calls. On macOS, workers keep servicing Cocoa events after their
editors close and do not add individual application icons to the Dock.

Playback includes pause, stop, seek, looping, and application output volume.
Changes to enabled plugins, order, and reported latency reset processing from the
current audible position. A short interruption can occur when rebuilding playback
state. Dragging an editor title bar does not move audio processing onto the UI
thread; see [native editors](editors.md).

Rendering captures the current enabled chain settings into independent instances.
The progress bar is updated through a thread-safe queue, and the GUI remains
responsive. Closing the application requests render cancellation and closes audio
and plugin resources. The player prevents overwriting the currently loaded source.
Output WAV files use floating-point samples. The volume control is an application
gain applied to both playback and export, rather than a hosted plugin parameter.

The example reads with SoundFile, converts to stereo, and uses the file's original
sample rate. It does not resample. Codec availability depends on the SoundFile /
libsndfile installation, and rates must be supported by both the host and the
output device. Export is WAV only; alternative file formats belong to application
code.

## Instrument piano

```sh
uv run --script examples/instrument.py
```

This separate Tk example loads one VST2/VST3/AU instrument, opens/closes its native
editor, and plays notes from a four-octave piano through the default audio output.
It includes velocity, volume, octave controls, and release-all. Mouse release and
glissando send note-offs. Background control tasks and an audio note queue keep
native plugin requests off Tk's event thread. It declares SoundDevice as its own
script dependency and does not require SoundFile. See [instruments](instruments.md).

## Local native smoke checks

```sh
uv run --script examples/smoke_plugins.py
uv run --script examples/smoke_plugins.py --editors --play
uv run --script examples/smoke_plugins.py --editors --drag-test --play
```

With no paths, the script looks for installed FabFilter Pro-Q 4, Pro-C 2, and
Pro-L 2 effects in standard directories. You can supply one or more explicit
plugin paths as positional arguments. The script inspects, loads, prepares,
saves/restores state, renders an array with progress, and writes a demo WAV to
`examples/output/`.

`--editors` exercises native window lifecycle. `--play` checks the application's
actual output device using the demo playback session. `--drag-test` is Windows
only: it places a real editor window in the operating system's move loop and
asserts that processing and timing requests continue. When combined with `--play`, it also enters a move loop while device playback is
active and verifies that the audible frame position keeps advancing.

The script uses a quiet half-second synthetic signal, or two seconds when
combining the playback and move-loop checks. GUI/device checks are
explicit because they open windows and send sound to the selected default output.

## Files to reuse in your own application

| File | Responsibility |
| --- | --- |
| `player.py` | Example UI, task executor, progress event queue, and user actions |
| `_audio_session.py` | Device playback, transport, latency warmup/flushing, WAV export |
| `_audio_io.py` | SoundFile decoding, array layout conversion, and stereo conversion |
| `smoke_plugins.py` | Local checks with installed native plugins |
| `instrument.py` | Single-instrument Tk interface and background control tasks |
| `_instrument_session.py` | Live instrument output and queued note-on/off events |
| `_piano_keyboard.py` | Piano drawing, hit testing, glissando, and key release |

These files are not part of the installed `pyaudiohost` public API. Applications
can use another decoder, audio backend, or GUI toolkit with the same array API.
