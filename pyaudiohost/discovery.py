"""Filesystem discovery and bounded plugin inspection in isolated processes."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ._modes import resolve_mode
from ._shared import inspect_bridge
from ._worker import Worker
from .errors import AudioHostError, UnsupportedFormatError


@dataclass(frozen=True)
class PluginDescription:
    """Immutable metadata identifying a native plugin class.

    Parameters
    ----------
    id : str
        Format-specific class or shell-child ID. Treat it as an opaque string;
        it differs from Plugin.id, which identifies an individual live handle.
    name : str
        Native display name.
    path : str
        Plugin path, normally resolved by inspection, or registered AU ID.
        Bundle paths refer to the outer directory.
    format : str
        Format code, normally ``vst2``, ``vst3``, or ``au``.
    vendor : str, default ""
        Vendor name, when reported by the plugin.
    version : str, default ""
        Plugin version, when available.
    is_instrument : bool, default False
        Whether inspection identifies the class as an instrument. Pass MidiNote
        events to Plugin.process() to play instruments that accept note input.

    Notes
    -----
    All constructor parameters are read-only dataclass fields. Pass an instance
    to Plugin or PluginChain.add_plugin() to select the exact native class.
    """

    id: str
    name: str
    path: str
    format: str
    vendor: str = ""
    version: str = ""
    is_instrument: bool = False

    def to_dict(self):
        """Return a new dictionary containing all description fields.

        The result contains plain strings and a boolean, suitable for JSON encoding
        or reconstruction with ``PluginDescription(**data)``.
        """
        return asdict(self)


@dataclass
class ScanResult:
    """Collected plugin metadata, per-candidate errors, and optional AAX reports.

    Parameters
    ----------
    plugins : list of PluginDescription, optional
        Successfully inspected classes in discovery order. Instruments are
        excluded by scan_plugins() unless explicitly requested.
    errors : dict of str to str, optional
        Candidate path or AU query mapped to its host error message. A failed
        candidate does not discard successful results from other candidates.
    aax_reports : dict of str to dict, optional
        AAX candidate paths mapped to probe_aax() reports, populated only when
        AAX probing is requested.

    Notes
    -----
    Constructor parameters are mutable dataclass fields. Each defaults to a
    separate empty container. Results contain metadata, not open plugin handles.
    """

    plugins: list[PluginDescription] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    aax_reports: dict[str, dict[str, Any]] = field(default_factory=dict)


def default_search_paths() -> list[Path]:
    """Return platform search roots plus environment-provided paths.

    Returns
    -------
    list of pathlib.Path
        Standard VST2/VST3 locations, macOS Audio Unit locations, and Windows
        or macOS AAX locations where applicable. VST_PATH and VST3_PATH append
        roots separated by os.pathsep. Duplicate entries are removed while
        preserving order; directories are not required to exist.

    Notes
    -----
    This does not load plugins or read every vendor's installer registry or
    custom DAW settings. Pass explicit roots to find_plugin_paths() for other
    installation locations.
    """
    user = Path.home()
    if sys.platform == "win32":
        common = Path(os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files"))
        programs = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        paths = [
            common / "VST3",
            common / "VST2",
            programs / "VstPlugins",
            programs / "Steinberg/VstPlugins",
            common / "Avid/Audio/Plug-Ins",
        ]
    elif sys.platform == "darwin":
        paths = [
            root / format
            for root in (user / "Library/Audio/Plug-Ins", Path("/Library/Audio/Plug-Ins"))
            for format in ("VST3", "VST", "Components")
        ]
        paths.append(Path("/Library/Application Support/Avid/Audio/Plug-Ins"))
    else:
        paths = [
            user / ".vst3",
            user / ".vst",
            Path("/usr/lib/vst3"),
            Path("/usr/local/lib/vst3"),
            Path("/usr/lib/vst"),
            Path("/usr/local/lib/vst"),
            Path("/usr/lib64/vst"),
            Path("/usr/lib64/vst3"),
        ]
    for name in ("VST_PATH", "VST3_PATH"):
        paths.extend(
            Path(path).expanduser() for path in os.environ.get(name, "").split(os.pathsep) if path
        )
    return list(dict.fromkeys(paths))


def capabilities() -> dict[str, Any]:
    """Describe the formats implemented on the current platform.

    Returns
    -------
    dict
        ``supported_formats`` lists processing formats; ``native_editor_formats``
        lists editor formats; ``probe_only_formats`` lists AAX on Windows/macOS;
        ``default_search_paths`` contains search roots as strings. VST2/VST3 are
        listed on all platforms and AU is added on macOS.

    Notes
    -----
    This reports implementation availability, not installed or licensed plugins,
    device availability, or successful native compatibility validation. No
    plugin code is loaded.
    """
    formats = ["vst2", "vst3"] + (["au"] if sys.platform == "darwin" else [])
    return {
        "supported_formats": formats,
        "native_editor_formats": formats,
        "probe_only_formats": ["aax"] if sys.platform in ("win32", "darwin") else [],
        "default_search_paths": [str(path) for path in default_search_paths()],
    }


def plugin_format(path: str | Path) -> str:
    if str(path).startswith(("au:", "au3:")) or Path(path).suffix.lower() == ".component":
        return "au"
    suffix = Path(path).suffix.lower()
    if suffix == ".aaxplugin":
        return "aax"
    if suffix == ".vst3":
        return "vst3"
    if suffix in (".dll", ".so", ".vst"):
        return "vst2"
    raise UnsupportedFormatError(f"Unrecognized plugin path: {path}")


def find_plugin_paths(paths: Iterable[str | Path] | str | Path | None = None) -> list[Path]:
    """Find candidate plugin files and outer bundles without loading native code.

    Parameters
    ----------
    paths : str, pathlib.Path, iterable of paths, or None, default None
        One file/directory, multiple roots, or None for default_search_paths().
        Home markers are expanded. A candidate itself can be supplied as a root.

    Returns
    -------
    list of pathlib.Path
        Sorted, resolved, deduplicated candidates with recognized platform
        extensions, including AAX candidates. Matching extensions alone do not
        prove that a candidate is a compatible audio plugin.

    Notes
    -----
    Traversal stops at a recognized plugin bundle rather than entering its
    contents. It skips inaccessible entries and is limited to depth 8, a budget
    of 100,000 visited entries, and 4,096 candidates. Registered Audio Units
    outside those roots are enumerated by scan_plugins() on macOS when paths
    is None, not by this filesystem-only function.
    """
    if isinstance(paths, (str, Path)):
        paths = [paths]
    roots = (
        default_search_paths()
        if paths is None
        else [Path(path).expanduser().resolve() for path in paths]
    )
    suffixes = {
        ".vst3",
        ".aaxplugin",
        ".component",
        ".dll" if sys.platform == "win32" else ".vst" if sys.platform == "darwin" else ".so",
    }
    found, visited = set(), set()
    remaining = 100000

    def visit(path, depth):
        nonlocal remaining
        if depth > 8 or remaining <= 0 or len(found) >= 4096:
            return
        remaining -= 1
        try:
            resolved = path.resolve()
            if resolved in visited:
                return
            visited.add(resolved)
            if path.suffix.lower() in suffixes and path.exists():
                found.add(resolved)
            elif path.is_dir():
                for child in path.iterdir():
                    visit(child, depth + 1)
        except OSError:
            return

    for root in roots:
        visit(root, 0)
    return sorted(found)


def inspect_plugin(
    path: str | Path, *, timeout: float = 20.0, bridge_python: str | Path | None = None
) -> list[PluginDescription]:
    """Read all supported plugin-class descriptions from one candidate.

    Parameters
    ----------
    path : str or pathlib.Path
        Outer plugin bundle, single plugin binary, or registered ``au:``/``au3:``
        identifier. On macOS, ``au:system`` enumerates registered Audio Units.
    timeout : float, default 20.0
        Maximum inspection request time in seconds before the worker is terminated.
    bridge_python : str or Path, optional
        Windows x86 Python interpreter for inspecting 32-bit plugins.

    Returns
    -------
    list of PluginDescription
        Descriptions of classes exposed by this candidate, including instruments.
        Multiple descriptions can share one bundle path. No live handle is kept.

    Raises
    ------
    UnsupportedFormatError
        The extension is unrecognized or the candidate is AAX; use probe_aax()
        for AAX module information.
    AudioHostError
        Inspection fails in the disposable worker. HostCrashedError and
        HostTimeoutError identify crashes and deadlines, respectively.

    Notes
    -----
    Native code is loaded only in a disposable worker. Code invoking inspection
    should be protected by the multiprocessing ``__main__`` guard.
    """
    format = plugin_format(path)
    if format == "aax":
        raise UnsupportedFormatError(
            "AAX is reserved for module inspection; use probe_aax(). Audio and GUI hosting are unavailable."
        )
    target = (
        str(path)
        if str(path).startswith(("au:", "au3:"))
        else str(Path(path).expanduser().resolve())
    )
    _, executable = resolve_mode("dedicated", format, target, bridge_python)
    if executable:
        descriptions = inspect_bridge(format, target, executable, timeout)
    else:
        descriptions = Worker(format, target, timeout=timeout, inspection=True).initial
    return [PluginDescription(**item) for item in descriptions]


def probe_aax(path: str | Path, *, timeout: float = 20.0) -> dict[str, Any]:
    """Inspect an AAX module's exports and SDK version in a disposable worker.

    Parameters
    ----------
    path : str or pathlib.Path
        Outer .aaxplugin bundle or a binary resolvable by the AAX backend.
    timeout : float, default 20.0
        Worker inspection timeout in seconds.

    Returns
    -------
    dict
        ``binary_path``, ``module_loaded``, ``found_exports``, ``missing_exports``,
        ``sdk_version``, ``sdk_version_result``, ``sdk_version_valid``, and
        ``audio_processing_available``. Unavailable version fields are None;
        audio_processing_available is always False.

    Raises
    ------
    AudioHostError
        The platform is unsupported, the module cannot be loaded, or the worker
        crashes or times out. AAX probing is implemented on Windows and macOS.

    Notes
    -----
    Probing loads the native module, but does not instantiate an audio processor
    or an editor. An export report is not evidence of standalone AAX hosting.
    """
    return Worker(
        "aax", Path(path).expanduser().resolve(), timeout=timeout, inspection=True
    ).initial


def scan_plugins(
    paths: Iterable[str | Path] | str | Path | None = None,
    *,
    timeout: float = 20.0,
    include_instruments: bool = False,
    probe_aax_plugins: bool = False,
    bridge_python: str | Path | None = None,
) -> ScanResult:
    """Inspect candidates and collect metadata without aborting on host failures.

    Parameters
    ----------
    paths : str, pathlib.Path, iterable of paths, or None, default None
        Search roots or candidates accepted by find_plugin_paths(). None uses
        platform defaults and also enumerates registered Audio Units on macOS.
    timeout : float, default 20.0
        Inspection timeout in seconds for each candidate, not the whole scan.
    bridge_python : str or Path, optional
        Windows x86 Python interpreter for inspecting 32-bit candidates.
    include_instruments : bool, default False
        Include instrument descriptions. Load a selected description and pass
        MidiNote events to Plugin.process() to generate instrument audio.
    probe_aax_plugins : bool, default False
        Probe AAX candidates and store their reports separately. Otherwise AAX
        candidates are skipped; AAX never appears as a processable Plugin.

    Returns
    -------
    ScanResult
        Successful descriptions in ``plugins``, host failure messages keyed by
        candidate/query in ``errors``, and requested AAX reports in ``aax_reports``.

    Notes
    -----
    Scanning is synchronous and uses disposable workers for native inspection.
    It catches AudioHostError per candidate and continues to the next candidate.
    Use a ``__main__`` guard when starting a scan from an application script.
    """
    result = ScanResult()
    options = {"bridge_python": bridge_python} if bridge_python is not None else {}
    for path in find_plugin_paths(paths):
        try:
            if path.suffix.lower() == ".aaxplugin":
                if probe_aax_plugins:
                    result.aax_reports[str(path)] = probe_aax(path, timeout=timeout)
                continue
            result.plugins.extend(
                item
                for item in inspect_plugin(path, timeout=timeout, **options)
                if include_instruments or not item.is_instrument
            )
        except AudioHostError as error:
            result.errors[str(path)] = str(error)
    if paths is None and sys.platform == "darwin":
        try:
            known = {item.id for item in result.plugins}
            result.plugins.extend(
                item
                for item in inspect_plugin("au:system", timeout=timeout)
                if item.id not in known and (include_instruments or not item.is_instrument)
            )
        except AudioHostError as error:
            result.errors["au:system"] = str(error)
    return result
