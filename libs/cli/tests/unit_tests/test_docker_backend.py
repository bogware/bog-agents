"""The Docker sandbox backend: it can be built, runs commands and moves files.

`--sandbox docker` could not start before this file existed: the backend left
two abstract methods unimplemented, so creating it raised, and `execute` passed
an argument its result type does not have.
"""

from __future__ import annotations

import importlib
import subprocess
from typing import TYPE_CHECKING

import pytest
from bog_agents.backends.protocol import ExecuteResponse

from bog_agents_cli.integrations import docker as docker_mod
from bog_agents_cli.integrations.docker import DockerBackend, DockerProvider

if TYPE_CHECKING:
    from collections.abc import Callable

_Done = subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str]
_Outcome = _Done | BaseException

_PROVIDER_BACKENDS = (
    ("docker", "DockerBackend"),
    ("daytona", "DaytonaBackend"),
    ("langsmith", "LangSmithBackend"),
    ("modal", "ModalBackend"),
    ("runloop", "RunloopBackend"),
)


@pytest.mark.parametrize(("module", "name"), _PROVIDER_BACKENDS)
def test_every_sandbox_backend_can_be_instantiated(module: str, name: str) -> None:
    """A backend with an abstract method left over fails only when a user picks it."""
    try:
        mod = importlib.import_module(f"bog_agents_cli.integrations.{module}")
    except ImportError as exc:
        pytest.skip(f"{module} extra is not installed: {exc}")
    backend = getattr(mod, name)
    assert sorted(getattr(backend, "__abstractmethods__", ())) == []


class _Runner:
    """Stands in for `subprocess.run`, recording each call."""

    def __init__(self, *results: _Outcome) -> None:
        self._results = list(results)
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> _Done:
        self.calls.append((argv, kwargs))
        result = self._results.pop(0) if self._results else _done(0)
        if isinstance(result, BaseException):
            raise result
        return result


def _done(code: int, stdout: bytes | str = b"", stderr: bytes | str = b"") -> _Done:
    return subprocess.CompletedProcess([], code, stdout, stderr)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _Runner]:
    def _install(*results: _Outcome) -> _Runner:
        runner = _Runner(*results)
        monkeypatch.setattr(docker_mod.subprocess, "run", runner)
        return runner

    return _install


class TestExecute:
    def test_returns_the_merged_output_and_exit_code(
        self, run: Callable[..., _Runner]
    ) -> None:
        runner = run(_done(3, "out\n", "err\n"))

        result = DockerBackend("c1").execute("make test")

        assert result == ExecuteResponse(output="out\n\nerr", exit_code=3)
        assert runner.calls[0][0] == ["docker", "exec", "c1", "bash", "-c", "make test"]

    def test_a_timeout_is_a_result_not_an_exception(
        self, run: Callable[..., _Runner]
    ) -> None:
        run(subprocess.TimeoutExpired(cmd="docker", timeout=5))

        result = DockerBackend("c1").execute("sleep 99", timeout=5)

        assert result.exit_code == 124
        assert "timed out after 5s" in result.output

    def test_a_docker_that_cannot_be_started_is_a_result(
        self, run: Callable[..., _Runner]
    ) -> None:
        run(FileNotFoundError("docker"))

        result = DockerBackend("c1").execute("true")

        assert result.exit_code == 1
        assert "docker exec failed" in result.output


