"""Array contracts, real delays, offline isolation and instance ownership."""

import base64
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import ClassVar

import numpy as np
import pytest

from pyaudiohost import AudioHostError, PluginDescription, host


class DelayEffect:
    instances: ClassVar[list] = []

    def __init__(self, path, **kwargs):
        self.description = (
            path
            if isinstance(path, PluginDescription)
            else PluginDescription(str(path), str(path), str(path), "test")
        )
        self.id = uuid.uuid4().hex
        self.delay = int(self.description.path) if self.description.path.isdigit() else 0
        self.gain = 1.0
        self.tail_samples = 0
        self.bypassed = False
        self.closed = False
        self.calls = []
        self.fail = False
        self.latency_change = False
        self.instances.append(self)

    @property
    def latency_samples(self):
        return self.delay

    def prepare(self, sample_rate, block_size, channels, **kwargs):
        self.channels = channels
        self.reset()
        return self

    def reset(self):
        self.pending = np.zeros((self.channels, self.delay), np.float32)

    def process(self, audio, **kwargs):
        if self.fail:
            raise AudioHostError("deliberate failure")
        self.calls.append(kwargs.get("position"))
        combined = np.concatenate((self.pending, audio * self.gain), axis=1)
        count = audio.shape[1]
        result, self.pending = combined[:, :count].copy(), combined[:, count:].copy()
        if self.latency_change:
            self.delay += 1
        return result

    def save_state(self):
        return json.dumps(
            {
                "delay": self.delay,
                "gain": self.gain,
                "tail_samples": self.tail_samples,
                "fail": self.fail,
                "latency_change": self.latency_change,
            }
        ).encode()

    def load_state(self, data):
        for key, value in json.loads(data).items():
            setattr(self, key, value)

    def snapshot(self):
        return {
            "instance_id": self.id,
            "plugin": self.description.to_dict(),
            "bypassed": self.bypassed,
            "state": base64.b64encode(self.save_state()).decode(),
        }

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def fake_effects(monkeypatch):
    DelayEffect.instances.clear()
    monkeypatch.setattr(host, "Plugin", DelayEffect)


def signal(frames=131):
    data = np.random.default_rng(26).uniform(-0.2, 0.2, (2, frames)).astype(np.float32)
    data[:, 0] = (0.1, -0.2)
    data[:, -1] = (-0.3, 0.4)
    return data


@pytest.mark.parametrize("delays", [[], [0], [1], [31], [100], [7, 63]])
def test_render_compensates_delay_and_retains_both_edges(delays):
    audio = signal()
    with host.PluginChain([str(d) for d in delays], block_size=17) as chain:
        progress = []
        result = chain.render(audio, progress=progress.append)
        np.testing.assert_array_equal(result, audio)
        assert progress[0] == 0 and progress[-1] == 1
        assert progress == sorted(progress)
        assert all(item.closed for item in DelayEffect.instances[len(delays) :])


def test_streaming_continues_across_short_blocks():
    audio = signal()
    with host.PluginChain(["29", "8"], block_size=17) as chain:
        blocks = [
            chain.process(audio[:, start : start + 17]) for start in range(0, audio.shape[1], 17)
        ]
        result = np.concatenate(blocks, axis=1)
        expected = np.concatenate((np.zeros((2, 37), np.float32), audio), axis=1)[
            :, : audio.shape[1]
        ]
        np.testing.assert_array_equal(result, expected)
        assert chain.plugins[0].calls == list(range(0, audio.shape[1], 17))


def test_render_uses_current_settings_without_advancing_live_instance():
    with host.PluginChain(["19"], block_size=17) as chain:
        live = chain.plugins[0]
        live.gain = 0.25
        chain.process(signal(13))
        pending = live.pending.copy()
        calls = list(live.calls)
        np.testing.assert_array_equal(chain.render(signal()), signal() * 0.25)
        np.testing.assert_array_equal(live.pending, pending)
        assert live.calls == calls


def test_explicit_tail_and_auto_tail_keep_input_length():
    audio = signal()
    with host.PluginChain(["31"], sample_rate=8000, block_size=17) as chain:
        chain.plugins[0].tail_samples = 43
        rendered = chain.render(audio, tail_seconds=0.01)
        assert rendered.shape == (2, audio.shape[1] + 80)
        np.testing.assert_array_equal(rendered[:, : audio.shape[1]], audio)
        np.testing.assert_array_equal(rendered[:, audio.shape[1] :], 0)
        np.testing.assert_array_equal(chain.render(audio, tail_seconds=None), audio)


