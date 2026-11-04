# Instruments and MIDI notes

`Plugin` supports VST2/VST3 instruments and registered macOS Audio Unit instruments.
An instrument can have no audio inputs: give it a zero array and receive its
generated float32 output. Main buses can have 1 through 64 channels, subject to
plugin support. Instruments with separate outputs can use `process_buses()` and
`render_buses()`; see [multichannel audio](multichannel.md). File I/O and output devices remain the
application's responsibility.

VSTi describes an instrument using the VST format. Its normal file extensions
remain `.dll` / `.vst` / `.so` for VST2 and `.vst3` for VST3.

## Array API

```python
import numpy as np
from pyaudiohost import MidiNote, Plugin, inspect_plugin

if __name__ == "__main__":
    descriptions = inspect_plugin("/path/to/instrument.vst3")
    instrument = next(item for item in descriptions if item.is_instrument)
    with Plugin(instrument) as plugin:
        plugin.prepare(48000, 256, 2)
        audio = plugin.process(
            np.zeros((2, 48000), dtype=np.float32),
            midi=[
                MidiNote(60, velocity=0.8),
                MidiNote(60, velocity=0, sample_offset=24000),
            ],
        )
        assert audio.shape == (2, 48000)
```

On macOS, `Plugin("au:aumu:dls :appl")` selects the built-in DLSMusicDevice.
The space in `dls ` is part of its four-character component code. Other registered
instrument IDs can be found in `inspect_plugin("au:system")`.

`MidiNote` accepts pitch 0–127, normalized velocity 0–1, MIDI channel 0–15, and a
nonnegative sample offset. Velocity zero means note-off. The offset is relative
to the beginning of the array passed to `process()`, not a global timestamp or
the start of the next native block. It must be smaller than that array's frame
count. Long arrays are split into prepared blocks and each event is delivered
once with its offset adjusted. Events at the same sample preserve input order.

Held notes continue into subsequent processing calls. Send a zero-velocity event
with the same pitch/channel when releasing a key. Continue processing zero input
after note-off to capture the instrument's release envelope and effects tail.
Native preset selection, oscillator configuration, and other sound settings can
be adjusted through `open_editor()`. A newly loaded sampler may need a sound bank
or preset before it generates audio.

`PluginChain` processes audio arrays and has no note routing. Render/process an
instrument using its `Plugin` handle, then feed that output into an effect chain.

## High-level offline rendering

`Plugin.render()` captures the instrument's current native settings into a separate
offline instance and returns generated audio with reported processing latency
removed. Its live instance and editor remain available, and its processing history
is not advanced by the render. It also works before the live handle is prepared.

```python
from threading import Event
from pyaudiohost import MidiNote, Plugin

if __name__ == "__main__":
    cancel = Event()
    with Plugin("au:aumu:dls :appl") as instrument:
        audio = instrument.render(
            duration_seconds=2.0,
            sample_rate=48000,
            midi=[
                MidiNote(60, velocity=0.8),
                MidiNote(60, velocity=0, sample_offset=48000),
            ],
            tail_seconds=None,
            max_tail_seconds=3.0,
            progress=lambda fraction: print(f"Rendering: {fraction:.1%}"),
            cancel=cancel,
        )
```

`duration_seconds` describes the score body, rounded to a whole number of frames.
`sample_rate`, `block_size`, and `channels` default to the live handle's prepared
configuration, or 48000 Hz / 1024 frames / stereo. Overrides configure only the
offline copy. MIDI offsets use the rendered sample rate. Note-ons must precede
the body's end; note-offs can be exactly at that boundary. Remaining held voices
automatically receive note-offs there, including overlapping notes of the same
pitch/channel. A score can exceed 4096 events overall; each native block retains
the 4096-event limit.

| Tail option | Behavior |
| --- | --- |
| `tail_seconds=0` | Exactly the score body's frame count |
| `tail_seconds=n` | Body plus exactly `round(n * sample_rate)` frames; `n` must be between 0 and 30 |
| `tail_seconds=None` (default) | Process the entire automatic search window, then trim trailing samples at or below magnitude `1e-6`, retaining the whole body |

`max_tail_seconds` sets that search window, between 0 and 30 seconds, defaulting
to 30. The whole window is processed even if there is an early silent interval:
an instrument can have a long unreported release or a delayed echo after silence.
Use a smaller window for quicker exports, or an explicit tail for a fixed output
length. Sound after the selected window is omitted. Plugin-reported tail length
does not limit the instrument's automatic search.

The `progress` and `cancel` contracts match [effect rendering](rendering.md):
progress starts at 0 before state capture, increases after processed blocks, and
reaches 1 after all blocks have completed. It counts latency and tail flushing,
not elapsed time. The callback runs synchronously in the render caller's thread;
GUI code should run rendering in a background thread and queue progress updates.
Setting `cancel` raises `AudioHostError("Render cancelled")` between native calls.
Callback exceptions propagate, and temporary workers close on success, failure,
or cancellation. One render may run per source handle at a time; closed,
bypassed, and effect-only handles are rejected.

The result is a `(channels, frames)` float32 array. `output_bus=0` selects the main
output by default; select another enabled index for its native channel width.
`output_bus=None`, or `render_buses()`, returns `{bus_index: array}` for every enabled
output, sharing progress and aligned frame counts. `input_buses` and `output_buses`
can override the offline copy's inherited routing. See the
[bus rendering example](multichannel.md#render-separate-instrument-outputs).
File encoding remains the
application's responsibility. The Tk piano example provides live playback;
applications can call this rendering API independently of its interface.

## Tk piano example

```sh
uv run --script examples/instrument.py
```

1. Select a discovered instrument, or choose a plugin file/bundle.
2. Click **Load instrument**. It starts a silent stereo stream on the default
   output device at 48 kHz with 256-frame processing blocks.
3. Use **Open plugin GUI** to select the instrument's sound if needed.
4. Hold a piano key to play; release it to send note-off. Dragging between keys
   releases the previous note before starting the next one.
5. Adjust velocity (1–127), output volume, or the visible octave range.
6. **Release all notes** sends note-offs for held keys. **Remove** closes the audio
   stream and plugin worker; loading a replacement also closes the previous one.

The piano shows four octaves with black keys taking precedence where they overlap
white keys. Loading, editor operations, and removal run outside Tk's event thread.
The audio thread drains a note queue, processes the instrument, and writes to
SoundDevice. Instrument discovery runs independently so manual loading remains
available during a scan. The original `player.py` continues to list audio effects.

## Current scope and validation

Note-on/off input is implemented for VST2, VST3, and AU. Controllers, sustain pedal,
pressure, pitch bend, SysEx, and MIDI output are not implemented by this API.
The example uses a mouse for single-note playing; this is not an external MIDI
keyboard input application. Its device stream remains stereo; the library's
multichannel and separate-output APIs are available to user applications.
Live output retains the native instrument's latency.

macOS checks include DLSMusicDevice and Sylenth1 AU generating nonzero audio and
releasing notes. A compiled VST3 fixture from the local reference Rust host
validates zero audio inputs, stereo output, exact sample offsets and note-off
across processing blocks. VST2 has event-layout and C-callback processing tests;
installed VST2 instruments and Windows/Linux instrument playback still need native
validation. The library does not require Rust or a compiled project extension.

To run the optional VST3 fixture regression after building/installing that fixture:

```sh
PYAUDIOHOST_TEST_INSTRUMENT_VST3=/path/to/Fixture.vst3 uv run pytest -q tests/test_instrument_integration.py
```
