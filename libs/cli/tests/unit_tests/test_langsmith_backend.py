"""The LangSmith sandbox provider, against the installed `langsmith` package.

The provider once called a template API the package had dropped, and nothing
noticed until a user ran `--sandbox langsmith`. The fake client here refuses
any call the real `Sandboxes` class would refuse (a method it does not have, an
argument it does not take), so that kind of drift fails a test.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
from langsmith.sandbox import (
    CommandTimeoutError,
    ResourceNotFoundError,
    Sandbox as RealSandbox,
    SandboxAuthenticationError,
    SandboxClientError,
    Sandboxes,
)

from bog_agents_cli.integrations.langsmith import (
    SESSION_IDLE_TTL_SECONDS,
    LangSmithBackend,
    LangSmithProvider,
)
from bog_agents_cli.integrations.sandbox_factory import (
    _PROVIDER_TO_WORKING_DIR,
    get_default_working_dir,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def _check_call(owner: type, name: str, args: tuple, kwargs: dict) -> None:
    """Fail unless the installed package's `owner.name` accepts this call."""
    real = getattr(owner, name, None)
    assert real is not None, f"langsmith's {owner.__name__} has no {name}()"
    inspect.signature(real).bind(None, *args, **kwargs)


@dataclass
class _Result:
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0


@dataclass
class _FakeSandbox:
    name: str = "sb-1"
    files: dict[str, bytes] = field(default_factory=dict)
    on_run: Callable[[str, int], _Result] | None = None
    runs: list[tuple[str, int]] = field(default_factory=list)

    def run(self, *args: str, **kwargs: int) -> _Result:
        _check_call(RealSandbox, "run", args, kwargs)
        command, timeout = args[0], kwargs["timeout"]
        self.runs.append((command, timeout))
        if self.on_run is not None:
            return self.on_run(command, timeout)
        return _Result(stdout="ready\n")

    def read(self, *args: str, **kwargs: int) -> bytes:
        _check_call(RealSandbox, "read", args, kwargs)
        path = args[0]
        if path.startswith("/locked"):
            msg = "read refused"
            raise SandboxClientError(msg)
        if path not in self.files:
            msg = "no such file"
            raise ResourceNotFoundError(msg, resource_type="file")
        return self.files[path]

    def write(self, *args: str | bytes, **kwargs: int) -> None:
        _check_call(RealSandbox, "write", args, kwargs)
        path, content = str(args[0]), args[1]
        if path.startswith("/locked"):
            msg = "write refused"
            raise SandboxClientError(msg)
        self.files[path] = content if isinstance(content, bytes) else content.encode()


@dataclass
class _FakeClient:
    sandbox: _FakeSandbox = field(default_factory=_FakeSandbox)
    create_error: Exception | None = None
    get_error: Exception | None = None
    created: list[dict] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    def create_sandbox(self, *args: str, **kwargs: str | int | None) -> _FakeSandbox:
        _check_call(Sandboxes, "create_sandbox", args, kwargs)
        assert not args, "pass create_sandbox arguments by keyword"
        if self.create_error is not None:
            raise self.create_error
        self.created.append(kwargs)
        return self.sandbox

    def get_sandbox(self, *args: str, **kwargs: str) -> _FakeSandbox:
        _check_call(Sandboxes, "get_sandbox", args, kwargs)
        if self.get_error is not None:
            raise self.get_error
        return self.sandbox

    def delete_sandbox(self, *args: str, **kwargs: str) -> None:
        _check_call(Sandboxes, "delete_sandbox", args, kwargs)
        self.deleted.append(args[0] if args else kwargs["name"])


def _provider(client: _FakeClient) -> LangSmithProvider:
    return LangSmithProvider(client=client)  # type: ignore[arg-type]


class _Response:
    def __init__(self, text: str) -> None:
        self.text = text


class _HttpError(Exception):
    def __init__(self, text: str) -> None:
        super().__init__("403 Forbidden")
        self.response = _Response(text)


def _refused(body: str) -> SandboxAuthenticationError:
    """Build the error the package raises for a 403, body on the chained cause."""
    error = SandboxAuthenticationError("Client error '403 Forbidden' for url 'x'")
    error.__cause__ = _HttpError(body)
    return error


