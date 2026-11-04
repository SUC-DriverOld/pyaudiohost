"""Instrument snapshots, note boundaries, release tails, latency and progress."""

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from pyaudiohost import AudioHostError, MidiNote, Plugin, PluginChain, PluginDescription


class Synth(Plugin):
    """A stateful note generator with a real sample delay and finite release."""

    def __init__(self, delay=0, release=0):
        self.description = PluginDescription("synth", "Synth", "synth", "test", is_instrument=True)
        self._setup = (8000, 17, 2, False)
        self._worker = SimpleNamespace(closed=False)
        self._render_lock = threading.Lock()
        self.bypassed = False
        self.delay, self.release = delay, release
        self.gain = 1.0
        self.voices, self.releases = {}, []
        self.pending = np.zeros((2, delay), np.float32)
        self.clones, self.calls = [], []
        self.failure = None
        self.echo = False
        self.echo_at = None

    def clone(self, *, sample_rate=None, block_size=None, channels=None, offline=True):
        clone = Synth(self.delay, self.release)
        clone._setup = (sample_rate or 8000, block_size or 17, channels or 2, offline)
        clone.pending = np.zeros((clone._setup[2], self.delay), np.float32)
        clone.gain, clone.failure, clone.echo = self.gain, self.failure, self.echo
        self.clones.append(clone)
        return clone

    @property
    def latency_samples(self):
        return self.delay + int(self.failure == "latency" and bool(self.calls))

    @property
    def tail_samples(self):
        return 0  # Unreported release envelopes still need to be retained.

    def process(self, audio, *, position=0, midi=(), **kwargs):
        if self.failure == "process":
            raise AudioHostError("Synth processing failed")
        self.calls.append((position, audio.shape[1], tuple(midi)))
        raw = np.zeros_like(audio)
        for frame in range(audio.shape[1]):
            for note in midi:
                if note.sample_offset != frame:
                    continue
                key = note.note, note.channel
                if note.velocity:
                    self.voices.setdefault(key, []).append(note.velocity)
                elif self.voices.get(key):
                    velocity = self.voices[key].pop()
                    if self.release:
                        self.releases.append([velocity, self.release])
                    if self.echo:
                        self.echo_at = position + frame + 80
            value = sum(sum(voices) for voices in self.voices.values())
            value += sum(velocity for velocity, remaining in self.releases)
            if position + frame == self.echo_at:
                value += 0.25
            raw[:, frame] = value * self.gain
            self.releases = [
                [velocity, remaining - 1] for velocity, remaining in self.releases if remaining > 1
            ]
        combined = np.concatenate((self.pending, raw), axis=1)
        output, self.pending = (
            combined[:, : audio.shape[1]].copy(),
            combined[:, audio.shape[1] :].copy(),
        )
        if self.failure == "nan":
            output[:] = np.nan
        return output

    def audio_buses(self):
        return {"inputs": [], "outputs": [{"index": 0, "channels": self._setup[2], "active": True}]}

    def process_buses(self, audio=None, *, frames, **kwargs):
        return {0: self.process(np.zeros((self._setup[2], frames), np.float32), **kwargs)}

    def close(self):
        self._worker.closed = True
        if self.failure == "close":
            raise AudioHostError("Synth close failed")


class MultibusSynth(Synth):
    """A delayed synth with a late echo on its final output only."""

    def clone(self, **kwargs):
        clone = super().clone(**kwargs)
        process = clone.process_buses
        widths = {0: 6, 1: 2, 2: 4}
        clone.audio_buses = lambda: {
            "inputs": [],
            "outputs": [
                {"index": index, "channels": width, "active": True}
                for index, width in widths.items()
            ],
        }

        def outputs(audio=None, *, frames, position=0, **options):
            mono = process(audio, frames=frames, position=position, **options)[0][:1]
            result = {
                index: np.repeat(mono * (index + 1), width, axis=0)
                for index, width in widths.items()
            }
            times = position + np.arange(frames) - clone.delay
            result[2][:, times == 120] += 0.25
            return result

        clone.process_buses = outputs
        return clone


