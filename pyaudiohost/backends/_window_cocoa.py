"""Cocoa plugin editor containers, backed by PyObjC."""

from __future__ import annotations


class NativeWindow:
    platform_type = b"NSView"

    def __init__(self, title, width, height, on_resize=None):
        import AppKit as A
        import objc

        self.on_resize = on_resize
        self.open = True
        self._A = A
        self._app = A.NSApplication.sharedApplication()
        self._app.setActivationPolicy_(A.NSApplicationActivationPolicyRegular)
        self._app.finishLaunching()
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
        A = self._A
        for _ in range(100):
            event = self._app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                A.NSAnyEventMask, A.NSDate.distantPast(), A.NSDefaultRunLoopMode, True
            )
            if event is None:
                break
            self._app.sendEvent_(event)
        self._app.updateWindows()
        self.open = bool(self._window.isVisible())
        frame = self._window.contentView().frame()
        size = int(frame.size.width), int(frame.size.height)
        if size != self._size and min(size) > 0:
            self._size = size
            if self.on_resize:
                self.on_resize(*size)

    def close(self):
        self.open = False
        self._window.close()
