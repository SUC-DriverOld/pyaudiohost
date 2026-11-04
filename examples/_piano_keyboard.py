"""Resizable Tk piano keyboard with black-key hit testing and mouse glissando."""

from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass

BLACK_NOTES = frozenset((1, 3, 6, 8, 10))


@dataclass(frozen=True)
class PianoKey:
    note: int
    black: bool
    rect: tuple[float, float, float, float]


def key_layout(width, height, first_note=48, octaves=4):
    if first_note % 12 or first_note < 0 or octaves < 1 or first_note + octaves * 12 > 128:
        raise ValueError("Choose complete octaves starting on a valid MIDI C note")
    key_width = width / (octaves * 7)
    whites, blacks, index = [], [], 0
    for note in range(first_note, first_note + octaves * 12):
        if note % 12 in BLACK_NOTES:
            center = index * key_width
            blacks.append(
                PianoKey(
                    note,
                    True,
                    (center - key_width * 0.31, 0, center + key_width * 0.31, height * 0.64),
                )
            )
        else:
            whites.append(
                PianoKey(note, False, (index * key_width, 0, (index + 1) * key_width, height))
            )
            index += 1
    return whites + blacks


def hit_test(keys, x, y):
    # Black keys overlap whites and must take precedence in the upper region.
    for key in reversed(keys):
        left, top, right, bottom = key.rect
        if left <= x < right and top <= y < bottom:
            return key.note
    return None


class PianoKeyboard(tk.Canvas):
    def __init__(self, master, note_on, note_off, first_note=48, octaves=4, **kwargs):
        super().__init__(master, background="#252a30", highlightthickness=0, height=180, **kwargs)
        self.note_on, self.note_off = note_on, note_off
        self.first_note, self.octaves = first_note, octaves
        self.keys, self._items = [], {}
        self._pressed = None
        self.enabled = False
        self.bind("<Configure>", lambda event: self.draw())
        self.bind("<ButtonPress-1>", self.press)
        self.bind("<B1-Motion>", self.press)
        self.bind("<ButtonRelease-1>", lambda event: self.release())
        self.bind("<FocusOut>", lambda event: self.release())

    def draw(self):
        self.delete("all")
        self._items.clear()
        self.keys = key_layout(
            max(1, self.winfo_width()), max(1, self.winfo_height()), self.first_note, self.octaves
        )
        for key in self.keys:
            left, top, right, bottom = key.rect
            fill = "#20242a" if key.black else "#d9dce0"
            item = self.create_rectangle(
                left, top, right, bottom, fill=fill, outline="#626970", width=1
            )
            self._items[key.note] = item, fill
            if key.black:
                self.create_line(left + 2, top + 2, left + 2, bottom - 4, fill="#4a5058", width=2)
            elif key.note % 12 == 0:
                self.create_text(
                    (left + right) / 2,
                    bottom - 16,
                    text=f"C{key.note // 12 - 1}",
                    fill="#5b636d",
                    font=("TkDefaultFont", 9),
                )
        if self._pressed is not None:
            self.itemconfigure(self._items[self._pressed][0], fill="#55bca9")

    def press(self, event):
        if not self.enabled:
            return
        note = hit_test(self.keys, event.x, event.y)
        if note == self._pressed:
            return
        self.release()
        if note is not None:
            self.focus_set()
            if self.note_on(note):
                self._pressed = note
                self.itemconfigure(self._items[note][0], fill="#55bca9")

    def release(self):
        if self._pressed is not None:
            note, self._pressed = self._pressed, None
            self.note_off(note)
            if note in self._items:
                item, fill = self._items[note]
                self.itemconfigure(item, fill=fill)

    def transpose(self, semitones):
        first_note = self.first_note + semitones
        if 0 <= first_note and first_note + self.octaves * 12 <= 128:
            self.release()
            self.first_note = first_note
            self.draw()
