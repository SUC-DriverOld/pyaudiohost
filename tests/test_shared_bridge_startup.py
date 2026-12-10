import subprocess
import sys

from pyaudiohost import _bridge


def test_bridge_uses_loaded_package_and_runtime_dependency_path(tmp_path, monkeypatch):
    package = tmp_path / "loaded" / "pyaudiohost"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    module = package / "_bridge.py"
    module.write_text(
        "def _main():\n    from host_runtime_module import marker\n"
        "    from cwd_module import suffix\n    print(marker + suffix)\n",
        encoding="utf-8",
    )
    deps = tmp_path / "host libraries"
    deps.mkdir()
    (deps / "host_runtime_module.py").write_text("marker = 'loaded'\n", encoding="utf-8")
    host_cwd = tmp_path / "working"
    host_cwd.mkdir()
    (host_cwd / "cwd_module.py").write_text("suffix = '-cwd'\n")
    monkeypatch.chdir(host_cwd)
    (tmp_path / "pyaudiohost.py").write_text("raise RuntimeError('shadow package')")
    monkeypatch.setattr(_bridge, "__file__", str(module))
    monkeypatch.setattr(sys, "path", ["", str(tmp_path), str(deps), *sys.path])
    args = _bridge._current_interpreter_bootstrap(tmp_path)
    run = subprocess.run(
        [sys.executable, *args, "54321"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert run.stdout.strip() == "loaded-cwd"


def test_frozen_application_uses_multiprocessing_spawn(monkeypatch):
    from unittest.mock import Mock

    import pytest

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    context = Mock()
    child = context.Process.return_value
    child.exitcode = 1
    get_context = Mock(return_value=context)
    monkeypatch.setattr(_bridge.multiprocessing, "get_context", get_context)
    monkeypatch.setattr(_bridge.subprocess, "Popen", Mock(side_effect=AssertionError))
    with pytest.raises(_bridge.AudioHostError, match="exited during startup"):
        _bridge.launch_bridge(None, 5)
    get_context.assert_called_once_with("spawn")
    assert context.Process.call_args.kwargs["target"] is _bridge._main
    child.start.assert_called_once_with()
    child.join.assert_called_once_with(None)
