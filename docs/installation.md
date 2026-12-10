# Installation

## Python and uv

Use Python 3.10 or newer. From the repository root:

```sh
uv sync --dev
uv run python -c "import pyaudiohost; print(pyaudiohost.__version__)"
```

`uv sync --dev` creates the project environment, installs this checkout as an
editable package, and includes pytest and Ruff. To add the checkout to a separate
uv application, run this command in that application's directory:

```sh
uv add /absolute/path/to/pyaudiohost
```

For an existing activated environment, `python -m pip install .` also works.

## Runtime dependencies

| Dependency | Installed where | Purpose |
| --- | --- | --- |
| NumPy | All platforms | Channel buffers and the public array interface |
| pywin32 | Windows | Native Win32 windows, messages, and COM thread initialization |
| python-xlib | Linux | X11 window creation and native editor event handling |
| PyObjC Cocoa framework | macOS | NSApplication, NSWindow, native editor views, and generic AU controls |
| Rubicon ObjC | macOS | Objective-C completion blocks for asynchronous Audio Unit operations |

The package uses the Python standard library for `ctypes`, multiprocessing,
threading, and serialization. It does not depend on Pedalboard, SoundDevice,
SoundFile, or SciPy. It does not perform file decoding, file encoding, device
playback, or sample rate conversion.

The standalone player declares its own SoundDevice and SoundFile dependencies.
`uv run --script examples/player.py` resolves those independently using the
script's inline dependency metadata.

## Frozen applications

When packaging a host with PyInstaller, call `multiprocessing.freeze_support()`
in the executable entry point before initializing the GUI or loading plugins.
This lets the executable start a worker for shared and dedicated processing.

```python
if __name__ == "__main__":
    from multiprocessing import freeze_support

    freeze_support()
    from my_application import main

    main()
```

A shared bridge using the host interpreter inherits the host's Python search
paths at startup. An external 32-bit bridge uses its own installed package and dependencies.

## Native platform requirements

On Windows, the editor container uses Win32 through pywin32. On macOS, it uses
Cocoa through PyObjC. Linux VST3 editors can use native Wayland with the optional
component below. X11 editors use python-xlib and require a valid `DISPLAY`.
Tkinter is used only by the standalone player, not by plugin editor containers.
A Linux Python installation may need a separate Tk package to run that player.

Headless array processing does not create an editor window. The plugin itself
may still have platform, graphics, licensing, or session requirements.

Install compatible plugin binaries yourself. The Python package does not bundle
plugins, plugin licenses, or vendor SDKs. Windows x64 applications can use a 32-bit Python bridge for x86 plugins. Configure the bridge as described in the [loading modes guide](../README.md#plugin-loading-modes). See [platform support](platform-support.md) for format limitations.

## Optional Wayland editor component

Build the Linux shared library once from the repository or the source distribution.
The Python wheel can be installed independently. For Ubuntu 24.04, install the
build prerequisites and run these commands from the source root:

```sh
sudo apt install build-essential cmake git pkg-config libwayland-dev libwayland-bin wayland-protocols
cmake -S native/wayland -B build/wayland -DCMAKE_BUILD_TYPE=Release
cmake --build build/wayland --parallel
sudo cmake --install build/wayland
sudo ldconfig
```

CMake fetches a pinned revision of Wayland Server Delegate. A user-local install
can set `-DCMAKE_INSTALL_PREFIX="$HOME/.local" -DCMAKE_INSTALL_LIBDIR=lib`
during configuration, omit sudo for installation, and add `$HOME/.local/lib`
to `LD_LIBRARY_PATH` before starting Python. The dynamic loader must be able to
find `libpyaudiohost-wayland.so.1` in the process hosting the editor. A Wayland
session and a Wayland-capable VST3 editor can then use the regular
`open_editor()` call in all three hosting modes.

## Plugin bundle paths

Pass the **outer bundle directory** to `load_plugin()`, `PluginChain`, or
`inspect_plugin()`. A bundle is a directory whose name ends in a plugin extension;
the same extension can also identify a single-file plugin.

For example, with this Windows VST3 bundle:

```text
C:/Program Files/Common Files/VST3/Effect.vst3/
    Contents/
        x86_64-win/
            Effect.vst3
```

Use:

```python
plugin_path = r"C:\Program Files\Common Files\VST3\Effect.vst3"
```

The host resolves the compatible binary in the bundle. Do not append
`Contents/x86_64-win/Effect.vst3`. On macOS, point to the outer `.vst3`, `.vst`, or
`.component` directory; on Linux, point to the outer VST3 bundle directory. For a
single-file Windows VST2 `.dll`, Linux VST2 `.so`, or single-file VST3, use that
file's path directly. Selecting **Plugin bundle** in the example player chooses
the outer directory.

## Distribution builds

```sh
uv build
```

Setuptools builds a pure Python `py3-none-any` wheel and a source distribution.
The build uses setuptools and the Python package sources directly. The host loads
native third-party plugin binaries at runtime.

Examples and tests are repository tools and are excluded from the installed
package. The source distribution includes these documentation guides.
