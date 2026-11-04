# Multichannel audio and plugin buses

The library accepts `(channels, frames)` float32 audio with 1 through 64 channels.
There are two independent uses: a wide main bus such as 5.1/7.1, and several
separate buses such as an external sidechain or a multi-output instrument. The
plugin must support the requested configuration. A channel count alone does not
describe speaker positions or guarantee that a plugin can use that layout.

## Query and negotiate a layout

`audio_buses()` reports the plugin's current native configuration. Call it before
preparation to inspect existing buses, request a layout with `prepare()`, and call
it again to read back the result:

```python
from pyaudiohost import Plugin

if __name__ == "__main__":
    with Plugin("/path/to/surround-effect.vst3") as effect:
        print(effect.audio_buses())
        effect.prepare(sample_rate=48000, block_size=512, channels=6)
        print(effect.audio_buses())
```

The result contains `inputs` and `outputs` lists. Each bus has:

| Field | Meaning |
| --- | --- |
| `index` | Zero-based native bus index, used in configuration and audio maps |
| `name` | Plugin-reported name, or a generated label |
| `channels` | Current native width, including for buses not selected for processing |
| `main` | Whether the format identifies it as a main bus |
| `arrangement` | VST3 speaker bitmask, or `None` when unavailable/inconsistent |
| `active` | Whether selected by this host; `None` before preparation |

Audio Units additionally return `supported_channels`, when available, as native
input/output channel pairs. Negative values are AU wildcard codes and are kept
unchanged. These describe channel-count rules, not every independent bus layout.

This query is not an exhaustive list of supported configurations. Some plugins
change their buses with presets or native settings. Re-query and prepare again
after such a change. Unsupported requests raise `AudioHostError`; the host reads
back native widths rather than trusting a success status alone.

Without explicit bus maps, preparation selects bus 0 in each available direction.
Zero-input instruments need no audio input. Existing mono/stereo conversion remains
available for default mono/stereo requests. Explicit maps and requests wider than
stereo must match the native configuration; surround audio is never silently
truncated or automatically downmixed.

## Process a wide main bus

The existing single-array API works with plugins that support the requested width:

```python
import numpy as np
from pyaudiohost import PluginChain

if __name__ == "__main__":
    audio = np.zeros((6, 48000), dtype=np.float32)
    audio[:, 0] = np.arange(1, 7, dtype=np.float32) / 10
    with PluginChain(["/path/to/surround-effect.vst3"], channels=6, sample_rate=48000) as chain:
        result = chain.render(audio)
        assert result.shape == audio.shape
```

`Plugin.process()`, `PluginChain.process()`, and `PluginChain.render()` use main bus
0. Every effect in a chain must support the main path's channel configuration.
Chains do not automatically connect sidechains or independent auxiliary outputs.
Use the individual `Plugin` bus API to build those connections in your application.

## Configure independent buses

`prepare(input_buses=..., output_buses=...)` maps native bus indices to widths.
For example, an effect with a stereo main input, stereo sidechain, and stereo
output can be processed as follows:

```python
import numpy as np
from pyaudiohost import Plugin

if __name__ == "__main__":
    with Plugin("/path/to/sidechain-effect.vst3") as effect:
        effect.prepare(
            48000,
            512,
            2,
            input_buses={0: 2, 1: 2},
            output_buses={0: 2},
        )
        main = np.zeros((2, 1024), dtype=np.float32)
        sidechain = np.full((2, 1024), 0.1, dtype=np.float32)
        outputs = effect.process_buses({0: main, 1: sidechain})
        assert outputs[0].shape == main.shape
```

The indices and widths in these examples must match the loaded plugin. Enable its
external sidechain mode in its native settings when required. Omitted input arrays
receive silence. An empty `input_buses={}` selects no input buses. At least one
output bus must be selected. Native input buses that are not selected also receive
silence; only selected outputs appear in the returned dictionary.

All supplied input arrays must share the same frame count and have the negotiated
width. `process_buses()` splits long arrays into prepared blocks and adjusts note
offsets once per block. It preserves native channel widths and order, including
asymmetric input/output widths. If every input is omitted, supply `frames=n`.
Streaming output retains the plugin's processing latency.

Bus configuration is inherited by `clone()` and offline instrument rendering.
Passing explicit maps overrides it. An explicit `prepare()` call without maps
selects main buses again. Automatic rate/channel reconfiguration in `process()`
preserves auxiliary maps; changing `channels` updates inherited main-bus widths
and clears their previous speaker masks.

