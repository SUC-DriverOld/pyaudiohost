"""macOS Audio Unit v2/v3 C bridge, with PyObjC Cocoa editor hosting."""

from __future__ import annotations

import ctypes as C
import math
import plistlib
import sys
import time
from pathlib import Path

import numpy as np

from .._channels import adapt_channels, bus_config, requested_buses
from ..errors import AudioHostError, UnsupportedFormatError
from ._common import D, F, I, P, U, check, text
from ._window import NativeWindow


def fourcc(value):
    if value.startswith("#"):
        return int(value[1:], 16)
    data = value.encode("latin1")
    if len(data) != 4:
        raise ValueError("Audio Unit component codes must contain four bytes")
    return int.from_bytes(data, "big")


def code(value):
    raw = value.to_bytes(4, "big")
    return raw.decode("ascii") if all(32 <= c < 127 and c != 58 for c in raw) else f"#{value:08X}"


class ComponentDescription(C.Structure):
    _fields_ = [(name, U) for name in ("type", "subtype", "manufacturer", "flags", "mask")]


class StreamFormat(C.Structure):
    _fields_ = [("sample_rate", D)] + [
        (name, U)
        for name in (
            "format",
            "flags",
            "bytes_packet",
            "frames_packet",
            "bytes_frame",
            "channels",
            "bits",
            "reserved",
        )
    ]


class SMPTE(C.Structure):
    _fields_ = [
        ("subframes", C.c_int16),
        ("divisor", C.c_int16),
        ("counter", U),
        ("type", U),
        ("flags", U),
        ("hours", C.c_int16),
        ("minutes", C.c_int16),
        ("seconds", C.c_int16),
        ("frames", C.c_int16),
    ]


class Timestamp(C.Structure):
    _fields_ = [
        ("sample_time", D),
        ("host_time", C.c_uint64),
        ("rate_scalar", D),
        ("word_clock", C.c_uint64),
        ("smpte", SMPTE),
        ("flags", U),
        ("reserved", U),
    ]


class Buffer(C.Structure):
    _fields_ = [("channels", U), ("bytes", U), ("data", P)]


class BufferList(C.Structure):
    _fields_ = [("count", U), ("buffers", Buffer * 64)]


class ParameterInfo(C.Structure):
    _fields_ = [
        ("name", C.c_char * 52),
        ("unit_name", P),
        ("clump", U),
        ("cf_name", P),
        ("unit", U),
        ("minimum", F),
        ("maximum", F),
        ("default", F),
        ("flags", U),
    ]


RENDER = C.CFUNCTYPE(I, P, C.POINTER(U), C.POINTER(Timestamp), U, U, C.POINTER(BufferList))


class RenderCallback(C.Structure):
    _fields_ = [("callback", RENDER), ("user", P)]


