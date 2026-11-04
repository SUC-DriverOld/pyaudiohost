"""Public note validation, block scheduling, and native event ABI checks."""

import ctypes as C
from types import SimpleNamespace

import numpy as np
import pytest

from pyaudiohost import AudioHostError, MidiNote, Plugin
from pyaudiohost.backends._com import call, query, release
from pyaudiohost.backends._common import I
from pyaudiohost.backends._vst3_events import Event, EventList
from pyaudiohost.backends.vst2 import VstMidiEvent, midi_events


@pytest.mark.parametrize(
    "kwargs",
    [
        {"note": -1},
        {"note": 128},
        {"note": True},
        {"note": 60.5},
        {"velocity": -0.1},
        {"velocity": 1.1},
        {"velocity": float("nan")},
        {"velocity": float("inf")},
        {"channel": -1},
        {"channel": 16},
        {"sample_offset": -1},
        {"sample_offset": 0.5},
        {"sample_offset": True},
    ],
)
def test_invalid_notes_are_rejected(kwargs):
    with pytest.raises(ValueError):
        MidiNote(**{"note": 60, **kwargs})


def test_note_messages_preserve_channel_and_zero_velocity_means_note_off():
    assert MidiNote(60, 1, channel=15).message() == (0x9F, 60, 127)
    assert MidiNote(60, 0, channel=15).message() == (0x8F, 60, 0)
    assert MidiNote(60, 0.0001).message() == (0x90, 60, 1)


class RecordingWorker:
    def __init__(self):
        self.calls = []

    def request(self, operation, audio, position, playing, tempo, **kwargs):
        notes = kwargs.get("midi", ())
        self.calls.append((audio.shape[1], position, notes))
        result = audio.copy()
        for note in notes:
            result[:, note.sample_offset] = note.velocity
        return {"audio": result, "timing": {"latency": 0, "tail": 0}}


def plugin_handle():
    plugin = Plugin.__new__(Plugin)
    plugin._worker = RecordingWorker()
    plugin._setup = (48000, 4, 2, False)
    plugin.bypassed = False
    return plugin


def test_public_process_sorts_events_and_adjusts_offsets_across_native_blocks():
    plugin = plugin_handle()
    notes = [
        MidiNote(63, 0.4, sample_offset=10),
        MidiNote(60, 0.8),
        MidiNote(61, 0.7, sample_offset=3),
        MidiNote(62, 0.6, sample_offset=4),
    ]
    result = plugin.process(np.zeros((2, 11), np.float32), position=100, midi=notes)
    np.testing.assert_allclose(result[0, [0, 3, 4, 10]], [0.8, 0.7, 0.6, 0.4])
    assert [(frames, position) for frames, position, events in plugin._worker.calls] == [
        (4, 100),
        (4, 104),
        (3, 108),
    ]
    assert [
        [(event.note, event.sample_offset) for event in events]
        for frames, position, events in plugin._worker.calls
    ] == [[(60, 0), (61, 3)], [(62, 0)], [(63, 2)]]
    assert notes[0].sample_offset == 10


def test_invalid_block_offsets_and_bypassed_notes_do_not_reach_worker():
    plugin = plugin_handle()
    for audio, notes in [
        (np.zeros((2, 4)), [MidiNote(60, sample_offset=4)]),
        (np.zeros((2, 0)), [MidiNote(60)]),
        (np.zeros((2, 4)), [object()]),
    ]:
        with pytest.raises((ValueError, TypeError)):
            plugin.process(audio, midi=notes)
    plugin.bypassed = True
    with pytest.raises(ValueError, match="bypassed"):
        plugin.process(np.zeros((2, 4)), midi=[MidiNote(60)])
    assert not plugin._worker.calls


def test_vst2_event_layout_and_pointer_lifetimes():
    notes = [
        MidiNote(60, 1, sample_offset=3),
        MidiNote(60, 0, channel=2, sample_offset=7),
        MidiNote(64, 0.5),
    ]
    header, keepalive = midi_events(notes)
    assert C.sizeof(VstMidiEvent) == 32
    assert VstMidiEvent.data.offset == 24
    assert type(header).events.offset == (16 if C.sizeof(C.c_void_p) == 8 else 8)
    assert header.count == 3 and len(keepalive) == 3
    events = [
        C.cast(header.events[i], C.POINTER(VstMidiEvent)).contents for i in range(header.count)
    ]
    assert [(event.type, event.size, event.offset) for event in events] == [
        (1, 32, 3),
        (1, 32, 7),
        (1, 32, 0),
    ]
    assert [tuple(event.data[:3]) for event in events] == [
        (0x90, 60, 127),
        (0x82, 60, 0),
        (0x90, 64, 64),
    ]


def test_vst3_events_through_real_c_vtable():
    assert C.sizeof(Event) == 48 and Event.payload.offset == 24
    events = EventList(
        [
            MidiNote(60, 0.5, channel=3, sample_offset=10),
            MidiNote(60, 0, channel=3, sample_offset=40),
        ]
    )
    identity = query(events.pointer, "event_list")
    assert identity == events.pointer
    assert call(identity, 3) == 2
    event = Event()
    assert call(identity, 4, I, (I, C.POINTER(Event)), (0, C.byref(event))) == 0
    assert (event.bus, event.offset, event.flags, event.type) == (0, 10, 1, 0)
    assert event.payload.note_on.channel == 3 and event.payload.note_on.pitch == 60
    assert event.payload.note_on.velocity == 0.5 and event.payload.note_on.note_id == -1
    assert call(identity, 4, I, (I, C.POINTER(Event)), (1, C.byref(event))) == 0
    assert event.type == 1 and event.offset == 40
    assert event.payload.note_off.channel == 3 and event.payload.note_off.note_id == -1
    assert call(identity, 4, I, (I, C.POINTER(Event)), (-1, C.byref(event))) != 0
    release(identity)