class TestCreate:
    def test_boots_the_default_image_when_no_snapshot_is_named(self) -> None:
        client = _FakeClient()

        backend = _provider(client).get_or_create()

        assert isinstance(backend, LangSmithBackend)
        assert backend.id == "sb-1"
        assert client.created == [
            {
                "snapshot": None,
                "timeout": 180,
                "idle_ttl_seconds": SESSION_IDLE_TTL_SECONDS,
            }
        ]

    def test_idle_timeout_is_one_the_service_accepts(self) -> None:
        # LangSmith rejects an idle timeout that is not a whole number of minutes.
        assert SESSION_IDLE_TTL_SECONDS > 0
        assert SESSION_IDLE_TTL_SECONDS % 60 == 0

    def test_snapshot_is_passed_through(self) -> None:
        client = _FakeClient()

        _provider(client).get_or_create(snapshot="python:3.12", timeout=60)

        assert client.created[0]["snapshot"] == "python:3.12"
        assert client.created[0]["timeout"] == 60

    def test_template_still_names_what_to_boot_from(self) -> None:
        client = _FakeClient()

        _provider(client).get_or_create(template="my-image")

        assert client.created[0]["snapshot"] == "my-image"

    def test_snapshot_wins_over_template(self) -> None:
        client = _FakeClient()

        _provider(client).get_or_create(snapshot="new", template="old")

        assert client.created[0]["snapshot"] == "new"

    def test_template_image_is_reported_and_not_sent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _FakeClient()

        with caplog.at_level(logging.WARNING):
            _provider(client).get_or_create(template_image="python:3")

        assert "template_image" not in client.created[0]
        assert "build a snapshot" in caplog.text

    def test_unknown_arguments_are_refused(self) -> None:
        with pytest.raises(TypeError, match="unsupported"):
            _provider(_FakeClient()).get_or_create(region="eu")

    def test_a_sandbox_that_runs_nothing_is_deleted(self) -> None:
        sandbox = _FakeSandbox(
            on_run=lambda _c, _t: _Result(stderr="boom", exit_code=1)
        )
        client = _FakeClient(sandbox=sandbox)

        with pytest.raises(RuntimeError, match="does not run commands: boom"):
            _provider(client).get_or_create()

        assert client.deleted == ["sb-1"]

    def test_a_sandbox_whose_first_command_raises_is_deleted(self) -> None:
        def fail(_command: str, _timeout: int) -> _Result:
            msg = "connection reset"
            raise SandboxClientError(msg)

        client = _FakeClient(sandbox=_FakeSandbox(on_run=fail))

        with pytest.raises(RuntimeError, match="connection reset"):
            _provider(client).get_or_create()

        assert client.deleted == ["sb-1"]