def libraries():
    if sys.platform != "darwin":
        raise UnsupportedFormatError("Audio Units require macOS")
    au = C.CDLL("/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox")
    cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    signatures = {
        "AudioComponentFindNext": (P, [P, C.POINTER(ComponentDescription)]),
        "AudioComponentGetDescription": (I, [P, C.POINTER(ComponentDescription)]),
        "AudioComponentCopyName": (I, [P, C.POINTER(P)]),
        "AudioComponentGetVersion": (I, [P, C.POINTER(U)]),
        "AudioComponentInstanceNew": (I, [P, C.POINTER(P)]),
        "AudioComponentInstanceDispose": (I, [P]),
        "AudioComponentInstantiate": (None, [P, U, P]),
        "AudioUnitInitialize": (I, [P]),
        "AudioUnitUninitialize": (I, [P]),
        "AudioUnitReset": (I, [P, U, U]),
        "AudioUnitGetPropertyInfo": (I, [P, U, U, U, C.POINTER(U), C.POINTER(C.c_ubyte)]),
        "AudioUnitGetProperty": (I, [P, U, U, U, P, C.POINTER(U)]),
        "AudioUnitSetProperty": (I, [P, U, U, U, P, U]),
        "AudioUnitGetParameter": (I, [P, U, U, U, C.POINTER(F)]),
        "AudioUnitSetParameter": (I, [P, U, U, U, F, U]),
        "AudioUnitRender": (
            I,
            [P, C.POINTER(U), C.POINTER(Timestamp), U, U, C.POINTER(BufferList)],
        ),
        "MusicDeviceMIDIEvent": (I, [P, U, U, U, U]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(au, name)
        function.restype = result
        function.argtypes = arguments
    for name, result, arguments in [
        ("CFRelease", None, [P]),
        ("CFStringGetCString", C.c_bool, [P, P, C.c_long, U]),
        ("CFDataCreate", P, [P, P, C.c_long]),
        ("CFDataGetLength", C.c_long, [P]),
        ("CFDataGetBytePtr", P, [P]),
        ("CFPropertyListCreateData", P, [P, P, C.c_long, U, C.POINTER(P)]),
        ("CFPropertyListCreateWithData", P, [P, P, U, P, C.POINTER(P)]),
    ]:
        function = getattr(cf, name)
        function.restype = result
        function.argtypes = arguments
    return au, cf


def cftext(cf, pointer):
    if not pointer:
        return ""
    buffer = C.create_string_buffer(4096)
    return (
        text(buffer.value)
        if cf.CFStringGetCString(pointer, buffer, len(buffer), 0x08000100)
        else ""
    )


def _components(au, requested):
    result = []
    for kind in requested:
        description = ComponentDescription(kind, 0, 0, 0, 0)
        component = None
        for _ in range(4096):
            component = au.AudioComponentFindNext(component, C.byref(description))
            if not component:
                break
            actual = ComponentDescription()
            check(
                au.AudioComponentGetDescription(component, C.byref(actual)),
                "AudioComponentGetDescription",
            )
            result.append((component, actual))
    return result


def scan(target="au:system"):
    au, cf = libraries()
    selection = None
    if str(target).startswith(("au:", "au3:")) and str(target) != "au:system":
        parts = str(target).split(":")
        if len(parts) != 4:
            raise AudioHostError("Invalid Audio Unit registry identifier")
        selection = (parts[0] == "au3", *(fourcc(value) for value in parts[1:]))
    elif str(target) != "au:system":
        path = Path(target)
        with (path / "Contents/Info.plist").open("rb") as stream:
            entries = plistlib.load(stream).get("AudioComponents", [])
        registered = scan("au:system")
        wanted = {
            (fourcc(item["type"]), fourcc(item["subtype"]), fourcc(item["manufacturer"]))
            for item in entries
        }
        return [
            item
            for item in registered
            if tuple(fourcc(value) for value in item["id"].split(":")[1:]) in wanted
        ]
    result = []
    kinds = (
        [selection[1]]
        if selection
        else [fourcc(value) for value in ("aufx", "aumf", "aumu", "augn")]
    )
    for component, actual in _components(au, kinds):
        if (
            selection
            and (bool(actual.flags & 4), actual.type, actual.subtype, actual.manufacturer)
            != selection
        ):
            continue
        name, version = P(), U()
        au.AudioComponentCopyName(component, C.byref(name))
        title = cftext(cf, name)
        if name:
            cf.CFRelease(name)
        au.AudioComponentGetVersion(component, C.byref(version))
        vendor, _, short = title.partition(": ")
        identifier = ("au3:" if actual.flags & 4 else "au:") + ":".join(
            code(value) for value in (actual.type, actual.subtype, actual.manufacturer)
        )
        result.append(
            {
                "id": identifier,
                "path": identifier,
                "name": short or title,
                "vendor": vendor if short else "",
                "version": str(version.value),
                "format": "au",
                "is_instrument": actual.type in (fourcc("aumu"), fourcc("augn")),
            }
        )
    return result


def _wait(values, timeout=10):
    from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop

    deadline = time.monotonic() + timeout
    while not values and time.monotonic() < deadline:
        NSRunLoop.currentRunLoop().runMode_beforeDate_(
            NSDefaultRunLoopMode, NSDate.dateWithTimeIntervalSinceNow_(0.01)
        )
    if not values:
        raise AudioHostError("Asynchronous Audio Unit request timed out")
    return values[0]


class AUBackend:
    def __init__(self, path, plugin_id=None):
        self.au, self.cf = libraries()
        descriptions = scan(plugin_id or path)
        self.description = next(
            (item for item in descriptions if not item["is_instrument"]),
            descriptions[0] if descriptions else None,
        )
        if self.description is None:
            raise AudioHostError("Audio Unit is not registered")
        parts = self.description["id"].split(":")
        wanted = tuple(fourcc(value) for value in parts[1:])
        self.component, description = next(
            (component, description)
            for component, description in _components(self.au, [wanted[0]])
            if (description.type, description.subtype, description.manufacturer) == wanted
            and bool(description.flags & 4) == (parts[0] == "au3")
        )
        self.unit = P()
        self._blocks = []
        if description.flags & 12:
            from rubicon.objc import Block

            result = []
            block = Block(lambda unit, status: result.append((unit, status)), None, P, I)
            self._blocks.append(block)
            self.au.AudioComponentInstantiate(self.component, 1, C.cast(block.block, P))
            pointer, status = _wait(result)
            check(status, "AudioComponentInstantiate")
            self.unit = P(pointer)
        else:
            check(
                self.au.AudioComponentInstanceNew(self.component, C.byref(self.unit)),
                "AudioComponentInstanceNew",
            )
        if not self.unit:
            raise AudioHostError("Audio Unit returned a null instance")
        self.window = None
        self.prepared = False
        self.sample_rate, self.block_size, self.channels = 48000, 1024, 2
        self.offline = False
        self.input_audio = np.zeros((2, 1024), np.float32)
        self._input_callback = RENDER(self._render_input)
        self._params = None
        self._cocoa_resources = []

    def _get(self, property, ctype, scope=0, element=0):
        value, size = ctype(), U(C.sizeof(ctype))
        check(
            self.au.AudioUnitGetProperty(
                self.unit, property, scope, element, C.byref(value), C.byref(size)
            ),
            f"AudioUnitGetProperty({property})",
        )
        return value

    def _set(self, property, value, scope=0, element=0, required=True):
        status = self.au.AudioUnitSetProperty(
            self.unit, property, scope, element, C.byref(value), C.sizeof(value)
        )
        if required:
            check(status, f"AudioUnitSetProperty({property})")
        return status

    def _render_input(self, user, flags, timestamp, bus, frames, buffers):
        try:
            target = buffers.contents
            source = self._bus_audio.get(bus, self._silent)
            if target.count > len(source) or frames > source.shape[1] or frames > self.block_size:
                return -50
            for index in range(target.count):
                buffer = target.buffers[index]
                if buffer.channels != 1:
                    return -50
                if buffer.data:
                    if buffer.bytes < frames * 4:
                        return -50
                    C.memmove(buffer.data, source[index].ctypes.data, frames * 4)
                else:
                    buffer.data = source[index].ctypes.data
                buffer.bytes = frames * 4
            return 0
        except Exception:  # noqa: BLE001 -- exceptions must never cross the native callback.
            return -50

    def audio_buses(self):
        result = {}
        for name, scope in (("inputs", 1), ("outputs", 2)):
            count = self._get(11, U, scope).value
            if not 0 <= count <= 32:
                raise AudioHostError("Invalid Audio Unit bus count")
            enabled = getattr(self, "_active_inputs" if scope == 1 else "_active_outputs", {})
            buses = []
            for index in range(count):
                try:
                    channels = self._get(8, StreamFormat, scope, index).channels
                except AudioHostError:
                    channels = 0
                if not 0 <= channels <= 64:
                    raise AudioHostError("Invalid Audio Unit bus channel count")
                buses.append(
                    {
                        "index": index,
                        "name": f"{name[:-1]} {index}",
                        "channels": channels,
                        "main": index == 0,
                        "arrangement": None,
                        "active": index in enabled if self.prepared else None,
                    }
                )
            result[name] = buses
        result["supported_channels"] = []
        getter = getattr(self.au, "AudioUnitGetPropertyInfo", None)
        if getter:
            size, writable = U(), C.c_ubyte()
            if (
                getter(self.unit, 13, 0, 0, C.byref(size), C.byref(writable)) == 0
                and 0 < size.value <= 4096
                and size.value % 4 == 0
            ):
                values = (C.c_int16 * (size.value // 2))()
                if self.au.AudioUnitGetProperty(self.unit, 13, 0, 0, values, C.byref(size)) == 0:
                    result["supported_channels"] = [
                        (int(values[i]), int(values[i + 1])) for i in range(0, len(values), 2)
                    ]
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
        if self.prepared:
            self.au.AudioUnitUninitialize(self.unit)
            self.prepared = False
        self.sample_rate, self.block_size, self.channels, self.offline = (
            sample_rate,
            block_size,
            channels,
            offline,
        )
        self._input_config, self._output_config = inputs, outputs
        self._set(14, U(block_size))
        self._set(37, U(int(offline)), required=False)
        for scope, config in ((1, inputs), (2, outputs)):
            if config is None:
                if scope != 1 or not self.description["is_instrument"]:
                    self._set(11, U(1), scope, required=False)
            elif config and self._get(11, U, scope).value <= max(config):
                self._set(11, U(max(config) + 1), scope)
        counts = [self._get(11, U, 1).value, self._get(11, U, 2).value]
        if not 0 <= counts[0] <= 32 or not 1 <= counts[1] <= 32:
            raise AudioHostError("Invalid Audio Unit input/output bus count")
        choices = (
            dict.fromkeys((channels, 1, 2))
            if channels <= 2 and (inputs is None or outputs is None)
            else (channels,)
        )
        last_error = None
        for main_channels in choices:
            desired = [
                requested_buses(inputs, range(counts[0]), main_channels),
                requested_buses(outputs, range(counts[1]), main_channels),
            ]
            try:
                for scope, plan in ((1, desired[0]), (2, desired[1])):
                    for index, layout in plan.items():
                        if layout["arrangement"] is not None:
                            raise AudioHostError(
                                "Explicit VST3 speaker masks cannot be applied to Audio Units"
                            )
                        count = layout["channels"]
                        format = StreamFormat(
                            sample_rate, fourcc("lpcm"), 1 | 8 | 32, 4, 1, 4, count, 32, 0
                        )
                        self._set(8, format, scope, index)
                        actual = self._get(8, StreamFormat, scope, index)
                        if (
                            actual.channels != count
                            or actual.format != fourcc("lpcm")
                            or actual.bits != 32
                            or actual.flags & 33 != 33
                        ):
                            raise AudioHostError(
                                f"Audio Unit bus {index} rejected {count} non-interleaved float32 channels"
                            )
                last_error = None
                break
            except AudioHostError as error:
                last_error = error
        if last_error:
            raise last_error
        self._active_inputs = {index: value["channels"] for index, value in desired[0].items()}
        self._active_outputs = {index: value["channels"] for index, value in desired[1].items()}
        self._unit_channels = self._active_outputs.get(0, 0)
        self._silent = np.zeros((64, block_size), np.float32)
        self._bus_audio = {}
        self.input_audio = self._silent[: max(1, self._unit_channels)]
        callback = RenderCallback(self._input_callback, None)
        for index in range(counts[0]):
            self._set(23, callback, 1, index)
        check(self.au.AudioUnitInitialize(self.unit), "AudioUnitInitialize")
        self.prepared = True
        return self.timing()

    def timing(self):
        values = {}
        for name, property in (("latency", 12), ("tail", 20)):
            try:
                value = self._get(property, D).value
                values[name] = (
                    round(max(0, min(30, value)) * self.sample_rate)
                    if math.isfinite(value)
                    else self.sample_rate * 30
                )
            except AudioHostError:
                values[name] = 0
        return values

    def process(self, audio, position=0, playing=True, tempo=120.0, midi=()):
        if 0 not in self._active_outputs:
            raise AudioHostError("Main output bus is disabled; use process_buses()")
        inputs = (
            {0: adapt_channels(audio, self._active_inputs[0])} if 0 in self._active_inputs else {}
        )
        output = self.process_buses(inputs, audio.shape[1], position, playing, tempo, midi=midi)
        return adapt_channels(output[0], self.channels)

    def process_buses(self, audio, frames, position=0, playing=True, tempo=120.0, midi=()):
        if not self.prepared or not 0 <= frames <= self.block_size:
            raise AudioHostError("The Audio Unit is not prepared for this block size")
        self._bus_audio = {}
        for index, data in audio.items():
            if index not in self._active_inputs or data.shape != (
                self._active_inputs[index],
                frames,
            ):
                raise AudioHostError(
                    f"Audio Unit input bus {index} does not match its negotiated layout"
                )
            self._bus_audio[index] = np.ascontiguousarray(data, dtype=np.float32)
        for event in midi:
            status, note, velocity = event.message()
            check(
                self.au.MusicDeviceMIDIEvent(
                    self.unit, status, note, velocity, event.sample_offset
                ),
                "MusicDeviceMIDIEvent",
            )
        timestamp = Timestamp()
        timestamp.sample_time, timestamp.flags = position, 1
        result = {}
        for index, channels in self._active_outputs.items():
            output = np.zeros((channels, frames), np.float32)
            buffers = BufferList()
            buffers.count = channels
            for channel in range(channels):
                buffers.buffers[channel] = Buffer(1, frames * 4, output[channel].ctypes.data)
            flags = U()
            check(
                self.au.AudioUnitRender(
                    self.unit, C.byref(flags), C.byref(timestamp), index, frames, C.byref(buffers)
                ),
                "AudioUnitRender",
            )
            result[index] = output
        return result

    def _parameter_metadata(self):
        size, writable = U(), C.c_ubyte()
        check(
            self.au.AudioUnitGetPropertyInfo(self.unit, 3, 0, 0, C.byref(size), C.byref(writable)),
            "Audio Unit parameter list",
        )
        if size.value % 4 or size.value > 4096 * 4:
            raise AudioHostError("Invalid Audio Unit parameter count")
        identifiers = (U * (size.value // 4))()
        check(
            self.au.AudioUnitGetProperty(self.unit, 3, 0, 0, identifiers, C.byref(size)),
            "Audio Unit parameter IDs",
        )
        result = {}
        for parameter in identifiers:
            info = self._get(4, ParameterInfo, 0, parameter)
            name = (
                cftext(self.cf, info.cf_name)
                if info.flags & (1 << 27) and info.cf_name
                else text(info.name)
            )
            if info.cf_name and info.flags & 16:
                self.cf.CFRelease(info.cf_name)
            result[parameter] = (
                name,
                float(info.minimum),
                float(info.maximum),
                float(info.default),
                info.flags,
            )
        self._params = result
        return result

    def parameters(self):
        result = []
        for parameter, (name, minimum, maximum, default, flags) in (
            self._params or self._parameter_metadata()
        ).items():
            value = F()
            check(
                self.au.AudioUnitGetParameter(self.unit, parameter, 0, 0, C.byref(value)),
                "AudioUnitGetParameter",
            )
            width = maximum - minimum
            result.append(
                {
                    "id": str(parameter),
                    "name": name,
                    "value": (value.value - minimum) / width if width else 0,
                    "default": (default - minimum) / width if width else 0,
                    "min": 0.0,
                    "max": 1.0,
                    "unit": "",
                    "display": str(value.value),
                    "read_only": not bool(flags & (1 << 31)),
                }
            )
        return result

    def set_parameter(self, parameter_id, value):
        parameter = int(parameter_id)
        metadata = self._params or self._parameter_metadata()
        if parameter not in metadata:
            raise AudioHostError("Unknown Audio Unit parameter")
        _, minimum, maximum, _, flags = metadata[parameter]
        if not flags & (1 << 31):
            raise AudioHostError("The Audio Unit parameter is read-only")
        check(
            self.au.AudioUnitSetParameter(
                self.unit, parameter, 0, 0, minimum + value * (maximum - minimum), 0
            ),
            "AudioUnitSetParameter",
        )

    def save_state(self):
        state = self._get(0, P)
        data = None
        error = P()
        try:
            data = self.cf.CFPropertyListCreateData(None, state, 200, 0, C.byref(error))
            if not data:
                raise AudioHostError("Audio Unit state serialization failed")
            length = self.cf.CFDataGetLength(data)
            if not 0 <= length <= 32 * 1024 * 1024:
                raise AudioHostError("Audio Unit state exceeds the size limit")
            return b"PYAU" + C.string_at(self.cf.CFDataGetBytePtr(data), length)
        finally:
            for pointer in (data, state, error):
                if pointer:
                    self.cf.CFRelease(pointer)

    def load_state(self, state):
        if not state.startswith(b"PYAU"):
            raise AudioHostError("Invalid Audio Unit state")
        buffer = C.create_string_buffer(state[4:])
        data = self.cf.CFDataCreate(None, buffer, len(state) - 4)
        error = P()
        value = self.cf.CFPropertyListCreateWithData(None, data, 0, None, C.byref(error))
        try:
            if not value:
                raise AudioHostError("Cannot parse Audio Unit state")
            self._set(0, P(value))
            self.reset()
        finally:
            for pointer in (value, data, error):
                if pointer:
                    self.cf.CFRelease(pointer)

    def reset(self):
        if self.prepared:
            check(self.au.AudioUnitReset(self.unit, 0, 0), "AudioUnitReset")

    def open_editor(self):
        if self.window:
            return True
        import objc
        from Foundation import NSBundle

        if self.description["id"].startswith("au3:"):
            from rubicon.objc import Block

            C.CDLL("/System/Library/Frameworks/CoreAudioKit.framework/CoreAudioKit")
            results = []

            def complete(pointer):
                results.append(objc.objc_object(c_void_p=pointer) if pointer else None)

            block = Block(complete, None, P)
            self._blocks.append(block)
            pointer = C.cast(block.block, P)
            self._set(56, pointer)
            controller = _wait(results)
            if controller is None:
                raise AudioHostError("This Audio Unit extension did not return an editor")
            view = controller.view()
            size = view.frame().size
            self.window = NativeWindow(
                self.description["name"], max(320, int(size.width)), max(200, int(size.height))
            )
            self.window._window.setContentViewController_(controller)
            self._cocoa_resources = [controller, view]
            return True
        size, writable = U(), C.c_ubyte()
        status = self.au.AudioUnitGetPropertyInfo(
            self.unit, 31, 0, 0, C.byref(size), C.byref(writable)
        )
        if (
            status
            or size.value < 2 * C.sizeof(P)
            or size.value > 65 * C.sizeof(P)
            or size.value % C.sizeof(P)
        ):
            return self._generic_editor()
        references = (P * (size.value // C.sizeof(P)))()
        check(
            self.au.AudioUnitGetProperty(self.unit, 31, 0, 0, references, C.byref(size)),
            "Audio Unit Cocoa view metadata",
        )
        try:
            bundle = NSBundle.bundleWithURL_(objc.objc_object(c_void_p=references[0]))
            if not bundle or not bundle.load():
                raise AudioHostError("Cannot load Audio Unit Cocoa editor bundle")
            factory = None
            for reference in references[1:]:
                candidate = bundle.classNamed_(str(objc.objc_object(c_void_p=reference)))
                if candidate and candidate.instancesRespondToSelector_(
                    b"uiViewForAudioUnit:withSize:"
                ):
                    factory = candidate.alloc().init()
                    break
            if factory is None:
                return self._generic_editor()

            class Size(C.Structure):
                _fields_ = [("width", D), ("height", D)]

            runtime = C.CDLL("/usr/lib/libobjc.A.dylib")
            runtime.sel_registerName.argtypes = [C.c_char_p]
            runtime.sel_registerName.restype = P
            make_view = C.CFUNCTYPE(P, P, P, P, Size)(("objc_msgSend", runtime))
            pointer = make_view(
                objc.pyobjc_id(factory),
                runtime.sel_registerName(b"uiViewForAudioUnit:withSize:"),
                self.unit,
                Size(640, 480),
            )
            if not pointer:
                raise AudioHostError("Audio Unit Cocoa factory returned no view")
            view = objc.objc_object(c_void_p=pointer)
            dimensions = view.frame().size
            self.window = NativeWindow(
                self.description["name"],
                max(100, int(dimensions.width)),
                max(100, int(dimensions.height)),
            )
            self.window.set_view(view)
            self._cocoa_resources = [bundle, factory, view]
            return True
        finally:
            for reference in references:
                if reference:
                    self.cf.CFRelease(reference)

    def _generic_editor(self):
        # System effects without their own view use native Cocoa controls.
        import AppKit as A

        target = _parameter_target(self)
        parameters = self.parameters()
        height = max(500, len(parameters) * 44 + 16)
        document = A.NSView.alloc().initWithFrame_(((0, 0), (680, height)))
        scroll = A.NSScrollView.alloc().initWithFrame_(((0, 0), (680, 500)))
        scroll.setHasVerticalScroller_(True)
        scroll.setAutohidesScrollers_(True)
        scroll.setAutoresizingMask_(18)
        scroll.setDocumentView_(document)
        controls = []
        for row, parameter in enumerate(parameters):
            y = height - (row + 1) * 44
            label = A.NSTextField.alloc().initWithFrame_(((12, y), (240, 24)))
            label.setStringValue_(parameter["name"])
            label.setEditable_(False)
            label.setSelectable_(False)
            label.setBordered_(False)
            label.setDrawsBackground_(False)
            slider = A.NSSlider.alloc().initWithFrame_(((260, y), (380, 24)))
            slider.setMinValue_(0)
            slider.setMaxValue_(1)
            slider.setDoubleValue_(parameter["value"])
            slider.setTag_(int(parameter["id"]))
            slider.setEnabled_(not parameter["read_only"])
            slider.setTarget_(target)
            slider.setAction_("parameterChanged:")
            document.addSubview_(label)
            document.addSubview_(slider)
            controls.extend((label, slider))
        self.window = NativeWindow(self.description["name"] + " - Parameters", 680, 500)
        self.window.set_view(scroll)
        self._cocoa_resources = [target, scroll, document, *controls]
        return True

    def idle(self):
        window = self.window
        if window:
            window.pump()
            if self.window is window and not window.open:
                self.close_editor()

    def close_editor(self):
        if self.window:
            self.window.close()
            self.window = None
        for resource in self._cocoa_resources:
            if hasattr(resource, "backend"):
                resource.backend = None
        self._cocoa_resources.clear()

    def close(self):
        self.close_editor()
        if self.prepared:
            self.au.AudioUnitUninitialize(self.unit)
            self.prepared = False
        if self.unit:
            self.au.AudioComponentInstanceDispose(self.unit)
            self.unit = P()
        self._blocks.clear()


_PARAMETER_TARGET = None


def _parameter_target(backend):
    global _PARAMETER_TARGET
    if _PARAMETER_TARGET is None:
        import objc
        from Foundation import NSObject

        class PyAudioHostParameterTarget(NSObject):
            @objc.IBAction
            def parameterChanged_(self, sender):
                self.backend.set_parameter(str(sender.tag()), float(sender.doubleValue()))

        _PARAMETER_TARGET = PyAudioHostParameterTarget
    target = _PARAMETER_TARGET.alloc().init()
    target.backend = backend
    return target
