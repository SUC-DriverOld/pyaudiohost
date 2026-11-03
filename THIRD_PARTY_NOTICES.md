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
No Steinberg or Avid SDK headers or proprietary plugin binaries are distributed.

The standalone examples optionally install SoundDevice (MIT) and SoundFile
(BSD-3-Clause). They are not dependencies of the pyaudiohost library.
