"""Cocoa plugin editor containers, backed by PyObjC."""

from __future__ import annotations

_application = None


def application(*, in_process=False):
    """Initialize the worker as an editor-capable app without its own Dock icon."""
    global _application
    if _application is None:
        import AppKit as A

        app = A.NSApplication.sharedApplication()
        if not in_process:
            app.setActivationPolicy_(A.NSApplicationActivationPolicyAccessory)
            app.finishLaunching()
        _application = app
    return _application


def pump_events():
    """Service Cocoa even when a loaded plugin has no editor window."""
    import AppKit as A
    import objc

    app = application()
    with objc.autorelease_pool():
        for _ in range(100):
            event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                A.NSAnyEventMask, A.NSDate.distantPast(), A.NSDefaultRunLoopMode, True
            )
            if event is None:
                break
            app.sendEvent_(event)
        app.updateWindows()


class NativeWindow:
    platform_type = b"NSView"

    def __init__(self, title, width, height, on_resize=None):
        import AppKit as A
        import objc

        self.on_resize = on_resize
        self.open = True
        self._app = application()
        self._window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (width, height)), 15, A.NSBackingStoreBuffered, False
        )
        self._window.setReleasedWhenClosed_(False)
        self._window.setTitle_(title)
        self._window.center()
        self._window.makeKeyAndOrderFront_(None)
        self._app.activateIgnoringOtherApps_(True)
        self.parent = objc.pyobjc_id(self._window.contentView())
        self.handle = objc.pyobjc_id(self._window)
        self._size = (width, height)

    def resize(self, width, height):
        if 0 < width < 16384 and 0 < height < 16384 and (width, height) != self._size:
            self._size = width, height
            self._window.setContentSize_((width, height))

    def set_view(self, view):
        self._window.setContentView_(view)

    def pump(self):
        pump_events()
        if not self.open:
            return
        self.open = bool(self._window.isVisible() or self._window.isMiniaturized())
        frame = self._window.contentView().frame()
        size = int(frame.size.width), int(frame.size.height)
        if size != self._size and min(size) > 0:
            self._size = size
            if self.on_resize:
                self.on_resize(*size)

    def close(self):
        self.open = False
        self._window.close()
