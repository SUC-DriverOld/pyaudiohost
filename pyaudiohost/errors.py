"""Errors reported by the Python bridge and the native plugin host."""


class AudioHostError(RuntimeError):
    """Base exception for host, native plugin, and worker operation failures.

    A recoverable native operation error includes its original type and message
    in the text. Crash and timeout subclasses identify unusable worker handles;
    discard those handles and load new instances before trying again. Invalid
    public arguments can instead raise ValueError.
    """


class HostCrashedError(AudioHostError):
    """The plugin worker exited unexpectedly or its communication channel failed.

    A native plugin crash can cause this error. The worker handle is no longer
    usable; close or discard it and load a fresh instance to recover. This is
    an AudioHostError subclass.
    """


class HostTimeoutError(AudioHostError, TimeoutError):
    """A worker operation exceeded its deadline and the worker was terminated.

    The timed-out handle must be replaced with a new instance. Inherits from
    both AudioHostError and Python's TimeoutError so callers can catch either
    the host-specific failure or a general timeout.
    """


class UnsupportedFormatError(AudioHostError):
    """The requested format or hosting operation is unavailable.

    Used for unrecognized plugin paths and unsupported formats or platforms.
    AAX processing/editor loading is rejected; probe_aax() only inspects module
    metadata. This is an AudioHostError subclass. Errors serialized by a worker
    may arrive as AudioHostError with the original exception name in the text.
    """
