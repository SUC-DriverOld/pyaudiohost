"""VST3 hosting through the public factory, component, processor and view ABIs."""

from __future__ import annotations

import ctypes as C
import os
import queue
import threading
import struct
import sys
from pathlib import Path

import numpy as np

from .._channels import adapt_channels, bus_config, requested_buses
from ..errors import AudioHostError
from . import _wayland
from ._com import (
    IDS,
    NOT_IMPLEMENTED,
    Interface,
    MemoryStream,
    Message,
    ParameterChanges,
    RunLoop,
    call,
    query,
    release,
)
from ._common import D, I, P, U, bundle_binary, channel_pointers, check, text, utf16
from ._vst3_events import EventList
from ._common import unload_library
from ._window import NativeWindow, Rect


class ClassInfo(C.Structure):
    _fields_ = [
        ("cid", C.c_ubyte * 16),
        ("cardinality", I),
        ("category", C.c_char * 32),
        ("name", C.c_char * 64),
    ]


class ClassInfo2(C.Structure):
    _fields_ = ClassInfo._fields_ + [
        ("flags", U),
        ("subcategories", C.c_char * 128),
        ("vendor", C.c_char * 64),
        ("version", C.c_char * 64),
        ("sdk", C.c_char * 64),
    ]


class FactoryInfo(C.Structure):
    _fields_ = [
        ("vendor", C.c_char * 64),
        ("url", C.c_char * 256),
        ("email", C.c_char * 128),
        ("flags", I),
    ]


class BusInfo(C.Structure):
    _fields_ = [
        ("media", I),
        ("direction", I),
        ("channels", I),
        ("name", C.c_uint16 * 128),
        ("type", I),
        ("flags", U),
    ]


class ParamInfo(C.Structure):
    _fields_ = [
        ("id", U),
        ("title", C.c_uint16 * 128),
        ("short_title", C.c_uint16 * 128),
        ("units", C.c_uint16 * 128),
        ("steps", I),
        ("default", D),
        ("unit_id", I),
        ("flags", I),
    ]


class ProcessSetup(C.Structure):
    _fields_ = [("mode", I), ("precision", I), ("block_size", I), ("sample_rate", D)]


class BusBuffers(C.Structure):
    _fields_ = [("channels", I), ("silence", C.c_uint64), ("buffers", P)]


class Chord(C.Structure):
    _fields_ = [("key", C.c_uint8), ("root", C.c_uint8), ("mask", C.c_int16)]


class FrameRate(C.Structure):
    _fields_ = [("fps", U), ("flags", U)]


class ProcessContext(C.Structure):
    _fields_ = [
        ("state", U),
        ("sample_rate", D),
        ("position", C.c_int64),
        ("system_time", C.c_int64),
        ("continuous", C.c_int64),
        ("music", D),
        ("bar", D),
        ("cycle_start", D),
        ("cycle_end", D),
        ("tempo", D),
        ("numerator", I),
        ("denominator", I),
        ("chord", Chord),
        ("smpte", I),
        ("frame_rate", FrameRate),
        ("next_clock", I),
    ]


class ProcessData(C.Structure):
    _fields_ = [
        ("mode", I),
        ("precision", I),
        ("samples", I),
        ("num_inputs", I),
        ("num_outputs", I),
        ("inputs", C.POINTER(BusBuffers)),
        ("outputs", C.POINTER(BusBuffers)),
        ("input_params", P),
        ("output_params", P),
        ("input_events", P),
        ("output_events", P),
        ("context", C.POINTER(ProcessContext)),
    ]


