"""Plugin architecture selection, process ownership and instance lifetime."""

import os
import struct
import sys
from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest

from pyaudiohost import AudioHostError, Plugin, PluginChain, _modes, inspect_plugin, scan_plugins


def pe(path, machine):
    header = bytearray(512)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 60, 128)
    header[128:132] = b"PE\0\0"
    struct.pack_into("<H", header, 132, machine)
    path.write_bytes(header)
    return path


@pytest.fixture
def windows_x64(monkeypatch):
    monkeypatch.setattr(_modes.sys, "platform", "win32")
    monkeypatch.setattr(_modes, "_host_arch", lambda: "x86_64")
    monkeypatch.delenv("PYAUDIOHOST_BRIDGE_PYTHON", raising=False)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("native", "native"),
        ("automatic", "native"),
        ("separate", "separate"),
        ("dedicated", "dedicated"),
    ],
)
def test_compatible_pe(windows_x64, tmp_path, requested, expected):
    plugin = pe(tmp_path / "effect.dll", 0x8664)
    assert _modes.resolve_mode(requested, "vst2", plugin, None) == (expected, None)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [("automatic", "separate"), ("separate", "separate"), ("dedicated", "dedicated")],
)
def test_foreign_bundle(windows_x64, tmp_path, requested, expected):
    bundle = tmp_path / "EQ.vst3"
    folder = bundle / "Contents/x86-win"
    folder.mkdir(parents=True)
    pe(folder / "EQ.vst3", 0x14C)
    bridge = pe(tmp_path / "python.exe", 0x14C)
    assert _modes.resolve_mode(requested, "vst3", bundle, bridge) == (
        expected,
        str(bridge.resolve()),
    )


def test_bridge_configuration(windows_x64, tmp_path, monkeypatch):
    plugin = pe(tmp_path / "effect.dll", 0x14C)
    bridge = pe(tmp_path / "python32.exe", 0x14C)
    with pytest.raises(AudioHostError):
        _modes.resolve_mode("native", "vst2", plugin, bridge)
    with pytest.raises(AudioHostError, match="32-bit"):
        _modes.resolve_mode("automatic", "vst2", plugin, None)
    monkeypatch.setenv("PYAUDIOHOST_BRIDGE_PYTHON", str(bridge))
    assert _modes.resolve_mode("automatic", "vst2", plugin, None) == ("separate", str(bridge))
    with pytest.raises(AudioHostError):
        _modes.resolve_mode("automatic", "vst2", plugin, pe(tmp_path / "wrong.exe", 0x8664))
    with pytest.raises(ValueError):
        _modes.resolve_mode("unknown", "vst2", plugin, None)


@pytest.mark.parametrize("environment", [True, False], ids=["environment", "relative-path"])
def test_clone_retains_resolved_interpreter(windows_x64, tmp_path, monkeypatch, environment):
    target = pe(tmp_path / "effect.dll", 0x14C)
    interpreter = pe(tmp_path / "python32.exe", 0x14C)
    opened = []

    class Worker:
        def __init__(self, format, path, plugin_id, *, timeout, executable, dedicated):
            opened.append(executable)
            self.initial = {"id": "vst2:01", "name": "Effect", "path": str(path), "format": format}
            self.timeout = timeout

        def request(self, op, *args, **kwargs):
            return {"save_state": b"state", "load_state": None, "prepare": {}}[op]

        def close(self):
            pass

    monkeypatch.setattr(sys.modules[Plugin.__module__], "SharedWorker", Worker)
    monkeypatch.chdir(tmp_path)
    if environment:
        monkeypatch.setenv("PYAUDIOHOST_BRIDGE_PYTHON", interpreter.name)
    with Plugin(
        target, mode="automatic", bridge_python=None if environment else interpreter.name
    ) as source:
        monkeypatch.delenv("PYAUDIOHOST_BRIDGE_PYTHON", raising=False)
        monkeypatch.chdir(tmp_path.parent)
        with source.clone() as clone:
            assert source.bridge_python == clone.bridge_python == str(interpreter)
    assert opened == [str(interpreter), str(interpreter)]


@pytest.fixture
def installed_eq():
    eq = Path(r"C:\Program Files\Common Files\VST3\FabFilter\FabFilter Pro-Q 4.vst3")
    if sys.platform != "win32" or not eq.exists():
        pytest.skip("requires the Windows FabFilter Pro-Q 4 integration fixture")
    return eq


