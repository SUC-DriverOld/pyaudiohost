"""Piano geometry and key release behavior without a native desktop."""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("tkinter")
spec = importlib.util.spec_from_file_location(
    "piano_under_test", Path(__file__).resolve().parents[1] / "examples/_piano_keyboard.py"
)
piano = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = piano
spec.loader.exec_module(piano)


def test_four_octaves_have_correct_white_and_black_key_groups():
    keys = piano.key_layout(840, 160)
    assert len(keys) == 48
    assert sum(key.black for key in keys) == 20
    assert [key.note for key in keys if key.black][:5] == [49, 51, 54, 56, 58]
    assert {key.note for key in keys} == set(range(48, 96))
    assert piano.hit_test(keys, 29, 10) == 49  # C# overlaps C and D.
    assert piano.hit_test(keys, 29, 150) == 48  # The same x below black keys is C.
    assert piano.hit_test(keys, 839, 150) == 95
    assert piano.hit_test(keys, -1, 10) is None
    assert piano.hit_test(keys, 840, 10) is None


def test_drag_releases_previous_note_and_mouse_release_is_idempotent():
    keyboard = piano.PianoKeyboard.__new__(piano.PianoKeyboard)
    keyboard.enabled = True
    keyboard._pressed = None
    keyboard.keys = piano.key_layout(840, 160)
    keyboard._items = {key.note: (key.note, "white") for key in keyboard.keys}
    keyboard.focus_set = lambda: None
    keyboard.itemconfigure = lambda *args, **kwargs: None
    notes = []
    keyboard.note_on = lambda note: notes.append(("on", note)) or True
    keyboard.note_off = lambda note: notes.append(("off", note))
    keyboard.press(SimpleNamespace(x=10, y=150))
    keyboard.press(SimpleNamespace(x=10, y=150))
    keyboard.press(SimpleNamespace(x=40, y=150))
    keyboard.release()
    keyboard.release()
    assert notes == [("on", 48), ("off", 48), ("on", 50), ("off", 50)]


def test_invalid_octave_ranges_are_rejected():
    for note, octaves in [(49, 4), (-12, 4), (96, 4), (48, 0)]:
        with pytest.raises(ValueError):
            piano.key_layout(840, 160, note, octaves)
