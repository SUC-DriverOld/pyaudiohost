# Third-party notices

pyaudiohost is distributed under the Apache License, Version 2.0. See [LICENSE](LICENSE).
Third-party dependencies and plugin SDKs retain their respective licenses.

The package uses NumPy (BSD-3-Clause), pywin32 on Windows, python-xlib
(LGPL-2.1-or-later) on Linux, and PyObjC (MIT) / Rubicon Objective-C
(BSD-3-Clause) on macOS. pywin32 includes multiple notices; consult its
distribution for the licenses of individual components.
These packages are installed as dependencies;
their source and binary distributions retain their own license notices.

VST2 and VST3 interface identifiers and ABI signatures describe Steinberg plugin
interfaces. Apple Audio Unit calls follow the public AudioToolbox APIs.
The optional Linux Wayland component includes adapted client context and surface
delegate sources from Steinberg's MIT-licensed VST3 editor host at revision
`586dc5e6c8012c3e4b01c79389375cbe96bdb1da`. Its license is included in
[native/wayland/sdk/LICENSE.txt](native/wayland/sdk/LICENSE.txt). The component
links CCL Software Licensing GmbH's Wayland Server Delegate at revision
`86c32c61f0c861448635c041da5c343ce097ccff`, with local resource-lifetime
fixes. The CMake install includes both licenses alongside the component.

The standalone examples optionally install SoundDevice (MIT) and SoundFile
(BSD-3-Clause). They are not dependencies of the pyaudiohost library.
