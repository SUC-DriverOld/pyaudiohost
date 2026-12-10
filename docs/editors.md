# Native plugin editors

```python
effect.open_editor()
assert effect.editor_is_open
# The application may continue processing arrays and handling its own UI events.
effect.close_editor()
```

`open_editor()` returns after the view is attached. Each plugin has its own native
OS window in the selected host process. The host does not require the application
to use a particular GUI toolkit or to supply a parent window handle.

## Window implementation

| Platform | Native container | Plugin attachment |
| --- | --- | --- |
| Windows | Win32 window created through pywin32 | HWND |
| macOS | Cocoa NSWindow and NSView through PyObjC | NSView / Audio Unit view controller |
| Linux, Wayland | Native xdg-shell window and a nested Wayland connection | WaylandSurfaceID (VST3) |
| Linux, X11 or XWayland | X11 window created through python-xlib | X11EmbedWindowID (VST3) or X11 window ID (VST2) |

Plugin editors and their containers do not use Tkinter. The standalone player uses
Tkinter for its own controls, which is independent of how plugin views are hosted.
The view inside the container is the plugin's own editor, with the vendor's widgets
and interaction behavior.

macOS AUv2 effects with no native Cocoa view receive a generic parameter editor
built with Cocoa labels and sliders. AUv3 effects use their requested native view
controller. VST2/VST3 effects without an editor report an error from `open_editor()`.

On macOS, plugin workers use Cocoa's accessory activation policy. They can display
and focus native editors without adding a separate application icon to the Dock.
Workers continue servicing Cocoa events and timers when no editor is open.

## Threading and window dragging

Native window creation, event pumping, view attachment, state operations, and
plugin lifecycle calls run on the plugin UI thread. Native mode on macOS uses the application main thread. Audio blocks are serviced
by a separate thread, with lifecycle changes synchronized against processing.

Windows runs a nested message loop while a user holds a title bar, drags a window,
or resizes it. The separate audio thread allows processing to continue during
that loop. VST3 DSP-to-controller parameter updates are queued back to the main
thread rather than invoking UI controller methods from the audio thread.

Operations that need the UI thread, such as opening/closing an editor or saving
state, can wait for a native modal interaction to end. Avoid repeatedly requesting
such operations from an application's audio production path.

## Closing, reopening, and resizing

Closing the title bar removes the editor view but keeps the effect loaded and
processing. `editor_is_open` reflects the window's status. The same handle can
open its editor again later. Closing the plugin or owning chain closes its editor
and releases its instance.

Minimizing a macOS editor preserves its view and settings; restoring it displays
the same editor. A minimized editor still counts as open.

VST3 resize requests are translated to the host container and forwarded to the
view. Support for particular editor dimensions, user resizing, DPI changes, and
multi-monitor behavior also depends on the plugin. These details still require
platform-specific compatibility testing.

In a Wayland session, `open_editor()` prefers native Wayland for VST3 editors that
advertise `WaylandSurfaceID`. Each plug-in gets a connection to the host's nested
Wayland server. Parent surfaces for the editor, menus and dialogs belong to that
connection. A separate thread services the compositor while the editor opens.
The host requests server-side decorations where available. On a desktop that
draws no title bar, use the window manager’s close shortcut or `close_editor()`.

A shared or dedicated bridge opens its own connection using `WAYLAND_DISPLAY`.
If the application has only an inherited `WAYLAND_SOCKET`, use native mode for
Wayland editors, or set a named `WAYLAND_DISPLAY` before starting the bridge.
A bridged VST3 editor that supports X11 can also use `DISPLAY`. Audio processing
works without either display.

VST2 and X11-only VST3 editors require XWayland and a valid `DISPLAY` in a
Wayland session. When the native component is missing or cannot create the
window, a dual-platform VST3 editor can also use XWayland. See
[installation](installation.md#optional-wayland-editor-component) for the native
component. Headless processing can omit `open_editor()`.
