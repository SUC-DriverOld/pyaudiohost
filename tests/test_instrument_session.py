"""Live example note queues, resource cleanup, and audio-device errors."""

import importlib.util
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from pyaudiohost import AudioHostError

spec = importlib.util.spec_from_file_location(
    "instrument_session_under_test",
    Path(__file__).resolve().parents[1] / "examples/_instrument_session.py",
)
session_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(session_module)


class FakeInstrument:
    name = "Test instrument"
    description = SimpleNamespace(is_instrument=True)

    def __init__(self):
        self.notes, self.closed = [], False
        self.heard = threading.Event()

    def prepare(self, *args):
        pass

    def process(self, audio, **kwargs):
        self.notes.extend(kwargs["midi"])
        if self.notes:
            self.heard.set()
        return audio.copy()

    def close(self):
        self.closed = True


class Output:
    def __init__(self, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def write(self, output):
        assert output.shape[1] == 2 and output.dtype == np.float32
        threading.Event().wait(0.003)
        return False


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(OutputStream=Output))
    instrument = FakeInstrument()
    monkeypatch.setattr(session_module, "load_plugin", lambda target: instrument)
    session = session_module.InstrumentSession()
    yield session, instrument
    session.close()


def test_live_notes_are_queued_and_release_all_does_not_drop_pending_note_offs(session):
    session, instrument = session
    assert not session.note_on(60)
    session.load("synth")
    session.note_on(60, 0.8)
    session.note_on(64, 0.5, channel=2)
    assert instrument.heard.wait(1)
    session.note_off(60)
    session.release_all()
    deadline = time.monotonic() + 1
    while len(instrument.notes) < 4 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert [(note.note, note.velocity, note.channel) for note in instrument.notes] == [
        (60, 0.8, 0),
        (64, 0.5, 2),
        (60, 0, 0),
        (64, 0, 2),
    ]
    session.unload()
    assert instrument.closed and not session.running and session.plugin is None


def test_failed_output_device_start_closes_the_new_plugin(session, monkeypatch):
    session, instrument = session

    class BrokenOutput(Output):
        def __enter__(self):
            raise RuntimeError("Output device unavailable")

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(OutputStream=BrokenOutput))
    with pytest.raises(AudioHostError, match="Output device unavailable"):
        session.load("synth")
    assert instrument.closed and session.plugin is None and not session.running


def test_effect_is_rejected_and_replacement_closes_previous_instrument(session, monkeypatch):
    session, first = session
    session.load("first")
    effect = FakeInstrument()
    effect.description = SimpleNamespace(is_instrument=False)
    monkeypatch.setattr(session_module, "load_plugin", lambda target: effect)
    with pytest.raises(AudioHostError, match="instrument"):
        session.load("effect")
    assert effect.closed and not first.closed and session.running
    second = FakeInstrument()
    monkeypatch.setattr(session_module, "load_plugin", lambda target: second)
    session.load("second")
    assert first.closed and session.plugin is second and session.running
