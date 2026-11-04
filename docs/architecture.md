# Architecture

## Package boundaries

The root `pyaudiohost/` package contains plugin discovery, handles, chains, isolated
workers, and format backends. It has no file decoder, WAV writer, playback device,
or resampler. The standalone `examples/` directory provides those application
responsibilities using separate script dependencies.

Plugin ABIs use `ctypes`; native window management uses existing platform libraries:
pywin32 on Windows, PyObjC on macOS, and python-xlib on Linux. Rubicon ObjC supplies
Objective-C completion blocks for AU operations. All host implementation code
is Python; third-party plugin binaries are loaded at runtime.

## Worker processes and threads

Each plugin handle launches one Python process using multiprocessing `spawn`.
Inspection uses disposable processes so a scanner does not load plugin binaries
into the caller. Regular handles exchange command messages and NumPy blocks over
a multiprocessing pipe. Audio arrays are serialized/copied; shared-memory transfer
is not currently implemented.

The worker creates the plugin on its main thread. It then starts a dedicated
thread for audio requests:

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

A native plugin crash normally terminates its isolated worker rather than the
application process. Communication failure becomes `HostCrashedError`. A timeout
terminates/reaps the worker and becomes `HostTimeoutError`. A Python/native-operation
error reported without a process crash becomes `AudioHostError`.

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