def test_cancel_releases_clones_and_allows_later_render():
    cancel = threading.Event()
    with host.PluginChain(["50"], block_size=17) as chain:
        with pytest.raises(AudioHostError, match="cancelled"):
            chain.render(
                signal(), cancel=cancel, progress=lambda value: cancel.set() if value > 0 else None
            )
        assert all(p.closed for p in DelayEffect.instances[1:])
        cancel.clear()
        np.testing.assert_array_equal(chain.render(signal()), signal())


def test_render_error_cleans_clones_and_latency_change_is_reported():
    with host.PluginChain(["5"], block_size=17) as chain:
        chain.plugins[0].fail = True
        with pytest.raises(AudioHostError, match="deliberate"):
            chain.render(signal())
        assert DelayEffect.instances[-1].closed
        chain.plugins[0].fail = False
        chain.plugins[0].latency_change = True
        with pytest.raises(AudioHostError, match="latency changed"):
            chain.render(signal())
        assert DelayEffect.instances[-1].closed
        chain.plugins[0].latency_change = False
        np.testing.assert_array_equal(chain.render(signal()), signal())


def test_state_round_trip_replaces_owned_but_preserves_borrowed():
    borrowed = DelayEffect("3")
    with host.PluginChain([borrowed, "7"], block_size=17) as chain:
        old_owned = chain.plugins[1]
        old_owned.gain = 0.5
        old_owned.bypassed = True
        state = chain.save_state()
        chain.load_state(state)
        assert old_owned.closed and not borrowed.closed
        assert chain.plugins[0].id == borrowed.id
        assert chain.plugins[1].gain == 0.5 and chain.plugins[1].bypassed
        restored = chain.plugins
    assert all(p.closed for p in restored)
    assert not borrowed.closed


def test_bad_restore_leaves_existing_chain_usable():
    with host.PluginChain(["11"]) as chain:
        previous = chain.plugins
        broken = chain.snapshot()
        broken["plugins"][0]["state"] = "invalid base64!"
        with pytest.raises(ValueError):
            chain.load_state(broken)
        assert chain.plugins == previous and not previous[0].closed
        assert DelayEffect.instances[-1].closed
        np.testing.assert_array_equal(chain.render(signal()), signal())


def test_bypass_removal_and_duplicate_ownership():
    borrowed = DelayEffect("7")
    with host.PluginChain([borrowed, "13"], block_size=17) as chain:
        with pytest.raises(AudioHostError, match="already"):
            chain.add_plugin(borrowed)
        chain.plugins[1].bypassed = True
        assert chain.latency_samples == 7
        chain.remove_plugin(borrowed)
        assert not borrowed.closed
        owned = chain.plugins[0]
        chain.remove_plugin(owned)
        assert owned.closed
        np.testing.assert_array_equal(chain.render(signal()), signal())


