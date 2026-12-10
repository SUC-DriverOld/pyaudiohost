# Architecture

## Package boundaries

The root `pyaudiohost/` package contains plugin discovery, handles, chains, isolated
workers, and format backends. It has no file decoder, WAV writer, playback device,
or resampler. The standalone `examples/` directory provides those application
responsibilities using separate script dependencies.

Plugin ABIs use `ctypes`; native window management uses existing platform libraries:
pywin32 on Windows, PyObjC on macOS, and python-xlib for X11. On Linux the optional
Wayland component creates xdg-shell windows and forwards VST3 client connections
to the session compositor on a dedicated event thread. Rubicon ObjC supplies
Objective-C completion blocks for AU operations. All host implementation code
is Python; third-party plugin binaries are loaded at runtime.

## Worker processes and threads

Native plugins run in the application process. Separate instances share a bridge per interpreter across chains, and dedicated instances own one process each. Automatic resolves the mode before loading native code. Discovery still uses disposable scanners. Bridge audio crosses a local IPC connection and is copied.

Each instance has a dedicated audio thread. Native instances share a lifecycle and
editor thread on Windows and Linux until the last instance closes. On macOS,
native lifecycle and editor calls use the application main thread. Each bridge
services its instances on the bridge's main thread.

On POSIX, a child forked after its parent initialized native hosting must use
`spawn` or `exec` to start a fresh interpreter for native plugins. This also
applies after the parent closes its native handles.

1. Audio requests are processed without waiting for the main GUI event pump.
2. Lifecycle, parameter/state, and editor requests are queued to the main thread.
3. A processing lock prevents lifecycle/state changes from overlapping a process call.
4. GUI event pumping never holds that lock, because OS modal interactions can block it.
5. Native timing is cached/refreshed on the main thread; reads do not require the
   GUI loop to finish a move/resize interaction.

This separation addresses Windows title-bar dragging, whose nested native message
loop otherwise blocks command handling on the UI thread. It also keeps VST3
controller updates on the main thread: processor output parameter changes are
queued to that thread. The model remains best-effort Python/IPC scheduling and
requires application buffering for low-dropout playback.

A handle serializes caller requests with an `RLock`. This protects command framing
but does not allow unrelated audio streams to share one plugin's DSP state.
A chain has its own lock for changes and a separate lock permitting one render.

## Format bridges

VST2 declares the `AEffect` layout, dispatcher, audio callback, host callback, time
information, chunks, and parameter access with `ctypes`. It supports shell-child
selection and float32 replacing processing.
Note input uses `VstMidiEvent` buffers delivered through `effProcessEvents`
immediately before the corresponding audio block.

VST3 declares portable COM-style interfaces, reference counts, IDs, process
structures, parameter queues, message attributes, state streams, host callbacks,
and editor frame callbacks. This is the VST3 ABI on every platform, not Windows
Automation COM. Linux also exposes the VST3 run-loop interface for native event
file descriptors and timers.
Instruments can have zero audio input buses. Note input activates event bus zero
and supplies an `IEventList` with note-on/off structures during processing.

AU uses AudioToolbox C APIs for discovery, stream configuration, callbacks,
rendering, parameters, and state. PyObjC hosts Cocoa views; Rubicon creates the
asynchronous completion blocks used by AUv3 instantiation and editor requests.
A generic Cocoa parameter view is available for AUv2 effects without a custom view.
AU host tempo/transport callbacks remain unimplemented.
AU instruments configure their output without requiring an audio input bus.
`MusicDeviceMIDIEvent` receives notes on the audio thread before `AudioUnitRender`.

AAX is a reserved module/ACF-export probe and does not provide an audio processor.

## Offline rendering

The chain captures settings and creates independent offline workers. It feeds the
input and enough trailing zeros, discards leading plugin latency, and returns the
requested audio/tail length. The renderer calls the application's progress callback
after blocks and checks its cancellation event between bounded operations.
All temporary workers are closed on completion, cancellation, or failure.

`Plugin.render()` snapshots a single instrument through an offline clone, schedules
score notes relative to each native block, and sends note-offs for remaining voices
at the body boundary. It shares the latency-flushing, finite-sample checking,
progress, cancellation, and trimming loop with effect-chain rendering. Automatic
instrument tails process a bounded search window before silence trimming, so
unreported releases and echoes after silent intervals can be retained.

`Plugin.render_buses()` processes all selected instrument outputs through one
clone. The renderer temporarily combines their channels for shared latency/tail
trimming, then returns separate arrays with their native widths and aligned frame
counts. Progress and cancellation apply to the whole operation.

## Failures and shutdown

A fatal native-mode crash terminates the application. A bridge crash invalidates
every handle it hosts. A dedicated request timeout terminates its worker. A
shared request timeout invalidates the affected handle and allows up to one
additional second, capped at the configured worker timeout, for the bridge to
acknowledge closure. If a close request times out, the host terminates the bridge
and invalidates its handles. A backend error returned by an explicit shared
close is reported to the caller. Sibling instances remain usable.

A native request can be cancelled while queued or waiting for the instance lock.
The handle remains usable and the backend skips the cancelled operation. Once
the backend starts the operation, a timeout invalidates the handle and cleanup
waits for the call to return. Synchronous calls on the owning thread, including
plugin loading on the macOS main thread, report an overrun when native code
returns control. Recoverable plugin errors raise `AudioHostError`.

VST3 `setProcessing()` is an optional processing notification: some effects,
including Ozone 12, return the SDK default `kNotImplemented`. The host allows that
result and continues to validate `process()` and the other required lifecycle
calls. Native result checking requires success by default; each allowance is
specified at its call site, so optional return values cannot change checks for
required processing or component state operations.

A VST3 bus-arrangement request can return `kResultFalse` while leaving a usable
layout. The backend reads the actual bus counts and channels after each request,
and requires matching widths for every selected bus. Explicit speaker masks must
also match. Only default mono/stereo requests can fall back between those widths;
wide requests are rejected if unsupported. Instruments may have no audio inputs.
Selected VST3 buses are activated explicitly; inactive inputs receive silence.
See [multichannel audio](multichannel.md) for the public routing contract.

Native text written to stderr is diagnostic output, separate from request results
and worker liveness. See [troubleshooting](troubleshooting.md#nonfatal-results-and-plugin-diagnostics)
for the compatibility rules. Module closure releases the factory, calls the module
exit hook, then releases the OS library handle while Python services are available.

On Windows, after native SDK teardown, audio-thread shutdown, COM cleanup, and pipe
closure, the isolated worker ends using native process termination. This prevents
Python finalization from interleaving with late plugin DLL/global destructors;
Ozone's GUI runtime can otherwise abort in ZeroMQ/Winsock at process exit. This
only affects the worker process. Exceptions during explicit backend cleanup are
not converted into a successful exit.

Explicit `close()` allows orderly editor and native instance teardown. A weakref
finalizer terminates abandoned workers as a fallback. The worker is not a security
sandbox, and interruption of a native modal operation may require process termination
if orderly shutdown cannot complete within the grace period.

## Builds

Setuptools discovers only the two explicit Python packages. Wheels are platform
independent for this project's code; conditional dependencies resolve to suitable
platform distributions. Source distributions include public documentation and
license notices. Both artifacts build directly from the Python package sources.
