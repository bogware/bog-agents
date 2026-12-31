"""The server child ends when its parent is killed, unless it was released first."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import time

import pytest
from bog_agents.session_registry import pid_alive

from bog_agents_cli._job_object import ChildJob

windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="job objects are a Windows facility"
)

_PARENT = textwrap.dedent(
    """
    import subprocess, sys, time
    from bog_agents_cli._job_object import ChildJob

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    job = ChildJob.assign(child._handle)
    assert job is not None and job.active
    if sys.argv[1] == "release":
        assert job.release() is True
    print(child.pid, flush=True)
    time.sleep(120)
    """
)


def _start_parent(mode: str) -> tuple[subprocess.Popen[str], int]:
    parent = subprocess.Popen(
        [sys.executable, "-c", _PARENT, mode], stdout=subprocess.PIPE, text=True
    )
    assert parent.stdout is not None
    return parent, int(parent.stdout.readline())


def _gone_within(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


def _kill(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/F", "/PID", str(pid)],
        capture_output=True,
        check=False,
    )


@windows_only
@pytest.mark.timeout(60)
def test_the_child_ends_when_the_parent_is_killed() -> None:
    parent, child_pid = _start_parent("hold")
    try:
        assert pid_alive(child_pid)
        parent.kill()  # TerminateProcess: no atexit hook, no Python runs
        parent.wait(timeout=10)

        assert _gone_within(child_pid, 10)
    finally:
        _kill(child_pid)


@windows_only
@pytest.mark.timeout(60)
def test_a_released_child_outlives_a_killed_parent() -> None:
    parent, child_pid = _start_parent("release")
    try:
        parent.kill()
        parent.wait(timeout=10)
        time.sleep(1.5)

        assert pid_alive(child_pid)
    finally:
        _kill(child_pid)
        assert _gone_within(child_pid, 10)


@windows_only
@pytest.mark.timeout(60)
def test_closing_the_job_ends_a_child_that_is_still_running() -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        job = ChildJob.assign(child._handle)  # type: ignore[attr-defined]
        assert job is not None

        job.close()

        # It would otherwise sleep for two minutes; `wait` raises if it is still up.
        child.wait(timeout=10)
        assert job.active is False
    finally:
        child.kill()


@windows_only
def test_a_bad_handle_yields_no_job_instead_of_an_error() -> None:
    assert ChildJob.assign(0) is None


@pytest.mark.skipif(sys.platform == "win32", reason="the no-op path of other systems")
def test_other_systems_get_no_job() -> None:
    assert ChildJob.assign(1234) is None


class TestServerProcessHoldsTheJob:
    def test_detach_releases_the_job_before_letting_go(self) -> None:
        from bog_agents_cli.server import ServerProcess

        class _Job:
            released = False

            def release(self) -> bool:
                self.released = True
                return True

        server = ServerProcess.adopt("http://127.0.0.1:2024", 4321)
        job = _Job()
        server._child_job = job  # type: ignore[assignment]

        pid, _url = server.detach()

        assert pid == 4321
        assert job.released is True
        assert server._child_job is None

    def test_detach_refuses_when_the_job_cannot_be_released(self) -> None:
        from bog_agents_cli.server import ServerProcess

        class _Stuck:
            def release(self) -> bool:
                return False

        server = ServerProcess.adopt("http://127.0.0.1:2024", 4321)
        server._child_job = _Stuck()  # type: ignore[assignment]

        with pytest.raises(RuntimeError, match="could not release the server"):
            server.detach()

        assert server._adopted_pid == 4321
