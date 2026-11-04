"""Shared offline block rendering for effects and instruments."""

from __future__ import annotations

import numpy as np

from .errors import AudioHostError


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise AudioHostError("Render cancelled")


def render_blocks(
    *,
    channels,
    block_size,
    output_frames,
    latency,
    process_block,
    progress=None,
    cancel=None,
    trim_tail_at=None,
    minimum_frames=0,
):
    """Flush latency and tails, reporting processed frames in the caller's thread.

    Callers emit initial progress before snapshot/setup. Extra minimum_frames
    allow a final instrument note-off even when the output ends at that sample.
    """
    check_cancel(cancel)
    output = np.empty((channels, output_frames), np.float32)
    total = max(output_frames + latency, minimum_frames)
    skip, written = latency, 0
    last_audible = trim_tail_at
    for position in range(0, total, block_size):
        check_cancel(cancel)
        count = min(block_size, total - position)
        data = process_block(position, count)
        if data.shape != (channels, count):
            raise AudioHostError("A plugin returned an invalid audio block shape")
        if not np.isfinite(data).all():
            raise AudioHostError("A plugin produced non-finite audio samples")
        ignored = min(skip, count)
        skip -= ignored
        data = data[:, ignored:][:, : output_frames - written]
        output[:, written : written + data.shape[1]] = data
        if trim_tail_at is not None:
            audible = np.flatnonzero(np.any(np.abs(data) > 1e-6, axis=0))
            if audible.size:
                last_audible = max(last_audible, written + int(audible[-1]) + 1)
        written += data.shape[1]
        if progress:
            progress(min(1.0, (position + count) / total))
    if progress and total == 0:
        progress(1.0)
    return output[:, :last_audible].copy() if trim_tail_at is not None else output
