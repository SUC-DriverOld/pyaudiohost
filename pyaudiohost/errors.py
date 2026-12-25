"""Errors reported by the Python bridge and the native plugin host."""


class AudioHostError(RuntimeError):
    """Base exception for host, native plugin, and worker operation failures.

    A recoverable native operation error includes its original type and message
    in the text. A worker crash invalidates its handles. Timeout recovery depends
    on the hosting mode and whether the request had started. Invalid
    public arguments can instead raise ValueError.
    """


class HostCrashedError(AudioHostError):
    """The plugin worker exited unexpectedly or its communication channel failed.

    A native plugin crash can cause this error. The worker handle is no longer
    usable; close or discard it and load a fresh instance to recover. This is
    an AudioHostError subclass.
    """


class HostTimeoutError(AudioHostError, TimeoutError):
    """A plugin operation exceeded its deadline.

    A native request cancelled while queued leaves the handle usable. An
    in-flight native timeout or a bridge request timeout invalidates the
    affected handle. A shared close timeout terminates its bridge. Callers
    can catch this exception as AudioHostError or Python's TimeoutError.
    """


class UnsupportedFormatError(AudioHostError):
    """The requested format or hosting operation is unavailable.

    Used for unrecognized plugin paths and unsupported formats or platforms.
    AAX processing/editor loading is rejected; probe_aax() only inspects module
    metadata. This is an AudioHostError subclass. Errors serialized by a worker
    may arrive as AudioHostError with the original exception name in the text.
    """
