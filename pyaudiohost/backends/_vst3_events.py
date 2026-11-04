"""VST3 IEventList and note event ABI, matching Steinberg's ivstevents.h."""

from __future__ import annotations

import ctypes as C

from ._com import Interface
from ._common import D, F, I


class NoteOn(C.Structure):
    _fields_ = [
        ("channel", C.c_int16),
        ("pitch", C.c_int16),
        ("tuning", F),
        ("velocity", F),
        ("length", I),
        ("note_id", I),
    ]


class NoteOff(C.Structure):
    _fields_ = [
        ("channel", C.c_int16),
        ("pitch", C.c_int16),
        ("velocity", F),
        ("note_id", I),
        ("tuning", F),
    ]


class Payload(C.Union):
    # Other SDK event types make the union 24 bytes, aligned to eight bytes.
    _fields_ = [("note_on", NoteOn), ("note_off", NoteOff), ("storage", C.c_uint64 * 3)]


class Event(C.Structure):
    _fields_ = [
        ("bus", I),
        ("offset", I),
        ("ppq", D),
        ("flags", C.c_uint16),
        ("type", C.c_uint16),
        ("payload", Payload),
    ]


class EventList(Interface):
    def __init__(self, notes, position=0, sample_rate=48000, tempo=120.0):
        self.events = []
        for note in notes:
            event = Event(
                bus=0,
                offset=note.sample_offset,
                ppq=(position + note.sample_offset) / sample_rate * tempo / 60,
                flags=1,
                type=0 if note.velocity else 1,
            )
            payload = event.payload.note_on if note.velocity else event.payload.note_off
            payload.channel, payload.pitch = note.channel, note.note
            payload.velocity, payload.note_id = note.velocity, -1
            self.events.append(event)
        super().__init__(
            "event_list",
            [
                (I, (), lambda: len(self.events)),
                (I, (I, C.POINTER(Event)), self.get_event),
                (I, (C.POINTER(Event),), lambda event: -1),
            ],
        )

    def get_event(self, index, output):
        if not output or not 0 <= index < len(self.events):
            return -1
        C.memmove(output, C.byref(self.events[index]), C.sizeof(Event))
        return 0
