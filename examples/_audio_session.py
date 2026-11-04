"""Demo-only file playback and WAV export using the array-only pyaudiohost API."""

from __future__ import annotations

import math
import threading
from pathlib import Path

import numpy as np
import soundfile as sf
from _audio_io import read_audio

from pyaudiohost import AudioHostError, PluginChain


class PlaybackSession:
    def __init__(self):
        self.chain = PluginChain()
        self.audio = None
        self.source = None
        self.position_frames = 0
        self.loop = False
        self.gain = 1.0
        self.error = None
        self.underruns = 0
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.RLock()

    @property
    def sample_rate(self):
        return self.chain.sample_rate

    @property
    def duration(self):
        return self.audio.shape[1] / self.sample_rate if self.audio is not None else 0

    @property
    def position(self):
        return self.position_frames / self.sample_rate

    @property
    def playing(self):
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def load_file(self, path):
        audio, rate, path = read_audio(path)
        self.pause()
        with self._lock:
            self.chain.prepare(rate, 1024, 2)
            self.audio, self.source, self.position_frames, self.error = audio, path, 0, None
        return path

    def add_plugin(self, path):
        with self._lock:
            return self.chain.add_plugin(path)

    def remove_plugin(self, plugin):
        with self._lock:
            self.chain.remove_plugin(plugin)

    def move_plugin(self, plugin, offset):
        with self._lock:
            plugins = self.chain.plugins
            index = plugins.index(plugin)
            target = max(0, min(len(plugins) - 1, index + offset))
            self.chain.move_plugin(plugin, target)
            return plugin

    def play(self):
        if self.audio is None:
            raise AudioHostError("Load an audio file first")
        if self.playing:
            return
        self.pause()
        if self.position_frames >= self.audio.shape[1]:
            self.position_frames = 0
        self.error = None
        self._stop.clear()
        self._thread = threading.Thread(target=self._play, name="demo-playback", daemon=True)
        self._thread.start()

    def _play(self):
        import sounddevice as sd

        try:
            with self._lock:
                self.chain.reset()
                latency = warmup = self.chain.latency_samples
                signature = tuple((item.id, item.bypassed) for item in self.chain.plugins)
            position, audible = self.position_frames, self.position_frames
            with sd.OutputStream(
                samplerate=self.sample_rate,
                channels=2,
                dtype="float32",
                blocksize=1024,
                latency="high",
            ) as stream:
                while not self._stop.is_set():
                    end = self.audio.shape[1]
                    with self._lock:
                        current = tuple((item.id, item.bypassed) for item in self.chain.plugins)
                        current_latency = self.chain.latency_samples
                        if current != signature or current_latency != latency:
                            self.chain.reset()
                            latency = warmup = self.chain.latency_samples
                            position = audible
                            signature = current
                        if audible >= end:
                            if not self.loop:
                                break
                            position = audible = 0
                            self.chain.reset()
                            latency = warmup = self.chain.latency_samples
                        count = min(1024, end + latency - position)
                        if count <= 0:
                            break
                        data = np.zeros((2, count), np.float32)
                        available = max(0, min(count, end - position))
                        if available:
                            data[:, :available] = self.audio[:, position : position + available]
                        data = self.chain.process(data, position=position)
                    position += count
                    skip = min(warmup, count)
                    warmup -= skip
                    data = data[:, skip:][:, : end - audible]
                    if data.shape[1]:
                        if not math.isfinite(self.gain) or not 0 <= self.gain <= 4:
                            raise ValueError("Invalid playback gain")
                        self.underruns += int(
                            stream.write(np.ascontiguousarray((data * self.gain).T))
                        )
                        audible += data.shape[1]
                        self.position_frames = min(end, audible)
        except Exception as error:  # noqa: BLE001 -- report errors from the audio thread to the UI.
            self.error = str(error)
        finally:
            self._stop.set()

    def pause(self):
        self._stop.set()
        if self._thread:
            self._thread.join(5)
            if self._thread.is_alive():
                raise AudioHostError("Audio device did not stop within five seconds")
        self._thread = None

    def stop(self):
        self.pause()
        self.position_frames = 0

    def seek(self, seconds):
        resume = self.playing
        self.pause()
        self.position_frames = round(max(0, min(self.duration, seconds)) * self.sample_rate)
        if resume:
            self.play()

    def render(self, path, *, tail_seconds=None, progress=None, cancel=None):
        if self.audio is None:
            raise AudioHostError("Load an audio file first")
        path = Path(path).expanduser().resolve()
        if path == self.source:
            raise ValueError("Choose an output different from the source file")
        with self._lock:
            audio, rate, gain = self.audio, self.sample_rate, self.gain
        processed = self.chain.render(
            audio, tail_seconds=tail_seconds, progress=progress, cancel=cancel
        )
        sf.write(path, (processed * gain).T, rate, subtype="FLOAT")
        return path

    def close(self):
        self.pause()
        self.chain.close()
