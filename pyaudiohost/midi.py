"""Validated MIDI note events, scheduled relative to an audio array."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class MidiNote:
    """A note-on or note-off event delivered with Plugin.process(midi=...).

    Parameters
    ----------
    note : int
        MIDI pitch from 0 through 127; 60 is middle C.
    velocity : float, default 1.0
        Normalized attack velocity in (0, 1]. Zero sends a note-off.
    channel : int, default 0
        Zero-based MIDI channel from 0 through 15.
    sample_offset : int, default 0
        Event position in frames relative to the beginning of the process()
        array or render() score. In process(), it must be smaller than the array's
        frame count. In render(), note-offs may be exactly at the score's end.
        Offsets are adjusted automatically for native processing blocks.

    Notes
    -----
    This interface supports note input only, without controllers, sustain pedal,
    pitch bend, SysEx, or MIDI output. A matching zero-velocity event releases a
    note; otherwise it can keep sounding across subsequent processing calls.
    """

    note: int
    velocity: float = 1.0
    channel: int = 0
    sample_offset: int = 0

    def __post_init__(self):
        for name, minimum, maximum in (("note", 0, 127), ("channel", 0, 15)):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not minimum <= value <= maximum
            ):
                raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
        if (
            not isinstance(self.velocity, (int, float))
            or not math.isfinite(self.velocity)
            or not 0 <= self.velocity <= 1
        ):
            raise ValueError("velocity must be a finite number between 0 and 1")
        if (
            isinstance(self.sample_offset, bool)
            or not isinstance(self.sample_offset, int)
            or self.sample_offset < 0
        ):
            raise ValueError("sample_offset must be a nonnegative integer")

    def message(self) -> tuple[int, int, int]:
        """Return the MIDI 1.0 status, pitch, and 7-bit velocity bytes."""
        velocity = max(1, round(self.velocity * 127)) if self.velocity else 0
        return (0x90 if velocity else 0x80) | self.channel, self.note, velocity


def validate_notes(notes, frames, *, limit=4096):
    result = tuple(notes)
    if limit is not None and len(result) > limit:
        raise ValueError("At most 4096 MIDI notes are accepted per process() call")
    for note in result:
        if not isinstance(note, MidiNote):
            raise TypeError("midi must contain MidiNote instances")
        if note.sample_offset >= frames:
            raise ValueError("MIDI sample_offset must be smaller than the audio frame count")
    return tuple(sorted(result, key=lambda note: note.sample_offset))
