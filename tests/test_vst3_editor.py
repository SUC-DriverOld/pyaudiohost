"""Native editor attachment order, validation, and partial-startup cleanup."""

import ctypes as C
from types import SimpleNamespace

import pytest

from pyaudiohost import AudioHostError
from pyaudiohost.backends import vst3


@pytest.fixture
def editor(monkeypatch):
    for variable in ("WAYLAND_DISPLAY", "WAYLAND_SOCKET", "XDG_SESSION_TYPE"):
        monkeypatch.delenv(variable, raising=False)
    backend = vst3.VST3Backend.__new__(vst3.VST3Backend)
    backend.controller = 100
    backend.description = {"name": "Test instrument"}
    backend.view = backend.window = backend.frame = None
    backend._view_attached = False
    state = SimpleNamespace(
        backend=backend,
        attached=False,
        initial_result=-2147418113,
        initial_size=(0, 0),
        final_result=0,
        final_size=(1249, 723),
        failure=None,
        windows=[],
        events=[],
    )

    class Window:
        platform_type = b"test-native-parent"
        parent = 300
        open = True

        def __init__(self, title, width, height, on_resize=None):
            if state.failure == "window":
                raise AudioHostError("Native window creation failed")
            self.initial_size = self.size = width, height
            self.on_resize = on_resize
            state.windows.append(self)
            # Creating a native window can synchronously dispatch size events.
            if on_resize:
                on_resize(width, height)

        def resize(self, width, height):
            self.size = width, height
            if self.on_resize:
                self.on_resize(width, height)

        def close(self):
            state.events.append("destroy")
            self.open = False

    def invoke(pointer, slot, restype=None, types=(), values=()):
        if pointer == 100 and slot == 17:
            state.events.append("create")
            return 200
        assert pointer == 200
        if slot == 9:
            state.events.append("size-attached" if state.attached else "size-unattached")
            width, height = state.final_size if state.attached else state.initial_size
            rect = C.cast(values[0], C.POINTER(vst3.Rect)).contents
            rect.left, rect.top, rect.right, rect.bottom = 0, 0, width, height
            return state.final_result if state.attached else state.initial_result
        if slot == 3:
            return -123 if state.failure == "platform" else 0
        if slot == 12:
            setting = values[0] is not None
            state.events.append("frame-set" if setting else "frame-clear")
            return -123 if setting and state.failure == "frame" else 0
        if slot == 4:
            state.parent, state.platform = values
            state.events.append("attach")
            if state.failure == "attach":
                return -123
            state.attached = True
        if slot == 5:
            state.events.append("remove")
            assert state.attached
            state.attached = False
            if state.failure == "remove":
                raise AudioHostError("Native editor removal failed")
        if slot == 10:
            state.events.append("resize")
            assert state.attached
        return 0

    monkeypatch.setattr(vst3, "NativeWindow", Window)
    monkeypatch.setattr(vst3, "call", invoke)
    monkeypatch.setattr(vst3, "release", lambda pointer: state.events.append("release"))
    return state


@pytest.mark.parametrize(
    ("result", "size"),
    [(-2147418113, (0, 0)), (1, (640, 480)), (0, (0, 0)), (0, (-1, 480))],
)
def test_editor_can_report_its_size_only_after_attachment(editor, result, size):
    editor.initial_result, editor.initial_size = result, size
    backend = editor.backend
    assert backend.open_editor()
    window = backend.window
    assert window.initial_size == (800, 600)
    assert window.size == editor.final_size
    assert editor.events.index("attach") < editor.events.index("size-attached")
    assert editor.events.index("size-attached") < editor.events.index("resize")
    backend.close_editor()
    assert editor.events[-4:] == ["remove", "frame-clear", "release", "destroy"]
    assert backend.view is backend.window is backend.frame is None
    backend.close_editor()
    assert editor.events.count("release") == 1
    assert backend.open_editor()
    backend.close_editor()
    assert editor.events.count("release") == 2


