"""Cocoa worker policy and minimized/closed editor lifecycle."""

import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from pyaudiohost.backends import _window_cocoa as cocoa


@pytest.fixture
def native_app(monkeypatch):
    policies = []
    events = []
    window = SimpleNamespace(
        setReleasedWhenClosed_=lambda value: None,
        setTitle_=lambda value: None,
        center=lambda: None,
        makeKeyAndOrderFront_=lambda sender: None,
        contentView=lambda: SimpleNamespace(
            frame=lambda: SimpleNamespace(size=SimpleNamespace(width=640, height=480))
        ),
        isVisible=lambda: False,
        isMiniaturized=lambda: True,
        close=lambda: events.append("close"),
    )
    app = SimpleNamespace(
        setActivationPolicy_=policies.append,
        finishLaunching=lambda: events.append("launch"),
        activateIgnoringOtherApps_=lambda value: None,
        nextEventMatchingMask_untilDate_inMode_dequeue_=lambda *args: None,
        updateWindows=lambda: events.append("pump"),
    )
    monkeypatch.setitem(
        sys.modules,
        "AppKit",
        SimpleNamespace(
            NSApplication=SimpleNamespace(sharedApplication=lambda: app),
            NSApplicationActivationPolicyAccessory=1,
            NSWindow=SimpleNamespace(
                alloc=lambda: SimpleNamespace(
                    initWithContentRect_styleMask_backing_defer_=lambda *args: window
                )
            ),
            NSBackingStoreBuffered=2,
            NSAnyEventMask=-1,
            NSDate=SimpleNamespace(distantPast=lambda: None),
            NSDefaultRunLoopMode="default",
        ),
    )
    monkeypatch.setitem(
        sys.modules, "objc", SimpleNamespace(pyobjc_id=id, autorelease_pool=nullcontext)
    )
    monkeypatch.setattr(cocoa, "_application", None)
    return SimpleNamespace(window=window, policies=policies, events=events)


def test_worker_and_reopened_editors_keep_accessory_activation_policy(native_app):
    cocoa.application()
    for _ in range(2):
        editor = cocoa.NativeWindow("Effect", 640, 480)
        editor.close()
    assert native_app.policies == [1]
    assert native_app.events.count("launch") == 1


def test_minimizing_editor_keeps_it_open_until_the_window_is_closed(native_app):
    editor = cocoa.NativeWindow("Effect", 640, 480)
    editor.pump()
    assert editor.open
    native_app.window.isMiniaturized = lambda: False
    native_app.window.isVisible = lambda: True
    editor.pump()
    assert editor.open
    native_app.window.isVisible = lambda: False
    editor.pump()
    assert not editor.open


def test_cocoa_events_can_be_pumped_without_creating_a_window(native_app):
    cocoa.pump_events()
    assert native_app.events == ["launch", "pump"]
