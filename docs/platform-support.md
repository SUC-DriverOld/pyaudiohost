# Platform support

## Implementation matrix

| Format | Windows | macOS | Linux |
| --- | --- | --- | --- |
| VST2 effects | Audio, state, parameters, native HWND editor | Audio, state, parameters, Cocoa editor | Audio, state, parameters, X11 editor |
| VST3 effects | Audio, state, parameters, native HWND editor | Audio, state, parameters, NSView editor | Audio, state, parameters, Wayland or X11 editor and VST3 run loop |
| AUv2/AUv3 effects | Unavailable | Registered AudioToolbox components, state, parameters, native views | Unavailable |
| VST2/VST3 instruments | Multichannel output, note input, native editor | Multichannel output, note input, Cocoa editor | Multichannel output, note input, X11 editor or native Wayland (VST3) |
| AU instruments | Unavailable | Registered instruments, note input, multichannel output, native views | Unavailable |
| AAX | Module/export/version probe only | Module/export/version probe only | Unavailable |

The matrix describes implemented code paths, not a certification of every plugin
or platform. AU uses PyObjC for Cocoa and Rubicon ObjC for completion blocks;
Windows containers use pywin32; Linux containers use python-xlib.

## Local verification

On Windows x64, real FabFilter Pro-Q 4,
Pro-C 2, and Pro-L 2 VST2/VST3 binaries have been checked for loading, parameter
metadata, native state, native editor open/close, processing during a real OS
window move loop, audio playback, and WAV export. Pro-Q 4 stereo passthrough and
parameter/state restoration also have native integration regression tests.
Pro-L 2 verifies latency compensation across multiple blocks and retained output
at the beginning/end of the input.

The 21 locally installed Ozone 12 VST3 effects have also passed preparation,
streaming processing, state restoration, and offline rendering. Ozone 12,
Equalizer, and Maximizer have been exercised with native editors, playback, and
OS window movement; main Ozone/Maximizer have GUI reopen/clean-exit regressions.
The backend accepts the SDK-default `kNotImplemented` from `setProcessing()` while
still checking actual processing results and other initialization failures.

The local Waves V16 VST3 WaveShell enumerates 75 effect classes. CLA-76 Mono,
CLA-76 Stereo, API-2500 Stereo, and NS1 Stereo have passed exact class selection,
parameter/state access, streaming, offline rendering, and clean worker shutdown.
This does not establish compatibility for every Waves effect or version.

On macOS Apple Silicon with Python 3.13, FabFilter Pro-C 2, Pro-Q 4, Pro-L 2, and
Ozone 12 AU editors have passed repeated open/close, title-bar close, minimize /
restore, additional instance loading, chain reordering/removal, and clean worker
shutdown checks without audio playback. Their workers retain accessory activation
policy before, during, and after editor use, avoiding separate Dock application
icons. A separate worker regression verifies Cocoa timers continue without an
editor. Pro-Q 4 array/state rendering and Pro-L 2 latency rendering also pass the
native integration suite. These results do not establish compatibility for other
effects, AUv3, or Linux native editors.

Instrument checks on macOS Apple Silicon cover MIDI note-on/off output from the
system DLSMusicDevice and installed Sylenth1 AU. A compiled VST3 test synthesizer
from the local `audio-host-rs` reference validates zero audio inputs, stereo output,
exact note offsets across native blocks, held notes, note-off, and clean teardown.
VST2 note delivery also has a C-ABI regression with a zero-input simulated instrument.
On Windows x64, installed Massive X and FabFilter One VST2/VST3 instruments pass
score rendering, progress, cancellation, and retry checks. The FabFilter One native
regression also verifies a held live note survives independent offline rendering.
Linux instruments still need native validation.

High-level instrument rendering has native DLSMusicDevice and Sylenth1 AU checks.
The VST3 fixture verifies score offsets, automatic note release, preserved live
notes, cancelled-render cleanup, and successful worker shutdown. Synthetic delayed
instruments cover latency beyond one block, unreported release tails, late echoes,
progress parity with effects, callback failures, and concurrent-render rejection.

Multichannel checks on macOS Apple Silicon cover Pro-Q 4 AU at 6, 8, and 16 channels
for streaming, offline rendering, and chain state restoration. A separate native
VST3 synthesizer fixture exposes 6-, 2-, and 4-channel outputs and verifies separate
streaming outputs and aligned offline bus rendering with common progress. ABI
models cover VST3 negotiation/readback, AU independent input callbacks and output
timestamps, and VST2 fixed pins, including 64-channel bounds. Installed commercial
instruments with multiple output buses have additional Windows x64 checks: Kontakt 8
passes streaming and offline rendering with independently selected output buses,
without an instrument bank loaded. These checks establish bus shapes and processing,
not audible bank playback. Pro-Q 4 VST3 passes 6/8-channel streaming, offline chain
rendering, state restoration, and independent stereo/6-channel sidechain checks on
Windows. VST2 effects with extra input pins retain mono/stereo processing with silent
unused inputs. Native VST2 surround processing and Linux multichannel operation still
need validation.

Configured CI covers general Python logic and builds on Windows/macOS/Linux; native
integration tests skip when their required plugins are absent. A passing general
CI run alone is not a native plugin compatibility guarantee.

## Scope

The public audio interface uses float32 arrays with 1 through 64 channels.
`prepare()` negotiates the requested channel configuration; `audio_buses()` reports
the current result. VST3 and AU support separate input/output buses through
`process_buses()`; VST2 exposes its fixed pin arrays as bus 0. See
[multichannel audio](multichannel.md) for speaker layouts, routing, and bounds.
`Plugin.process()`
accepts sample-offset `MidiNote` input for instruments. `Plugin.render()` adds
independent offline score rendering, latency compensation, tails, progress, and
cancellation. `render_buses()` renders all enabled instrument outputs together.
MIDI controllers, sustain, pressure, pitch bend, SysEx, MIDI output,
sample-accurate parameter automation, and device/file
management are not provided by the library. `PluginChain` remains an audio-array
effect-chain interface; pass notes to an individual instrument handle, then send
its resulting array through an effect chain. Chains route main buses only; omitted
inputs in individual bus processing receive silence. The Tk examples use stereo
device streams. Plugins and
Python must have matching architecture; there is no 32/64-bit or cross-CPU bridge.

VST2 Carbon editors are unsupported. On Linux, VST3 editors with Wayland support
can use the optional native component. X11-only editors need X11 or XWayland.
Audio Unit tempo/transport callbacks are not
forwarded by the current AU backend. AAX processing/editor hosting remains reserved.

A fatal plugin crash affects the application in native mode, one bridge group in separate mode, and one instance in dedicated mode.
This is not a security sandbox. Bridge audio transfer uses blocking IPC and Python
scheduling, so applications need buffering appropriate to their playback backend.
