# Troubleshooting

## Spawn/bootstrap errors

Create plugin handles under `if __name__ == "__main__":` in a real Python script.
The host uses multiprocessing spawn on every platform, so importing your script in
a child must not start additional plugin processes. For a frozen application, also
call `multiprocessing.freeze_support()` at the guarded entry point. Interactive
notebooks and non-importable interactive entry points may require a separate script.

## A plugin cannot load

Check that Python and the plugin use the same operating system/architecture.
Select the outer `.vst3`, `.vst`, `.component`, or `.aaxplugin` bundle when relevant,
not an arbitrary file inside it. Install/activate the plugin through its vendor's
normal mechanism. A plugin can fail because of a missing system library, license,
unsupported format, or incompatible version.

Use `inspect_plugin(path)` to enumerate classes and select the intended effect by
description. AAX is probe only. `capabilities()` describes host implementations,
not the availability of installed or activated plugins.

## Waves names are missing from a plugin list

Look for the WaveShell module in `find_plugin_paths()`. It represents multiple
Waves effects in one file, so a filesystem-only list shows **WaveShell** rather
than the individual product names. `inspect_plugin(shell_path)` and
`scan_plugins(shell_path)` return each effect's description, including its class ID.
Keep those descriptions distinct even when their paths are identical. See
[WaveShell discovery](discovery.md#waves-waveshell-modules) for a loading example.

The player expands WaveShell effects into named choices at startup. If inspection
fails, open **Scan details** for the native error; the shell path stays selectable
for retry. A manually added module with multiple effects opens a searchable
selector. Use the registered WaveShell module installed in the VST directory,
and complete the vendor's installation and activation normally.

## Ozone 12 and `setProcessing()`

Older checkouts rejected Ozone 12 with `VST3 setProcessing failed` and native code
`0x80004001` (sometimes displayed as signed `-0x7fffbfff`). This is the SDK's
`kNotImplemented`, rather than an unsupported plugin file or bundle path. The host
now accepts this optional notification result and continues with audio processing.
Restart the application after updating the source so new workers load the fix.
Other initialization/processing errors are still reported normally.

## Nonfatal results and plugin diagnostics

Native results are handled according to the operation that returned them.
The following compatibility rules are applied automatically:

| Operation or diagnostic | Handling |
| --- | --- |
| VST3 `setProcessing()` returns `kResultFalse` or `kNotImplemented` | Accept this optional processing notification and continue to actual processing. |
| VST3 `setBusArrangements()` returns `kResultFalse` | Read back all selected buses. Accept matching widths/masks; only default mono/stereo requests can fall back between those widths. Reject unsupported wide or explicit layouts. |
| Vendor output such as `SkIcuLoader` / `icudtl.dat` text | Treat it as native diagnostic output. Text on stderr alone does not make a host request fail. |

Bus counts and channel counts are refreshed after negotiation, including declined
requests, because a plugin can select a different layout. The audio processor
uses the verified layout for buffer allocation and mono/stereo adaptation.
Use `audio_buses()` before and after `prepare()` to inspect current widths and
activation. A bus query is not a list of every layout the plugin supports. For
surround, sidechains, and separate output buses, see [multichannel audio](multichannel.md).

Allowances belong to individual operations. The same nonzero result remains an
error for required calls such as float32 support checks, `setupProcessing()`,
`setActive(true)`, `process()`, and component state save/restore. Unexpected native
errors, worker crashes, and timeouts still propagate to the caller. Vendor logs
remain available on stderr for diagnosis; the host does not infer success or
failure by matching their text.

## Worker timeouts and native crashes

`HostTimeoutError` means an operation exceeded its deadline. Check `plugin.closed`
when handling a native timeout. If the request expires in a queue or while waiting
for the instance lock, the plugin remains usable. An operation that times out
inside native code invalidates its handle. On the owning thread, the exception
is delivered when the plugin returns control.
In shared mode, replace the timed-out handle. If the bridge could not acknowledge
closure, reload its other instances as well. Dedicated timeouts require a new
worker. `HostCrashedError` indicates a worker exit or communication failure.

Calls requiring the main thread can wait while a native dialog or modal window
interaction is active. Audio processing uses a separate thread so normal editor
move/resize loops do not stop array requests. A vendor's own plugin can still
introduce blocking behavior internally.

## Silent or incomplete output

Confirm the array is `(channels, frames)` rather than `(frames, channels)`, the
sample rate is the actual array rate, and the plugin is an effect with a compatible
main bus. Check native bypass/mute/output settings and vendor licensing.

Streaming processing retains native latency. The first block of a lookahead
limiter can be entirely silent, and the final input remains buffered until you
flush zeros. Use `render()` for compensated offline results. Use explicit tails
when a delay/reverb is cut off after the original input length.

If rendering reports a latency change, let the plugin finish changing settings
and retry. Do not change an offline instance's configuration during a render.

## Editor cannot open

VST2/VST3 effects may lack a custom editor. macOS supports Cocoa/NSView paths, not
legacy Carbon editors. On Linux, check that the Wayland socket is accessible
and `libpyaudiohost-wayland.so.1` is on the dynamic loader path for native VST3
editors. X11-only VST3 and VST2 editors need X11 or XWayland with a valid `DISPLAY`. Windows uses pywin32 and
macOS uses PyObjC. Plugin editor containers do not require Tkinter.

On Weston 14.0.2 with the headless backend and kiosk shell, repeatedly opening
and closing windows can terminate the compositor. This also reproduces with
Weston's `weston-simple-shm` client. Use the desktop shell for headless editor tests.

Tkinter import errors from `examples/player.py` concern the standalone application.
Install Tk support for that Python distribution, or use another application UI.

## Playback errors, rate rejection, or dropouts

The library does not open an audio device. In the example, inspect the default
SoundDevice output and select audio with a rate supported by that device. The
example preserves file sample rate and does not resample it. Different file codecs
also depend on the installed SoundFile/libsndfile support.

Python scheduling, IPC, plugin DSP, and device buffering contribute to playback
behavior. Use an audio production thread and suitable device latency; avoid
blocking host calls directly in a strict low-latency callback. Chain edits may
require rebuilding the processing state and playback buffer.

## Progress does not update the GUI

`progress=` executes in the render caller's thread. If rendering runs on the GUI
thread, that thread cannot repaint while blocked. Run it in a background thread and
pass progress through a queue. Update widgets from the GUI thread's event loop.
Progress measures completed audio frames; native loading and cleanup can take time
without intermediate fractional updates. See [rendering](rendering.md).