class Module:
    def __init__(self, path):
        self.path = str(Path(path).resolve())
        binary = bundle_binary(path, "vst3")
        self.library = (C.WinDLL if os.name == "nt" else C.CDLL)(str(binary))
        self.factory = None
        self.exit = None
        self.bundle = None
        try:
            self._open()
        except BaseException:
            self.close()
            raise

    def _open(self):
        if os.name == "nt" and hasattr(self.library, "InitDll"):
            self.library.InitDll.restype = C.c_bool
            if not self.library.InitDll():
                raise AudioHostError("VST3 InitDll failed")
            self.exit = self.library.ExitDll
        elif sys.platform == "darwin":
            self._cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            self._cf.CFURLCreateFromFileSystemRepresentation.argtypes = [
                P,
                C.c_char_p,
                C.c_long,
                C.c_bool,
            ]
            self._cf.CFURLCreateFromFileSystemRepresentation.restype = P
            self._cf.CFBundleCreate.argtypes = [P, P]
            self._cf.CFBundleCreate.restype = P
            self._cf.CFRelease.argtypes = [P]
            encoded = os.fsencode(self.path)
            url = self._cf.CFURLCreateFromFileSystemRepresentation(
                None, encoded, len(encoded), True
            )
            self.bundle = self._cf.CFBundleCreate(None, url)
            self._cf.CFRelease(url)
            if hasattr(self.library, "bundleEntry"):
                self.library.bundleEntry.argtypes = [P]
                self.library.bundleEntry.restype = C.c_bool
                if not self.library.bundleEntry(self.bundle):
                    raise AudioHostError("VST3 bundleEntry failed")
                self.exit = self.library.bundleExit
        elif hasattr(self.library, "ModuleEntry"):
            self.library.ModuleEntry.argtypes = [P]
            self.library.ModuleEntry.restype = C.c_bool
            if not self.library.ModuleEntry(self.library._handle):
                raise AudioHostError("VST3 ModuleEntry failed")
            self.exit = self.library.ModuleExit
        self.library.GetPluginFactory.restype = P
        self.factory = self.library.GetPluginFactory()
        if not self.factory:
            raise AudioHostError("VST3 factory is unavailable")

    def scan(self):
        info = FactoryInfo()
        call(self.factory, 3, I, (C.POINTER(FactoryInfo),), (C.byref(info),))
        factory2 = query(self.factory, "factory2")
        result = []
        try:
            count = call(self.factory, 4)
            if not 0 <= count <= 4096:
                raise AudioHostError("Invalid VST3 class count")
            for index in range(count):
                cls = ClassInfo2() if factory2 else ClassInfo()
                code = call(
                    factory2 or self.factory,
                    7 if factory2 else 5,
                    I,
                    (I, C.POINTER(type(cls))),
                    (index, C.byref(cls)),
                )
                if code or text(cls.category) != "Audio Module Class":
                    continue
                categories = text(cls.subcategories) if factory2 else ""
                result.append(
                    {
                        "id": "vst3:" + bytes(cls.cid).hex().upper(),
                        "name": text(cls.name),
                        "path": self.path,
                        "format": "vst3",
                        "vendor": (text(cls.vendor) or text(info.vendor))
                        if factory2
                        else text(info.vendor),
                        "version": text(cls.version) if factory2 else "",
                        "is_instrument": "Instrument" in categories,
                    }
                )
        finally:
            release(factory2)
        return result

    def create(self, class_id, interface):
        output = P()
        check(
            call(
                self.factory,
                6,
                I,
                (P, P, C.POINTER(P)),
                (C.c_char_p(class_id), C.c_char_p(IDS[interface]), C.byref(output)),
            ),
            "VST3 createInstance",
        )
        if not output.value:
            raise AudioHostError("VST3 returned a null instance")
        return output.value

    def close(self):
        release(self.factory)
        self.factory = None
        if self.exit:
            self.exit.restype = C.c_bool
            self.exit()
            self.exit = None
        if self.bundle:
            self._cf.CFRelease(self.bundle)
            self.bundle = None
        library, self.library = self.library, None
        if library:
            unload_library(library)


_module_lock = threading.RLock()
_loaded_modules = {}


