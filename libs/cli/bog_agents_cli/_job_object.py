"""Tie a child process's lifetime to this process on Windows.

`atexit` covers an orderly exit. A parent that is killed (Task Manager, a
closed terminal window, `taskkill /F`) runs no Python at all, so its
`langgraph dev` child kept running, holding its port and the checkpointer.

A job object with `KILL_ON_JOB_CLOSE` moves the guarantee into the kernel: the
child is terminated when the last handle to the job closes, and this process
holds the only one. Processes the child starts later join the same job.

Everything here is best effort. Where job objects are unavailable (not Windows)
or a call fails, `ChildJob.assign` returns `None` and the caller carries on with
the `atexit` hook alone.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


def _kernel32() -> Any:  # noqa: ANN401 — a ctypes WinDLL with typed entry points
    """Return `kernel32` with the job-object entry points declared."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # ty: ignore[unresolved-attribute]
    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _set_limit_flags(k32: Any, job: int, flags: int) -> bool:  # noqa: ANN401
    """Set the job's basic limit flags; `True` on success."""
    import ctypes
    from ctypes import wintypes

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong) for name in ("r", "w", "o", "rt", "wt", "ot")
        ]

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    info = _ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = flags
    return bool(
        k32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
    )


class ChildJob:
    """A job object that kills its member processes when this process goes away."""

    def __init__(self, k32: Any, handle: int) -> None:  # noqa: ANN401
        self._k32 = k32
        self._handle: int | None = handle

    @classmethod
    def assign(cls, process_handle: int) -> ChildJob | None:
        """Put a just-started child into a new kill-on-close job.

        Args:
            process_handle: The child's process handle (`Popen._handle` on Windows).

        Returns:
            The job, or `None` when this is not Windows or any step failed. A
            `None` result changes nothing for the child.
        """
        if sys.platform != "win32":
            return None
        try:
            k32 = _kernel32()
            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return None
            if not _set_limit_flags(
                k32, handle, _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ) or not k32.AssignProcessToJobObject(handle, int(process_handle)):
                # Closing an empty job is harmless; the child was not added.
                k32.CloseHandle(handle)
                return None
        except Exception:
            logger.debug("could not create a job object for the child", exc_info=True)
            return None
        return cls(k32, handle)

    @property
    def active(self) -> bool:
        """Whether this object still holds the job handle."""
        return self._handle is not None

    def release(self) -> bool:
        """Let the members outlive this process (the `/detach` hand-off).

        Clears the kill-on-close limit first, then closes the handle. If the
        limit cannot be cleared the handle is kept open: closing it would kill
        a server the user asked to keep.

        Returns:
            `True` when the members are now independent of this process.
        """
        if self._handle is None:
            return True
        try:
            if not _set_limit_flags(self._k32, self._handle, 0):
                return False
            self._k32.CloseHandle(self._handle)
        except Exception:
            logger.debug("could not release the child's job object", exc_info=True)
            return False
        self._handle = None
        return True

    def close(self) -> None:
        """Close the job handle; any member still running is terminated."""
        if self._handle is None:
            return
        try:
            self._k32.CloseHandle(self._handle)
        except Exception:
            logger.debug("could not close the child's job object", exc_info=True)
        self._handle = None