def check_stereo(plugin):
    plugin.prepare(48000, 127, 2)
    signal = np.linspace(-0.25, 0.25, 127, dtype=np.float32)
    block = np.stack((signal, -signal))
    np.testing.assert_allclose(plugin.process(block), block, atol=1e-6, rtol=0)


@pytest.mark.parametrize(
    ("requested", "effective"),
    [
        (None, "native"),
        ("automatic", "native"),
        ("separate", "separate"),
        ("dedicated", "dedicated"),
    ],
)
def test_instance_loading_and_lifetime(installed_eq, requested, effective):
    options = {} if requested is None else {"mode": requested}
    with Plugin(installed_eq, **options) as survivor:
        assert survivor.mode == (requested or "native")
        assert survivor.effective_mode == effective
        with Plugin(installed_eq, **options) as other:
            if effective in ("separate", "dedicated"):
                pids = (survivor._worker._process.pid, other._worker._process.pid)
                assert os.getpid() not in pids
                assert (pids[0] == pids[1]) == (effective == "separate")
            check_stereo(other)
        check_stereo(survivor)


def test_chain_inheritance(monkeypatch, tmp_path):
    created = []

    class RecordingPlugin:
        def __init__(self, path, *, plugin_id=None, mode="native", bridge_python=None):
            created.append((path, plugin_id, mode, bridge_python))

        def prepare(self, *args, **kwargs):
            pass

        def close(self):
            pass

    monkeypatch.setattr(sys.modules[PluginChain.__module__], "Plugin", RecordingPlugin)
    bridge = tmp_path / "python32.exe"
    with PluginChain(["one.dll"], mode="separate", bridge_python=bridge) as chain:
        chain.add_plugin("two.dll", mode="dedicated")
        chain.add_plugin("three.dll", plugin_id="third", bridge_python="other.exe")
    assert created == [
        ("one.dll", None, "separate", bridge),
        ("two.dll", None, "dedicated", bridge),
        ("three.dll", "third", "separate", "other.exe"),
    ]


def test_installed_x86_bridge(monkeypatch, tmp_path):
    if sys.platform != "win32" or _modes._host_arch() != "x86_64":
        pytest.skip("requires Windows x64 Python")
    path = os.environ.get("PYAUDIOHOST_TEST_X86_STEREO_EFFECT")
    if not path or not os.environ.get("PYAUDIOHOST_BRIDGE_PYTHON"):
        pytest.skip("requires an installed x86 effect and bridge interpreter")
    bridge_python = os.environ["PYAUDIOHOST_BRIDGE_PYTHON"]
    descriptions = inspect_plugin(path)
    assert descriptions
    scan = scan_plugins([path], include_instruments=True)
    assert not scan.errors and scan.plugins == descriptions
    with Plugin(path, mode="automatic") as plugin:
        assert plugin.effective_mode == "separate"
        plugin.prepare(48000, 127, 2)
        output = plugin.process(np.ones((2, 127), np.float32))
        assert output.shape == (2, 127) and np.isfinite(output).all()

    with PluginChain() as chain:
        original = chain.add_plugin(path, mode="automatic")
        assert original.bridge_python == str(Path(bridge_python).resolve())
        monkeypatch.delenv("PYAUDIOHOST_BRIDGE_PYTHON")
        with PluginChain() as borrowed:
            interpreter = Path(original.bridge_python)
            monkeypatch.chdir(interpreter.parent)
            borrowed.add_plugin(original, bridge_python=interpreter.name)
        monkeypatch.chdir(tmp_path)
        with original.clone() as clone:
            assert clone.bridge_python == original.bridge_python
        assert chain.render(np.zeros((2, 128), np.float32), tail_seconds=0).shape == (2, 128)
        chain.load_state(chain.save_state())
        (restored,) = chain.plugins
        assert (
            original.closed and restored.id == original.id and restored.effective_mode == "separate"
        )
        assert np.isfinite(chain.process(np.ones((2, 127), np.float32))).all()