def test_editor_uses_the_attached_size_when_it_changes_during_startup(editor):
    editor.initial_result = 0
    editor.initial_size = 640, 360
    assert editor.backend.open_editor()
    assert editor.backend.window.initial_size == (640, 360)
    assert editor.backend.window.size == editor.final_size
    editor.backend.close_editor()


@pytest.mark.parametrize("failure", ["platform", "window", "frame", "attach"])
def test_failed_editor_startup_releases_the_view_without_removing_an_unattached_view(
    editor, failure
):
    editor.failure = failure
    with pytest.raises(AudioHostError):
        editor.backend.open_editor()
    assert editor.events.count("release") == 1
    assert "remove" not in editor.events
    assert all(not window.open for window in editor.windows)
    assert editor.backend.view is editor.backend.window is editor.backend.frame is None
    editor.backend.close_editor()
    assert editor.events.count("release") == 1
    editor.failure = None
    assert editor.backend.open_editor()
    editor.backend.close_editor()


@pytest.mark.parametrize(
    ("result", "size", "message"),
    [
        (-123, (640, 480), "getSize"),
        (1, (640, 480), "getSize"),
        (0, (0, 480), "invalid size"),
        (0, (-1, 480), "invalid size"),
        (0, (16384, 480), "invalid size"),
    ],
)
def test_editor_rejects_an_unusable_attached_size_and_cleans_up(editor, result, size, message):
    editor.final_result, editor.final_size = result, size
    with pytest.raises(AudioHostError, match=message):
        editor.backend.open_editor()
    assert editor.events[-4:] == ["remove", "frame-clear", "release", "destroy"]
    assert editor.backend.view is editor.backend.window is editor.backend.frame is None


def test_editor_cleanup_releases_the_view_and_parent_even_if_removal_raises(editor):
    backend = editor.backend
    assert backend.open_editor()
    editor.failure = "remove"
    with pytest.raises(AudioHostError, match="removal failed"):
        backend.close_editor()
    assert editor.events[-4:] == ["remove", "frame-clear", "release", "destroy"]
    assert backend.view is backend.window is backend.frame is None
    backend.close_editor()
    assert editor.events.count("release") == 1


def test_wayland_view_negotiates_frame_and_reopens_without_stale_parents(editor, monkeypatch):
    from pyaudiohost.backends import _com, _wayland

    monkeypatch.setattr(vst3.sys, "platform", "linux")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("DISPLAY", raising=False)
    editor.backend.runloop = _com.RunLoop()
    handles = iter((120, 121))
    closed = []
    monkeypatch.setattr(
        _wayland,
        "library",
        lambda: SimpleNamespace(
            pah_wl_create=lambda *args: next(handles),
            pah_wl_proxy=lambda handle, display, kind: handle + display + kind,
            pah_wl_resize=lambda *args: None,
            pah_wl_destroy=closed.append,
        ),
    )
    for handle in (120, 121):
        assert editor.backend.open_editor()
        assert (editor.parent, editor.platform) == (None, b"WaylandSurfaceID")
        frame = editor.backend.frame.pointer
        names = ("frame", "wayland_frame", "runloop", "wayland_host")
        for name in names:
            source = _com.query(frame, name)
            assert source
            try:
                for target in ("unknown", *names):
                    result = _com.query(source, target)
                    expected = (
                        frame
                        if target == "unknown"
                        else editor.backend.frame.interfaces[_com.IDS[target]].pointer
                    )
                    assert result == expected
                    _com.release(result)
            finally:
                _com.release(source)
        interface = editor.backend.frame.interfaces[_com.IDS["wayland_frame"]]
        assert _com.call(interface.pointer, 3, vst3.P, (vst3.P,), (10,)) == handle + 10
        editor.backend.close_editor()
        assert _com.call(interface.pointer, 3, vst3.P, (vst3.P,), (10,)) is None
    assert closed == [120, 121]