def test_vst2_zero_input_instrument_receives_notes_before_float_processing():
    from pyaudiohost.backends import vst2

    notes, level = [], [0.0]

    @vst2.CALLBACK
    def dispatch(effect, opcode, index, value, pointer, option):
        if opcode == 25:

            class Header(C.Structure):
                _fields_ = [("count", I), ("reserved", C.c_ssize_t), ("events", C.c_void_p * 2)]

            header = C.cast(pointer, C.POINTER(Header)).contents
            assert header.count == 2
            for address in header.events:
                event = C.cast(address, C.POINTER(VstMidiEvent)).contents
                notes.append((event.offset, event.data[0], event.data[2]))
        return 0

    @vst2.PROCESS
    def process(effect, inputs, outputs, frames):
        for frame in range(frames):
            for offset, status, velocity in notes:
                if offset == frame:
                    level[0] = velocity / 127 if status & 0xF0 == 0x90 else 0
            for channel in range(2):
                outputs[channel][frame] = level[0]
        notes.clear()

    effect = vst2.AEffect(
        inputs=0, outputs=2, flags=256, dispatcher=dispatch, process_replacing=process
    )
    backend = vst2.VST2Backend.__new__(vst2.VST2Backend)
    backend.effect, backend.time = C.pointer(effect), vst2.TimeInfo()
    backend.description, backend.prepared = {"is_instrument": True}, False
    backend.prepare(48000, 64, 2)
    result = backend.process(
        np.full((2, 64), 9, np.float32),
        midi=[MidiNote(60, 1, sample_offset=10), MidiNote(60, 0, sample_offset=40)],
    )
    expected = np.zeros((2, 64), np.float32)
    expected[:, 10:40] = 1
    np.testing.assert_array_equal(result, expected)


def test_au_zero_input_instrument_configuration_and_midi_before_render():
    from pyaudiohost.backends import au

    backend = au.AUBackend.__new__(au.AUBackend)
    backend.description = {"is_instrument": True}
    backend.prepared = False
    backend.unit = None
    backend._input_callback = au.RENDER(lambda *args: 0)
    calls = []
    backend._set = lambda prop, value, scope=0, *args, **kwargs: calls.append(("set", prop, scope))
    backend._get = lambda prop, ctype, scope=0, element=0: (
        au.U(0 if scope == 1 else 1)
        if prop == 11
        else au.StreamFormat(48000, au.fourcc("lpcm"), 41, 4, 1, 4, 2, 32, 0)
    )
    backend.timing = lambda: {"latency": 0, "tail": 0}

    def render(unit, flags, timestamp, bus, frames, buffers):
        calls.append(("render", frames))
        return 0

    backend.au = SimpleNamespace(
        AudioUnitInitialize=lambda unit: 0,
        AudioUnitRender=render,
        MusicDeviceMIDIEvent=lambda unit, *args: calls.append(("midi", *args)) or 0,
    )
    backend.prepare(48000, 64)
    assert ("set", 8, 2) in calls and ("set", 8, 1) not in calls
    backend.process(
        np.zeros((2, 64), np.float32),
        midi=[MidiNote(60, 1, sample_offset=10), MidiNote(60, 0, sample_offset=40)],
    )
    assert calls[-3:] == [("midi", 0x90, 60, 127, 10), ("midi", 0x80, 60, 0, 40), ("render", 64)]


def test_au_mono_output_downmixes_a_stereo_only_instrument():
    from pyaudiohost.backends import au

    backend = au.AUBackend.__new__(au.AUBackend)
    backend.description = {"is_instrument": True}
    backend.prepared, backend.unit = False, None
    backend._input_callback = au.RENDER(lambda *args: 0)
    backend._get = lambda prop, ctype, scope=0, element=0: (
        au.U(0 if scope == 1 else 1)
        if prop == 11
        else au.StreamFormat(48000, au.fourcc("lpcm"), 41, 4, 1, 4, 2, 32, 0)
    )
    backend.timing = lambda: {"latency": 0, "tail": 0}
    layouts = []

    def set_property(prop, value, scope=0, *args, **kwargs):
        if prop == 8:
            layouts.append(value.channels)
            if value.channels != 2:
                raise AudioHostError("This instrument accepts stereo output only")

    def render(unit, flags, timestamp, bus, frames, buffers):
        output = C.cast(buffers, C.POINTER(au.BufferList)).contents
        for channel in range(output.count):
            pointer = C.cast(output.buffers[channel].data, C.POINTER(C.c_float))
            np.ctypeslib.as_array(pointer, shape=(frames,))[:] = channel + 1
        return 0

    backend._set = set_property
    backend.au = SimpleNamespace(AudioUnitInitialize=lambda unit: 0, AudioUnitRender=render)
    backend.prepare(48000, 64, channels=1)
    assert layouts == [1, 2] and backend._unit_channels == 2
    result = backend.process(np.zeros((1, 64), np.float32))
    assert result.shape == (1, 64)
    np.testing.assert_array_equal(result, 1.5)