def test_shared_crash_invalidates_group_and_allows_replacement(installed_eq):
    from pyaudiohost import HostCrashedError

    with PluginChain(mode="separate") as left, PluginChain(mode="separate") as right:
        first = left.add_plugin(installed_eq)
        second = right.add_plugin(installed_eq)
        process = first._worker._process
        assert second._worker._process.pid == process.pid
        process.kill()
        process.wait(timeout=5)
        assert first.closed and second.closed
        with pytest.raises(HostCrashedError):
            first.parameters()
        with Plugin(installed_eq, mode="separate") as replacement:
            assert replacement._worker._process.pid != process.pid
            check_stereo(replacement)


def test_mixed_chain_restore_and_borrowed_instance(installed_eq):
    import json

    with Plugin(installed_eq, mode="separate") as live, PluginChain(mode="dedicated") as chain:
        assert chain.add_plugin(live) is live
        with pytest.raises(ValueError):
            chain.add_plugin(live, mode="native")
        chain.add_plugin(installed_eq)
        saved = json.loads(chain.save_state())
        assert [entry["mode"] for entry in saved["plugins"]] == ["separate", "dedicated"]
        chain.load_state(saved)
        assert [p.mode for p in chain.plugins] == ["separate", "dedicated"]
        assert not live.closed
        saved["plugins"].pop()
        saved["plugins"][0].pop("mode")
        chain.load_state(saved)
        assert chain.plugins[0].mode == "dedicated"


def test_native_worker_threads(monkeypatch):
    import threading

    from pyaudiohost import _native

    calls = {}

    def record(op):
        calls[op] = os.getpid(), threading.get_ident()

    class Backend:
        description: ClassVar[dict] = {}
        window = None

        def timing(self):
            return {}

        def idle(self):
            pass

        def probe(self):
            record("ui")

        def process(self, block):
            record("audio")
            return block

        def close(self):
            record("close")

    def load(*args):
        record("load")
        return Backend()

    monkeypatch.setattr(_native, "_backend", load)
    worker = _native.NativeWorker("vst2", "unused")
    try:
        worker.request("probe")
        worker.request("process", np.zeros((2, 8), np.float32))
    finally:
        worker.close()
    assert {pid for pid, _ in calls.values()} == {os.getpid()}
    assert calls["load"] == calls["ui"] == calls["close"]
    assert calls["audio"] != calls["ui"]
    if sys.platform == "darwin":
        assert calls["ui"][1] == threading.main_thread().ident


def test_universal_vst3_selects_second_slice(tmp_path, monkeypatch):
    import plistlib

    bundle = tmp_path / "Universal.vst3"
    binary = bundle / "Contents/MacOS/Universal"
    binary.parent.mkdir(parents=True)
    (bundle / "Contents/Info.plist").write_bytes(
        plistlib.dumps({"CFBundleExecutable": binary.name})
    )
    header = bytearray(48)
    struct.pack_into(">II", header, 0, 0xCAFEBABE, 2)
    struct.pack_into(">I", header, 8, 0x01000007)
    struct.pack_into(">I", header, 28, 0x0100000C)
    binary.write_bytes(header)
    monkeypatch.setattr(_modes.sys, "platform", "darwin")
    monkeypatch.setattr(_modes, "_host_arch", lambda: "arm64")
    assert _modes._plugin_arches("vst3", bundle) == {"x86_64", "arm64"}
    assert _modes.resolve_mode("automatic", "vst3", bundle) == ("native", None)


def test_linux_bundle_uses_the_interpreter_elf_architecture(tmp_path, monkeypatch):
    from pyaudiohost.backends._common import bundle_binary

    bundle = tmp_path / "Effect.vst3"
    for folder, elf_class, machine in (("armv7l", 1, 40), ("aarch64", 2, 183), ("x86_64", 2, 62)):
        member = bundle / "Contents" / f"{folder}-linux" / "Effect.so"
        member.parent.mkdir(parents=True)
        header = bytearray(64)
        header[:7] = b"\x7fELF" + bytes((elf_class, 1, 1))
        struct.pack_into("<H", header, 18, machine)
        member.write_bytes(header)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(_modes, "_host_arch", lambda: "arm")
    assert _modes.resolve_mode("automatic", "vst3", bundle) == ("native", None)
    selected = bundle / "Contents/armv7l-linux/Effect.so"
    assert bundle_binary(bundle, "vst3") == selected
    selected.unlink()
    with pytest.raises(AudioHostError, match="Linux binary for arm"):
        _modes.resolve_mode("automatic", "vst3", bundle)