class _HostContext(_wayland.HostApplication):
    def __init__(self, owner=None):
        self.messages = []
        self._message_lock = threading.Lock()
        super().__init__(
            "host",
            [(I, (P,), self._host_name), (I, (P, P, C.POINTER(P)), self._create_message)],
            owner,
        )

    def _host_name(self, target):
        name = "PyAudioHost".encode("utf-16-le") + b"\0\0"
        C.memmove(target, name, len(name))
        return 0

    def _create_message(self, cid, requested, output):
        output[0] = None
        key = C.string_at(requested, 16)
        if (
            key in (IDS["wayland_host"], IDS["unknown"])
            and C.string_at(cid, 16) == IDS["wayland_host"]
        ):
            return _wayland.query_host(requested, output)
        if key not in (IDS["message"], IDS["attributes"]):
            return -1
        message = Message()
        with self._message_lock:
            self.messages = [
                item for item in self.messages if item.message.refs or item.attributes.refs
            ]
            self.messages.append(message)
        output[0] = message.message.pointer if key == IDS["message"] else message.attributes.pointer
        return 0


class _ModuleEntry:
    def __init__(self, key, path):
        self.key = key
        self.module = Module(path)
        self.references = 1
        self.factory_host = None
        self.factory_loop = None
        self.driver = None
        self._pump_lock = threading.Lock()

    def set_factory_host(self, backend):
        with _module_lock:
            if self.factory_host is not None:
                return
            factory = query(self.module.factory, "factory3")
            if factory:
                try:
                    self.factory_host = _HostContext()
                    if sys.platform.startswith("linux"):
                        self.factory_loop = RunLoop(self.factory_host)
                        self.driver = id(backend)
                    call(factory, 9, I, (P,), (self.factory_host.pointer,))
                finally:
                    release(factory)

    def pump_factory(self, backend):
        if self.factory_loop is None or not self._pump_lock.acquire(blocking=False):
            return
        try:
            # One live UI thread drives the factory until its instance closes.
            if self.driver is None:
                self.driver = id(backend)
            if self.driver == id(backend):
                self.factory_loop.pump()
        finally:
            self._pump_lock.release()


def _retain_module(path):
    key = bundle_binary(path, "vst3").resolve()
    with _module_lock:
        entry = _loaded_modules.get(key)
        if entry is None:
            entry = _ModuleEntry(key, path)
            _loaded_modules[key] = entry
        else:
            entry.references += 1
        return entry


def _release_module(entry, backend):
    with _module_lock:
        if entry.driver == id(backend):
            entry.driver = None
        entry.references -= 1
        if entry.references == 0:
            try:
                try:
                    if entry.factory_loop is not None:
                        entry.factory_loop.close()
                finally:
                    entry.module.close()
            finally:
                _loaded_modules.pop(entry.key, None)
                entry.factory_host = entry.factory_loop = None


