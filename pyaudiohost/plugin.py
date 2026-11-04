"""Public plugin handles. Each handle owns an isolated native-code process."""

from __future__ import annotations

import base64
import math
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path

import numpy as np

from ._render import check_cancel, render_blocks
from ._worker import Worker
from .discovery import PluginDescription, plugin_format
from .errors import AudioHostError, UnsupportedFormatError
from .midi import MidiNote, validate_notes


class Plugin:
    """One audio effect or instrument hosted in an isolated worker process.

    Supports VST2 and VST3 plugins, plus Audio Units on macOS. Each handle owns
    its worker and native editor. Use a context manager or call close() when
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
        Startup or a request exceeds timeout and the worker is terminated.
    """

    def __init__(
        self,
        path: str | Path | PluginDescription,
        *,
        plugin_id: str | None = None,
        timeout: float = 30.0,
    ):
        """Load the native effect and start its owned worker.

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
        self._worker = Worker(format, target, plugin_id, timeout=timeout)
        self.description = PluginDescription(**self._worker.initial)
        self.id = uuid.uuid4().hex
        self.bypassed = False
        self._setup = None
        self._timing = {"latency": 0, "tail": 0}
        self._render_lock = threading.Lock()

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
    ):
        """Configure the effect for mono or stereo processing.

        Parameters
        ----------
        sample_rate : int, default 48000
            Sample rate in Hz, from 8000 through 192000.
        block_size : int, default 1024
            Maximum processing block size in frames, from 1 through 8192.
        channels : int, default 2
            Channel count: 1 for mono or 2 for stereo.
        offline : bool, default False
            Request offline processing mode where the format supports it.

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
        remain managed by the plugin.
        """
        if not isinstance(sample_rate, int) or not 8000 <= sample_rate <= 192000:
            raise ValueError("sample_rate must be an integer between 8000 and 192000")
        if not isinstance(block_size, int) or not 1 <= block_size <= 8192:
            raise ValueError("block_size must be an integer between 1 and 8192")
        if channels not in (1, 2):
            raise ValueError("Only mono and stereo processing are supported")
        self._timing = self._worker.request("prepare", sample_rate, block_size, channels, offline)
        self._setup = (sample_rate, block_size, channels, offline)
        return self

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
            Finite samples shaped ``(channels, frames)`` with one or two channels.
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
        and do not provide a hard real-time guarantee.
        """
        data = np.asarray(audio, dtype=np.float32)
        if data.ndim == 1:
            data = data[None, :]
        if data.ndim != 2 or data.shape[0] not in (1, 2):
            raise ValueError("audio must have shape (channels, frames), with one or two channels")
        if not np.isfinite(data).all():
            raise ValueError("Audio samples must be finite")
        notes = validate_notes(midi, data.shape[1])
        data = np.ascontiguousarray(data)
        rate = (
            sample_rate if sample_rate is not None else (self._setup[0] if self._setup else 48000)
        )
        if self._setup is None or self._setup[0] != rate or self._setup[2] != len(data):
            self.prepare(rate, min(max(data.shape[1], 1024), 8192), len(data))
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
    ) -> np.ndarray:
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

        Returns
        -------
        numpy.ndarray
            Mono/stereo float32 audio shaped (channels, frames), with reported
            processing latency removed. File writing belongs to the application.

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
            ("channels", channel_count, 1, 2),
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
            clone = self.clone(
                sample_rate=rate, block_size=block, channels=channel_count, offline=True
            )
            clone.bypassed = False
            check_cancel(cancel)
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
                data = clone.process(
                    np.zeros((channel_count, count), np.float32),
                    position=position,
                    tempo=tempo,
                    midi=events,
                )
                if clone.latency_samples != latency:
                    raise AudioHostError(
                        "Plugin latency changed during render; retry with stable settings"
                    )
                return data

            return render_blocks(
                channels=channel_count,
                block_size=block,
                output_frames=frames + tail,
                latency=latency,
                process_block=process_block,
                progress=progress,
                cancel=cancel,
                trim_tail_at=frames if tail_seconds is None else None,
                minimum_frames=frames + 1 if notes and notes[-1].sample_offset == frames else 0,
            )
        finally:
            try:
                if clone is not None:
                    clone.close()
            finally:
                self._render_lock.release()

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
            "plugin": self.description.to_dict(),
            "bypassed": self.bypassed,
            "state": base64.b64encode(self.save_state()).decode("ascii"),
        }

    def clone(self, *, sample_rate=None, block_size=None, channels=None, offline=True):
        """Create an independent plugin with a copy of the current settings.

        Parameters
        ----------
        sample_rate : int, optional
            Override the prepared sample rate. Defaults to this handle's rate,
            or 48000 if this handle has not been prepared.
        block_size : int, optional
            Override the block size. Defaults to this handle's size, or 1024.
        channels : int, optional
            Override the channel count. Defaults to this handle's count, or two.
        offline : bool, default True
            Request offline mode for the new instance.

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
        clone = Plugin(self.description, timeout=self._worker.timeout)
        try:
            clone.load_state(state)
            previous = self._setup or (48000, 1024, 2, False)
            clone.prepare(
                previous[0] if sample_rate is None else sample_rate,
                previous[1] if block_size is None else block_size,
                previous[2] if channels is None else channels,
                offline=offline,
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
