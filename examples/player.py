# /// script
# requires-python = ">=3.10"
# dependencies = ["pyaudiohost", "sounddevice>=0.5", "soundfile>=0.13"]
# [tool.uv.sources]
# pyaudiohost = { path = "..", editable = true }
# ///
"""Run from the repository: uv run --script examples/player.py

File I/O, audio output and this Tk interface are intentionally outside the library.
"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from _audio_session import PlaybackSession
from _plugin_catalog import choice_labels, discover_plugin_choices, inspect_effects

from pyaudiohost import PluginDescription


class Player:
    def __init__(self, root):
        self.root = root
        self.session = PlaybackSession()
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="player")
        self.events = queue.SimpleQueue()
        self.cancel = threading.Event()
        self.closing = False
        self.dragging = False
        self.plugin_choices = {}
        self.scan_errors = {}
        root.title("pyaudiohost · Plugin player")
        root.geometry("1000x630")
        root.minsize(800, 520)
        root.protocol("WM_DELETE_WINDOW", self.close)
        panel = ttk.Frame(root, padding=16)
        panel.pack(fill="both", expand=True)
        header = ttk.Frame(panel)
        header.pack(fill="x")
        ttk.Button(header, text="Open audio…", command=self.choose_audio).pack(side="left")
        self.song = tk.StringVar(value="WAV / FLAC / MP3 / OGG / AIFF")
        ttk.Label(header, textvariable=self.song).pack(side="left", padx=12)
        transport = ttk.Frame(panel)
        transport.pack(fill="x", pady=(18, 6))
        for text, action in (
            ("Play", self.session.play),
            ("Pause", self.session.pause),
            ("Stop", self.session.stop),
        ):
            ttk.Button(transport, text=text, command=lambda fn=action: self.submit(fn)).pack(
                side="left", padx=(0, 6)
            )
        self.loop = tk.BooleanVar()
        ttk.Checkbutton(
            transport,
            text="Loop",
            variable=self.loop,
            command=lambda: setattr(self.session, "loop", self.loop.get()),
        ).pack(side="left", padx=8)
        ttk.Label(transport, text="Volume").pack(side="left", padx=(20, 4))
        ttk.Scale(
            transport,
            from_=0,
            to=1.5,
            value=1,
            length=160,
            command=lambda value: setattr(self.session, "gain", float(value)),
        ).pack(side="left")
        self.clock = tk.StringVar(value="00:00 / 00:00")
        ttk.Label(transport, textvariable=self.clock).pack(side="right")
        self.position = ttk.Scale(panel, from_=0, to=1)
        self.position.pack(fill="x")
        self.position.bind("<ButtonPress-1>", lambda _: setattr(self, "dragging", True))
        self.position.bind("<ButtonRelease-1>", self.seek)
        ttk.Separator(panel).pack(fill="x", pady=14)
        chooser = ttk.Frame(panel)
        chooser.pack(fill="x")
        self.path = tk.StringVar()
        self.candidates = ttk.Combobox(chooser, textvariable=self.path)
        self.candidates.pack(side="left", fill="x", expand=True)
        ttk.Button(chooser, text="Plugin file…", command=self.choose_plugin).pack(
            side="left", padx=5
        )
        ttk.Button(chooser, text="Plugin bundle…", command=self.choose_bundle).pack(side="left")
        ttk.Button(chooser, text="Add plugin", command=self.add_plugin).pack(
            side="left", padx=(5, 0)
        )
        middle = ttk.Frame(panel)
        middle.pack(fill="both", expand=True, pady=12)
        self.chain = tk.Listbox(
            middle, activestyle="dotbox", font=("TkDefaultFont", 11), exportselection=False
        )
        self.chain.pack(side="left", fill="both", expand=True)
        self.chain.bind("<Double-Button-1>", lambda _: self.plugin_action("open_editor"))
        actions = ttk.Frame(middle)
        actions.pack(side="right", fill="y", padx=(12, 0))
        for text, action in (
            ("Open plugin GUI", lambda: self.plugin_action("open_editor")),
            ("Close plugin GUI", lambda: self.plugin_action("close_editor")),
            ("Enable / bypass", self.bypass),
            ("Move up", lambda: self.move(-1)),
            ("Move down", lambda: self.move(1)),
            ("Remove", self.remove),
        ):
            ttk.Button(actions, text=text, command=action, width=16).pack(fill="x", pady=(0, 8))
        export = ttk.Frame(panel)
        export.pack(fill="x")
        ttk.Label(export, text="Tail (seconds / auto)").pack(side="left")
        self.tail = tk.StringVar(value="auto")
        ttk.Entry(export, textvariable=self.tail, width=8).pack(side="left", padx=6)
        self.render_button = ttk.Button(export, text="Render to WAV…", command=self.render)
        self.render_button.pack(side="right")
        self.progress = ttk.Progressbar(panel, maximum=1)
        self.progress.pack(fill="x", pady=(12, 6))
        self.status = tk.StringVar(value="Discovering plugins… Editors run in separate processes.")
        status_row = ttk.Frame(panel)
        status_row.pack(fill="x")
        ttk.Label(status_row, textvariable=self.status).pack(side="left", fill="x", expand=True)
        ttk.Button(status_row, text="Scan details…", command=self.scan_details).pack(side="right")
        self.submit(discover_plugin_choices, callback=self.discovered)
        root.after(100, self.tick)

    def submit(self, function, *args, callback=None):
        if self.closing:
            return
        future = self.executor.submit(function, *args)

        def done(result):
            try:
                self.events.put(("done", (callback, result.result())))
            except Exception as error:  # noqa: BLE001 -- deliver worker failures to Tk's main thread.
                self.events.put(("error", str(error)))

        future.add_done_callback(done)

    def discovered(self, result):
        choices, self.scan_errors = result
        self.plugin_choices = {**choices, **self.plugin_choices}
        self.candidates["values"] = list(self.plugin_choices)
        if self.plugin_choices and not self.path.get():
            self.path.set(next(iter(self.plugin_choices)))
        issues = (
            f" {len(self.scan_errors)} scan issue(s); see Scan details." if self.scan_errors else ""
        )
        self.status.set(
            f"Found {len(self.plugin_choices)} choices, including shell effects."
            f" Open audio to begin.{issues}"
        )

    def scan_details(self):
        if self.scan_errors:
            details = "\n\n".join(f"{path}\n{error}" for path, error in self.scan_errors.items())
        else:
            details = "No discovery errors. WaveShell entries include their individual effects."
        messagebox.showinfo("Plugin discovery", details, parent=self.root)

    def choose_audio(self):
        path = filedialog.askopenfilename(
            filetypes=[("Audio", "*.wav *.flac *.mp3 *.ogg *.aif *.aiff"), ("All", "*")]
        )
        if path:
            self.status.set("Reading audio…")
            self.submit(
                self.session.load_file, path, callback=lambda result: self.audio_loaded(result)
            )

    def audio_loaded(self, path):
        self.song.set(f"{Path(path).name} · {self.session.sample_rate} Hz")
        self.status.set("Audio loaded. Add effects and open their editors during playback.")

    def choose_plugin(self):
        path = filedialog.askopenfilename(
            filetypes=[("Plugin", "*.vst3 *.dll *.so *.vst *.component"), ("All", "*")]
        )
        if path:
            self.path.set(path)

    def choose_bundle(self):
        path = filedialog.askdirectory(title="Select a .vst3 / .vst / .component plugin bundle")
        if path:
            self.path.set(path)

    def add_plugin(self):
        label = self.path.get().strip()
        target = self.plugin_choices.get(label, label)
        if isinstance(target, PluginDescription):
            self.load_plugin(target)
        elif target:
            self.status.set("Inspecting plugin classes…")
            self.submit(inspect_effects, target, callback=self.inspected)

    def inspected(self, descriptions):
        choices = choice_labels(descriptions)
        self.plugin_choices.update(choices)
        self.candidates["values"] = list(self.plugin_choices)
        if len(descriptions) == 1:
            self.path.set(next(iter(choices)))
            self.load_plugin(descriptions[0])
            return
        self.status.set(f"Found {len(descriptions)} effects in this module. Select one to load.")
        dialog = tk.Toplevel(self.root)
        dialog.title("Select an effect")
        dialog.geometry("650x440")
        dialog.transient(self.root)
        panel = ttk.Frame(dialog, padding=12)
        panel.pack(fill="both", expand=True)
        ttk.Label(
            panel, text="This module contains multiple effects. Select the one to load."
        ).pack(anchor="w")
        query = tk.StringVar()
        search = ttk.Entry(panel, textvariable=query)
        search.pack(fill="x", pady=(8, 0))
        listing = tk.Listbox(panel, exportselection=False)
        listing.pack(fill="both", expand=True, pady=8)
        visible = []

        def filtered(*_):
            visible[:] = [
                item for item in descriptions if query.get().casefold() in item.name.casefold()
            ]
            listing.delete(0, "end")
            for item in visible:
                listing.insert("end", f"{item.name} ({item.format.upper()}) · {item.vendor}")
            if visible:
                listing.selection_set(0)

        def selected(*_):
            selection = listing.curselection()
            if selection:
                description = visible[selection[0]]
                self.path.set(next(label for label, item in choices.items() if item == description))
                dialog.destroy()
                self.load_plugin(description)

        query.trace_add("write", filtered)
        listing.bind("<Double-Button-1>", selected)
        listing.bind("<Return>", selected)
        buttons = ttk.Frame(panel)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Load effect", command=selected).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=8)
        filtered()
        search.focus_set()

    def load_plugin(self, description):
        self.status.set(f"Loading {description.name}…")
        self.submit(self.session.add_plugin, description, callback=self.added)

    def added(self, plugin):
        self.refresh_chain()
        self.chain.selection_clear(0, "end")
        self.chain.selection_set(len(self.session.chain.plugins) - 1)
        self.submit(plugin.open_editor)
        self.status.set(f"Loaded {plugin.name}. Adjust the effect in its native editor.")

    def refresh_chain(self):
        selected = self.chain.curselection()
        self.chain.delete(0, "end")
        for plugin in self.session.chain.plugins:
            self.chain.insert(
                "end",
                f"{'[Bypassed] ' if plugin.bypassed else ''}{plugin.name}  ({plugin.description.format.upper()})",
            )
        if selected and selected[0] < self.chain.size():
            self.chain.selection_set(selected[0])

    def selected(self):
        selected = self.chain.curselection()
        plugins = self.session.chain.plugins
        return plugins[selected[0]] if selected and selected[0] < len(plugins) else None

    def plugin_action(self, method):
        plugin = self.selected()
        if plugin:
            self.submit(getattr(plugin, method))

    def bypass(self):
        plugin = self.selected()
        if plugin:
            plugin.bypassed = not plugin.bypassed
            self.refresh_chain()

    def remove(self):
        plugin = self.selected()
        if plugin:
            self.submit(self.session.remove_plugin, plugin, callback=lambda _: self.refresh_chain())

    def move(self, offset):
        plugin = self.selected()
        if plugin:
            index = self.session.chain.plugins.index(plugin)
            target = max(0, min(len(self.session.chain.plugins) - 1, index + offset))
            self.session.chain.move_plugin(plugin, target)
            self.refresh_chain()
            self.chain.selection_clear(0, "end")
            self.chain.selection_set(target)

    def seek(self, _):
        self.dragging = False
        self.submit(self.session.seek, float(self.position.get()))

    def render(self):
        if self.session.audio is None:
            messagebox.showinfo("Open audio", "Open an audio file first.")
            return
        try:
            tail = None if self.tail.get().strip().lower() == "auto" else float(self.tail.get())
        except ValueError:
            messagebox.showerror("Tail", "Enter auto or a number of seconds between 0 and 30.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".wav", filetypes=[("WAV", "*.wav")])
        if not path:
            return
        self.cancel.clear()
        self.render_button.state(["disabled"])
        self.status.set("Rendering a snapshot of the current plugin settings…")

        def export():
            try:
                return self.session.render(
                    path,
                    tail_seconds=tail,
                    progress=lambda value: self.events.put(("progress", value)),
                    cancel=self.cancel,
                )
            finally:
                self.events.put(("render_finished", None))

        self.submit(export, callback=lambda result: self.status.set(f"Saved: {result}"))

    def tick(self):
        if self.closing:
            return
        while not self.events.empty():
            kind, payload = self.events.get()
            if kind == "done":
                callback, result = payload
                if callback:
                    callback(result)
            elif kind == "error":
                self.status.set(payload)
                messagebox.showerror("pyaudiohost", payload)
            elif kind == "progress":
                self.progress["value"] = payload
            elif kind == "render_finished":
                self.render_button.state(["!disabled"])
        seconds, duration = self.session.position, self.session.duration
        self.clock.set(
            f"{int(seconds) // 60:02}:{int(seconds) % 60:02} / {int(duration) // 60:02}:{int(duration) % 60:02}"
        )
        self.position.configure(to=max(1, duration))
        if not self.dragging:
            self.position.set(seconds)
        if self.session.error:
            self.status.set("Playback failed: " + self.session.error)
        self.root.after(100, self.tick)

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.cancel.set()
        self.status.set("Closing audio device and plugins…")
        future = self.executor.submit(self.session.close)

        def finish():
            if future.done():
                self.executor.shutdown(wait=False, cancel_futures=True)
                self.root.destroy()
            else:
                self.root.after(100, finish)

        finish()


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    root = tk.Tk()
    Player(root)
    root.mainloop()