def note_on(note=60, velocity=0.75, offset=0, channel=0):
    return MidiNote(note, velocity, channel, offset)


def test_multibus_render_compensates_latency_and_keeps_late_auxiliary_tail_aligned():
    synth = MultibusSynth(delay=37)
    notes = [note_on(velocity=0.5, offset=10), note_on(velocity=0, offset=50)]
    progress = []
    options = {"midi": notes, "max_tail_seconds": 0.01}
    outputs = synth.render_buses(80 / 8000, progress=progress.append, **options)
    for index, width in ((0, 6), (1, 2), (2, 4)):
        expected = np.zeros((width, 121), np.float32)
        expected[:, 10:50] = 0.5 * (index + 1)
        if index == 2:
            expected[:, 120] = 0.25
        np.testing.assert_array_equal(outputs[index], expected)
    assert progress.count(0) == progress.count(1) == 1
    assert progress == sorted(progress)
    clone = synth.clones[0]
    delivered = [
        (position + note.sample_offset, note.velocity)
        for position, frames, events in clone.calls
        for note in events
    ]
    assert delivered == [(10, 0.5), (50, 0)]
    assert clone.closed and not synth.calls
    selected = synth.render(80 / 8000, output_bus=2, **options)
    np.testing.assert_array_equal(selected, outputs[2])


def test_rendering_a_disabled_output_closes_the_clone_and_allows_retry():
    synth = MultibusSynth()
    with pytest.raises(AudioHostError, match="not enabled"):
        synth.render(0.01, output_bus=3, tail_seconds=0)
    assert synth.clones[-1].closed
    assert synth.render(0.01, output_bus=2, tail_seconds=0).shape == (4, 80)


@pytest.mark.parametrize("delay", [0, 1, 37, 257])
def test_render_offsets_latency_and_progress_match_effect_contract(delay):
    synth = Synth(delay)
    progress, threads = [], []

    def update(value):
        progress.append(value)
        threads.append(threading.get_ident())

    output = synth.render(
        100 / 8000,
        midi=[note_on(offset=10), note_on(velocity=0, offset=70)],
        tail_seconds=0,
        progress=update,
    )
    expected = np.zeros((2, 100), np.float32)
    expected[:, 10:70] = 0.75
    np.testing.assert_array_equal(output, expected)
    assert progress[0] == 0 and progress[-1] == 1
    assert progress == sorted(progress) and all(0 <= value <= 1 for value in progress)
    assert set(threads) == {threading.get_ident()}
    assert synth.clones[0].closed and synth.clones[0]._setup == (8000, 17, 2, True)
    assert not synth.closed and not synth.calls


def test_snapshot_uses_current_settings_without_advancing_live_notes_or_history():
    synth = Synth(37)
    synth.gain = 0.5
    synth.voices[(42, 0)] = [0.8]
    synth.pending[:] = 0.25
    previous = synth.pending.copy()

    def progress(value):
        if value > 0:
            synth.gain = 0.1

    result = synth.render(0.01, midi=[note_on(60, 1)], tail_seconds=0, progress=progress)
    np.testing.assert_array_equal(result, 0.5)
    np.testing.assert_array_equal(synth.pending, previous)
    assert synth.voices == {(42, 0): [0.8]} and not synth.calls


def test_auto_tail_keeps_unreported_release_and_releases_each_held_channel():
    synth = Synth(37, release=10)
    result = synth.render(
        100 / 8000,
        midi=[note_on(60, 0.25), note_on(64, 0.5, channel=2), note_on(60, 0, offset=10)],
        max_tail_seconds=0.02,
    )
    assert result.shape == (2, 110)
    np.testing.assert_array_equal(result[:, 100:], 0.5)
    clone = synth.clones[0]
    terminal = [
        (position + event.sample_offset, event.note, event.channel, event.velocity)
        for position, frames, events in clone.calls
        for event in events
        if position + event.sample_offset >= 100
    ]
    assert terminal == [(100, 64, 2, 0)]
    assert not any(clone.voices.values())


