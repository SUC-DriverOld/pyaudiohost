"""VST 2.4 ABI implemented with ctypes, including shell effects and native editors."""

from __future__ import annotations

import ctypes as C
import json
import os
from pathlib import Path

import numpy as np

from .._channels import adapt_channels, bus_config, requested_buses
from ..errors import AudioHostError
from ._common import F, I, P, bundle_binary, channel_pointers, text, unload_library
from ._window import NativeWindow


class AEffect(C.Structure):
    pass


EFFECT_P = C.POINTER(AEffect)
CALLBACK = C.CFUNCTYPE(C.c_ssize_t, EFFECT_P, I, I, C.c_ssize_t, P, F)
PROCESS = C.CFUNCTYPE(None, EFFECT_P, C.POINTER(C.POINTER(F)), C.POINTER(C.POINTER(F)), I)
SET_PARAM = C.CFUNCTYPE(None, EFFECT_P, I, F)
GET_PARAM = C.CFUNCTYPE(F, EFFECT_P, I)
AEffect._fields_ = [
    ("magic", I),
    ("dispatcher", CALLBACK),
    ("legacy_process", P),
    ("set_parameter", SET_PARAM),
    ("get_parameter", GET_PARAM),
    ("programs", I),
    ("parameters", I),
    ("inputs", I),
    ("outputs", I),
    ("flags", I),
    ("reserved1", C.c_ssize_t),
    ("reserved2", C.c_ssize_t),
    ("initial_delay", I),
    ("real_qualities", I),
    ("off_qualities", I),
    ("io_ratio", F),
    ("object", P),
    ("user", P),
    ("unique_id", I),
    ("version", I),
    ("process_replacing", PROCESS),
    ("process_double", P),
    ("future", C.c_char * 56),
]


class TimeInfo(C.Structure):
    _fields_ = [
        (name, C.c_double)
        for name in (
            "position",
            "sample_rate",
            "nanoseconds",
            "ppq",
            "tempo",
            "bar",
            "cycle_start",
            "cycle_end",
        )
    ] + [
        (name, I)
        for name in (
            "numerator",
            "denominator",
            "smpte_offset",
            "smpte_rate",
            "next_clock",
            "flags",
        )
    ]


class EditorRect(C.Structure):
    _fields_ = [(name, C.c_int16) for name in ("top", "left", "bottom", "right")]


class VstMidiEvent(C.Structure):
    _fields_ = [
        ("type", I),
        ("size", I),
        ("offset", I),
        ("flags", I),
        ("note_length", I),
        ("note_offset", I),
        ("data", C.c_uint8 * 4),
        ("detune", C.c_int8),
        ("off_velocity", C.c_uint8),
        ("reserved1", C.c_uint8),
        ("reserved2", C.c_uint8),
    ]


def midi_events(notes):
    """Own VstEvents and all referenced VstMidiEvent buffers for effProcessEvents."""

    class Events(C.Structure):
        _fields_ = [("count", I), ("reserved", C.c_ssize_t), ("events", P * max(2, len(notes)))]

    events = []
    for note in notes:
        event = VstMidiEvent(
            type=1, size=C.sizeof(VstMidiEvent), offset=note.sample_offset, flags=1
        )
        event.data[:3] = note.message()
        events.append(event)
    header = Events(count=len(events))
    for index, event in enumerate(events):
        header.events[index] = C.addressof(event)
    return header, events


