# /// script
# requires-python = ">=3.10"
# dependencies = ["pyaudiohost", "sounddevice>=0.5"]
# [tool.uv.sources]
# pyaudiohost = { path = "..", editable = true }
# ///
"""Single-instrument piano: uv run --script examples/instrument.py"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog, messagebox, ttk

from _instrument_session import InstrumentSession
from _piano_keyboard import PianoKeyboard
from _plugin_catalog import choice_labels, discover_instrument_choices, inspect_instruments

from pyaudiohost import PluginDescription


class InstrumentPlayer:
    def __init__(self, root):
        self.root = root
        self.session = InstrumentSession()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="instrument-control")
        self.scanner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="instrument-scan")
        self.cancel_scan = threading.Event()
        self.events = queue.SimpleQueue()
        self.choices, self.scan_errors = {}, {}
        self.closing = self.busy = False
        root.title("pyaudiohost · Instrument piano")
        root.geometry("1000x450")
        root.minsize(760, 360)
        root.protocol("WM_DELETE_WINDOW", self.close)
        panel = ttk.Frame(root, padding=16)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="Instrument piano", font=("TkDefaultFont", 17, "bold")).pack(
            anchor="w"
        )
        chooser = ttk.Frame(panel)
        chooser.pack(fill="x", pady=(12, 8))
        self.path = tk.StringVar()
        self.candidates = ttk.Combobox(chooser, textvariable=self.path)
        self.candidates.pack(side="left", fill="x", expand=True)
        ttk.Button(chooser, text="Plugin file…", command=self.choose_file).pack(side="left", padx=5)
        ttk.Button(chooser, text="Plugin bundle…", command=self.choose_bundle).pack(side="left")
        actions = ttk.Frame(panel)
        actions.pack(fill="x", pady=(0, 12))
        self.load_button = ttk.Button(actions, text="Load instrument", command=self.load)
        self.load_button.pack(side="left")
        self.plugin_buttons = []
        for text, action in (
            ("Open plugin GUI", self.session.open_editor),
            ("Close plugin GUI", self.session.close_editor),
            ("Remove", self.session.unload),
        ):
            button = ttk.Button(actions, text=text, command=lambda fn=action: self.submit(fn))
            button.pack(side="left", padx=(6, 0))
            self.plugin_buttons.append(button)
        self.loaded_name = tk.StringVar(value="No instrument loaded")
        ttk.Label(actions, textvariable=self.loaded_name).pack(side="right")
        controls = ttk.Frame(panel)
        controls.pack(fill="x", pady=(0, 10))
        self.velocity = tk.IntVar(value=100)
        ttk.Label(controls, text="Velocity").pack(side="left")
        ttk.Spinbox(controls, from_=1, to=127, textvariable=self.velocity, width=5).pack(
            side="left", padx=(6, 18)
        )
        ttk.Label(controls, text="Volume").pack(side="left")
        ttk.Scale(
            controls,
            from_=0,
            to=1,
            value=0.2,
            length=140,
            command=lambda value: setattr(self.session, "gain", float(value)),
        ).pack(side="left", padx=6)
        self.level = ttk.Progressbar(controls, maximum=1, length=100)
        self.level.pack(side="left", padx=(8, 18))
        ttk.Button(controls, text="Release all notes", command=self.release_all).pack(side="right")
        self.keyboard = PianoKeyboard(panel, self.note_on, self.session.note_off)
        self.keyboard.pack(fill="both", expand=True)
        footer = ttk.Frame(panel)
        footer.pack(fill="x", pady=(10, 0))
        ttk.Button(footer, text="← Octave", command=lambda: self.keyboard.transpose(-12)).pack(
            side="left"
        )
        ttk.Button(footer, text="Octave →", command=lambda: self.keyboard.transpose(12)).pack(
            side="left", padx=5
        )
        ttk.Label(footer, text="Hold a key to play · drag across keys · release to stop").pack(
            side="left", padx=10
        )
        ttk.Button(footer, text="Scan details…", command=self.scan_details).pack(side="right")
        self.status = tk.StringVar(
            value="Discovering instruments… You can also select a plugin file or bundle."
        )
        ttk.Label(panel, textvariable=self.status, wraplength=940).pack(anchor="w", pady=(10, 0))
        self.scan_future = self.scanner.submit(discover_instrument_choices, self.cancel_scan)
        self.scan_future.add_done_callback(lambda future: self.completed("scan", None, future))
        root.after(40, self.tick)

    def completed(self, kind, callback, future):
        try:
            self.events.put((kind, callback, future.result()))
        except Exception as error:  # noqa: BLE001 -- all widgets are updated on Tk's thread.
            self.events.put(("error", kind, str(error)))

    def submit(self, function, *args, callback=None):
        if self.closing or self.busy:
            return
        self.busy = True
        self.status.set("Working…")
        future = self.executor.submit(function, *args)
        future.add_done_callback(lambda result: self.completed("done", callback, result))

    def choose_file(self):
        path = filedialog.askopenfilename(
            filetypes=[("Plugin", "*.vst3 *.dll *.so *.vst *.component"), ("All", "*")]
        )
        if path:
            self.path.set(path)

    def choose_bundle(self):
        path = filedialog.askdirectory(
            title="Select an instrument .vst3 / .vst / .component bundle"
        )
        if path:
            self.path.set(path)

    def load(self):
        target = self.choices.get(self.path.get().strip(), self.path.get().strip())
        if isinstance(target, PluginDescription):
            self.release_all()
            self.submit(self.session.load, target, callback=self.loaded)
        elif target:
            self.submit(inspect_instruments, target, callback=self.inspected)

    def inspected(self, descriptions):
        choices = choice_labels(descriptions)
        self.choices.update(choices)
        self.candidates["values"] = list(self.choices)
        self.path.set(next(iter(choices)))
        if len(descriptions) == 1:
            self.load()
        else:
            self.status.set(
                f"Found {len(descriptions)} instruments. Choose one in the list, then Load instrument."
            )

    def loaded(self, plugin):
        self.status.set(
            f"Loaded {plugin.name}. Click the piano keys, or open the plugin GUI to choose a sound."
        )

    def note_on(self, note):
        try:
            velocity = self.velocity.get()
            if not 1 <= velocity <= 127:
                raise ValueError("Velocity must be between 1 and 127")
            return self.session.note_on(note, velocity / 127)
        except (ValueError, tk.TclError) as error:
            self.status.set(str(error))
            return False

    def release_all(self):
        self.keyboard.release()
        self.session.release_all()

    def scan_details(self):
        text = "\n\n".join(f"{path}\n{error}" for path, error in self.scan_errors.items())
        messagebox.showinfo(
            "Instrument discovery", text or "No discovery errors.", parent=self.root
        )

    def tick(self):
        if self.closing:
            return
        while True:
            try:
                kind, callback, result = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "scan":
                choices, self.scan_errors = result
                self.choices.update(choices)
                self.candidates["values"] = list(self.choices)
                if self.choices and not self.path.get():
                    self.path.set(next(iter(self.choices)))
                if not self.busy and not self.session.plugin:
                    self.status.set(
                        f"Found {len(self.choices)} instruments. Select one and click Load instrument."
                    )
            elif kind == "done":
                self.busy = False
                self.status.set("Ready. Click the piano keys to play.")
                if callback:
                    callback(result)
            elif kind == "error":
                if callback == "done":
                    self.busy = False
                self.status.set(result)
        self.load_button.state(["disabled" if self.busy else "!disabled"])
        for button in self.plugin_buttons:
            button.state(["!disabled" if self.session.plugin and not self.busy else "disabled"])
        self.keyboard.enabled = self.session.running
        self.loaded_name.set(
            self.session.plugin.name if self.session.plugin else "No instrument loaded"
        )
        self.level["value"] = self.session.peak
        if self.session.error:
            self.status.set("Audio output failed: " + self.session.error)
            self.keyboard.release()
        self.root.after(40, self.tick)

    def close(self):
        if self.closing:
            return
        self.release_all()
        self.closing = True
        self.cancel_scan.set()
        self.status.set("Closing instrument and audio output…")
        future = self.executor.submit(self.session.close)

        def finish():
            if future.done() and self.scan_future.done():
                self.executor.shutdown(wait=False, cancel_futures=True)
                self.scanner.shutdown(wait=False, cancel_futures=True)
                self.root.destroy()
            else:
                self.root.after(40, finish)

        finish()


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    root = tk.Tk()
    InstrumentPlayer(root)
    root.mainloop()
