"""Array-only plugin chains. File I/O, devices and playback belong to applications."""

from __future__ import annotations

import base64
import json
import math
import threading
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from pathlib import Path

import numpy as np

from ._channels import audio_array, channel_count
from ._modes import interpreter_path, validate_mode
from ._render import render_blocks
from .discovery import PluginDescription
from .errors import AudioHostError
from .plugin import Plugin


def _audio_array(audio):
    return audio_array(audio)


def _close_all(plugins):
    with ExitStack() as cleanup:
        for plugin in plugins:
            cleanup.callback(plugin.close)


class PluginChain:
    """An ordered chain of audio effects with NumPy input and output.

    Paths and descriptions create owned Plugin instances. Existing handles are
    borrowed and remain open when removed or when this chain closes. An instance
    cannot appear twice in one chain. Use separate instances for independent
    processing streams because live plugins retain processing history.

    Parameters
    ----------
    plugins : iterable, default ()
        Paths, PluginDescription objects, or existing Plugin handles in processing
        order. Each is prepared with the chain's audio configuration.
    sample_rate : int, default 48000
        Sample rate in Hz, from 8000 through 192000.
    block_size : int, default 1024
        Maximum native processing block size in frames, from 1 through 8192.
    channels : int, default 2
        Main-bus channel count, from 1 through 64, supported by every effect.

    Attributes
    ----------
    sample_rate : int
        Current sample rate in Hz. Change with prepare().
    block_size : int
        Current maximum native block size in frames. Change with prepare().
    channels : int
        Current channel count. Change with prepare().

    Notes
    -----
    process() retains live state and latency. render() snapshots settings into
    independent offline instances, compensates latency, and optionally appends
    tails. Close the chain explicitly or use its context manager. AudioHost
    and Host are aliases of this class. Chains route main buses only. Use
    Plugin.process_buses() for sidechains and independent output buses.
    """

    def __init__(
        self,
        plugins: Iterable = (),
        *,
        sample_rate: int = 48000,
        block_size: int = 1024,
        channels: int = 2,
        mode: str = "native",
        bridge_python: str | Path | None = None,
    ):
        """Prepare the chain and add the supplied effects in order.

        See the class docstring for configuration and ownership. If adding an
        effect fails, any instances already owned by this chain are closed.
        """
        self._mode = validate_mode(mode)
        self._bridge_python = bridge_python
        self._plugins = ()
        self._owned = set()
        self._lock = threading.RLock()
        self._render_lock = threading.Lock()
        self._closed = False
        self._position = 0
        self.prepare(sample_rate, block_size, channels)
        try:
            for plugin in plugins:
                self.add_plugin(plugin)
        except BaseException:
            self.close()
            raise

    @property
    def mode(self):
        return self._mode

    @property
    def bridge_python(self):
        return self._bridge_python

    def _ensure_open(self):
        if self._closed:
            raise AudioHostError("Plugin chain is closed")

    def prepare(self, sample_rate=48000, block_size=1024, channels=2):
        """Configure every live effect and reset the chain's transport position.

        Parameters
        ----------
        sample_rate : int, default 48000
            Sample rate in Hz, from 8000 through 192000.
        block_size : int, default 1024
            Maximum processing block size in frames, from 1 through 8192.
        channels : int, default 2
            Main-bus channel count, from 1 through 64, supported by every effect.

        Returns
        -------
        PluginChain
            This chain, allowing chained calls.

        Raises
        ------
        ValueError
            The requested configuration is outside the supported range.
        AudioHostError
            The chain is closed or an effect cannot be prepared.

        Notes
        -----
        Each effect is prepared in live mode. Native reconfiguration may reset
        processing history. The chain's next implicit sample position becomes zero.
        """
        self._ensure_open()
        if not isinstance(sample_rate, int) or not 8000 <= sample_rate <= 192000:
            raise ValueError("sample_rate must be an integer between 8000 and 192000")
        if not isinstance(block_size, int) or not 1 <= block_size <= 8192:
            raise ValueError("block_size must be an integer between 1 and 8192")
        channel_count(channels)
        with self._lock:
            for plugin in self._plugins:
                plugin.prepare(sample_rate, block_size, channels)
            self.sample_rate, self.block_size, self.channels = sample_rate, block_size, channels
            self._position = 0
        return self

    @property
    def plugins(self):
        """tuple of Plugin: Current handles in processing order.

        The tuple is a snapshot of membership, available without waiting for
        native processing or lifecycle calls. Its handles remain live and can be
        used to adjust parameters, bypass an effect, or open its editor.
        """
        return self._plugins

    def add_plugin(
        self,
        path: str | Path | PluginDescription | Plugin,
        *,
        plugin_id=None,
        mode=None,
        bridge_python=None,
    ):
        """Prepare and append an effect, returning its handle.

        Parameters
        ----------
        path : str, pathlib.Path, PluginDescription, or Plugin
            A path or description creates an owned instance. An existing Plugin
            is borrowed and reconfigured to this chain's rate, block size, and
            channel count; the caller retains responsibility for closing it.
        plugin_id : str, optional
            Native class or shell-child ID when loading from a path. Descriptions
            select their own ID; existing handles ignore this argument.

        Returns
        -------
        Plugin
            The prepared handle at the end of the chain.

        Raises
        ------
        AudioHostError
            The chain is closed, the handle is already present, or loading or
            preparation fails. Newly created handles are closed on failure.
        """
        self._ensure_open()
        borrowed = isinstance(path, Plugin)
        if borrowed:
            if mode is not None and validate_mode(mode) != path.mode:
                raise ValueError("The loaded plugin already has a different hosting mode")
            if bridge_python is not None and (
                path.bridge_python is None
                or interpreter_path(bridge_python) != interpreter_path(path.bridge_python)
            ):
                raise ValueError("The loaded plugin already has a different bridge interpreter")
            plugin = path
        else:
            plugin = Plugin(
                path,
                plugin_id=plugin_id,
                mode=self.mode if mode is None else mode,
                bridge_python=self.bridge_python if bridge_python is None else bridge_python,
            )
        try:
            with self._lock:
                self._ensure_open()
                if plugin in self._plugins:
                    raise AudioHostError("This instance is already in the chain")
                plugin.prepare(self.sample_rate, self.block_size, self.channels)
                # A prepare callback can re-enter close() on this thread.
                self._ensure_open()
                self._plugins += (plugin,)
                if not borrowed:
                    self._owned.add(plugin)
            return plugin
        except BaseException:
            if not borrowed:
                plugin.close()
            raise

    def remove_plugin(self, plugin: Plugin):
        """Remove an effect and close it if the chain owns it.

        Parameters
        ----------
        plugin : Plugin
            Handle currently present in this chain.

        Returns
        -------
        Plugin
            The removed handle. Owned handles are already closed; borrowed handles
            remain open and are the caller's responsibility.

        Raises
        ------
        AudioHostError
            The chain is closed or the handle is not a member.
        """
        self._ensure_open()
        with self._lock:
            if plugin not in self._plugins:
                raise AudioHostError("Plugin is not in this chain")
            index = self._plugins.index(plugin)
            self._plugins = self._plugins[:index] + self._plugins[index + 1 :]
            owned = plugin in self._owned
            self._owned.discard(plugin)
        if owned:
            plugin.close()
        return plugin

    def move_plugin(self, plugin: Plugin, index: int):
        """Move a member to a new position in processing order.

        Parameters
        ----------
        plugin : Plugin
            Handle currently present in this chain.
        index : int
            Insertion index after removing the handle from its old position.
            Uses Python list.insert() semantics, including negative indices.

        Raises
        ------
        AudioHostError
            The chain is closed or the handle is not a member.

        Notes
        -----
        Reordering preserves native history. Call reset() when a fresh stream is
        needed after changing the order.
        """
        self._ensure_open()
        with self._lock:
            if plugin not in self._plugins:
                raise AudioHostError("Plugin is not in this chain")
            plugins = list(self._plugins)
            plugins.remove(plugin)
            plugins.insert(index, plugin)
            self._plugins = tuple(plugins)

    @property
    def latency_samples(self):
        """int: Sum of the latest reported delays of enabled effects.

        Bypassed effects do not contribute. Timing may briefly lag native editor
        changes until each worker refreshes its cached values.
        """
        self._ensure_open()
        with self._lock:
            return sum(plugin.latency_samples for plugin in self._plugins if not plugin.bypassed)

    def reset(self):
        """Reset every effect's processing history and set transport to zero.

        Parameter settings, effect order, and bypass flags remain unchanged.
        Raises AudioHostError if the chain is closed or a native reset fails.
        """
        self._ensure_open()
        with self._lock:
            for plugin in self._plugins:
                plugin.reset()
            self._position = 0

    def process(
        self,
        audio: np.ndarray,
        *,
        reset: bool = False,
        position: int | None = None,
        tempo: float = 120.0,
    ) -> np.ndarray:
        """Process a streaming block with live effect state and native latency.

        Parameters
        ----------
        audio : numpy.ndarray
            Finite samples shaped ``(channels, frames)`` matching the configured
            channel count. One-dimensional input is treated as mono. Input is
            converted to contiguous float32 without changing the caller's array.
        reset : bool, default False
            Reset native histories and the tracked position before this block.
        position : int, optional
            Transport sample position of the first frame. By default, continue
            from the end of the previous block, starting at zero after preparation
            or reset. An explicit value also sets the position for the next call.
        tempo : float, default 120.0
            Tempo in beats per minute, supplied to backends that support it.

        Returns
        -------
        numpy.ndarray
            Float32 output shaped ``(channels, frames)``. Bypassed effects are
            skipped; native delay and history are retained across calls. Mono
            input returns a two-dimensional array.

        Raises
        ------
        ValueError
            Samples are non-finite, the shape is invalid, or channels do not match.
        AudioHostError
            The chain is closed or an effect or its worker fails.

        See Also
        --------
        render : Independent offline processing with latency compensation.
        """
        self._ensure_open()
        data = _audio_array(audio)
        if data.shape[0] != self.channels:
            raise ValueError("Audio channel count differs from prepare(channels=...)")
        with self._lock:
            if reset:
                self.reset()
            current = self._position if position is None else position
            for plugin in self._plugins:
                if not plugin.bypassed:
                    data = plugin.process(data, position=current, tempo=tempo)
            self._position = current + data.shape[1]
        return data.copy()

    def snapshot(self):
        """Return a serializable snapshot of configuration and effect settings.

        Returns
        -------
        dict
            ``version`` (currently 1), ``sample_rate``, ``block_size``, ``channels``,
            and an ordered ``plugins`` list containing Plugin.snapshot() results.
            Includes bypass flags and native state but not editor windows, stream
            history, or the current transport position.
        """
        self._ensure_open()
        with self._lock:
            return {
                "version": 1,
                "sample_rate": self.sample_rate,
                "block_size": self.block_size,
                "channels": self.channels,
                "plugins": [plugin.snapshot() for plugin in self._plugins],
            }

    def save_state(self) -> bytes:
        """Return the chain snapshot as UTF-8 JSON bytes.

        The caller chooses how and where to persist the bytes. Restore them with
        load_state(); native plugin paths must remain valid on that machine.
        """
        return json.dumps(self.snapshot(), ensure_ascii=False, allow_nan=False).encode("utf-8")

    def load_state(
        self, state: bytes | dict, *, bridge_pythons: Mapping[str, str | Path | None] | None = None
    ):
        """Replace the chain with effects restored from a saved snapshot.

        Parameters
        ----------
        state : bytes or dict
            UTF-8 JSON bytes from save_state(), or a dictionary from snapshot().
            Referenced plugins must be available at their recorded paths or IDs.
        bridge_pythons : mapping, optional
            Trusted interpreter overrides keyed by saved instance ID. Matching live
            handles otherwise retain their interpreter, then the chain default applies.

        Raises
        ------
        AudioHostError
            The chain is closed, the snapshot version/configuration is unsupported,
            or a native effect cannot be loaded, restored, or prepared.
        ValueError, KeyError, TypeError
            Serialized JSON, required fields, or encoded native state are malformed.

        Notes
        -----
        All replacement instances are loaded and prepared before membership changes.
        A failure during that stage closes the replacements and keeps the old chain.
        On success, old owned handles are closed and old borrowed handles are
        detached without being closed. New handles are owned by this chain;
        configuration, order, instance IDs, state, and bypass flags are restored,
        and the transport position resets to zero.
        """
        self._ensure_open()
        snapshot = json.loads(state) if isinstance(state, bytes) else state
        if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
            raise AudioHostError("Unsupported plugin chain state")
        rate, block = snapshot["sample_rate"], snapshot["block_size"]
        channels = snapshot["channels"]
        # Validate before loading any native modules.
        if (
            not isinstance(rate, int)
            or not 8000 <= rate <= 192000
            or not isinstance(block, int)
            or not 1 <= block <= 8192
            or isinstance(channels, bool)
            or not isinstance(channels, int)
            or not 1 <= channels <= 64
        ):
            raise AudioHostError("Invalid plugin chain audio configuration")
        with self._lock:
            interpreters = {
                p.id: p.bridge_python
                for p in self._plugins
                if getattr(p, "bridge_python", None) is not None
            }
        if bridge_pythons is not None:
            interpreters.update(bridge_pythons)
        plugins = []
        with ExitStack() as staged:
            for item in snapshot["plugins"]:
                instance_id = item["instance_id"]
                plugin = Plugin(
                    PluginDescription(**item["plugin"]),
                    mode=item.get("mode", self.mode),
                    bridge_python=interpreters.get(instance_id, self.bridge_python),
                )
                staged.callback(plugin.close)
                plugins.append(plugin)
                plugin.load_state(base64.b64decode(item["state"], validate=True))
                plugin.prepare(rate, block, channels)
                plugin.bypassed = bool(item.get("bypassed", False))
                plugin.id = instance_id
            with self._lock:
                self._ensure_open()
                previous = self._owned
                self._plugins, self._owned = tuple(plugins), set(plugins)
                self.sample_rate, self.block_size, self.channels = rate, block, channels
                self._position = 0
                staged.pop_all()
        _close_all(previous)

    def render(
        self,
        audio: np.ndarray,
        *,
        tail_seconds: float | None = 0.0,
        progress: Callable[[float], None] | None = None,
        cancel: threading.Event | None = None,
        tempo: float = 120.0,
    ) -> np.ndarray:
        """Render a settings snapshot through independent offline instances.

        Parameters
        ----------
        audio : numpy.ndarray
            Finite samples shaped ``(channels, frames)`` matching this chain.
            One-dimensional input is accepted for mono. Converted to float32.
        tail_seconds : float or None, default 0.0
            Explicit tail duration from 0 through 30 seconds. Appends exactly
            ``round(tail_seconds * sample_rate)`` frames. None uses the sum of
            reported tails, capped at 30 seconds, and trims trailing samples at or
            below magnitude 1e-6 without shortening the original input duration.
        progress : callable, optional
            Receives a fraction in [0, 1] synchronously in the calling thread:
            0 before snapshot/setup, then updates after processing blocks, reaching
            1 when all audio is processed. This is processing progress, not a time
            estimate. Callback exceptions propagate after temporary workers close.
        cancel : threading.Event, optional
            Checked before setup, between effect creation, and between blocks.
            Setting it raises AudioHostError with the message "Render cancelled";
            cancellation does not interrupt a native request already in progress.
        tempo : float, default 120.0
            Transport tempo in beats per minute where supported by the backend.

        Returns
        -------
        numpy.ndarray
            Float32 audio shaped ``(channels, output_frames)`` with leading plugin
            latency removed. The default returns exactly the input frame count.
            Explicit tails have the exact requested length; automatic tails can
            be shorter after silence trimming.

        Raises
        ------
        ValueError
            Input samples, channel count, or tail duration are invalid.
        AudioHostError
            The chain is closed, another render is running, cancellation is
            requested, a worker fails, combined latency exceeds 30 seconds, latency
            changes during processing, or a plugin produces non-finite samples.

        Notes
        -----
        Enabled effects are snapshotted once. Later editor/parameter changes do not
        affect this render. Live workers and editors can continue running; their
        processing histories and the chain's transport position are not advanced.
        Only one render may run per chain. This method blocks its calling thread;
        GUI applications should run it in a background thread and marshal progress
        to their UI. Temporary workers close on success, cancellation, or failure.
        """
        self._ensure_open()
        source = _audio_array(audio)
        if source.shape[0] != self.channels:
            raise ValueError("Audio channel count differs from prepare(channels=...)")
        if tail_seconds is not None and (
            not math.isfinite(tail_seconds) or not 0 <= tail_seconds <= 30
        ):
            raise ValueError("tail_seconds must be between 0 and 30, or None")
        if not self._render_lock.acquire(blocking=False):
            raise AudioHostError("A render is already running")
        clones = []
        with ExitStack() as cleanup:
            cleanup.callback(self._render_lock.release)
            if cancel is not None and cancel.is_set():
                raise AudioHostError("Render cancelled")
            if progress:
                progress(0.0)
            with self._lock:
                rate, block, channels = self.sample_rate, self.block_size, self.channels
                snapshots = [
                    (plugin.snapshot(), getattr(plugin, "bridge_python", self.bridge_python))
                    for plugin in self._plugins
                    if not plugin.bypassed
                ]
            for item, bridge_python in snapshots:
                if cancel is not None and cancel.is_set():
                    raise AudioHostError("Render cancelled")
                clone = Plugin(
                    PluginDescription(**item["plugin"]),
                    mode=item.get("mode", self.mode),
                    bridge_python=bridge_python,
                )
                cleanup.callback(clone.close)
                clones.append(clone)
                clone.load_state(base64.b64decode(item["state"]))
                clone.prepare(rate, block, channels, offline=True)
            latencies = [plugin.latency_samples for plugin in clones]
            latency = sum(latencies)
            if latency > rate * 30:
                raise AudioHostError("Combined plugin latency exceeds 30 seconds")
            tail = (
                round(tail_seconds * rate)
                if tail_seconds is not None
                else min(sum(plugin.tail_samples for plugin in clones), rate * 30)
            )
            desired = source.shape[1] + tail

            def process_block(position, count):
                data = np.zeros((channels, count), np.float32)
                available = max(0, min(count, source.shape[1] - position))
                if available:
                    data[:, :available] = source[:, position : position + available]
                for plugin, expected_latency in zip(clones, latencies, strict=True):
                    data = plugin.process(data, position=position, tempo=tempo)
                    if plugin.latency_samples != expected_latency:
                        raise AudioHostError(
                            "Plugin latency changed during render; retry with stable settings"
                        )
                return data

            return render_blocks(
                channels=channels,
                block_size=block,
                output_frames=desired,
                latency=latency,
                process_block=process_block,
                progress=progress,
                cancel=cancel,
                trim_tail_at=source.shape[1] if tail_seconds is None else None,
            )

    def close(self):
        """Close all owned effects and detach all borrowed effects.

        Safe to call repeatedly. Borrowed handles remain usable and must be closed
        by their owner. Operations requiring an open chain raise AudioHostError
        after closure.
        """
        with self._lock:
            if not self._closed:
                owned = self._owned
                self._plugins, self._owned = (), set()
                self._closed = True
            else:
                owned = set()
        _close_all(owned)

    def __enter__(self):
        """Return this open chain for use in a with statement.

        Raises AudioHostError if the chain has already been closed.
        """
        self._ensure_open()
        return self

    def __exit__(self, *_):
        """Close the chain on context exit without suppressing exceptions."""
        self.close()


AudioHost = PluginChain
Host = PluginChain
