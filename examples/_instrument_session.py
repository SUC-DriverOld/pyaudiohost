"""Example-only live output for one instrument; Tk only enqueues MIDI notes."""

from __future__ import annotations

import threading
from collections import deque

import numpy as np

from pyaudiohost import AudioHostError, MidiNote, load_plugin


class InstrumentSession:
    def __init__(self, sample_rate=48000, block_size=256):
        self.sample_rate, self.block_size = sample_rate, block_size
        self.plugin = None
        self.gain = 0.2
        self.peak = 0.0
        self.error = None
        self.frames_written = 0
        self.underruns = 0
        self._thread = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._notes_lock = threading.Lock()
        self._controls = threading.RLock()
        self._pending = deque()
        self._held = set()

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def load(self, target):
        with self._controls:
            plugin = load_plugin(target)
            try:
                if not plugin.description.is_instrument:
                    raise AudioHostError("Select an instrument plugin rather than an audio effect")
                plugin.prepare(self.sample_rate, self.block_size, 2)
                self.unload()
                with self._notes_lock:
                    self.plugin = plugin
                    self._pending.clear()
                    self._held.clear()
                self.error, self.peak, self.frames_written, self.underruns = None, 0.0, 0, 0
                self._stop.clear()
                self._ready.clear()
                self._thread = threading.Thread(
                    target=self._play, name="instrument-audio", daemon=True
                )
                self._thread.start()
                if not self._ready.wait(10):
                    raise AudioHostError("Audio output did not start within ten seconds")
                if self.error:
                    raise AudioHostError(self.error)
                return plugin
            except BaseException:
                if self.plugin is plugin:
                    self.unload()
                else:
                    plugin.close()
                raise

    def note_on(self, note, velocity=0.8, channel=0):
        event = MidiNote(note, velocity, channel)
        with self._notes_lock:
            if self.plugin is None or self._stop.is_set():
                return False
            key = note, channel
            if key in self._held:
                self._pending.append(MidiNote(note, 0, channel))
            self._pending.append(event)
            self._held.add(key)
            return True

    def note_off(self, note, channel=0):
        event = MidiNote(note, 0, channel)
        with self._notes_lock:
            if (note, channel) in self._held:
                self._pending.append(event)
                self._held.discard((note, channel))

    def release_all(self):
        with self._notes_lock:
            for note, channel in sorted(self._held):
                self._pending.append(MidiNote(note, 0, channel))
            self._held.clear()

    def _play(self):
        try:
            import sounddevice as sd

            silence = np.zeros((2, self.block_size), np.float32)
            position = 0
            with sd.OutputStream(
                samplerate=self.sample_rate,
                channels=2,
                dtype="float32",
                blocksize=self.block_size,
                latency="low",
            ) as stream:
                self._ready.set()
                while not self._stop.is_set():
                    with self._notes_lock:
                        notes = tuple(self._pending)
                        self._pending.clear()
                    output = self.plugin.process(silence, position=position, midi=notes)
                    if not np.isfinite(output).all():
                        raise AudioHostError("The instrument produced non-finite samples")
                    output = np.clip(output * self.gain, -0.95, 0.95)
                    self.peak = float(np.max(np.abs(output)))
                    self.underruns += int(stream.write(np.ascontiguousarray(output.T)))
                    position += self.block_size
                    self.frames_written = position
        except Exception as error:  # noqa: BLE001 -- report audio failures through the UI poll.
            self.error = str(error)
        finally:
            self._stop.set()
            self._ready.set()

    def open_editor(self):
        with self._controls:
            if self.plugin:
                self.plugin.open_editor()

    def close_editor(self):
        with self._controls:
            if self.plugin:
                self.plugin.close_editor()

    def unload(self):
        with self._controls:
            self._stop.set()
            if self._thread:
                # A native process call has a 30-second worker timeout. Keep this
                # bounded wait off Tk, allowing it to finish or time out first.
                self._thread.join(35)
                if self._thread.is_alive():
                    raise AudioHostError("Instrument audio thread did not stop")
            self._thread = None
            with self._notes_lock:
                plugin, self.plugin = self.plugin, None
                self._pending.clear()
                self._held.clear()
            self.peak = 0.0
            if plugin:
                plugin.close()

    def close(self):
        self.unload()
