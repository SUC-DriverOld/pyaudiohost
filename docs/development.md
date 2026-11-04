# Development and packaging

## Environment

```sh
uv sync --dev
uv run ruff check pyaudiohost examples tests
uv run ruff format --check pyaudiohost examples tests
uv run pytest -m "not hardware"
uv build
```

The development dependency group contains pytest and Ruff. Runtime dependencies
stay focused on NumPy and native platform bridges. Playback/file libraries belong
to the standalone script metadata.

## Test layers

General tests use a real FIFO-style delay model to check array length, leading
latency removal, retained first/last samples, state isolation, ownership, tail
behavior, cancellation, and cleanup. These tests run without commercial plugins.

ABI-helper tests call Python-owned COM vtables through C signatures to validate
identity/refcounts, state streams, typed message attributes, parameter queues, and
run-loop ownership. Worker tests cover startup failure, crashes, timeouts, and
audio requests serviced while a simulated GUI modal loop blocks the main thread.

VST3 lifecycle tests exercise accepted optional processing notifications, declined
bus arrangements with working stereo/mono buffer processing, changed bus counts,
and incompatible layouts. Fault injection also confirms that optional result
allowances do not suppress failures in required setup, processing, or component
state operations.

Multichannel ABI models check wide buses, independent sidechains and outputs,
speaker-mask readback, format rejection, and buffer bounds for VST3, VST2, and AU.
On macOS, installed Pro-Q 4 AU tests cover 6, 8, and 16 channels. Optional compiled
instrument fixtures are selected separately:

```sh
PYAUDIOHOST_TEST_INSTRUMENT_VST3=/path/to/stereo/Fixture.vst3 \
PYAUDIOHOST_TEST_MULTICHANNEL_VST3=/path/to/multibus/Fixture.vst3 \
uv run pytest -q
```

The stereo fixture covers note scheduling and rendering; the multibus fixture must
expose 6-, 2-, and 4-channel outputs. Neither fixture is a runtime dependency.

Native integration tests find locally installed FabFilter Pro-Q 4 and Pro-L 2
binaries, or paths supplied in `PYAUDIOHOST_TEST_PLUGINS` (separated by
`os.pathsep`). They verify actual parameter/state changes, stereo processing,
latency compensation, and retained boundaries. They skip if the named compatible
plugins are unavailable. Supplying arbitrary plugin names does not turn the
FabFilter-specific assertions into generic conformance tests.

Ozone 12 native regressions cover the installed series' optional processing
notification, streaming, state restore, offline rendering, and clean worker exit.
`PYAUDIOHOST_TEST_PLUGINS` can also select their paths. Tests marked `hardware`
include Windows editor close/reopen and clean process exit for Ozone/Maximizer;
run these only in an interactive desktop session:

```sh
uv run pytest tests/test_integration.py -m hardware
```

WaveShell regressions keep multiple native classes at the same module path.
Portable player-catalog tests verify named choices, preserved class IDs, manual module
inspection, and visible shell errors without loading Tk or audio-device libraries.
Native Waves VST3 tests enumerate installed shells and exercise representative
CLA-76 Mono/Stereo, API-2500 Stereo, and NS1 Stereo effects when installed.

GUI and output-device checks are provided by the standalone smoke script:

```sh
uv run --script examples/smoke_plugins.py --editors --drag-test --play
```

`--drag-test` requires Windows. See [examples](examples.md) for what each phase
checks. Avoid opening editors in a headless CI session.

## Packaging checks

The build backend is `setuptools.build_meta`, using the flat `pyaudiohost/`
package layout. Inspect the wheel and sdist after meaningful packaging changes:

- Wheel tag is `py3-none-any`.
- Package source is under `pyaudiohost/`.
- Tests, examples, local audio output, and `py.typed` are absent.
- Runtime metadata includes NumPy and only the applicable native platform bridges.
- Metadata declares `License-Expression: Apache-2.0`.
- The Apache-2.0 license and third-party notices are included in both artifacts.
- The README and detailed documentation guides are included in the source distribution.

Type annotations remain inline for readability; the package does not ship the
optional `py.typed` distribution marker.

## CI and native platform validation

The configured workflow builds/tests on Windows, macOS, and Linux with Python
3.10, 3.12, and 3.14. General tests do not require an installed commercial plugin;
native tests skip when their prerequisites are absent.

Changes to macOS AU/Cocoa or Linux native views still need a real native test run
with appropriate plugins and a desktop. Do not infer GUI/plugin compatibility from
portable unit tests or a successful pure Python wheel build alone.
