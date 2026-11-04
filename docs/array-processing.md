# Array processing

## Array contract

Every processing method accepts audio in **`(channels, frames)`** order. The host
supports 1 through 64 channels and converts input to contiguous NumPy `float32`.
A one-dimensional array is interpreted as mono and becomes shape `(1, frames)`.
Outputs are always two-dimensional, even when input was one-dimensional.

Samples must be finite. The library does not normalize amplitudes or clip values
to `[-1, 1]`. File readers commonly use `(frames, channels)`; transpose that data
before passing it to the host. The application owns file I/O, conversion of channel
layouts, resampling, output devices, and saving.

Preparation accepts integer sample rates from 8,000 through 192,000 Hz, block sizes
from 1 through 8,192 frames, and a channel count from 1 through 64. The plugin must
support the requested channel configuration. Supplying a sample rate
informs the plugin of the array's rate; it does not resample the array.

`process()` and `PluginChain` use main bus 0. For surround layouts, different input
and output widths, external sidechains, or several instrument outputs, see
[multichannel audio](multichannel.md). Mono/stereo adaptation is retained; wider
layouts require matching channel counts and are never silently truncated.

## A single effect

```python
import numpy as np
from pyaudiohost import load_plugin

if __name__ == "__main__":
    block = np.zeros((2, 512), dtype=np.float32)
    with load_plugin("/path/to/effect.vst3") as effect:
        effect.prepare(sample_rate=48000, block_size=512, channels=2)
        effect.open_editor()
        output = effect.process(block, position=0, tempo=120)
        assert output.shape == block.shape
```

`Plugin.process()` retains DSP state and reported native latency. If the input is
longer than the prepared maximum block size, the handle splits it into smaller
blocks and joins the results. If not already prepared, it prepares at 48 kHz, or
the explicit `sample_rate`, using a suitable maximum block size. Changing rate or
channel count automatically prepares again and interrupts the existing stream.

## A streaming effect chain

```python
import numpy as np
from pyaudiohost import PluginChain

if __name__ == "__main__":
    audio = np.zeros((2, 48000), dtype=np.float32)
    with PluginChain(
        ["/path/to/eq.vst3", "/path/to/compressor.vst3"],
        sample_rate=48000,
        block_size=512,
        channels=2,
    ) as chain:
        blocks = []
        for start in range(0, audio.shape[1], 512):
            blocks.append(chain.process(audio[:, start : start + 512]))
        processed = np.concatenate(blocks, axis=1)
```

A chain advances its frame position automatically. `position=` can override the
position of an individual call. The host forwards sample position and tempo to
VST2/VST3 effects; AU transport/tempo callbacks are not implemented. Each call
returns exactly as many frames as it receives. The last block may be shorter.
`reset()` clears native processing state and returns the chain position to zero.
`process(reset=True)` does this immediately before processing its input.

## Latency and the end of a stream

`chain.latency_samples` sums the reported latencies of enabled effects. Streaming
output retains that latency: its initial samples may be silent and the final
input samples may remain buffered in the plugins. Applications that need to hear
the entire input must feed enough zero samples to flush the delayed end, discard
the initial latency, and track the audible playback position separately.

Use `chain.render(audio)` for offline output with latency compensation and an
exact input-length result. See [rendering](rendering.md) for tail handling.
The standalone player's session implements latency warmup, flushing, and
playback-position tracking outside the library.

## Concurrency and ownership

Use one processing stream per plugin instance. Do not pass the same live instance
to independently running chains. The command channel serializes access, but that
does not make shared DSP history appropriate for unrelated audio streams.

Native processing happens in a dedicated thread inside each plugin worker.
Lifecycle operations and editor events use the worker's main thread. IPC calls
are blocking, so run audio production in an application worker and buffer device
output appropriately. This design does not offer a hard real-time scheduling
guarantee. See [architecture](architecture.md).
