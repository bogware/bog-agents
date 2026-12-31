"""On Linux and macOS the server child ends when its parent is killed, unless released."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from bog_agents_cli._parent_watch import ParentWatch
from bog_agents_cli.server import ServerProcess

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows uses a job object instead"
)

_SLEEPER = "import time; time.sleep(120)"
# Ignores SIGTERM, so only SIGKILL ends it. Prints once the handler is in place.
_STUBBORN = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('ready', flush=True); time.sleep(120)"
)

_PARENT = textwrap.dedent(
    """
    import subprocess, sys, time
    from bog_agents_cli._parent_watch import ParentWatch

    mode, child_code, grace = sys.argv[1], sys.argv[2], float(sys.argv[3])
    child = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE, text=True)
    if "ready" in child_code:
        child.stdout.readline()
    watch = ParentWatch.start(child.pid, grace_seconds=grace)
    assert watch is not None and watch.active
    if mode == "release":
        assert watch.release() is True
    print(child.pid, flush=True)
    time.sleep(120)
    """
)


def _start_parent(
    mode: str, child_code: str = _SLEEPER, grace: float = 5.0
) -> tuple[subprocess.Popen[str], int]:
    parent = subprocess.Popen(
        [sys.executable, "-c", _PARENT, mode, child_code, str(grace)],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert parent.stdout is not None
    return parent, int(parent.stdout.readline())


def _running(pid: int) -> bool:
    """Whether `pid` is a live process; an unreaped zombie counts as gone."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            return stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] != "Z"
        except (OSError, IndexError):
            return False
    return True


def _gone_within(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _running(pid):
            return True
        time.sleep(0.1)
    return not _running(pid)


def _kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


@posix_only
@pytest.mark.timeout(60)
def test_the_child_ends_when_the_parent_is_killed() -> None:
    parent, child_pid = _start_parent("hold")
    try:
        assert _running(child_pid)
        parent.kill()  # SIGKILL: no atexit hook, no Python runs
        parent.wait(timeout=10)

        assert _gone_within(child_pid, 10)
    finally:
        _kill(child_pid)


@posix_only
@pytest.mark.timeout(60)
def test_a_child_that_ignores_sigterm_is_killed_after_the_grace_period() -> None:
    parent, child_pid = _start_parent("hold", _STUBBORN, grace=1.0)
    try:
        parent.kill()
        parent.wait(timeout=10)

        assert _gone_within(child_pid, 15)
    finally:
        _kill(child_pid)


@posix_only
@pytest.mark.timeout(60)
def test_a_released_child_outlives_a_killed_parent() -> None:
    parent, child_pid = _start_parent("release")
    try:
        parent.kill()
        parent.wait(timeout=10)
        time.sleep(1.5)

        assert _running(child_pid)
    finally:
        _kill(child_pid)
        assert _gone_within(child_pid, 10)


@posix_only
@pytest.mark.timeout(60)
def test_closing_the_watch_leaves_the_child_to_the_caller() -> None:
    child = subprocess.Popen([sys.executable, "-c", _SLEEPER])
    try:
        watch = ParentWatch.start(child.pid)
        assert watch is not None
        assert watch.active

        watch.close()

        assert watch.active is False
        time.sleep(1.0)
        assert child.poll() is None
    finally:
        child.kill()
        child.wait(timeout=10)


@posix_only
@pytest.mark.timeout(60)
def test_a_pid_that_cannot_be_identified_is_never_signalled() -> None:
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait(timeout=10)

    watch = ParentWatch.start(finished.pid)

    # Nothing has that pid any more: the watcher stands down at once rather
    # than wait to signal whatever might take the pid later.
    assert watch is not None
    watch._watcher.wait(timeout=10)
    assert watch.active is False
    assert watch.release() is True


@posix_only
def test_releasing_twice_is_harmless() -> None:
    child = subprocess.Popen([sys.executable, "-c", _SLEEPER])
    try:
        watch = ParentWatch.start(child.pid)
        assert watch is not None

        assert watch.release() is True
        assert watch.release() is True
    finally:
        child.kill()
        child.wait(timeout=10)


def test_no_watch_for_an_invalid_pid_or_on_windows() -> None:
    assert ParentWatch.start(0) is None
    if sys.platform == "win32":
        assert ParentWatch.start(os.getpid()) is None


class _Watch:
    def __init__(self, *, releases: bool) -> None:
        self._releases = releases
        self.calls: list[str] = []

    def release(self) -> bool:
        self.calls.append("release")
        return self._releases

    def close(self) -> None:
        self.calls.append("close")


def _server_with(watch: _Watch) -> ServerProcess:
    server = ServerProcess.adopt("http://127.0.0.1:2024", 4321)
    server._parent_watch = watch  # type: ignore[assignment]
    return server


def test_detach_releases_the_watch() -> None:
    watch = _Watch(releases=True)
    server = _server_with(watch)

    server.detach()

    assert watch.calls == ["release"]
    assert server._parent_watch is None


def test_detach_refuses_when_the_watch_cannot_be_released() -> None:
    server = _server_with(_Watch(releases=False))

    with pytest.raises(RuntimeError, match="would stop when this session exits"):
        server.detach()

    assert server._adopted_pid == 4321
