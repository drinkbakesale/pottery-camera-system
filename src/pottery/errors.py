"""Typed errors shared across the system."""

from __future__ import annotations


class PotteryError(Exception):
    """Base class for expected, reportable failures."""


class ConfigError(PotteryError, ValueError):
    """Configuration failed validation."""


class CameraError(PotteryError):
    """A camera operation failed.

    ``reason`` is a short machine-readable slug used for alerts/events;
    ``retryable`` says whether automatic retry with backoff is sensible.
    """

    reason = "camera_error"
    retryable = True

    def __init__(self, message: str = "", *, reason: str | None = None, retryable: bool | None = None):
        super().__init__(message or (reason or self.reason))
        if reason is not None:
            self.reason = reason
        if retryable is not None:
            self.retryable = retryable


class CameraTimeout(CameraError):
    reason = "timeout"


class CameraDisconnected(CameraError):
    reason = "disconnected"


class WakeRequired(CameraError):
    """Camera not reachable over USB: asleep, unpowered or unplugged.

    USB cannot wake a sleeping HERO11; a human (or power cycle) is required.
    """

    reason = "wake_required"


class CameraNotReady(CameraError):
    """Camera is encoding or busy and refuses the operation (e.g. download)."""

    reason = "not_ready"


class CommandRejected(CameraError):
    reason = "command_rejected"


class StorageFull(CameraError):
    reason = "sd_full"
    retryable = False


class ThermalFault(CameraError):
    reason = "overheating"


class AmbiguousIdentity(CameraError):
    reason = "ambiguous_identity"
    retryable = False


class UnsupportedCapability(CameraError):
    reason = "unsupported"
    retryable = False


class TransferPaused(CameraError):
    """Download aborted on purpose so the camera can be controlled."""

    reason = "transfer_paused"


class ResourceExhausted(PotteryError):
    """Local disk space (or reserve) exhausted; work pauses, nothing is purged."""


class MediaInvalid(PotteryError):
    """Downloaded or generated media failed validation."""

    def __init__(self, message: str, *, reason: str = "invalid_media"):
        super().__init__(message)
        self.reason = reason


class AnalysisError(PotteryError):
    """Motion analysis could not produce a trustworthy result (fail closed)."""


class LeaseLost(PotteryError):
    """The job lease was taken by another worker."""


class Deferred(PotteryError):
    """Handler asks the runner to try again later without counting a failure."""

    def __init__(self, reason: str, delay_s: float = 60.0):
        super().__init__(reason)
        self.reason = reason
        self.delay_s = delay_s


class SimulatedCrash(BaseException):
    """Raised by fault injection; derives from BaseException so that no
    ``except Exception`` handler in production code can swallow it."""
