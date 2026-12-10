"""Public plugin handles. Each handle owns one plugin instance."""

from __future__ import annotations

import base64
import copy
import math
import threading
import uuid
import weakref
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from pathlib import Path

import numpy as np

from ._channels import adapt_channels, audio_array, bus_config, channel_count
from ._modes import resolve_mode, validate_mode
from ._native import NativeWorker, finalize_worker
from ._render import check_cancel, render_blocks
from ._shared import SharedWorker
from ._worker import Worker
from .discovery import PluginDescription, plugin_format
from .errors import AudioHostError, UnsupportedFormatError
from .midi import MidiNote, validate_notes


class Plugin:
    """One audio effect or instrument with selectable process isolation.

    Supports VST2 and VST3 plugins, plus Audio Units on macOS. Each handle owns
    its instance and native editor. Use a context manager or call close() when
    finished. Processing calls block until the worker replies; use one live
    instance per independent audio stream to avoid sharing processing history.

    Parameters
    ----------
    path : str, pathlib.Path, or PluginDescription
        Outer plugin bundle directory, single plugin binary, or registered
        ``au:``/``au3:`` identifier. A description selects its own class ID.
    plugin_id : str, optional
        Format-specific class or shell-child ID. Ignored when path is a
        PluginDescription. Omit to let the backend select its default class.
    timeout : float, default 30.0
        Worker startup and request timeout in seconds.
    mode : str, default "native"
        One of native, separate, dedicated or automatic.
    bridge_python : str or Path, optional
        Windows x86 Python interpreter for 32-bit plugins.

    Attributes
    ----------
    description : PluginDescription
        Metadata returned by the loaded native instance.
    id : str
        Unique ID for this handle, distinct from the native plugin class ID.
    bypassed : bool
        Whether process() passes samples through and chains skip this effect.
        Defaults to False.

    Raises
    ------
    UnsupportedFormatError
        The format or platform is unsupported, including AAX processing.
    AudioHostError
        The native effect cannot be loaded or initialized.
    HostCrashedError
        The worker exits or communication fails.
    HostTimeoutError
        Startup or a request exceeds its deadline. A synchronous native call
        on the owning thread reports its timeout when control returns to Python.
    """

    def __init__(
        self,
        path: str | Path | PluginDescription,
        *,
        plugin_id: str | None = None,
        timeout: float = 30.0,
        mode: str = "native",
        bridge_python: str | Path | None = None,
    ):
        """Load the effect using the selected runtime.

        See the class docstring for path selection, timeout, and error semantics.
        Audio configuration is deferred until prepare() or the first process().
        """
        if isinstance(path, PluginDescription):
            plugin_id = path.id
            target, format = path.path, path.format
        else:
            format = plugin_format(path)
            target = (
                str(path)
                if str(path).startswith(("au:", "au3:"))
                else str(Path(path).expanduser().resolve())
            )
        if format == "aax":
            raise UnsupportedFormatError(
                "AAX is reserved for probe_aax(); processing and GUI hosting are unavailable"
            )
        self._mode = validate_mode(mode)
        self._effective_mode, executable = resolve_mode(mode, format, target, bridge_python)
        self._bridge_python = executable if executable is not None else bridge_python
        if self.effective_mode == "native":
            self._worker = NativeWorker(format, target, plugin_id, timeout=timeout)
            self._native_finalizer = weakref.finalize(self, finalize_worker, self._worker)
        elif self.effective_mode == "dedicated" and executable is None:
            self._worker = Worker(format, target, plugin_id, timeout=timeout)
        else:
            self._worker = SharedWorker(
                format,
                target,
                plugin_id,
                timeout=timeout,
                executable=executable,
                dedicated=self.effective_mode == "dedicated",
            )
        self.description = PluginDescription(**self._worker.initial)
        self.id = uuid.uuid4().hex
        self.bypassed = False
        self._setup = None
        self._timing = {"latency": 0, "tail": 0}
        self._render_lock = threading.Lock()
        self._bus_config = (None, None)
        self._audio_layout = None

    @property
    def mode(self):
        return self._mode

    @property
    def effective_mode(self):
        return self._effective_mode

    @property
    def bridge_python(self):
        return self._bridge_python

    @property
    def name(self):
        """str: Display name reported by the loaded plugin."""
        return self.description.name

    @property
    def closed(self):
        """bool: Whether this handle's worker has closed or is no longer running."""
        return self._worker.closed

    def prepare(
        self,
        sample_rate: int = 48000,
        block_size: int = 1024,
        channels: int = 2,
        *,
        offline: bool = False,
        input_buses=None,
        output_buses=None,
    ):
        """Negotiate the plugin's channel layout and enable selected audio buses.

        Parameters
        ----------
        sample_rate : int, default 48000
            Sample rate in Hz, from 8000 through 192000.
        block_size : int, default 1024
            Maximum processing block size in frames, from 1 through 8192.
        channels : int, default 2
            Default main-bus channel count, from 1 through 64. The plugin must
            support the requested layout. Legacy mono/stereo adaptation remains
            available when explicit bus maps are omitted.
        offline : bool, default False
            Request offline processing mode where the format supports it.
        input_buses, output_buses : mapping, optional
            Enabled native bus indices mapped to channel counts, for example
            {0: 6, 1: 2}. Values can also be dictionaries with channels and an
            optional VST3 arrangement speaker mask. Omitted maps select main bus
            0 at the channels argument's width, if present. An empty input map supplies
            silence to all native inputs. At least one output is required.
            Each direction supports at most 64 enabled channels in total.

        Returns
        -------
        Plugin
            This handle, allowing chained calls.

        Raises
        ------
        ValueError
            An audio configuration value is outside the supported range.
        AudioHostError
            The plugin rejects the requested configuration or the worker fails.

        Notes
        -----
        Reconfiguration can reset native processing history. Parameter settings
        remain managed by the plugin. Call audio_buses() to inspect the negotiated
        layout. Use process_buses() for separate inputs/outputs or asymmetric widths.
        """
        if not isinstance(sample_rate, int) or not 8000 <= sample_rate <= 192000:
            raise ValueError("sample_rate must be an integer between 8000 and 192000")
        if not isinstance(block_size, int) or not 1 <= block_size <= 8192:
            raise ValueError("block_size must be an integer between 1 and 8192")
        channel_count(channels)
        inputs, outputs = bus_config(input_buses), bus_config(output_buses, output=True)
        options = {}
        if inputs is not None:
            options["input_buses"] = inputs
        if outputs is not None:
            options["output_buses"] = outputs
        self._timing = self._worker.request(
            "prepare", sample_rate, block_size, channels, offline, **options
        )
        self._setup = (sample_rate, block_size, channels, offline)
        self._bus_config = (inputs, outputs)
        self._audio_layout = self._timing.pop("buses", None)
        return self

    def audio_buses(self) -> dict:
        """Query native input/output buses, channel counts, layouts and activation.

        Available before and after prepare(). Lists use native zero-based bus
        indices. VST3 arrangement masks describe speaker positions. AU also
        reports supported input/output channel pairs when available. Configuration
        is negotiated by prepare(); this query alone does not activate buses.
        """
        layout = self._worker.request("audio_buses")
        self._audio_layout = copy.deepcopy(layout)
        return layout

    @property
    def latency_samples(self):
        """int: Latest reported processing delay in samples.

        Queries the worker's cached timing. Native editor changes may briefly
        precede the next timing refresh. Streaming output retains this delay.
        """
        self._timing = self._worker.request("timing")
        return int(self._timing["latency"])

    @property
    def tail_samples(self):
        """int: Latest reported effect tail length in samples.

        Queries cached native timing. This is a plugin estimate, not a measured
        guarantee of silence; PluginChain.render() caps automatic tails at 30 seconds.
        """
        self._timing = self._worker.request("timing")
        return int(self._timing["tail"])

    def _bus_options(self, channels=None, input_buses=None, output_buses=None):
        previous = self._setup or (48000, 1024, 2, False)
        inherited = getattr(self, "_bus_config", (None, None))
        inputs = copy.deepcopy(inherited[0] if input_buses is None else bus_config(input_buses))
        outputs = copy.deepcopy(
            inherited[1] if output_buses is None else bus_config(output_buses, output=True)
        )
        if channels is not None and channels != previous[2]:
            for config, explicit in ((inputs, input_buses), (outputs, output_buses)):
                if explicit is None and config is not None and 0 in config:
                    config[0] = {"channels": channels, "arrangement": None}
        bus_options = {}
        if inputs is not None:
            bus_options["input_buses"] = inputs
        if outputs is not None:
            bus_options["output_buses"] = outputs
        return bus_options

    def process(
        self,
        audio: np.ndarray,
        sample_rate: int | None = None,
        *,
        position: int = 0,
        playing: bool = True,
        tempo: float = 120.0,
        midi: Iterable[MidiNote] = (),
    ) -> np.ndarray:
        """Process samples while retaining native history and latency.

        Parameters
        ----------
        audio : numpy.ndarray
            Finite samples shaped ``(channels, frames)`` with 1 through 64 channels.
            A one-dimensional input is treated as mono. Samples are converted to
            contiguous float32 without modifying the caller's array.
        sample_rate : int, optional
            Sample rate in Hz. Uses the prepared rate, or 48000 before preparation.
            A changed rate or channel count triggers prepare() automatically.
        position : int, default 0
            Transport sample position of the first frame. This method advances it
            between internal blocks, but does not track it across separate calls.
        playing : bool, default True
            Transport playback flag supplied to backends that support it.
        tempo : float, default 120.0
            Transport tempo in beats per minute where supported by the backend.
        midi : iterable of MidiNote, default ()
            Note-on/off input with offsets relative to this audio array. Pass
            zeros as audio when rendering an instrument. Events are delivered
            with their corresponding native block, including for long arrays.

        Returns
        -------
        numpy.ndarray
            Float32 audio shaped ``(channels, frames)``. Mono input still returns
            two dimensions. Bypassed or empty input returns a copy. Long input is
            split into prepared blocks; the plugin's leading latency is retained.

        Raises
        ------
        ValueError
            Input shape, samples, or automatically prepared configuration is invalid.
        AudioHostError
            Native processing or worker communication fails.

        Notes
        -----
        For latency-compensated offline output, use render() on instruments or
        PluginChain.render() on effect chains. Processing and IPC are synchronous
        and do not provide a hard real-time guarantee. This method uses main bus
        0; use process_buses() for auxiliary buses or different input/output widths.
        Surround channels are never silently truncated or downmixed.
        """
        data = audio_array(audio)
        notes = validate_notes(midi, data.shape[1])
        data = np.ascontiguousarray(data)
        rate = (
            sample_rate if sample_rate is not None else (self._setup[0] if self._setup else 48000)
        )
        if self._setup is None or self._setup[0] != rate or self._setup[2] != len(data):
            self.prepare(
                rate,
                min(max(data.shape[1], 1024), 8192),
                len(data),
                **self._bus_options(channels=len(data)),
            )
        if self.bypassed or data.shape[1] == 0:
            if notes:
                raise ValueError("Cannot deliver MIDI notes to a bypassed plugin")
            return data.copy()
        if data.shape[1] <= self._setup[1]:
            kwargs = {"midi": notes} if notes else {}
            result = self._worker.request("process", data, position, playing, tempo, **kwargs)
            self._timing = result["timing"]
            return result["audio"]
        outputs = []
        for start in range(0, data.shape[1], self._setup[1]):
            end = min(data.shape[1], start + self._setup[1])
            events = tuple(
                replace(note, sample_offset=note.sample_offset - start)
                for note in notes
                if start <= note.sample_offset < end
            )
            kwargs = {"midi": events} if events else {}
            result = self._worker.request(
                "process", data[:, start:end], position + start, playing, tempo, **kwargs
            )
            self._timing = result["timing"]
            outputs.append(result["audio"])
        return np.concatenate(outputs, axis=1)

    def process_buses(
        self, audio=None, *, frames=None, position=0, playing=True, tempo=120.0, midi=()
    ):
        """Process active buses independently and return {output_bus: audio_array}.

        Configure buses with prepare(input_buses=..., output_buses=...). audio maps
        enabled input indices to finite float32-compatible arrays, each shaped
        (native_channels, frames). All inputs must have the same frame count.
        Omitted inputs receive silence. Supply a nonnegative frames value for
        instruments or when every input is omitted; otherwise it can be inferred.
        Long inputs are split automatically and MIDI offsets follow each block.
        Mono/stereo conversion belongs to process(); this method keeps each bus's
        negotiated channel order and width exactly.

        position, playing, tempo and midi follow process() conventions. Returned
        arrays contain exactly the requested frame count and retain native latency.
        Bypassed processing copies matching input buses and silences other outputs;
        MIDI delivery to bypassed plugins is rejected. Invalid maps/shapes raise
        ValueError; native failures or a changed output layout raise AudioHostError.
        """
        if self._setup is None:
            self.prepare()
        layout = self._audio_layout or self.audio_buses()
        inputs = {bus["index"]: bus["channels"] for bus in layout["inputs"] if bus["active"]}
        outputs = {bus["index"]: bus["channels"] for bus in layout["outputs"] if bus["active"]}
        if audio is not None and not isinstance(audio, Mapping):
            raise TypeError("audio must map input bus indices to arrays")
        data = {}
        for index, value in (audio or {}).items():
            if isinstance(index, bool) or not isinstance(index, int) or index not in inputs:
                raise ValueError(f"Input bus {index!r} is not enabled")
            value = audio_array(value)
            if value.shape[0] != inputs[index]:
                raise ValueError(f"Input bus {index} requires {inputs[index]} channels")
            if frames is None:
                frames = value.shape[1]
            if value.shape[1] != frames:
                raise ValueError("Every input bus must have the same frame count")
            data[index] = value
        if isinstance(frames, bool) or not isinstance(frames, int) or frames < 0:
            raise ValueError("frames must be a nonnegative integer when no input is supplied")
        notes = validate_notes(midi, frames)
        if self.bypassed and notes:
            raise ValueError("Cannot deliver MIDI notes to a bypassed plugin")
        if self.bypassed or frames == 0:
            return {
                index: data[index].copy()
                if index in data and data[index].shape[0] == width
                else np.zeros((width, frames), np.float32)
                for index, width in outputs.items()
            }
        chunks = {index: [] for index in outputs}
        for start in range(0, frames, self._setup[1]):
            end = min(frames, start + self._setup[1])
            events = tuple(
                replace(note, sample_offset=note.sample_offset - start)
                for note in notes
                if start <= note.sample_offset < end
            )
            result = self._worker.request(
                "process_buses",
                {index: value[:, start:end] for index, value in data.items()},
                end - start,
                position + start,
                playing,
                tempo,
                midi=events,
            )
            self._timing = result["timing"]
            if result["audio"].keys() != outputs.keys():
                raise AudioHostError("Plugin bus layout changed; call prepare() again")
            for index, value in result["audio"].items():
                if value.shape != (outputs[index], end - start):
                    raise AudioHostError("Plugin bus channel count changed; call prepare() again")
                chunks[index].append(value)
        return {index: np.concatenate(values, axis=1) for index, values in chunks.items()}

    def render(
        self,
        duration_seconds: float,
        *,
        midi: Iterable[MidiNote] = (),
        sample_rate: int | None = None,
        block_size: int | None = None,
        channels: int | None = None,
        tail_seconds: float | None = None,
        max_tail_seconds: float = 30.0,
        progress: Callable[[float], None] | None = None,
        cancel: threading.Event | None = None,
        tempo: float = 120.0,
        input_buses=None,
        output_buses=None,
        output_bus: int | None = 0,
    ) -> np.ndarray | dict[int, np.ndarray]:
        """Render an instrument's current settings through an independent copy.

        Parameters
        ----------
        duration_seconds : float
            Nonnegative finite score duration. The body contains
            round(duration_seconds * sample_rate) frames.
        midi : iterable of MidiNote, default ()
            Notes at sample offsets relative to the score, at the rendered rate.
            Note-ons must precede its end; note-offs may be exactly at the end.
            Remaining held voices receive note-offs at that boundary. Events at
            the same sample retain their input order.
        sample_rate, block_size, channels : int, optional
            Override this handle's configuration for the offline copy. Defaults
            are its prepared values, or 48000 Hz, 1024 frames and stereo.
            channels accepts 1 through 64; the plugin must support the layout.
        tail_seconds : float or None, default None
            A finite value from 0 through 30 appends exactly that many seconds.
            None renders max_tail_seconds after the body, then trims trailing
            samples at or below absolute magnitude 1e-6, retaining the full body.
        max_tail_seconds : float, default 30.0
            Automatic tail search window, from 0 through 30 seconds. The entire
            window is processed to preserve releases or echoes after silent gaps,
            including when the plugin reports no tail. Ignored in explicit mode.
        progress : callable, optional
            Same convention as PluginChain.render(): 0 before snapshot/setup,
            increasing fractions after processed blocks, 1 after the last block.
            Executes synchronously in the caller's thread. Callback exceptions
            propagate after the temporary instance closes.
        cancel : threading.Event, optional
            Checked before setup and between blocks. Cancellation raises
            AudioHostError("Render cancelled"); no partial array is returned.
        tempo : float, default 120.0
            Positive finite transport tempo where supported by the plugin.
        input_buses, output_buses : mapping, optional
            Bus configuration overrides following prepare() conventions. Omitted
            maps inherit this handle's configuration. All enabled inputs receive
            silence. Only the offline copy is reconfigured.
        output_bus : int or None, default 0
            Select an enabled output bus. None returns all enabled buses together,
            sharing one progress stream, latency compensation and tail trimming.

        Returns
        -------
        numpy.ndarray or dict of int to numpy.ndarray
            Float32 audio shaped (channels, frames), with reported processing
            latency removed. Main-bus mono/stereo adaptation is retained; other
            selected outputs use their native widths. With output_bus=None, the
            dictionary preserves every bus's native width and aligned frame count.
            File writing belongs to the application.

        Raises
        ------
        ValueError, TypeError
            Invalid duration, configuration, note schedule or callback.
        AudioHostError
            This handle is closed, bypassed, not an instrument, or already
            rendering; processing fails, is cancelled, produces invalid samples,
            or changes latency. Reported latency above 30 seconds is rejected.

        Notes
        -----
        Current native settings are cloned once. The live instance's history and
        editor are preserved. One render is allowed per handle. Native calls are
        bounded by worker timeouts; cancellation cannot interrupt an in-flight
        native operation. Run this blocking method off an application's GUI thread.
        """
        if self.closed:
            raise AudioHostError("Plugin is closed")
        if not self.description.is_instrument:
            raise AudioHostError(
                "Plugin.render() requires an instrument; use PluginChain.render() for effects"
            )
        if self.bypassed:
            raise AudioHostError("Cannot render a bypassed instrument")
        previous = self._setup or (48000, 1024, 2, False)
        rate = previous[0] if sample_rate is None else sample_rate
        block = previous[1] if block_size is None else block_size
        channel_count = previous[2] if channels is None else channels
        for name, value, low, high in (
            ("sample_rate", rate, 8000, 192000),
            ("block_size", block, 1, 8192),
            ("channels", channel_count, 1, 64),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"{name} must be an integer between {low} and {high}")
        for name, value, maximum in (
            ("duration_seconds", duration_seconds, math.inf),
            ("max_tail_seconds", max_tail_seconds, 30),
            ("tail_seconds", tail_seconds, 30),
        ):
            if name == "tail_seconds" and value is None:
                continue
            if (
                not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not 0 <= value <= maximum
            ):
                raise ValueError(
                    f"{name} must be a nonnegative finite duration"
                    + (" of at most 30 seconds" if maximum == 30 else "")
                )
        if not isinstance(tempo, (int, float)) or not math.isfinite(tempo) or tempo <= 0:
            raise ValueError("tempo must be positive and finite")
        if progress is not None and not callable(progress):
            raise TypeError("progress must be callable")
        if output_bus is not None and (
            isinstance(output_bus, bool)
            or not isinstance(output_bus, int)
            or not 0 <= output_bus < 32
        ):
            raise ValueError(
                "output_bus must be a bus index between 0 and 31, or None for all outputs"
            )
        inputs = bus_config(input_buses)
        outputs = bus_config(output_buses, output=True)
        frames = round(duration_seconds * rate)
        notes = validate_notes(midi, frames + 1, limit=None)
        if any(note.velocity and note.sample_offset == frames for note in notes):
            raise ValueError("MIDI note-on sample_offset must precede the score duration")
        held = Counter()
        for note in notes:
            key = note.note, note.channel
            if note.velocity:
                held[key] += 1
            elif held[key]:
                held[key] -= 1
        notes += tuple(
            MidiNote(note, 0, channel, frames)
            for (note, channel), count in sorted(held.items())
            for _ in range(count)
        )
        if not self._render_lock.acquire(blocking=False):
            raise AudioHostError("A render is already running for this plugin")
        clone = None
        try:
            check_cancel(cancel)
            if progress:
                progress(0.0)
            check_cancel(cancel)
            bus_options = {}
            if inputs is not None:
                bus_options["input_buses"] = inputs
            if outputs is not None:
                bus_options["output_buses"] = outputs
            clone = self.clone(
                sample_rate=rate,
                block_size=block,
                channels=channel_count,
                offline=True,
                **bus_options,
            )
            clone.bypassed = False
            check_cancel(cancel)
            layout = clone.audio_buses()
            widths = {bus["index"]: bus["channels"] for bus in layout["outputs"] if bus["active"]}
            if output_bus is not None and output_bus not in widths:
                raise AudioHostError(f"Output bus {output_bus} is not enabled")
            mono_stereo = output_bus == 0 and channel_count <= 2 and widths[0] <= 2
            rendered_channels = (
                sum(widths.values())
                if output_bus is None
                else channel_count
                if mono_stereo
                else widths[output_bus]
            )
            latency = clone.latency_samples
            if not 0 <= latency <= rate * 30:
                raise AudioHostError(
                    "Instrument processing latency exceeds 30 seconds or is invalid"
                )
            tail = round((max_tail_seconds if tail_seconds is None else tail_seconds) * rate)
            cursor = 0

            def process_block(position, count):
                nonlocal cursor
                start = cursor
                while cursor < len(notes) and notes[cursor].sample_offset < position + count:
                    cursor += 1
                events = tuple(
                    replace(note, sample_offset=note.sample_offset - position)
                    for note in notes[start:cursor]
                )
                buses = clone.process_buses(
                    frames=count, position=position, tempo=tempo, midi=events
                )
                data = (
                    np.concatenate([buses[index] for index in widths], axis=0)
                    if output_bus is None
                    else buses[output_bus]
                )
                if mono_stereo:
                    data = adapt_channels(data, channel_count)
                if clone.latency_samples != latency:
                    raise AudioHostError(
                        "Plugin latency changed during render; retry with stable settings"
                    )
                return data

            rendered = render_blocks(
                channels=rendered_channels,
                block_size=block,
                output_frames=frames + tail,
                latency=latency,
                process_block=process_block,
                progress=progress,
                cancel=cancel,
                trim_tail_at=frames if tail_seconds is None else None,
                minimum_frames=frames + 1 if notes and notes[-1].sample_offset == frames else 0,
            )
            if output_bus is not None:
                return rendered
            result, offset = {}, 0
            for index, width in widths.items():
                result[index] = rendered[offset : offset + width]
                offset += width
            return result
        finally:
            try:
                if clone is not None:
                    clone.close()
            finally:
                self._render_lock.release()

    def render_buses(self, duration_seconds: float, **kwargs) -> dict[int, np.ndarray]:
        """Render all enabled instrument outputs together as {bus_index: array}.

        Accepts render() options except output_bus. Bus configuration is inherited
        from prepare() or supplied through input_buses/output_buses. Every output
        shares note timing, latency compensation, tail length, progress and cancel.
        Arrays preserve each bus's native width; no mono/stereo conversion is applied.
        """
        return self.render(duration_seconds, output_bus=None, **kwargs)

    def parameters(self) -> list[dict]:
        """Read parameter metadata and current normalized values.

        Returns
        -------
        list of dict
            Each entry contains ``id``, ``name``, ``value``, ``default``, ``min``,
            ``max``, ``unit``, ``display``, and ``read_only``. Values and bounds use
            the normalized range [0, 1]. A missing native default is None; VST3
            entries also include ``steps``. IDs are opaque strings accepted by
            set_parameter(). An effect without exposed parameters returns [].
        """
        return self._worker.request("parameters")

    def set_parameter(self, parameter_id: str | int, value: float):
        """Set an exposed parameter to a normalized value.

        Parameters
        ----------
        parameter_id : str or int
            ID from parameters(), rather than the parameter's display name.
        value : float
            Finite normalized value in [0, 1], regardless of native units.

        Raises
        ------
        ValueError
            The value is non-finite or outside [0, 1].
        AudioHostError
            The backend rejects the ID or cannot apply the change.
        """
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("Parameter values must be normalized finite numbers between 0 and 1")
        self._worker.request("set_parameter", str(parameter_id), float(value))

    def save_state(self) -> bytes:
        """Return opaque native state as bytes.

        The blob captures plugin settings for load_state(). Its format is backend
        specific; persist it unchanged and restore it to the same native class.
        Audio stream history, editor geometry, and this handle's bypass flag are
        not guaranteed to be included.
        """
        return self._worker.request("save_state")

    def load_state(self, state: bytes):
        """Restore a native state blob into this instance.

        Parameters
        ----------
        state : bytes
            Unmodified state from save_state() for the same native plugin class.
            The size must not exceed 32 MiB.

        Raises
        ------
        ValueError
            State is not bytes or exceeds 32 MiB.
        AudioHostError
            The native plugin rejects the state or the worker fails.

        Notes
        -----
        This updates native settings, not the handle ID or bypass flag. Native
        processing history may be reset by the plugin.
        """
        if not isinstance(state, bytes) or len(state) > 32 * 1024 * 1024:
            raise ValueError("state must be bytes, at most 32 MiB")
        self._worker.request("load_state", state)

    def snapshot(self) -> dict:
        """Return a serializable description of this instance and its state.

        Returns
        -------
        dict
            ``instance_id`` identifies this handle; ``plugin`` is a description
            dictionary; ``bypassed`` records bypass; ``state`` is the base64-encoded
            native state. No live worker, editor, or stream history is serialized.
        """
        return {
            "instance_id": self.id,
            "mode": self.mode,
            "plugin": self.description.to_dict(),
            "bypassed": self.bypassed,
            "state": base64.b64encode(self.save_state()).decode("ascii"),
        }

    def clone(
        self,
        *,
        sample_rate=None,
        block_size=None,
        channels=None,
        offline=True,
        input_buses=None,
        output_buses=None,
    ):
        """Create an independent plugin with a copy of the current settings.

        Parameters
        ----------
        sample_rate : int, optional
            Override the prepared sample rate. Defaults to this handle's rate,
            or 48000 if this handle has not been prepared.
        block_size : int, optional
            Override the block size. Defaults to this handle's size, or 1024.
        channels : int, optional
            Override the default main-bus count with an integer from 1 through 64.
            Defaults to this handle's count, or two.
        offline : bool, default True
            Request offline mode for the new instance.
        input_buses, output_buses : mapping, optional
            Override enabled buses using prepare() conventions. Omitted maps
            inherit this handle's configuration. Changing channels also updates
            inherited main-bus widths and clears their old speaker masks.

        Returns
        -------
        Plugin
            A new owned worker with its own ID and the same native class, state,
            and bypass flag, prepared with the selected audio configuration.
            Unprepared sources default to stereo. Close it or use its context manager.

        Notes
        -----
        Live processing history and the editor are not copied. If restoration or
        preparation fails, the partially created clone is closed before raising.
        """
        state = self.save_state()
        clone = Plugin(
            self.description,
            timeout=self._worker.timeout,
            mode=self.mode,
            bridge_python=self.bridge_python,
        )
        try:
            clone.load_state(state)
            previous = self._setup or (48000, 1024, 2, False)
            bus_options = self._bus_options(channels, input_buses, output_buses)
            clone.prepare(
                previous[0] if sample_rate is None else sample_rate,
                previous[1] if block_size is None else block_size,
                previous[2] if channels is None else channels,
                offline=offline,
                **bus_options,
            )
            clone.bypassed = self.bypassed
            return clone
        except BaseException:
            clone.close()
            raise

    def open_editor(self):
        """Open or activate the plugin editor in a native host window.

        Returns
        -------
        bool
            True if an editor was opened successfully or was already open.

        Raises
        ------
        AudioHostError
            The effect has no supported editor, native editor creation fails,
            or the worker is unavailable.

        Notes
        -----
        The request waits for editor creation; the worker then pumps the window
        independently of the caller's GUI. An application event loop is not required
        to keep the plugin editor responsive.
        """
        return self._worker.request("open_editor")

    def close_editor(self):
        """Close the native editor while keeping the effect available.

        Processing, parameters, and state remain accessible. A later open_editor()
        can create the editor again.
        """
        self._worker.request("close_editor")

    @property
    def editor_is_open(self):
        """bool: Whether the worker currently has an open native editor."""
        return self._worker.request("editor_status")

    def reset(self):
        """Reset processing history while preserving the effect's settings.

        Use when restarting a stream or seeking to unrelated audio. This does not
        close the editor or change the handle ID or bypass flag.
        """
        self._worker.request("reset")

    def close(self):
        """Close the editor and release this handle's worker and native effect.

        Safe to call repeatedly. Further operations that require the worker raise
        AudioHostError. Use a new Plugin to load another usable instance.
        """
        self._worker.close()
        finalizer = getattr(self, "_native_finalizer", None)
        if finalizer is not None:
            finalizer.detach()

    def __enter__(self):
        """Return this handle for use in a with statement."""
        return self

    def __exit__(self, *_):
        """Close this handle on context exit without suppressing exceptions."""
        self.close()


def load_plugin(path: str | Path | PluginDescription, **kwargs) -> Plugin:
    """Load one effect or instrument and return an owned Plugin handle.

    Parameters
    ----------
    path : str, pathlib.Path, or PluginDescription
        Outer bundle directory, single plugin binary, registered AU identifier,
        or description selecting a native class.
    **kwargs
        Keyword arguments passed to Plugin: ``plugin_id`` selects a class and
        ``timeout`` sets worker startup/request deadlines in seconds.

    Returns
    -------
    Plugin
        A newly loaded effect. Close it explicitly or use it as a context manager.

    Raises
    ------
    UnsupportedFormatError
        The format or platform is unsupported, including AAX processing.
    AudioHostError
        Loading fails, the worker crashes, or a worker operation times out.

    See Also
    --------
    Plugin : Full constructor options, ownership, and supported formats.
    """
    return Plugin(path, **kwargs)
