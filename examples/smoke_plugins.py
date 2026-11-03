# /// script
# requires-python = ">=3.10"
# dependencies = ["pyaudiohost", "sounddevice>=0.5", "soundfile>=0.13"]
# [tool.uv.sources]
# pyaudiohost = { path = "..", editable = true }
# ///
"""Local smoke check: uv run --script examples/smoke_plugins.py --editors --play

Use --drag-test on Windows to enter a real OS window move loop while streaming.
File playback/export dependencies are confined to this standalone example.
"""

from __future__ import annotations

import argparse
import ctypes as C
import json
import sys
import time
from pathlib import Path

import numpy as np

from pyaudiohost import PluginChain, find_plugin_paths, inspect_plugin


def check_window_move(plugin, block=None, session=None):
    if sys.platform != "win32":
        raise RuntimeError("--drag-test requires Windows")
    from ctypes import wintypes as W

    user = C.WinDLL("user32", use_last_error=True)
    enum_proc = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)

    class ThreadInfo(C.Structure):
        _fields_ = (
            [("size", W.DWORD), ("flags", W.DWORD)]
            + [(name, W.HWND) for name in ("active", "focus", "capture", "menu", "move", "caret")]
            + [("rect", W.RECT)]
        )

    user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    user.GetWindowThreadProcessId.restype = W.DWORD
    user.EnumWindows.argtypes = [enum_proc, W.LPARAM]
    user.IsWindowVisible.argtypes = [W.HWND]
    user.IsWindowVisible.restype = W.BOOL
    user.GetGUIThreadInfo.argtypes = [W.DWORD, C.POINTER(ThreadInfo)]
    user.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    handles = []

    def visit(handle, unused):
        pid = W.DWORD()
        thread = user.GetWindowThreadProcessId(handle, C.byref(pid))
        # This helper intentionally inspects the isolated process for diagnostics.
        if pid.value == plugin._worker._process.pid and user.IsWindowVisible(handle):
            handles.append((handle, thread))
        return True

    callback = enum_proc(visit)
    user.EnumWindows(callback, 0)
    if not handles:
        raise RuntimeError("No native plugin window found")
    handle, thread = handles[0]
    user.PostMessageW(handle, 0x0112, 0xF010, 0)  # WM_SYSCOMMAND / SC_MOVE
    info = ThreadInfo()
    info.size = C.sizeof(info)
    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline:
            user.GetGUIThreadInfo(thread, C.byref(info))
            if info.flags & 2:  # GUI_INMOVESIZE
                break
            time.sleep(0.01)
        else:
            raise RuntimeError("The window did not enter the OS move loop")
        start = time.monotonic()
        if session is not None:
            first = session.position_frames
            while time.monotonic() - start < 0.35:
                assert not session.error, session.error
                time.sleep(0.02)
            assert session.position_frames > first, "Playback stopped during native window move"
        else:
            for position in range(0, 8192, block.shape[1]):
                output = plugin.process(block, position=position)
                assert np.isfinite(output).all()
                assert plugin.latency_samples >= 0
        elapsed = time.monotonic() - start
        assert elapsed < 1, f"Audio stalled during window move: {elapsed:.2f}s"
        return elapsed
    finally:
        user.PostMessageW(handle, 0x0100, 0x1B, 0)  # Escape ends the move loop.
        user.PostMessageW(handle, 0x0101, 0x1B, 0)
        time.sleep(0.1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", help="Optional effect paths")
    parser.add_argument("--editors", action="store_true")
    parser.add_argument("--play", action="store_true")
    parser.add_argument("--drag-test", action="store_true")
    args = parser.parse_args()
    paths = args.paths or [
        path
        for path in find_plugin_paths()
        if any(
            name in str(path).lower()
            for name in ("fabfilter pro-q 4.", "fabfilter pro-c 2.", "fabfilter pro-l 2.")
        )
        and "(mono)" not in str(path).lower()
    ]
    if not paths:
        parser.error("No test effects found; provide one or more VST2/VST3/AU paths")
    timeline = np.arange(96000 if args.play and args.drag_test else 24000) / 48000
    source = np.stack(
        (
            0.02 * np.sin(2 * np.pi * 220 * timeline + 0.3),
            0.03 * np.sin(2 * np.pi * 337 * timeline + 0.8),
        )
    ).astype(np.float32)
    output_dir = Path(__file__).resolve().parent / "output"
    output_dir.mkdir(exist_ok=True)
    for path in paths:
        description = next(item for item in inspect_plugin(path) if not item.is_instrument)
        report = {"name": description.name, "format": description.format}
        with PluginChain([description], block_size=1024) as chain:
            plugin = chain.plugins[0]
            report["latency"] = chain.latency_samples
            report["parameters"] = len(plugin.parameters())
            state = plugin.save_state()
            plugin.load_state(state)
            if args.editors or args.drag_test:
                plugin.open_editor()
                assert plugin.editor_is_open
                if args.drag_test:
                    report["move_loop_processing_seconds"] = check_window_move(
                        plugin, source[:, :1024]
                    )
                time.sleep(0.15)
            progress = []
            rendered = chain.render(source, progress=progress.append)
            assert rendered.shape == source.shape and np.isfinite(rendered).all()
            assert progress[0] == 0 and progress[-1] == 1
            if "pro-q 4" in description.name.lower():
                np.testing.assert_allclose(rendered, source, rtol=0, atol=1e-6)
            import soundfile as sf

            output = output_dir / f"{description.name}-{description.format}.wav"
            sf.write(output, rendered.T, 48000, subtype="FLOAT")
            assert sf.info(output).frames == source.shape[1]
            report["frames"] = rendered.shape[1]
            if args.play:
                from _audio_session import PlaybackSession

                with_session = PlaybackSession()
                try:
                    with_session.load_file(output)
                    with_session.chain.add_plugin(plugin)
                    with_session.play()
                    if args.drag_test:
                        started = time.monotonic()
                        while with_session.position_frames == 0 and time.monotonic() - started < 3:
                            assert not with_session.error, with_session.error
                            time.sleep(0.01)
                        assert with_session.playing
                        report["move_loop_playback_seconds"] = check_window_move(
                            plugin, session=with_session
                        )
                    deadline = time.monotonic() + 5
                    while with_session.playing and time.monotonic() < deadline:
                        time.sleep(0.02)
                    assert not with_session.error, with_session.error
                    assert with_session.position_frames == source.shape[1]
                    report["underruns"] = with_session.underruns
                finally:
                    with_session.close()
            if args.editors or args.drag_test:
                plugin.close_editor()
                assert not plugin.editor_is_open
        print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    main()