class TestRefusals:
    def test_the_services_reason_reaches_the_user(self) -> None:
        client = _FakeClient(
            create_error=_refused('{"error":"Forbidden - no plan found"}')
        )

        with pytest.raises(RuntimeError) as caught:
            _provider(client).get_or_create()

        assert "Forbidden - no plan found" in str(caught.value)
        assert "the default image" in str(caught.value)

    def test_a_named_snapshot_is_in_the_message(self) -> None:
        client = _FakeClient(create_error=_refused('{"detail":"snapshot not found"}'))

        with pytest.raises(RuntimeError, match="snapshot 'nope': snapshot not found"):
            _provider(client).get_or_create(snapshot="nope")

    def test_a_body_that_is_not_json_is_shown_as_is(self) -> None:
        client = _FakeClient(create_error=_refused("upstream unavailable"))

        with pytest.raises(RuntimeError, match="upstream unavailable"):
            _provider(client).get_or_create()

    def test_without_a_body_the_exception_message_is_used(self) -> None:
        client = _FakeClient(create_error=SandboxClientError("quota exhausted"))

        with pytest.raises(RuntimeError, match="quota exhausted"):
            _provider(client).get_or_create()

    def test_a_refused_key_points_at_the_workspace_setting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LANGSMITH_WORKSPACE_ID", raising=False)
        client = _FakeClient(create_error=_refused('{"error":"Forbidden"}'))

        with pytest.raises(RuntimeError, match="LANGSMITH_WORKSPACE_ID"):
            _provider(client).get_or_create()

    def test_no_workspace_hint_when_one_is_already_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LANGSMITH_WORKSPACE_ID", "ws-1")
        client = _FakeClient(
            create_error=_refused('{"error":"Forbidden - no plan found"}')
        )

        with pytest.raises(RuntimeError) as caught:
            _provider(client).get_or_create()

        assert "LANGSMITH_WORKSPACE_ID" not in str(caught.value)

    def test_no_workspace_hint_for_other_failures(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LANGSMITH_WORKSPACE_ID", raising=False)
        client = _FakeClient(create_error=SandboxClientError("quota exhausted"))

        with pytest.raises(RuntimeError) as caught:
            _provider(client).get_or_create()

        assert "LANGSMITH_WORKSPACE_ID" not in str(caught.value)


class TestExisting:
    def test_connects_by_name_without_creating(self) -> None:
        client = _FakeClient()

        backend = _provider(client).get_or_create(sandbox_id="sb-1")

        assert backend.id == "sb-1"
        assert client.created == []

    def test_a_missing_sandbox_is_a_clear_error(self) -> None:
        client = _FakeClient(get_error=ResourceNotFoundError("not found", "sandbox"))

        with pytest.raises(RuntimeError, match="existing sandbox 'gone': not found"):
            _provider(client).get_or_create(sandbox_id="gone")

    def test_delete_removes_the_sandbox(self) -> None:
        client = _FakeClient()

        _provider(client).delete(sandbox_id="sb-1")

        assert client.deleted == ["sb-1"]


class TestProviderSetup:
    def test_a_missing_key_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)

        with pytest.raises(ValueError, match="LANGSMITH_API_KEY"):
            LangSmithProvider()

    def test_the_client_is_the_current_sandboxes_class(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LANGSMITH_WORKSPACE_ID", raising=False)

        provider = LangSmithProvider(api_key="lsv2_pt_not_a_real_key")

        # Constructing it makes no request.
        assert isinstance(provider._client, Sandboxes)

    def test_working_directory_is_a_path_inside_the_sandbox(self) -> None:
        # It used to be this machine's temp directory: a Windows path on Windows.
        assert get_default_working_dir("langsmith") == "/tmp"
        for provider, path in _PROVIDER_TO_WORKING_DIR.items():
            assert path.startswith("/"), provider
            assert "\\" not in path, provider


class TestBackend:
    def test_output_joins_stdout_and_stderr(self) -> None:
        sandbox = _FakeSandbox(on_run=lambda _c, _t: _Result("out", "err", 3))

        response = LangSmithBackend(sandbox).execute("make")  # type: ignore[arg-type]

        assert response.output == "out\nerr"
        assert response.exit_code == 3

    def test_default_and_explicit_timeouts_reach_the_sandbox(self) -> None:
        sandbox = _FakeSandbox()
        backend = LangSmithBackend(sandbox)  # type: ignore[arg-type]

        backend.execute("a")
        backend.execute("b", timeout=7)

        assert sandbox.runs == [("a", 30 * 60), ("b", 7)]

    def test_a_command_that_times_out_is_a_result_not_a_crash(self) -> None:
        def slow(_command: str, timeout: int) -> _Result:
            msg = "timed out"
            raise CommandTimeoutError(msg, timeout=timeout)

        backend = LangSmithBackend(_FakeSandbox(on_run=slow))  # type: ignore[arg-type]

        response = backend.execute("sleep 99", timeout=3)

        assert response.exit_code == 124
        assert "timed out after 3s" in response.output

    def test_files_round_trip(self) -> None:
        backend = LangSmithBackend(_FakeSandbox())  # type: ignore[arg-type]
        payload = bytes(range(256))

        uploaded = backend.upload_files([("/tmp/a.bin", payload)])
        downloaded = backend.download_files(["/tmp/a.bin"])

        assert [u.error for u in uploaded] == [None]
        assert downloaded[0].content == payload

    def test_one_bad_path_does_not_lose_the_rest_of_a_download(self) -> None:
        sandbox = _FakeSandbox(files={"/ok": b"1"})
        backend = LangSmithBackend(sandbox)  # type: ignore[arg-type]

        results = backend.download_files(["/missing", "/locked/x", "/ok"])

        assert [r.error for r in results] == [
            "file_not_found",
            "permission_denied",
            None,
        ]
        assert results[2].content == b"1"

    def test_one_bad_path_does_not_lose_the_rest_of_an_upload(self) -> None:
        sandbox = _FakeSandbox()
        backend = LangSmithBackend(sandbox)  # type: ignore[arg-type]

        results = backend.upload_files([("/locked/x", b"1"), ("/ok", b"2")])

        assert [r.error for r in results] == ["permission_denied", None]
        assert sandbox.files == {"/ok": b"2"}