def test_fixed_tail_length_and_tail_cap_are_exact():
    synth = Synth(release=500)
    fixed = synth.render(0.01, midi=[note_on()], tail_seconds=0.005)
    assert fixed.shape == (2, 120)
    np.testing.assert_array_equal(fixed, 0.75)
    capped = synth.render(0.01, midi=[note_on()], max_tail_seconds=0.02)
    assert capped.shape == (2, 240)


def test_auto_tail_keeps_a_late_echo_after_a_silent_gap():
    synth = Synth()
    synth.echo = True
    output = synth.render(100 / 8000, midi=[note_on()], max_tail_seconds=0.02)
    assert output.shape == (2, 181)
    np.testing.assert_array_equal(output[:, 100:180], 0)
    np.testing.assert_array_equal(output[:, 180], 0.25)


def test_final_note_off_is_sent_even_without_tail_or_latency():
    synth = Synth()
    output = synth.render(0.01, midi=[note_on()], tail_seconds=0)
    assert output.shape == (2, 80)
    clone = synth.clones[0]
    assert clone.calls[-1][:2] == (68, 13)
    assert not any(clone.voices.values())


def test_explicit_off_at_duration_and_equal_time_order_are_supported():
    synth = Synth()
    output = synth.render(0.01, midi=[note_on(), note_on(velocity=0, offset=80)], tail_seconds=0)
    np.testing.assert_array_equal(output, 0.75)
    for notes, expected in [
        ([note_on(), note_on(velocity=0)], 0),
        ([note_on(velocity=0), note_on()], 0.75),
    ]:
        np.testing.assert_array_equal(synth.render(0.01, midi=notes, tail_seconds=0), expected)


def test_repeated_same_pitch_voices_are_all_released():
    synth = Synth()
    synth.render(0.01, midi=[note_on(), note_on(), note_on(velocity=0, offset=20)], tail_seconds=0)
    assert not any(synth.clones[0].voices.values())


def test_empty_render_reports_start_and_completion():
    synth = Synth()
    progress = []
    result = synth.render(0, tail_seconds=0, progress=progress.append)
    assert result.shape == (2, 0) and progress == [0, 1]
    assert synth.clones[0].closed


def test_rate_block_size_and_channel_overrides_do_not_reconfigure_live_instance():
    synth = Synth()
    result = synth.render(
        0.01, sample_rate=16000, block_size=31, channels=1, midi=[note_on()], tail_seconds=0
    )
    assert result.shape == (1, 160)
    assert synth.clones[0]._setup == (16000, 31, 1, True)
    assert synth._setup == (8000, 17, 2, False)


def test_render_can_schedule_more_than_one_native_blocks_event_limit():
    synth = Synth()
    notes = [note_on(velocity=0.5 if i % 2 == 0 else 0, offset=i) for i in range(4100)]
    result = synth.render(4100 / 8000, midi=notes, tail_seconds=0)
    np.testing.assert_array_equal(result[:, ::2], 0.5)
    np.testing.assert_array_equal(result[:, 1::2], 0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"duration_seconds": -1},
        {"duration_seconds": float("nan")},
        {"duration_seconds": float("inf")},
        {"sample_rate": 0},
        {"sample_rate": 48000.5},
        {"block_size": 0},
        {"block_size": 8193},
        {"channels": 65},
        {"output_bus": -1},
        {"output_bus": True},
        {"output_bus": 32},
        {"output_buses": {}},
        {"tail_seconds": -0.1},
        {"tail_seconds": 31},
        {"tail_seconds": float("nan")},
        {"max_tail_seconds": -1},
        {"max_tail_seconds": 31},
        {"tempo": 0},
        {"tempo": float("inf")},
        {"midi": [MidiNote(60, sample_offset=81)]},
        {"midi": [MidiNote(60, sample_offset=80)]},
    ],
)
def test_invalid_render_arguments_fail_before_cloning(kwargs):
    synth = Synth()
    with pytest.raises(ValueError):
        synth.render(**{"duration_seconds": 0.01, **kwargs})
    assert not synth.clones