class VST3Backend:
    def __init__(self, path, plugin_id=None):
        self._component_initialized = False
        self._module_entry = _retain_module(path)
        self.module = self._module_entry.module
        try:
            self._initialize(plugin_id)
        except BaseException:
            self._release_interfaces()
            raise

    def _initialize(self, plugin_id):
        descriptions = self.module.scan()
        self.description = (
            next((item for item in descriptions if item["id"] == plugin_id), None)
            if plugin_id
            else next(
                (item for item in descriptions if not item["is_instrument"]),
                descriptions[0] if descriptions else None,
            )
        )
        if self.description is None:
            raise AudioHostError("VST3 plugin class was not found")
        self.pending = {}
        self.controller_updates = queue.SimpleQueue()
        self.restart_flags = 0
        self.window = None
        self.view = None
        self.frame = None
        self._view_attached = False
        self.active = False
        self.prepared = False
        self._controller_separate = False
        self.interfaces = {}
        self.host = _HostContext(self)
        self.runloop = RunLoop(self) if sys.platform.startswith("linux") else None
        self.handler = Interface(
            "handler",
            [
                (I, (U,), lambda parameter: 0),
                (I, (U, D), self._edit),
                (I, (U,), lambda parameter: 0),
                (I, (I,), self._restart),
            ],
            self,
        )
        self._module_entry.set_factory_host(self)
        self.component = self.module.create(bytes.fromhex(self.description["id"][5:]), "component")
        check(call(self.component, 3, I, (P,), (self.host.pointer,)), "VST3 initialize")
        self._component_initialized = True
        self.processor = query(self.component, "processor")
        if not self.processor:
            raise AudioHostError("The VST3 component has no audio processor")
        self.controller = query(self.component, "controller")
        if not self.controller:
            cid = (C.c_ubyte * 16)()
            if call(self.component, 5, I, (P,), (C.byref(cid),)) == 0:
                self.controller = self.module.create(bytes(cid), "controller")
                check(
                    call(self.controller, 3, I, (P,), (self.host.pointer,)),
                    "VST3 controller initialize",
                )
                self._controller_separate = True
        self.connections = (
            query(self.component, "connection"),
            query(self.controller, "connection") if self.controller else None,
        )
        if all(self.connections):
            left, right = self.connections
            call(left, 3, I, (P,), (right,))
            call(right, 3, I, (P,), (left,))
        if self.controller:
            check(
                call(self.controller, 16, I, (P,), (self.handler.pointer,)),
                "VST3 setComponentHandler",
            )
            state = MemoryStream()
            if call(self.component, 13, I, (P,), (state.pointer,)) == 0:
                state.data.seek(0)
                call(self.controller, 5, I, (P,), (state.pointer,))
        self.inputs = ParameterChanges()
        self.outputs = ParameterChanges()
        self.sample_rate = 48000
        self.block_size = 1024
        self.channels = 2
        self.offline = False
        self._parameter_ids = None

    def _release_interfaces(self):
        left, right = getattr(self, "connections", (None, None))
        if left and right:
            call(left, 4, I, (P,), (right,))
            call(right, 4, I, (P,), (left,))
        release(left)
        release(right)
        controller = getattr(self, "controller", None)
        if controller:
            call(controller, 16, I, (P,), (None,))
            if self._controller_separate:
                call(controller, 4)
            release(controller)
        release(getattr(self, "processor", None))
        if self._component_initialized:
            call(self.component, 4)
        release(getattr(self, "component", None))
        runloop = getattr(self, "runloop", None)
        if runloop is not None:
            runloop.close()
        _release_module(self._module_entry, self)

    def _edit(self, parameter, value):
        self.pending[parameter] = max(0.0, min(1.0, value))
        return 0

    def _restart(self, flags):
        self.restart_flags |= flags
        return 0

    def _bus_info(self, direction):
        count = call(self.component, 7, I, (I, I), (0, direction))
        minimum = 0 if direction == 0 and self.description["is_instrument"] else 1
        if not minimum <= count <= 32:
            raise AudioHostError("Invalid VST3 audio bus count or missing main audio bus")
        result = []
        for index in range(count):
            info = BusInfo()
            check(
                call(
                    self.component,
                    8,
                    I,
                    (I, I, I, C.POINTER(BusInfo)),
                    (0, direction, index, C.byref(info)),
                ),
                "VST3 getBusInfo",
            )
            if not 0 <= info.channels <= 64:
                raise AudioHostError("Invalid VST3 bus channel count")
            result.append(info)
        return result

    def _arrangement(self, direction, index):
        value = C.c_uint64()
        result = call(
            self.processor, 4, I, (I, I, C.POINTER(C.c_uint64)), (direction, index, C.byref(value))
        )
        return value.value if result == 0 and value.value else None

    def audio_buses(self):
        result = {}
        for direction, name in ((0, "inputs"), (1, "outputs")):
            enabled = getattr(self, "_active_inputs" if direction == 0 else "_active_outputs", {})
            result[name] = []
            for index, info in enumerate(self._bus_info(direction)):
                arrangement = self._arrangement(direction, index)
                if arrangement is not None and arrangement.bit_count() != info.channels:
                    arrangement = None
                result[name].append(
                    {
                        "index": index,
                        "name": utf16(info.name) or f"{name[:-1]} {index}",
                        "channels": info.channels,
                        "main": info.type == 0,
                        "arrangement": arrangement,
                        "active": index in enabled if self.prepared else None,
                    }
                )
        return result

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
        inputs, outputs = bus_config(input_buses), bus_config(output_buses, output=True)
        self._deactivate()
        self.sample_rate, self.block_size, self.channels, self.offline = (
            sample_rate,
            block_size,
            channels,
            offline,
        )
        self._input_config, self._output_config = inputs, outputs
        check(call(self.processor, 5, I, (I,), (0,)), "VST3 float32 processing")
        ins, outs = self._bus_info(0), self._bus_info(1)
        defaults = {1: 1 << 19, 2: 3, 3: 7, 4: 0x33, 5: 0x37, 6: 0x3F, 7: 0x637, 8: 0x63F}
        choices = (
            dict.fromkeys((channels, 1, 2))
            if channels <= 2 and (inputs is None or outputs is None)
            else (channels,)
        )
        accepted = False
        for main_channels in choices:
            desired = [
                requested_buses(inputs, ins, main_channels),
                requested_buses(outputs, outs, main_channels),
            ]
            arrangements = []
            for direction, buses in ((0, ins), (1, outs)):
                masks = []
                for index, info in enumerate(buses):
                    layout = desired[direction].get(index)
                    current = self._arrangement(direction, index)
                    count = layout["channels"] if layout else info.channels
                    mask = layout.get("arrangement") if layout else None
                    if mask is None:
                        mask = (
                            current
                            if current is not None and current.bit_count() == count
                            else defaults.get(count)
                        )
                    if mask is None and count:
                        raise AudioHostError(
                            f"VST3 bus {index} needs an explicit speaker arrangement for {count} channels"
                        )
                    masks.append(mask or 0)
                arrangements.append((C.c_uint64 * len(masks))(*masks))
            code = call(
                self.processor,
                3,
                I,
                (P, I, P, I),
                (arrangements[0] if ins else None, len(ins), arrangements[1], len(outs)),
            )
            check(code, "VST3 setBusArrangements", allowed=(1,))
            ins, outs = self._bus_info(0), self._bus_info(1)
            accepted = all(
                index < len(buses)
                and (
                    buses[index].channels == layout["channels"]
                    or (
                        config is None
                        and index == 0
                        and channels <= 2
                        and main_channels != channels
                        and buses[index].channels in (1, 2)
                    )
                )
                and (
                    layout["arrangement"] is None
                    or self._arrangement(direction, index) == layout["arrangement"]
                )
                for direction, buses, config in ((0, ins, inputs), (1, outs, outputs))
                for index, layout in desired[direction].items()
            )
            if accepted:
                break
        if not accepted:
            raise AudioHostError(
                "VST3 rejected the requested channel/bus layout (mono/stereo main bus fallback applies only to mono/stereo requests)"
            )
        self._in_info, self._out_info = ins, outs
        self._active_inputs = {index: ins[index].channels for index in desired[0]}
        self._active_outputs = {index: outs[index].channels for index in desired[1]}
        for direction, buses in ((0, ins), (1, outs)):
            for index, info in enumerate(buses):
                check(
                    call(
                        self.component,
                        10,
                        I,
                        (I, I, I, C.c_uint8),
                        (0, direction, index, index in desired[direction]),
                    ),
                    "VST3 activate audio bus",
                )
            event_count = call(self.component, 7, I, (I, I), (1, direction))
            if direction == 0:
                self._event_inputs = event_count
            for index in range(max(0, min(event_count, 32))):
                call(
                    self.component,
                    10,
                    I,
                    (I, I, I, C.c_uint8),
                    (1, direction, index, direction == 0 and index == 0),
                )
        setup = ProcessSetup(2 if offline else 0, 0, block_size, sample_rate)
        check(
            call(self.processor, 7, I, (C.POINTER(ProcessSetup),), (C.byref(setup),)),
            "VST3 setupProcessing",
        )
        check(call(self.component, 11, I, (C.c_uint8,), (1,)), "VST3 setActive")
        self.active = True
        check(
            call(self.processor, 8, I, (C.c_uint8,), (1,)),
            "VST3 setProcessing",
            allowed=(1, NOT_IMPLEMENTED),
        )
        self.prepared = True
        self._latency = call(self.processor, 6, U)
        self.restart_flags = 0
        return self.timing()

    def _deactivate(self):
        if self.prepared:
            call(self.processor, 8, I, (C.c_uint8,), (0,))
        if self.active:
            call(self.component, 11, I, (C.c_uint8,), (0,))
        self.active = self.prepared = False

    def timing(self):
        return {
            "latency": int(call(self.processor, 6, U)),
            "tail": int(call(self.processor, 10, U)),
        }

    def process(self, audio, position=0, playing=True, tempo=120.0, midi=()):
        if 0 not in self._active_outputs:
            raise AudioHostError("Main output bus is disabled; use process_buses()")
        inputs = (
            {0: adapt_channels(audio, self._active_inputs[0])} if 0 in self._active_inputs else {}
        )
        outputs = self.process_buses(inputs, audio.shape[1], position, playing, tempo, midi=midi)
        return adapt_channels(outputs[0], self.channels)

    def process_buses(self, audio, frames, position=0, playing=True, tempo=120.0, midi=()):
        if not self.prepared or not 0 <= frames <= self.block_size:
            raise AudioHostError("The VST3 plugin is not prepared for this block size")
        events = None
        if midi:
            if not self._event_inputs:
                raise AudioHostError("This VST3 plugin has no MIDI event input bus")
            events = EventList(midi, position, self.sample_rate, tempo)
        keepalive, input_data, output_data, outputs = [], [], [], {}
        for index, info in enumerate(self._in_info):
            data = np.zeros((info.channels, frames), np.float32)
            if index in audio:
                if index not in self._active_inputs or audio[index].shape != data.shape:
                    raise AudioHostError(f"Input bus {index} does not match its negotiated layout")
                data[:] = audio[index]
            pointers = channel_pointers(data)
            keepalive.extend((data, pointers))
            input_data.append(
                BusBuffers(
                    info.channels,
                    0 if index in audio else (1 << info.channels) - 1,
                    C.cast(pointers, P),
                )
            )
        for index, info in enumerate(self._out_info):
            data = np.zeros((info.channels, frames), np.float32)
            pointers = channel_pointers(data)
            keepalive.extend((data, pointers))
            output_data.append(BusBuffers(info.channels, 0, C.cast(pointers, P)))
            if index in self._active_outputs:
                outputs[index] = data
        input_buses = (BusBuffers * len(input_data))(*input_data)
        output_buses = (BusBuffers * len(output_data))(*output_data)
        pending, self.pending = self.pending, {}
        self.inputs.set(pending)
        self.outputs.clear()
        context = ProcessContext()
        context.state = 512 | 1024 | 8192 | 131072 | (2 if playing else 0)
        context.sample_rate = self.sample_rate
        context.position = context.continuous = int(position)
        context.tempo = tempo
        context.music = position / self.sample_rate * tempo / 60
        context.bar = int(context.music // 4) * 4
        context.numerator = context.denominator = 4
        data = ProcessData(
            2 if self.offline else 0,
            0,
            frames,
            len(input_data),
            len(output_data),
            input_buses if input_data else None,
            output_buses,
            self.inputs.pointer,
            self.outputs.pointer,
            events.pointer if events else None,
            None,
            C.pointer(context),
        )
        check(
            call(self.processor, 9, I, (C.POINTER(ProcessData),), (C.byref(data),)), "VST3 process"
        )
        if self.controller:
            for queue in self.outputs.queues:
                if queue.points:
                    self.controller_updates.put((queue.parameter, queue.points[-1][1]))
        return outputs

    def parameters(self):
        if not self.controller:
            return []
        count = call(self.controller, 8)
        if not 0 <= count <= 16384:
            raise AudioHostError("Invalid VST3 parameter count")
        result = []
        for index in range(count):
            info = ParamInfo()
            if call(self.controller, 9, I, (I, C.POINTER(ParamInfo)), (index, C.byref(info))):
                continue
            value = call(self.controller, 14, D, (U,), (info.id,))
            display = (C.c_uint16 * 128)()
            call(self.controller, 10, I, (U, D, P), (info.id, value, display))
            result.append(
                {
                    "id": str(info.id),
                    "name": utf16(info.title),
                    "value": value,
                    "default": info.default,
                    "min": 0.0,
                    "max": 1.0,
                    "unit": utf16(info.units),
                    "display": utf16(display),
                    "steps": info.steps,
                    "read_only": bool(info.flags & 2),
                }
            )
        self._parameter_ids = {int(item["id"]) for item in result}
        return result

    def set_parameter(self, parameter_id, value):
        parameter = int(parameter_id)
        if self._parameter_ids is None:
            self.parameters()
        if parameter not in self._parameter_ids:
            raise AudioHostError(f"Unknown VST3 parameter: {parameter_id}")
        check(call(self.controller, 15, I, (U, D), (parameter, value)), "VST3 setParamNormalized")
        self.pending[parameter] = value

    def save_state(self):
        if self.pending and self.prepared:
            self.process(np.zeros((self.channels, 0), np.float32))
        component = MemoryStream()
        check(call(self.component, 13, I, (P,), (component.pointer,)), "VST3 getState")
        controller = MemoryStream()
        if self.controller:
            call(self.controller, 7, I, (P,), (controller.pointer,))
        first, second = component.data.getvalue(), controller.data.getvalue()
        return b"PYV3" + struct.pack("<II", len(first), len(second)) + first + second

    def load_state(self, data):
        if not data.startswith(b"PYV3") or len(data) < 12:
            raise AudioHostError("Invalid VST3 state")
        a, b = struct.unpack("<II", data[4:12])
        if a + b != len(data) - 12:
            raise AudioHostError("Truncated VST3 state")
        prepared = self.prepared
        self._deactivate()
        component = MemoryStream(data[12 : 12 + a])
        check(call(self.component, 12, I, (P,), (component.pointer,)), "VST3 setState")
        if self.controller:
            component.data.seek(0)
            call(self.controller, 5, I, (P,), (component.pointer,))
            if b:
                controller = MemoryStream(data[12 + a :])
                call(self.controller, 6, I, (P,), (controller.pointer,))
        self.pending.clear()
        if prepared:
            self.prepare(
                self.sample_rate,
                self.block_size,
                self.channels,
                self.offline,
                input_buses=self._input_config,
                output_buses=self._output_config,
            )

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

    def _editor_window(self, view, width, height):
        title = self.description["name"]

        def supports(platform):
            return call(view, 3, I, (C.c_char_p,), (platform,)) == 0

        if _wayland.bridge_needs_display() and (
            not os.environ.get("DISPLAY") or not supports(NativeWindow.platform_type)
        ):
            raise AudioHostError(
                "A bridged editor cannot use the application's WAYLAND_SOCKET. "
                "Set WAYLAND_DISPLAY for the bridge or load the plugin in native mode."
            )
        if sys.platform.startswith("linux") and _wayland.session_available():
            if supports(_wayland.NativeWindow.platform_type):
                try:
                    return _wayland.NativeWindow(title, width, height)
                except AudioHostError:
                    if not os.environ.get("DISPLAY") or not supports(NativeWindow.platform_type):
                        raise
                    return NativeWindow(title, width, height)
            if not os.environ.get("DISPLAY"):
                raise AudioHostError(
                    "This VST3 editor does not support Wayland; enable XWayland and set DISPLAY"
                )
        if not supports(NativeWindow.platform_type):
            raise AudioHostError("This VST3 editor does not support the host window platform")
        return NativeWindow(title, width, height)

    def open_editor(self):
        if self.window:
            return True
        if not self.controller:
            raise AudioHostError("This VST3 effect has no edit controller")
        view = call(self.controller, 17, P, (C.c_char_p,), (b"editor",))
        if not view:
            raise AudioHostError("This VST3 effect has no native editor")
        self.view = view
        self._view_attached = False
        try:
            rect = Rect()
            result = call(view, 9, I, (C.POINTER(Rect),), (C.byref(rect),))
            width, height = rect.right - rect.left, rect.bottom - rect.top
            # Some editors report their size only after attaching to a native parent.
            if result != 0 or not (0 < width < 16384 and 0 < height < 16384):
                width, height = 800, 600
            self.window = self._editor_window(view, width, height)
            wayland = isinstance(self.window, _wayland.NativeWindow)
            self.frame = Interface(
                "frame", [(I, (P, C.POINTER(Rect)), self._resize_view)], None if wayland else self
            )
            if wayland:
                self.runloop.expose_to(self.frame)
                _wayland.expose_host(self.frame)
                self.window.add_frame_interface(self.frame)
            check(call(view, 12, I, (P,), (self.frame.pointer,)), "VST3 setFrame")
            check(
                call(view, 4, I, (P, C.c_char_p), (self.window.parent, self.window.platform_type)),
                "VST3 attach editor",
            )
            self._view_attached = True
            rect = Rect()
            check(call(view, 9, I, (C.POINTER(Rect),), (C.byref(rect),)), "VST3 editor getSize")
            width, height = rect.right - rect.left, rect.bottom - rect.top
            if not (0 < width < 16384 and 0 < height < 16384):
                raise AudioHostError("VST3 editor returned an invalid size after attachment")
            self.window.resize(width, height)
            self.window.on_resize = self._resized
            self._resized(width, height)
        except Exception:
            self.close_editor()
            raise
        return True

    def _resized(self, width, height):
        if self.view and width > 0 and height > 0:
            rect = Rect(0, 0, width, height)
            call(self.view, 10, I, (C.POINTER(Rect),), (C.byref(rect),))

    def _resize_view(self, view, rect):
        if self.window and rect:
            value = rect.contents
            self.window.resize(value.right - value.left, value.bottom - value.top)
            call(view, 10, I, (C.POINTER(Rect),), (rect,))
        return 0

    def service_main(self):
        if self.restart_flags & 8 and self.prepared:
            self.prepare(
                self.sample_rate,
                self.block_size,
                self.channels,
                self.offline,
                input_buses=self._input_config,
                output_buses=self._output_config,
            )
        while not self.controller_updates.empty():
            parameter, value = self.controller_updates.get_nowait()
            if self.controller:
                call(self.controller, 15, I, (U, D), (parameter, value))

    def idle(self):
        if self.runloop:
            self._module_entry.pump_factory(self)
            self.runloop.pump()
        window = self.window
        if window:
            window.pump()
            if self.window is window and not window.open:
                self.close_editor()

    def close_editor(self):
        view, self.view = self.view, None
        window, self.window = self.window, None
        frame, self.frame = self.frame, None
        attached, self._view_attached = self._view_attached, False
        if window:
            window.on_resize = None
        try:
            if view:
                try:
                    if attached:
                        call(view, 5)
                finally:
                    try:
                        if frame:
                            call(view, 12, I, (P,), (None,))
                    finally:
                        release(view)
        finally:
            if window:
                window.close()

    def close(self):
        self.close_editor()
        self._deactivate()
        self._release_interfaces()
