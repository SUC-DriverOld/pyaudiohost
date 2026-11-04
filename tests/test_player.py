"""Player controls must return to Tk while native chain mutations are pending."""

import importlib.util
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_reorder_runs_in_background_and_updates_selection_after_completion(monkeypatch):
    pytest.importorskip("tkinter")
    # Import only the UI code: this regression needs neither a desktop nor audio I/O.
    monkeypatch.setitem(sys.modules, "_audio_session", SimpleNamespace(PlaybackSession=object))
    monkeypatch.setitem(
        sys.modules,
        "_plugin_catalog",
        SimpleNamespace(choice_labels=None, discover_plugin_choices=None, inspect_effects=None),
    )
    spec = importlib.util.spec_from_file_location(
        "player_under_test", Path(__file__).resolve().parents[1] / "examples/player.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    first, second = object(), object()
    entered, release = threading.Event(), threading.Event()
    chain = SimpleNamespace(plugins=(first, second))

    def move(plugin, offset):
        entered.set()
        if not release.wait(3):
            raise TimeoutError("Test did not release chain mutation")
        chain.plugins = (second, first)
        return plugin

    # The old UI called chain.move_plugin() directly and waited here on Tk's thread.
    chain.move_plugin = move
    player = module.Player.__new__(module.Player)
    player.closing = False
    player.events = queue.SimpleQueue()
    player.session = SimpleNamespace(chain=chain, move_plugin=move)
    player.selected = lambda: first
    selections, refreshes = [], []
    player.chain = SimpleNamespace(
        selection_clear=lambda *args: None, selection_set=selections.append
    )
    player.refresh_chain = lambda: refreshes.append(chain.plugins)
    with ThreadPoolExecutor(max_workers=1) as ui, ThreadPoolExecutor(max_workers=1) as executor:
        player.executor = executor
        action = ui.submit(player.move, 1)
        try:
            action.result(timeout=0.3)
            assert entered.wait(1)
            assert not refreshes
        finally:
            release.set()
    kind, (callback, result) = player.events.get_nowait()
    assert kind == "done"
    callback(result)
    assert refreshes == [(second, first)]
    assert selections == [1]
