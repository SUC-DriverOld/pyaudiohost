"""Channel and bus validation shared by public handles and native bridges."""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np

from .errors import AudioHostError

MAX_CHANNELS = 64
MAX_BUSES = 32


def channel_count(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_CHANNELS:
        raise ValueError("channels must be an integer between 1 and 64")
    return value


def audio_array(audio):
    data = np.asarray(audio, dtype=np.float32)
    if data.ndim == 1:
        data = data[None, :]
    if data.ndim != 2 or not 1 <= data.shape[0] <= MAX_CHANNELS:
        raise ValueError("audio must have shape (channels, frames), with 1 through 64 channels")
    if not np.isfinite(data).all():
        raise ValueError("Audio samples must be finite")
    return np.ascontiguousarray(data)


def bus_config(config, *, output=False):
    if config is None:
        return None
    if not isinstance(config, Mapping):
        raise TypeError(
            "Bus configuration must map integer bus indices to channel counts or layouts"
        )
    if output and not config:
        raise ValueError("At least one output bus must be enabled")
    result = {}
    for index, value in config.items():
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < MAX_BUSES:
            raise ValueError("Bus indices must be integers between 0 and 31")
        layout = dict(value) if isinstance(value, Mapping) else {"channels": value}
        count = channel_count(layout.get("channels"))
        arrangement = layout.get("arrangement")
        if arrangement is not None and (
            isinstance(arrangement, bool)
            or not isinstance(arrangement, int)
            or not 0 < arrangement < 1 << 64
            or arrangement.bit_count() != count
        ):
            raise ValueError("A VST3 arrangement must be a 64-bit mask with one bit per channel")
        result[index] = {"channels": count, "arrangement": arrangement}
    if sum(item["channels"] for item in result.values()) > MAX_CHANNELS:
        raise ValueError("At most 64 channels can be enabled per input/output direction")
    return dict(sorted(result.items()))


def adapt_channels(audio, channels):
    """Preserve exact layouts; retain legacy mono/stereo conversion only."""
    if audio.shape[0] == channels:
        return np.ascontiguousarray(audio, dtype=np.float32)
    if audio.shape[0] == 1 and channels == 2:
        return np.repeat(audio, 2, axis=0)
    if audio.shape[0] == 2 and channels == 1:
        return audio.mean(axis=0, keepdims=True)
    raise AudioHostError(
        f"Cannot convert {audio.shape[0]} channels to {channels}; configure a matching layout or use process_buses()"
    )


def requested_buses(config, counts, channels):
    result = bus_config(config)
    if result is None:
        result = {0: {"channels": channels, "arrangement": None}} if counts else {}
    if any(index >= len(counts) for index in result):
        raise AudioHostError(
            f"Requested audio bus does not exist; plugin exposes {len(counts)} bus(es)"
        )
    return result