class VST2Backend:
    def __init__(self, path, plugin_id=None):
        self.path = str(Path(path).resolve())
        self.selected_id = C.c_int32(int(plugin_id.split(":", 1)[1], 16)).value if plugin_id else 0
        self.sample_rate, self.block_size, self.channels, self.offline = 48000, 1024, 2, False
        self.prepared = False
        self.window = None
        self.time = TimeInfo()
        self.time.sample_rate = self.sample_rate
        self.time.tempo = 120
        self.time.numerator = self.time.denominator = 4
        self._directory = C.create_string_buffer(os.fsencode(Path(path).parent))
        self._callback = CALLBACK(self._host)
        self.library = C.CDLL(str(bundle_binary(path, "vst2")))
        self.effect = None
        try:
            self._open(path, plugin_id)
        except BaseException:
            self.close()
            raise

    def _open(self, path, plugin_id):
        entry = next(
            (
                getattr(self.library, name)
                for name in ("VSTPluginMain", "main", "main_macho")
                if hasattr(self.library, name)
            ),
            None,
        )
        if entry is None:
            raise AudioHostError("No VSTPluginMain entry point")
        entry.argtypes = [CALLBACK]
        entry.restype = EFFECT_P
        self.effect = entry(self._callback)
        if not self.effect or self.effect.contents.magic != 0x56737450:
            self.effect = None
            raise AudioHostError("The binary did not return a valid VST2 effect")
        self.dispatch(0)
        effect = self.effect.contents
        if (
            not 0 <= effect.parameters <= 16384
            or not 0 <= effect.inputs <= 64
            or not 0 < effect.outputs <= 64
        ):
            raise AudioHostError("Invalid VST2 channel or parameter count")
        self.description = {
            "id": f"vst2:{effect.unique_id & 0xFFFFFFFF:08X}",
            "name": self._string(45) or self._string(48) or Path(path).stem,
            "path": self.path,
            "format": "vst2",
            "vendor": self._string(47),
            "version": str(effect.version),
            "is_instrument": bool(effect.flags & 256) or self.dispatch(35) in (2, 11),
        }
        if plugin_id and self.description["id"] != plugin_id:
            raise AudioHostError("The VST2 shell returned a different effect ID")

    def dispatch(self, opcode, index=0, value=0, pointer=None, option=0.0):
        return self.effect.contents.dispatcher(self.effect, opcode, index, value, pointer, option)

    def _string(self, opcode, index=0):
        buffer = C.create_string_buffer(512)
        self.dispatch(opcode, index=index, pointer=buffer)
        return text(buffer.value)

    def _host(self, effect, opcode, index, value, pointer, option):
        try:
            if opcode == 1:
                return 2400
            if opcode == 2:
                return self.selected_id
            if opcode == 7:
                return C.addressof(self.time)
            if opcode in (0, 13, 14, 42, 43):
                return 1
            if opcode == 15:
                if self.window:
                    self.window.resize(index, value)
                return 1
            if opcode == 16:
                return int(self.sample_rate)
            if opcode == 17:
                return self.block_size
            if opcode == 23:
                return 4 if self.offline else (2 if self.prepared else 1)
            if opcode == 24:
                return 1
            if opcode in (32, 33):
                C.memmove(pointer, b"PyAudioHost\0", 12)
                return 1
            if opcode == 34:
                return 1000
            if opcode == 37:
                feature = C.string_at(pointer) if pointer else b""
                return (
                    1
                    if feature
                    in (
                        b"sendVstTimeInfo",
                        b"sizeWindow",
                        b"startStopProcess",
                        b"shellCategory",
                        b"supportShell",
                        b"sendVstEvents",
                        b"sendVstMidiEvent",
                    )
                    else 0
                )
            if opcode == 38:
                return 1
            if opcode == 41:
                return C.addressof(self._directory)
        except Exception:  # noqa: BLE001 -- exceptions must never escape a C ABI callback.
            return 0
        return 0

    def scan(self):
        if self.dispatch(35) != 10:
            return [self.description]
        result, seen = [], set()
        for _ in range(4096):
            name = C.create_string_buffer(256)
            identifier = self.dispatch(70, pointer=name) & 0xFFFFFFFF
            if identifier == 0:
                return result
            if identifier in seen:
                raise AudioHostError("VST2 shell repeated a child identifier")
            seen.add(identifier)
            result.append(
                {
                    **self.description,
                    "id": f"vst2:{identifier:08X}",
                    "name": text(name.value),
                    "is_instrument": False,
                }
            )
        raise AudioHostError("VST2 shell did not terminate its enumeration")

    def audio_buses(self):
        result = {}
        for name, count in (
            ("inputs", self.effect.contents.inputs),
            ("outputs", self.effect.contents.outputs),
        ):
            if not 0 <= count <= 64:
                raise AudioHostError("Invalid VST2 channel count")
            enabled = getattr(self, "_active_inputs" if name == "inputs" else "_active_outputs", {})
            result[name] = (
                [
                    {
                        "index": 0,
                        "name": name[:-1],
                        "channels": count,
                        "main": True,
                        "arrangement": None,
                        "active": 0 in enabled if self.prepared else None,
                    }
                ]
                if count
                else []
            )
        return result

    def _configure_buses(self, channels, input_buses, output_buses):
        effect = self.effect.contents
        self._input_config = bus_config(input_buses)
        self._output_config = bus_config(output_buses, output=True)
        plans = [
            requested_buses(self._input_config, [effect.inputs] if effect.inputs else [], channels),
            requested_buses(self._output_config, [effect.outputs], channels),
        ]
        for is_input, config, actual, plan in (
            (True, self._input_config, effect.inputs, plans[0]),
            (False, self._output_config, effect.outputs, plans[1]),
        ):
            if not 0 <= actual <= 64:
                raise AudioHostError("Invalid VST2 channel count")
            if any(value["arrangement"] is not None for value in plan.values()):
                raise AudioHostError("Explicit speaker masks are available for VST3 only")
            legacy = (
                config is None
                and channels in (1, 2)
                and (actual in (1, 2) or (is_input and actual > 2 and effect.outputs in (1, 2)))
            )
            if plan and actual != plan[0]["channels"] and not legacy:
                raise AudioHostError(
                    f"VST2 exposes {effect.inputs} input and {effect.outputs} output pins; requested layout is unsupported"
                )
        self._active_inputs = {0: effect.inputs} if plans[0] else {}
        self._active_outputs = {0: effect.outputs} if plans[1] else {}

    def prepare(
        self,
        sample_rate,
        block_size,
        channels=2,
        offline=False,
        *,
        input_buses=None,
        output_buses=None,
    ):
        if not self.effect.contents.process_replacing:
            raise AudioHostError("The VST2 effect has no float32 replacing processor")
        if self.prepared:
            self.dispatch(72)
            self.dispatch(12, value=0)
        self.sample_rate, self.block_size, self.channels, self.offline = (
            sample_rate,
            block_size,
            channels,
            offline,
        )
        self.prepared = False
        self._configure_buses(channels, input_buses, output_buses)
        self.time.sample_rate = sample_rate
        self.dispatch(10, option=sample_rate)
        self.dispatch(11, value=block_size)
        self.dispatch(77, value=0)
        self.dispatch(12, value=1)
        self.dispatch(71)
        try:
            self._configure_buses(channels, input_buses, output_buses)
        except BaseException:
            self.dispatch(72)
            self.dispatch(12, value=0)
            self.prepared = False
            raise
        self.prepared = True
        return self.timing()

    def timing(self):
        tail = max(0, int(self.dispatch(52)))
        return {
            "latency": max(0, self.effect.contents.initial_delay),
            "tail": 0 if tail == 1 else tail,
        }

    def process(self, audio, position=0, playing=True, tempo=120.0, midi=()):
        if 0 not in self._active_outputs:
            raise AudioHostError("Main output bus is disabled; use process_buses()")
        inputs = {}
        if 0 in self._active_inputs:
            width = self._active_inputs[0]
            if self._input_config is None and self.channels <= 2 and width > 2:
                # Legacy stereo effects may expose extra sidechain input pins.
                data = np.zeros((width, audio.shape[1]), np.float32)
                data[:2] = adapt_channels(audio, 2)
            else:
                data = adapt_channels(audio, width)
            inputs[0] = data
        outputs = self.process_buses(inputs, audio.shape[1], position, playing, tempo, midi=midi)
        return adapt_channels(outputs[0], self.channels)

    def process_buses(self, audio, frames, position=0, playing=True, tempo=120.0, midi=()):
        if not self.prepared:
            raise AudioHostError("Prepare the VST2 effect before processing")
        if not 0 <= frames <= self.block_size:
            raise AudioHostError("Audio block exceeds prepared block size")
        effect = self.effect.contents
        if not 0 <= effect.inputs <= 64 or not 1 <= effect.outputs <= 64:
            raise AudioHostError("Invalid VST2 channel count")
        if effect.inputs != self._active_inputs.get(
            0, effect.inputs
        ) or effect.outputs != self._active_outputs.get(0, effect.outputs):
            raise AudioHostError("VST2 pin layout changed; call prepare() again")
        inputs = np.zeros((effect.inputs, frames), np.float32)
        if 0 in audio:
            if 0 not in self._active_inputs or audio[0].shape != inputs.shape:
                raise AudioHostError("VST2 input does not match its configured pin layout")
            inputs[:] = audio[0]
        outputs = np.zeros((effect.outputs, frames), np.float32)
        input_pointers, output_pointers = channel_pointers(inputs), channel_pointers(outputs)
        self.time.position = position
        self.time.tempo = tempo
        self.time.ppq = position / self.sample_rate * tempo / 60
        self.time.bar = int(self.time.ppq // 4) * 4
        self.time.flags = 512 | 1024 | 2048 | 8192 | (2 if playing else 0)
        if midi:
            events, _keepalive = midi_events(midi)
            self.dispatch(25, pointer=C.byref(events))
        effect.process_replacing(self.effect, input_pointers, output_pointers, frames)
        return {0: outputs}

    def parameters(self):
        result = []
        for index in range(self.effect.contents.parameters):
            result.append(
                {
                    "id": str(index),
                    "name": self._string(8, index),
                    "value": float(self.effect.contents.get_parameter(self.effect, index)),
                    "default": None,
                    "min": 0.0,
                    "max": 1.0,
                    "unit": self._string(6, index),
                    "display": self._string(7, index),
                    "read_only": False,
                }
            )
        return result

    def set_parameter(self, parameter_id, value):
        index = int(parameter_id)
        if not 0 <= index < self.effect.contents.parameters:
            raise AudioHostError("Unknown VST2 parameter")
        self.effect.contents.set_parameter(self.effect, index, value)

    def save_state(self):
        if self.effect.contents.flags & 32:
            pointer = P()
            length = self.dispatch(23, pointer=C.byref(pointer))
            if not 0 <= length <= 32 * 1024 * 1024 or (length and not pointer.value):
                raise AudioHostError("Invalid VST2 state chunk")
            return b"PYV2C" + C.string_at(pointer, length)
        values = [
            float(self.effect.contents.get_parameter(self.effect, i))
            for i in range(self.effect.contents.parameters)
        ]
        return b"PYV2P" + json.dumps(values).encode()

    def load_state(self, data):
        if data.startswith(b"PYV2C"):
            chunk = C.create_string_buffer(data[5:])
            self.dispatch(24, value=len(data) - 5, pointer=chunk)
        elif data.startswith(b"PYV2P"):
            values = json.loads(data[5:])
            if len(values) != self.effect.contents.parameters:
                raise AudioHostError("VST2 state parameter count differs")
            for index, value in enumerate(values):
                self.set_parameter(index, value)
        else:
            raise AudioHostError("Invalid VST2 state")
        self.reset()

    def reset(self):
        if self.prepared:
            self.prepare(
                self.sample_rate,
                self.block_size,
                self.channels,
                self.offline,
                input_buses=self._input_config,
                output_buses=self._output_config,
            )

    def open_editor(self):
        if self.window:
            return True
        if not self.effect.contents.flags & 1:
            raise AudioHostError("This VST2 effect has no native editor")
        rect = C.POINTER(EditorRect)()
        self.dispatch(13, pointer=C.byref(rect))
        width, height = (
            (rect.contents.right - rect.contents.left, rect.contents.bottom - rect.contents.top)
            if rect
            else (800, 600)
        )
        self.window = NativeWindow(self.description["name"], max(100, width), max(100, height))
        self.dispatch(14, pointer=self.window.parent)
        self.dispatch(19)
        return True

    def idle(self):
        window = self.window
        if window:
            window.pump()
            if self.window is window and window.open:
                self.dispatch(19)
            if self.window is window and not window.open:
                self.close_editor()

    def close_editor(self):
        if self.window:
            self.dispatch(15)
            self.window.close()
            self.window = None

    def close(self):
        self.close_editor()
        if self.prepared:
            self.dispatch(72)
            self.dispatch(12, value=0)
            self.prepared = False
        if self.effect:
            self.dispatch(1)
            self.effect = None
        library, self.library = self.library, None
        if library is not None:
            unload_library(library)
