"""End a child process when this process disappears, on Linux and macOS.

`atexit` covers an orderly exit. A parent that is killed (`kill -9`, the OOM
killer, a closed terminal that takes the session down hard) runs no Python at
all, so its `langgraph dev` child kept running, holding its port and the
checkpointer. `_job_object` closes that gap on Windows; this is the POSIX half.

There is no job object here, and Linux's `PR_SET_PDEATHSIG` fires when the
*thread* that spawned the child ends and cannot be undone from outside, which
rules out `/detach`. So a small watcher process holds the read end of a pipe
whose only write end is in this process:

- this process dies, by any means: the kernel closes the write end, the watcher
  reads end-of-file and stops the child (SIGTERM, then SIGKILL after a grace
  period, the same ladder `ServerProcess.stop` uses);
- this process writes one byte (`release`): the watcher exits and leaves the
  child alone. A normal stop and `/detach` both do that first.

The watcher signals a process id it did not start, so it never signals one it
cannot identify: it records the child's start time when it begins and does
nothing unless the process holding that id still has it. If the start time
cannot be read at all, it exits at once.

Everything here is best effort. On Windows, or when the watcher cannot be
started, `ParentWatch.start` returns `None` and the caller carries on with the
`atexit` hook alone.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess  # noqa: S404
import sys

logger = logging.getLogger(__name__)

_RELEASE = b"r"

# Runs under `python -I -S -c`: standard library only, no site packages.
_WATCHER = r"""
import os, signal, sys, time

fd, pid, grace = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])


def born(pid):
    try:
        with open("/proc/%d/stat" % pid, "rb") as handle:
            return handle.read().rsplit(b")", 1)[1].split()[19]
    except (OSError, IndexError):
        pass
    try:
        import subprocess

        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True, timeout=10, check=False,
        ).stdout.strip()
    except Exception:
        return None
    return out or None


started = born(pid)
if started is None:
    sys.exit(0)
for name in ("SIGINT", "SIGTERM", "SIGHUP"):
    signal.signal(getattr(signal, name), signal.SIG_IGN)
try:
    released = os.read(fd, 1)
except OSError:
    sys.exit(0)
if released or born(pid) != started:
    sys.exit(0)
try:
    os.kill(pid, signal.SIGTERM)
except OSError:
    sys.exit(0)
deadline = time.monotonic() + grace
while time.monotonic() < deadline:
    if born(pid) != started:
        sys.exit(0)
    time.sleep(0.2)
try:
    os.kill(pid, signal.SIGKILL)
except OSError:
    pass
"""


class ParentWatch:
    """A watcher that stops one child if this process disappears."""

    def __init__(self, write_fd: int, watcher: subprocess.Popen[bytes]) -> None:
        self._write_fd: int | None = write_fd
        self._watcher = watcher

    @classmethod
    def start(
        cls, child_pid: int, *, grace_seconds: float = 10.0
    ) -> ParentWatch | None:
        """Start watching for this process's death on behalf of `child_pid`.

        Args:
            child_pid: The process to stop if this process disappears.
            grace_seconds: How long the child gets between SIGTERM and SIGKILL.

        Returns:
            The watch, or `None` on Windows, for an invalid pid, or when the
            watcher could not be started.
        """
        if sys.platform == "win32" or child_pid <= 0:
            return None
        read_fd = write_fd = -1
        try:
            read_fd, write_fd = os.pipe()
            watcher = subprocess.Popen(  # noqa: S603 — fixed argv, our own interpreter
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    _WATCHER,
                    str(read_fd),
                    str(child_pid),
                    str(grace_seconds),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(read_fd,),
                # Its own session: a signal sent to this process's group, or a
                # terminal hang-up, must not take the watcher down with it.
                start_new_session=True,
            )
        except (OSError, ValueError):
            logger.debug("Could not start the parent watcher", exc_info=True)
            for fd in (read_fd, write_fd):
                if fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(fd)
            return None
        # Only the watcher may hold the read end, and only this process the
        # write end (`os.pipe` descriptors are not inherited by other children).
        os.close(read_fd)
        return cls(write_fd, watcher)

    @property
    def active(self) -> bool:
        """Whether the watcher would still stop the child."""
        return self._write_fd is not None and self._watcher.poll() is None

    def release(self) -> bool:
        """Tell the watcher to leave the child alone, and stop watching.

        Returns:
            `True` once the child can no longer be stopped by the watcher:
            it was told to stand down, or it is already gone.
        """
        fd, self._write_fd = self._write_fd, None
        if fd is None:
            return True
        try:
            os.write(fd, _RELEASE)
        except OSError:
            # No reader: the watcher has already exited and can stop nothing.
            logger.debug("Parent watcher was already gone", exc_info=True)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
        try:
            self._watcher.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # It read the release byte or it did not; either way it must not
            # be left to act later.
            self._watcher.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._watcher.wait(timeout=5)
        return self._watcher.poll() is not None

    def close(self) -> None:
        """Stop watching. The child is left alone; the caller stops it."""
        self.release()
