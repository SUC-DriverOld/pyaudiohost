# Documentation

pyaudiohost hosts audio effects and instruments and exchanges NumPy arrays with your application.
Start with the short [project overview](../README.md), then choose the relevant guide.

| Guide | Contents |
| --- | --- |
| [Installation](installation.md) | Python, uv, dependencies, and platform prerequisites |
| [Array processing](array-processing.md) | Array shape, streaming blocks, preparation, and latency |
| [Multichannel audio](multichannel.md) | Channel negotiation, surround layouts, sidechains, and separate output buses |
| [Instruments](instruments.md) | MIDI notes, offline score rendering, and the Tk piano example |
| [Offline rendering](rendering.md) | Snapshots, progress callbacks, cancellation, and tails |
| [Native editors](editors.md) | OS windows, threading, resizing, and live adjustment |
| [Parameters and state](parameters-and-state.md) | Normalized parameters, snapshots, restore, and ownership |
| [Discovery](discovery.md) | Search paths, inspection, multiple classes, AU IDs, and AAX probing |
| [Player and smoke checks](examples.md) | Standalone playback, WAV export, and installed plugin checks |
| [API reference](api-reference.md) | Public functions, classes, signatures, and errors |
| [Platform support](platform-support.md) | Format matrix, implementation scope, and verification limits |
| [Architecture](architecture.md) | Process isolation, audio/UI threads, ctypes bridges, and builds |
| [Development](development.md) | Tests, lint, packaging, and CI |
| [Troubleshooting](troubleshooting.md) | Loading failures, editor issues, timeouts, and playback problems |

All examples that create plugin processes must run from an importable Python
script under an `if __name__ == "__main__":` guard. Plugin binaries must match the
operating system and CPU architecture of Python.
