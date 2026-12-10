"""Authenticated loopback transport for the current or an external Python."""

from __future__ import annotations

import json
import math
import multiprocessing
import os
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from multiprocessing.connection import Client, Connection, answer_challenge, deliver_challenge

from ._modes import _host_arch
from .errors import AudioHostError, HostTimeoutError

_PROTOCOL = ("pyaudiohost.bridge", 1)
_KEY_SIZE = 32


def _abi():
    return sys.platform, _host_arch(), struct.calcsize("P") * 8


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HostTimeoutError("Plugin bridge startup timed out")
    return remaining


def _accept(listener, process, deadline):
    while True:
        if process.poll() is not None:
            raise AudioHostError(
                f"Bridge interpreter {process.args[0]!r} exited during startup (code {process.returncode}); check its pyaudiohost installation"
            )
        listener.settimeout(min(0.1, _remaining(deadline)))
        try:
            peer, _ = listener.accept()
        except TimeoutError:
            continue
        peer.setblocking(True)
        return peer


def _handshake(peer, key, expected_abi, deadline):
    expired = threading.Event()

    def interrupt():
        expired.set()
        try:
            peer.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    alarm = threading.Timer(_remaining(deadline), interrupt)
    alarm.daemon = True
    control = Connection(peer.dup().detach())
    try:
        alarm.start()
        try:
            deliver_challenge(control, key)
            answer_challenge(control, key)
            hello = control.recv()
            if hello != (*_PROTOCOL, *expected_abi):
                raise AudioHostError(f"Incompatible bridge protocol or architecture: {hello!r}")
            control.send("start")
            if control.recv() != "ready":
                raise AudioHostError("Plugin bridge did not confirm startup")
        finally:
            alarm.cancel()
            alarm.join()
        return control
    except BaseException as error:
        control.close()
        if expired.is_set():
            raise HostTimeoutError("Plugin bridge handshake timed out") from error
        raise


class _FrozenBridgeProcess:
    """Expose the subprocess operations used by the bridge pool."""

    def __init__(self, port, key):
        self.args = (sys.executable, "--multiprocessing-fork")
        self._process = multiprocessing.get_context("spawn").Process(
            target=_main, args=(port, key), name="pyaudiohost bridge", daemon=True
        )
        self._process.start()

    @property
    def pid(self):
        return self._process.pid

    @property
    def returncode(self):
        return self._process.exitcode

    def poll(self):
        return self.returncode

    def kill(self):
        self._process.kill()

    def wait(self, timeout=None):
        self._process.join(timeout)
        code = self.returncode
        if code is None:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return code


def _current_interpreter_bootstrap(directory):
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    paths = [package_root]
    for entry in tuple(sys.path):
        if isinstance(entry, str):
            # Resolve the caller's current-directory entry before starting the child.
            absolute = os.path.abspath(entry)
            if os.path.normcase(absolute) != os.path.normcase(package_root):
                paths.append(absolute)

    filename = os.path.join(directory, "paths.json")
    with open(filename, "w", encoding="utf-8") as stream:
        json.dump(paths, stream)
    bootstrap = (
        "import json, sys\n"
        "with open(sys.argv.pop(1), encoding='utf-8') as stream:\n"
        "    sys.path[:] = json.load(stream)\n"
        "from pyaudiohost._bridge import _main\n"
        "_main()\n"
    )
    return ["-I", "-c", bootstrap, filename]


def launch_bridge(executable, timeout):
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Bridge startup timeout must be finite and positive")
    deadline = time.monotonic() + timeout
    python = sys.executable if executable is None else os.fspath(executable)
    expected_abi = _abi() if executable is None else ("win32", "x86", 32)
    key = secrets.token_bytes(_KEY_SIZE)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        process = None
        try:
            with ExitStack() as startup:
                if executable is None and getattr(sys, "frozen", False):
                    process = _FrozenBridgeProcess(port, key)
                else:
                    if executable is None:
                        directory = startup.enter_context(
                            tempfile.TemporaryDirectory(prefix="pyaudiohost-")
                        )
                        bootstrap_args = _current_interpreter_bootstrap(directory)
                    else:
                        # The foreign interpreter owns its package, user site, and native dependencies.
                        bootstrap_args = [
                            "-E",
                            "-c",
                            (
                                "import sys; sys.path[:] = [p for p in sys.path if p]; "
                                "import runpy; runpy.run_module('pyaudiohost._bridge', run_name='__main__')"
                            ),
                        ]
                    process = subprocess.Popen(
                        [python, *bootstrap_args, str(port)], stdin=subprocess.PIPE
                    )
                    with process.stdin as bootstrap:
                        bootstrap.write(key)
                with _accept(listener, process, deadline) as peer:
                    control = _handshake(peer, key, expected_abi, deadline)
                return process, control
        except BaseException:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait()
            raise


def _main(port=None, key=None):
    from ._worker import _prepare_bridge_environment

    _prepare_bridge_environment()
    if key is None:
        key = sys.stdin.buffer.read(_KEY_SIZE)
    if len(key) != _KEY_SIZE:
        raise AudioHostError("Incomplete plugin bridge credentials")
    if port is None:
        port = int(sys.argv[1])
    with Client(("127.0.0.1", port), family="AF_INET", authkey=key) as control:
        control.send((*_PROTOCOL, *_abi()))
        if control.recv() != "start":
            raise AudioHostError("Plugin bridge startup rejected")
        from ._shared import serve_bridge

        control.send("ready")
        serve_bridge(control)
    if sys.platform == "win32":
        import win32api

        win32api.TerminateProcess(win32api.GetCurrentProcess(), 0)


if __name__ == "__main__":
    _main()