@pytest.mark.parametrize("operation", ["prepare", "process"])
def test_membership_snapshot_does_not_wait_for_native_calls(operation, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    with host.PluginChain(["0"]) as chain, ThreadPoolExecutor(max_workers=2) as executor:
        original = getattr(DelayEffect, operation)

        def slow_native_call(self, *args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("Test did not release native call")
            return original(self, *args, **kwargs)

        monkeypatch.setattr(DelayEffect, operation, slow_native_call)
        before = chain.plugins
        if operation == "prepare":
            pending = executor.submit(chain.add_plugin, "1")
        else:
            pending = executor.submit(chain.process, signal())
        try:
            assert entered.wait(1)
            # This is the read made by Tk selection and list refresh callbacks.
            snapshot = executor.submit(lambda: chain.plugins).result(timeout=0.3)
            assert snapshot == before
        finally:
            release.set()
            pending.result(timeout=1)
        assert before == (chain.plugins[0],)
        if operation == "prepare":
            assert len(chain.plugins) == 2


def test_membership_snapshots_preserve_order_after_move_remove_restore_and_close():
    chain = host.PluginChain(["1", "2", "3"])
    initial = chain.plugins
    first, second, third = initial
    chain.move_plugin(first, -1)
    assert chain.plugins == (second, first, third)
    chain.move_plugin(third, 0)
    assert chain.plugins == (third, second, first)
    chain.remove_plugin(second)
    assert chain.plugins == (third, first)
    state = chain.save_state()
    chain.load_state(state)
    assert isinstance(chain.plugins, tuple)
    assert [p.description.path for p in chain.plugins] == ["3", "1"]
    chain.close()
    assert chain.plugins == ()
    assert initial == (first, second, third)


def test_empty_mono_and_invalid_audio():
    with host.PluginChain(channels=1) as chain:
        assert chain.render(np.empty((1, 0))).shape == (1, 0)
        assert chain.process(np.zeros(4)).shape == (1, 4)
        with pytest.raises(ValueError, match="finite"):
            chain.render([float("nan")])
        with pytest.raises(ValueError, match="channel"):
            chain.process(np.zeros((2, 4)))
        with pytest.raises(ValueError, match="tail"):
            chain.render(np.zeros(4), tail_seconds=-1)
    with pytest.raises(AudioHostError, match="closed"):
        chain.process(np.zeros(4))


def test_render_close_failure_releases_all_clones_and_render_lock(monkeypatch):
    with host.PluginChain(["0", "1"]) as chain:
        original_close = DelayEffect.close

        def close(effect):
            original_close(effect)
            if effect is DelayEffect.instances[-1]:
                raise AudioHostError("clone teardown failed")

        with monkeypatch.context() as patch:
            patch.setattr(DelayEffect, "close", close)
            with pytest.raises(AudioHostError, match="clone teardown failed"):
                chain.render(signal())
        assert all(effect.closed for effect in DelayEffect.instances[2:])
        assert all(not effect.closed for effect in chain.plugins)
        np.testing.assert_array_equal(chain.render(signal()), signal())


def test_restore_uses_trusted_bridge_by_instance_id(monkeypatch):
    class RecordedEffect(DelayEffect):
        def __init__(self, path, *, bridge_python=None, **kwargs):
            super().__init__(path, **kwargs)
            self.bridge_python = bridge_python

    monkeypatch.setattr(host, "Plugin", RecordedEffect)
    with host.PluginChain(bridge_python="chain-default") as chain:
        first = chain.add_plugin("0", bridge_python="first-override")
        second = chain.add_plugin("0", bridge_python="second-override")
        state = chain.snapshot()
        state["plugins"].reverse()
        for item in state["plugins"]:
            item["bridge_python"] = "untrusted-snapshot-value"
        chain.load_state(state)
        assert [(p.id, p.bridge_python) for p in chain.plugins] == [
            (second.id, "second-override"),
            (first.id, "first-override"),
        ]
        assert first.closed and second.closed
    with host.PluginChain(bridge_python="fresh-default") as fresh:
        fresh.load_state(state, bridge_pythons={first.id: "caller-override"})
        assert [p.bridge_python for p in fresh.plugins] == ["fresh-default", "caller-override"]


def test_close_while_owned_plugin_is_loading(monkeypatch):
    entered = threading.Event()
    resume = threading.Event()

    class LoadingEffect(DelayEffect):
        def __init__(self, path, **kwargs):
            super().__init__(path, **kwargs)
            entered.set()
            assert resume.wait(5)

        def prepare(self, *args, **kwargs):
            pytest.fail("A closed chain must reject the loaded effect before prepare")

    monkeypatch.setattr(host, "Plugin", LoadingEffect)
    chain = host.PluginChain()
    with ThreadPoolExecutor(max_workers=1) as executor:
        addition = executor.submit(chain.add_plugin, "0")
        try:
            assert entered.wait(5)
            chain.close()
        finally:
            resume.set()
        with pytest.raises(AudioHostError, match="closed"):
            addition.result(timeout=5)
    assert chain.plugins == ()
    (effect,) = LoadingEffect.instances
    assert effect.closed


@pytest.mark.parametrize("borrowed", [False, True])
def test_reentrant_close_during_prepare_preserves_ownership(monkeypatch, borrowed):
    chain = host.PluginChain()

    class ClosingEffect(DelayEffect):
        def prepare(self, *args, **kwargs):
            chain.close()
            return super().prepare(*args, **kwargs)

    monkeypatch.setattr(host, "Plugin", ClosingEffect)
    with pytest.raises(AudioHostError, match="closed"):
        chain.add_plugin(ClosingEffect("0") if borrowed else "0")
    (effect,) = ClosingEffect.instances
    assert chain.plugins == ()
    assert effect.closed == (not borrowed)
    if borrowed:
        effect.close()