## Render separate instrument outputs

For an instrument with three stereo outputs, enable all three and render them
together:

```python
from pyaudiohost import MidiNote, Plugin

if __name__ == "__main__":
    with Plugin("/path/to/multi-output-instrument.vst3") as instrument:
        instrument.prepare(48000, 256, 2, output_buses={0: 2, 1: 2, 2: 2})
        # Select the preset and part routing before starting a render in your app.
        outputs = instrument.render_buses(
            duration_seconds=2.0,
            midi=[MidiNote(60, velocity=0.8)],
            tail_seconds=1.0,
            progress=lambda fraction: print(f"Rendering: {fraction:.0%}"),
        )
        assert set(outputs) == {0, 1, 2}
        assert all(audio.shape == (2, 144000) for audio in outputs.values())
```

Each `outputs[index]` is an independent `(native_channels, frames)` array. Buses may
have different widths. Notes and transport are delivered to the instrument once
per block; the instrument determines which parts reach which audio outputs. Audio
bus indices and zero-based MIDI channels are separate concepts.

`render_buses()` is equivalent to `render(output_bus=None)`. All buses are generated
by one offline clone, with common note timing, latency compensation, automatic
note release, and a single progress callback. Tail trimming examines all selected
outputs together and keeps their frame counts aligned. Cancellation and callback
exceptions follow the [standard rendering contract](rendering.md).

`render(output_bus=1)` selects just output bus 1; `render()` selects bus 0 by default.
The selected bus must be enabled. Bus 0 retains legacy mono/stereo adaptation;
other selected outputs and `render_buses()` use native widths. Pass `output_buses`
to override routing for the offline copy without reconfiguring the live instance.

For streaming instruments, use the same prepared configuration with
`process_buses(frames=n, midi=notes)`. Events use sample offsets relative to that
call. Continue processing after note-off to capture releases and effects.

## Speaker positions and format behavior

VST3 negotiation uses `setBusArrangements`, checks the resulting bus widths, and
activates selected buses. Matching current speaker masks are preserved. Common
layouts up to eight channels have default masks; other layouts require a matching
existing mask or an explicit one. For example, a specific VST3 5.1 arrangement can
be requested with:

```python
layout_51 = {0: {"channels": 6, "arrangement": 0x3F}}
effect.prepare(48000, 512, 6, input_buses=layout_51, output_buses=layout_51)
```

An explicit mask must be a nonzero 64-bit integer with exactly one set bit per
channel. The plugin must return the requested arrangement. Equal channel counts
can represent different speaker positions: inspect the returned mask and specify
one when placement matters. The host preserves native channel order and does not
reorder speakers or convert arbitrary surround layouts.

| Format | Bus and channel behavior |
| --- | --- |
| VST3 | Independent audio buses; negotiated speaker arrangements and readback |
| AU | Independent stream formats per selected bus; outputs rendered with the same sample timestamp, with notes submitted once |
| VST2 | Fixed native input/output pin arrays, each exposed as bus 0; separate VST3-style groups are unavailable |

AU accepts float32 non-interleaved streams. It does not accept VST3 masks or expose
AU speaker-position layouts through this API. VST2 uses the plugin's declared pin
counts and does not negotiate `effSetSpeakerArrangement`. For a 16-output VST2
instrument, request `output_buses={0: 16}` and obtain one 16-channel array. Split
those pins according to the instrument's documentation in your application.

For a VST2 effect with mono/stereo output and additional input pins, the default
mono/stereo array path fills the first two input pins and silences the remaining
pins, preserving existing sidechain-effect behavior. Explicit input bus maps still
require the full native pin count; use `process_buses()` to supply sidechain data.

## Limits and verification

- Up to 64 enabled channels in total per direction, not 64 per simultaneous bus.
- Native bus indices range from 0 through 31.
- File encoders, output devices, mixing, and speaker remapping belong to the caller.
- The Tk player and instrument examples use stereo device streams.
- Commercial plugin and platform coverage varies; see [platform support](platform-support.md).

The optional native VST3 multibus regression can be run with an installed fixture
that exposes the expected 6-, 2-, and 4-channel outputs:

```sh
PYAUDIOHOST_TEST_MULTICHANNEL_VST3=/path/to/Fixture.vst3 uv run pytest -q tests/test_multichannel_integration.py
```
