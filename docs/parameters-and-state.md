# Parameters and state

## Normalized parameters

```python
for parameter in effect.parameters():
    print(parameter["id"], parameter["name"], parameter["value"], parameter["display"])

# Choose a writable parameter by name or ID rather than assuming a fixed index.
parameter = next(p for p in effect.parameters() if not p["read_only"])
effect.set_parameter(parameter["id"], 0.5)
```

Every format exposes normalized values from `0.0` through `1.0`. These are not
necessarily physical units: `0.5` might represent 0 dB, a frequency, or a discrete
option depending on the plugin. Use its display string for presentation. For AU,
normalization currently maps the native minimum/maximum linearly.

Common parameter dictionary fields:

| Field | Meaning |
| --- | --- |
| `id` | String identifier accepted by `set_parameter()` |
| `name` | Native parameter title |
| `value` | Current normalized value |
| `min`, `max` | Normalized API bounds, 0 and 1 |
| `default` | Normalized default when available; may be `None` |
| `unit` | Native unit label when available |
| `display` | Display string derived from the native parameter |
| `read_only` | Whether the plugin identifies it as read only |
| `steps` | Discrete-step metadata when provided by the VST3 backend |

Non-finite or out-of-range values raise `ValueError`. Read-only support and native
automation behavior depend on the format/plugin. VST3 parameter changes are queued
to the next audio process call. State capture flushes queued changes when the
processor has been prepared. There is no sample-accurate automation scheduling API.

## A plugin's native state

```python
state = effect.save_state()  # bytes
# Store these bytes wherever your application chooses.
effect.load_state(state)
```

VST2 uses a native chunk when available and otherwise stores parameter values.
VST3 stores component/controller streams. AU serializes its class-info property.
The byte format is host-specific, not a generic `.fxp`, `.fxb`, or vendor preset
file format. `load_state()` accepts at most 32 MiB.

Restore state into the same plugin class and use a compatible installed plugin
version. The amount of editor, preset, or DSP information included depends on the
plugin. Native state is not a portable copy of the plugin binary or its license.

`effect.snapshot()` returns a serializable dictionary with `instance_id`, a
`PluginDescription` dictionary, `bypassed`, and base64-encoded native `state`.
`effect.clone()` creates a fresh independently owned instance with the current
settings, prepares it, and returns a `Plugin` handle. Cloning copies settings,
not a live stream's in-flight delay buffers. Close clones explicitly.

## Saving an entire chain

```python
saved = chain.save_state()  # UTF-8 JSON bytes
chain.load_state(saved)

# A dictionary snapshot is also accepted.
chain.load_state(chain.snapshot())
```

Chain state records version, sample rate, block size, channel count, ordered
plugin descriptions, instance IDs, bypass flags, and native states. Loading first
creates/prepares replacements. If a replacement fails, it is closed and the
existing chain remains in place. After success, the old owned instances are
closed, old borrowed instances are detached, and playback position resets to zero.
Plugin paths must still resolve on the destination machine; the host does not
relocate missing plugins automatically.

## Ownership and bypass

Paths or descriptions passed to `PluginChain` create instances owned by that
chain. Closing the chain or removing one of those instances closes its worker.
`remove_plugin()` returns that now-closed handle; use its saved state to create a
new instance if necessary.

An existing `Plugin` passed to the chain is borrowed. Removing it, restoring the
chain, or closing the chain does not close that external handle. The caller keeps
responsibility for its lifetime. A plugin instance cannot appear twice in one
chain, and should not be shared by independent active audio streams.

Set `effect.bypassed = True` to skip it in streaming processing and offline
snapshots. Bypassing removes its contribution to reported chain latency. Changes
to chain order/bypass can change stream timing, so applications should reset or
rebuild their playback buffers appropriately; the example session does this.
