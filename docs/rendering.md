# Offline rendering

`PluginChain.render()` for effects and `Plugin.render()` for instruments return
NumPy arrays. `Plugin.render_buses()` returns a dictionary of arrays for separate
instrument outputs. They process snapshots using separate offline plugin
instances; file writing belongs to the application.

```python
result = chain.render(
    audio,
    tail_seconds=2.0,
    progress=lambda fraction: print(f"Rendering: {fraction:.1%}"),
)
```

The chain must be configured for the array's channel count and actual sample rate.
See [array processing](array-processing.md) for the input contract.

## Instrument rendering

For an instrument, call `instrument.render(duration_seconds, midi=notes, ...)`.
It generates audio from a note score, releases held notes at the end, compensates
native latency, and optionally retains a release/effects tail. It shares the
block renderer and progress/cancellation conventions with effect-chain rendering.
See [instruments](instruments.md#high-level-offline-rendering) for the full API and
an example. The caller's live instrument is not reconfigured or advanced.

Pass `output_bus=index` to select an enabled instrument output, or call
`render_buses()` to collect all enabled outputs in one pass. Bus configuration is
inherited from the live handle and can be overridden for the offline copy. All
outputs share note timing, latency compensation, tail trimming, and one progress
callback; arrays stay aligned even when their widths differ. See
[multiple output rendering](multichannel.md#render-separate-instrument-outputs).

An instrument's automatic tail uses a configurable search window
(`max_tail_seconds`, default 30 seconds), then trims trailing silence. The whole
window is processed to preserve unreported releases and delayed echoes. The
effect-chain automatic tail below uses the sum of plugin-reported tails instead.

## Snapshots and latency

Rendering captures the enabled plugins' current native states, creates new
instances, restores those states, and prepares the copies for offline processing.
Parameters changed through native editors are included when the plugin's state
implementation saves them. The playback instances and their editors remain alive;
rendering does not consume their audio history. Capturing state briefly serializes
with other commands on the corresponding live instance.

The renderer discards the combined leading processing latency and feeds enough
zeros to retrieve the final input frames. A plugin chain with a latency longer
than one block still produces a complete input-length result. Reported combined
latency above 30 seconds is rejected. A detected latency change during rendering
raises `AudioHostError`; retry after the plugin's settings have stabilized.

## Progress callbacks

Pass a callable as `progress=`. The callback receives a float in `[0.0, 1.0]`:

- `0.0` when the rendering operation begins.
- Increasing values after processed audio blocks, including latency/tail flushing.
- `1.0` when all audio blocks have completed successfully.

Progress is based on processed frames, not elapsed time. Plugin loading, state
capture, preparation, and cleanup do not have frame-based sub-progress. Rendering
an empty array still emits start/completion progress on success.

The callback runs synchronously in the thread that called `render()`. Keep it
quick. If it raises, rendering stops, temporary instances are closed, and the
exception propagates to the caller. The return value is the rendered array, or
bus dictionary when requesting all outputs; progress is delivered through the
callback rather than returned as a second value.

For a GUI, run rendering in a background thread and pass progress through a queue:

```python
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, SimpleQueue
from threading import Event

executor = ThreadPoolExecutor(max_workers=1)
updates = SimpleQueue()
cancel = Event()

# Run this from an application's start-render action.
future = executor.submit(
    chain.render,
    audio,
    tail_seconds=1.0,
    progress=updates.put,
    cancel=cancel,
)


# Call this periodically from the GUI's own thread/event loop.
def poll_render():
    try:
        while True:
            fraction = updates.get_nowait()
            print(f"Update your progress widget: {fraction:.1%}")
    except Empty:
        pass
    if future.done():
        result = future.result()  # Propagates failures; use result in your app.
        return result
    return None
```

Keep `chain` alive until the future finishes. Do not update Tk, Cocoa, Qt, or other
GUI widgets directly from the render callback. Shut down the executor during
application cleanup, after cancelling/waiting for any active render. The
[standalone player](examples.md) shows the queue pattern in a complete application.

## Cancellation and failures

Pass a `threading.Event` as `cancel=`. Calling `cancel.set()` requests cancellation;
the renderer checks between plugin creations and audio blocks and raises
`AudioHostError("Render cancelled")`. No partial array is returned. Cancellation
cannot interrupt a native call already in progress; worker timeouts still apply.

Each chain or instrument handle permits one render at a time. A second concurrent render on it
raises `AudioHostError`. A failed or cancelled render releases its temporary
plugins and render lock, so a later render can start normally. The live instances
are not replaced by the offline copies.

## Tail modes

| Value | Result length and behavior |
| --- | --- |
| `tail_seconds=0.0` (default) | Exactly the input frame count, with leading latency compensated |
| `tail_seconds=n` | Input frames plus `round(n * sample_rate)` frames; `n` must be finite and between 0 and 30 |
| `tail_seconds=None` | Flush the sum of reported tails, capped at 30 seconds, then trim trailing samples at or below `1e-6` in absolute amplitude |

Automatic trimming never shortens the result below the original input length.
Reported tails can be inaccurate or infinite; choose an explicit duration when a
reproducible output length matters. Delays and reverbs may need a longer explicit
tail than a plugin reports. Latency compensation removes processing delay and
does not remove a musically intentional delay or reverb.