class TestDownload:
    def test_returns_the_bytes_the_container_wrote(
        self, run: Callable[..., _Runner]
    ) -> None:
        payload = bytes(range(256))
        runner = run(_done(0, payload))

        [response] = DockerBackend("c1").download_files(["/data/blob.bin"])

        assert response.content == payload
        assert response.error is None
        argv, kwargs = runner.calls[0]
        assert argv[:6] == ["docker", "exec", "c1", "sh", "-c", docker_mod._READ_SCRIPT]
        assert argv[6:] == ["sh", "/data/blob.bin"]
        assert kwargs["input"] is None

    @pytest.mark.parametrize(
        ("code", "error"),
        [
            (21, "is_directory"),
            (22, "file_not_found"),
            (23, "permission_denied"),
            (1, "permission_denied"),
            (137, "permission_denied"),
        ],
    )
    def test_maps_exit_codes_to_the_standard_errors(
        self, run: Callable[..., _Runner], code: int, error: str
    ) -> None:
        run(_done(code, b"", b"boom"))

        [response] = DockerBackend("c1").download_files(["/x"])

        assert response.content is None
        assert response.error == error

    def test_one_bad_path_does_not_stop_the_others(
        self, run: Callable[..., _Runner]
    ) -> None:
        run(_done(0, b"a"), _done(22), _done(0, b"c"))

        responses = DockerBackend("c1").download_files(["/a", "/b", "/c"])

        assert [r.path for r in responses] == ["/a", "/b", "/c"]
        assert [r.error for r in responses] == [None, "file_not_found", None]
        assert [r.content for r in responses] == [b"a", None, b"c"]

    def test_an_empty_path_is_rejected_without_starting_docker(
        self, run: Callable[..., _Runner]
    ) -> None:
        runner = run()

        [response] = DockerBackend("c1").download_files([""])

        assert response.error == "invalid_path"
        assert runner.calls == []

    def test_a_hung_transfer_is_an_error_for_that_file(
        self, run: Callable[..., _Runner]
    ) -> None:
        run(subprocess.TimeoutExpired(cmd="docker", timeout=120), _done(0, b"ok"))

        responses = DockerBackend("c1").download_files(["/slow", "/fast"])

        assert [r.error for r in responses] == ["permission_denied", None]


class TestUpload:
    def test_sends_the_bytes_on_stdin(self, run: Callable[..., _Runner]) -> None:
        payload = b"\x00\xff binary \r\n"
        runner = run(_done(0))

        [response] = DockerBackend("c1").upload_files([("/out/dir/f.bin", payload)])

        assert response.error is None
        argv, kwargs = runner.calls[0]
        assert argv[:3] == ["docker", "exec", "-i"]
        assert argv[3:] == [
            "c1",
            "sh",
            "-c",
            docker_mod._WRITE_SCRIPT,
            "sh",
            "/out/dir/f.bin",
        ]
        assert kwargs["input"] == payload

    def test_the_path_is_an_argument_never_part_of_the_script(
        self, run: Callable[..., _Runner]
    ) -> None:
        hostile = '/tmp/$(rm -rf /); "x"'
        runner = run(_done(0))

        DockerBackend("c1").upload_files([(hostile, b"")])

        argv = runner.calls[0][0]
        assert argv[-1] == hostile
        assert hostile not in argv[-3]

    def test_writing_onto_a_directory_is_reported(
        self, run: Callable[..., _Runner]
    ) -> None:
        run(_done(21), _done(0))

        responses = DockerBackend("c1").upload_files(
            [("/workspace", b"x"), ("/ok", b"y")]
        )

        assert [r.error for r in responses] == ["is_directory", None]


class TestStartNew:
    def test_a_container_whose_setup_fails_is_removed(
        self, run: Callable[..., _Runner], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = run(_done(0), _done(0, "0123456789abcdef\n", ""), _done(0))

        def _boom(self: DockerBackend, command: str, **_: object) -> ExecuteResponse:
            msg = "setup failed"
            raise RuntimeError(msg)

        monkeypatch.setattr(DockerBackend, "execute", _boom)

        with pytest.raises(RuntimeError, match="setup failed"):
            DockerProvider(cwd=".").get_or_create()

        assert runner.calls[-1][0] == ["docker", "rm", "-f", "0123456789ab"]

    def test_a_started_container_is_returned(self, run: Callable[..., _Runner]) -> None:
        run(
            _done(0),
            _done(0, "0123456789abcdef\n", ""),
            _done(0, "/usr/bin/pip3\n", ""),
        )

        backend = DockerProvider(cwd=".").get_or_create()

        assert backend.id == "0123456789ab"