def test_effect_bypassed_and_closed_handles_fail_clearly():
    synth = Synth()
    synth.description = PluginDescription("effect", "Effect", "effect", "test")
    with pytest.raises(AudioHostError, match="instrument"):
        synth.render(0.01)
    synth.description = PluginDescription("synth", "Synth", "synth", "test", is_instrument=True)
    synth.bypassed = True
    with pytest.raises(AudioHostError, match="bypass"):
        synth.render(0.01)
    synth.bypassed = False
    synth.close()
    with pytest.raises(AudioHostError, match="closed"):
        synth.render(0.01)


def test_cancel_before_and_during_render_releases_clone_and_allows_retry():
    synth = Synth()
    cancel, progress = threading.Event(), []
    cancel.set()
    with pytest.raises(AudioHostError, match="cancelled"):
        synth.render(0.01, cancel=cancel, progress=progress.append)
    assert not synth.clones and not progress
    cancel.clear()

    def update(value):
        if value > 0:
            cancel.set()

    with pytest.raises(AudioHostError, match="cancelled"):
        synth.render(0.01, tail_seconds=0, cancel=cancel, progress=update)
    assert synth.clones[-1].closed
    cancel.clear()
    assert synth.render(0.01, tail_seconds=0, cancel=cancel).shape == (2, 80)


@pytest.mark.parametrize("failure", ["process", "nan", "latency", "close"])
def test_native_failures_close_clone_and_release_render_lock(failure):
    synth = Synth()
    synth.failure = failure
    with pytest.raises(AudioHostError):
        synth.render(0.01, midi=[note_on()], tail_seconds=0)
    assert synth.clones[-1].closed
    synth.failure = None
    synth.render(0.01, tail_seconds=0)


@pytest.mark.parametrize("when", ["start", "block", "end"])
def test_callback_exception_propagates_and_cleans_up(when):
    synth = Synth()

    def update(value):
        if (
            when == "start"
            and value == 0
            or when == "block"
            and 0 < value < 1
            or when == "end"
            and value == 1
        ):
            raise RuntimeError("UI callback failed")

    with pytest.raises(RuntimeError, match="UI callback failed"):
        synth.render(0.01, tail_seconds=0, progress=update)
    assert all(clone.closed for clone in synth.clones)
    synth.render(0.01, tail_seconds=0)


def test_a_second_render_on_the_same_handle_is_rejected():
    synth = Synth()

    def update(value):
        if value == 0:
            with pytest.raises(AudioHostError, match="render"):
                synth.render(0.01, tail_seconds=0)

    synth.render(0.01, tail_seconds=0, progress=update)
    assert len(synth.clones) == 1


def test_progress_fractions_match_effect_render_for_the_same_frame_count():
    synth = Synth()
    instrument_progress, effect_progress = [], []
    synth.render(0.01, tail_seconds=0.005, progress=instrument_progress.append)
    with PluginChain(sample_rate=8000, block_size=17) as effects:
        effects.render(
            np.zeros((2, 80), np.float32), tail_seconds=0.005, progress=effect_progress.append
        )
    assert instrument_progress == effect_progress


def test_cancellation_from_initial_progress_does_not_start_a_clone():
    synth = Synth()
    cancel = threading.Event()
    with pytest.raises(AudioHostError, match="cancelled"):
        synth.render(0.01, cancel=cancel, progress=lambda value: cancel.set())
    assert not synth.clones
    cancel.clear()
    synth.render(0.01, tail_seconds=0)


def test_invalid_note_types_and_non_callable_progress_fail_before_cloning():
    synth = Synth()
    with pytest.raises(TypeError, match="MidiNote"):
        synth.render(0.01, midi=[object()])
    with pytest.raises(TypeError, match="callable"):
        synth.render(0.01, progress=42)
    assert not synth.clones
