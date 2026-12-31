"""LangSmith sandbox backend implementation.

Written against `langsmith>=0.18`: the `Sandboxes` client, sandboxes booted
from snapshots. With no snapshot named, LangSmith boots its built-in
`system/default` image (Ubuntu with Python, Node, git and the usual build
tools). The template API earlier versions of this module called
(`get_template`, `create_template`, `create_sandbox(template_name=...)`) no
longer exists in the package.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from typing import TYPE_CHECKING, Any

from bog_agents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
    SandboxBackendProtocol,
)
from bog_agents.backends.sandbox import BaseSandbox
from langsmith.sandbox import (
    CommandTimeoutError,
    ResourceNotFoundError,
    SandboxAuthenticationError,
    SandboxClientError,
)

from bog_agents_cli.integrations.sandbox_provider import SandboxProvider

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from langsmith.sandbox import Sandbox, Sandboxes

# LangSmith stops a sandbox that has been idle for ten minutes by default, and
# a stop discards what was written to it. A person reading a diff is idle for
# longer than that, so sessions ask for an hour. Must be a multiple of 60.
SESSION_IDLE_TTL_SECONDS = 3600
_TIMEOUT_EXIT_CODE = 124
_WORKSPACE_ENV = "LANGSMITH_WORKSPACE_ID"


def _service_reason(error: BaseException) -> str:
    """Say why LangSmith refused a request, in the service's own words.

    The package reports a refused request as `Client error '403 Forbidden' for
    url ...` and keeps the body, which is where the reason is (`no plan
    found`, a quota, a bad snapshot name), on the HTTP error it chains from.

    Args:
        error: The exception a sandbox call raised.

    Returns:
        The reason from the response body when there is one, otherwise the
        exception's own message.
    """
    seen: BaseException | None = error
    while seen is not None:
        body = getattr(getattr(seen, "response", None), "text", None)
        if isinstance(body, str) and body.strip():
            try:
                data = json.loads(body)
            except ValueError:
                return body.strip()[:300]
            if isinstance(data, dict):
                for key in ("error", "detail", "message"):
                    if isinstance(data.get(key), str) and data[key].strip():
                        return data[key].strip()
            return body.strip()[:300]
        seen = seen.__cause__
    return str(error)


def _workspace_hint(error: BaseException) -> str:
    """Point at the workspace setting when a refusal looks like a missing one.

    An organisation-level API key is refused with a bare `Forbidden` until the
    request names a workspace.

    Args:
        error: The exception a sandbox call raised.

    Returns:
        A sentence to append to the error message, or an empty string.
    """
    if isinstance(error, SandboxAuthenticationError) and not os.environ.get(
        _WORKSPACE_ENV
    ):
        return (
            f" If this is an organisation-level API key, set {_WORKSPACE_ENV} "
            "to the workspace to use."
        )
    return ""


class LangSmithBackend(BaseSandbox):
    """LangSmith backend implementation conforming to SandboxBackendProtocol.

    This implementation inherits all file operation methods from BaseSandbox
    and only implements the execute() method using LangSmith's API.
    """

    def __init__(self, sandbox: Sandbox) -> None:
        """Initialize the LangSmithBackend with a sandbox instance.

        Args:
            sandbox: LangSmith Sandbox instance
        """
        self._sandbox = sandbox
        self._default_timeout: int = 30 * 60  # 30 mins default

    @property
    def id(self) -> str:
        """Unique identifier for the sandbox backend."""
        return self._sandbox.name

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """Execute a command in the sandbox and return ExecuteResponse.

        Args:
            command: Full shell command string to execute.
            timeout: Maximum time in seconds to wait for the command to complete.

                If None, uses the backend's default timeout.
                A value of 0 disables the command timeout when the
                `langsmith[sandbox]` extra is installed.

        Returns:
            ExecuteResponse with combined output, exit code, and truncation flag.
        """
        effective_timeout = timeout if timeout is not None else self._default_timeout
        try:
            result = self._sandbox.run(command, timeout=effective_timeout)
        except CommandTimeoutError:
            return ExecuteResponse(
                output=f"Command timed out after {effective_timeout}s",
                exit_code=_TIMEOUT_EXIT_CODE,
            )

        # Combine stdout and stderr (matching other backends' approach)
        output = result.stdout or ""
        if result.stderr:
            output += "\n" + result.stderr if output else result.stderr

        return ExecuteResponse(
            output=output,
            exit_code=result.exit_code,
            truncated=False,
        )

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Download multiple files from the LangSmith sandbox.

        Leverages LangSmith's native file read API for efficiency.
        Supports partial success - individual downloads may fail without
        affecting others.

        Args:
            paths: List of file paths to download.

        Returns:
            List of FileDownloadResponse objects, one per input path.
            Response order matches input order.
        """
        responses: list[FileDownloadResponse] = []

        for path in paths:
            try:
                # Use LangSmith's native file read API (returns bytes)
                content = self._sandbox.read(path)
                responses.append(
                    FileDownloadResponse(path=path, content=content, error=None)
                )
            except ResourceNotFoundError:
                responses.append(
                    FileDownloadResponse(
                        path=path, content=None, error="file_not_found"
                    )
                )
            except SandboxClientError as e:
                # One unreadable path must not lose the rest of the batch.
                logger.debug("Failed to download %s: %s", path, e)
                responses.append(
                    FileDownloadResponse(
                        path=path, content=None, error="permission_denied"
                    )
                )

        return responses

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Upload multiple files to the LangSmith sandbox.

        Leverages LangSmith's native file write API for efficiency.
        Supports partial success - individual uploads may fail without
        affecting others.

        Args:
            files: List of (path, content) tuples to upload.

        Returns:
            List of FileUploadResponse objects, one per input file.
            Response order matches input order.
        """
        responses: list[FileUploadResponse] = []

        for path, content in files:
            try:
                # Use LangSmith's native file write API
                self._sandbox.write(path, content)
                responses.append(FileUploadResponse(path=path, error=None))
            except SandboxClientError as e:
                logger.debug("Failed to upload %s: %s", path, e)
                responses.append(
                    FileUploadResponse(path=path, error="permission_denied")
                )

        return responses


class LangSmithProvider(SandboxProvider):
    """LangSmith sandbox provider implementation.

    Manages LangSmith sandbox lifecycle using the LangSmith SDK.
    """

    def __init__(
        self, api_key: str | None = None, *, client: Sandboxes | None = None
    ) -> None:
        """Initialize LangSmith provider.

        Args:
            api_key: LangSmith API key (defaults to LANGSMITH_API_KEY env var)
            client: Sandbox client to use instead of building one from the
                API key.

        Raises:
            ValueError: If LANGSMITH_API_KEY environment variable not set
        """
        if client is not None:
            self._api_key = api_key
            self._client: Sandboxes = client
            return

        from langsmith import Client, sandbox

        self._api_key = api_key or os.environ.get("LANGSMITH_API_KEY")
        if not self._api_key:
            msg = "LANGSMITH_API_KEY environment variable not set"
            raise ValueError(msg)
        # Through a `Client`, not `Sandboxes(api_key=...)`: only the client
        # form sends the workspace (LANGSMITH_WORKSPACE_ID), which an
        # organisation-level key is refused without.
        self._client = sandbox.Sandboxes(client=Client(api_key=self._api_key))

    def get_or_create(
        self,
        *,
        sandbox_id: str | None = None,
        timeout: int = 180,
        snapshot: str | None = None,
        template: str | None = None,
        template_image: str | None = None,
        **kwargs: Any,
    ) -> SandboxBackendProtocol:
        """Get existing or create new LangSmith sandbox.

        Args:
            sandbox_id: Optional existing sandbox name to reuse
            timeout: Timeout in seconds for sandbox startup (default: 180)
            snapshot: Snapshot to boot from, as an id, `name:tag` or a bare
                name. Omit for LangSmith's built-in default image.
            template: Former name of `snapshot`, kept so existing callers
                still work; `snapshot` wins when both are given.
            template_image: No longer used. LangSmith does not build an image
                when a sandbox starts; build a snapshot from the image once
                and pass its name as `snapshot`.
            **kwargs: Additional LangSmith-specific parameters

        Returns:
            LangSmithBackend instance

        Raises:
            RuntimeError: If sandbox connection or startup fails
            TypeError: If unsupported keyword arguments are provided
        """
        if kwargs:
            msg = f"Received unsupported arguments: {list(kwargs.keys())}"
            raise TypeError(msg)
        if sandbox_id:
            # Connect to existing sandbox by name
            try:
                sandbox = self._client.get_sandbox(name=sandbox_id)
            except Exception as e:
                msg = (
                    f"Failed to connect to existing sandbox '{sandbox_id}': "
                    f"{_service_reason(e)}.{_workspace_hint(e)}"
                )
                raise RuntimeError(msg) from e
            return LangSmithBackend(sandbox)

        if template_image:
            logger.warning(
                "LangSmith sandboxes no longer start from a Docker image "
                "(template_image=%r ignored); build a snapshot from it and "
                "pass snapshot=<name>",
                template_image,
            )
        reference = snapshot or template
        source = f"snapshot '{reference}'" if reference else "the default image"

        try:
            sandbox = self._client.create_sandbox(
                snapshot=reference,
                timeout=timeout,
                idle_ttl_seconds=SESSION_IDLE_TTL_SECONDS,
            )
        except Exception as e:
            msg = (
                f"Failed to create a LangSmith sandbox from {source}: "
                f"{_service_reason(e)}.{_workspace_hint(e)}"
            )
            raise RuntimeError(msg) from e

        # `create_sandbox` waits for the sandbox to report ready; one command
        # confirms it actually accepts work before the session depends on it.
        try:
            result = sandbox.run("echo ready", timeout=30)
            ready = result.exit_code == 0
            detail = (result.stderr or result.stdout or "").strip()
        except Exception as e:  # any failure here means "not usable"
            ready, detail = False, str(e)
        if not ready:
            with contextlib.suppress(Exception):
                self._client.delete_sandbox(sandbox.name)
            msg = f"LangSmith sandbox started but does not run commands: {detail}"
            raise RuntimeError(msg)

        return LangSmithBackend(sandbox)

    def delete(self, *, sandbox_id: str, **kwargs: Any) -> None:  # noqa: ARG002  # Required by SandboxFactory interface
        """Delete a LangSmith sandbox.

        Args:
            sandbox_id: Sandbox name to delete
            **kwargs: Additional parameters
        """
        self._client.delete_sandbox(sandbox_id)
