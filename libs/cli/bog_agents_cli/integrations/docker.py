# ruff: noqa: S404,S603  -- subprocess required for docker CLI; args are list-form (no shell injection)
"""Docker sandbox backend for bog-agents-cli.

Runs agent commands inside a Docker container. The host working directory
is mounted read-write so file edits made by the agent are reflected on disk.

Requirements:
- Docker Engine installed and the ``docker`` CLI on PATH.
- The specified image pulled (or pullable at start).

Usage::

    bog-agents --sandbox docker
    bog-agents --sandbox docker --sandbox-id <container-name-or-id>

Environment variables:
    BOG_DOCKER_IMAGE   Base image to use (default: ``python:3.11-slim``).
    BOG_DOCKER_MEMORY  Memory limit (default: ``2g``).
    BOG_DOCKER_CPUS    CPU quota (default: ``2.0``).
"""

from __future__ import annotations

import logging
import os
import subprocess
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bog_agents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from bog_agents.backends.sandbox import BaseSandbox

from bog_agents_cli.integrations.sandbox_provider import SandboxError, SandboxProvider

if TYPE_CHECKING:
    from bog_agents.backends.protocol import FileOperationError

logger = logging.getLogger(__name__)

_DEFAULT_IMAGE = "python:3.11-slim"
_DEFAULT_MEMORY = "2g"
_DEFAULT_CPUS = "2.0"
_CONTAINER_WORKDIR = "/workspace"
_FILE_TRANSFER_TIMEOUT = 120

# File transfer goes through `docker exec` with the bytes on stdin / stdout, so
# binary content survives and nothing is staged on the host. The path is passed
# as `$1`, never spliced into the script. Exit codes above 20 are ours.
_EXIT_IS_DIRECTORY = 21
_EXIT_NOT_FOUND = 22
_EXIT_DENIED = 23
_READ_SCRIPT = (
    f'if [ -d "$1" ]; then exit {_EXIT_IS_DIRECTORY}; fi; '
    f'if [ ! -e "$1" ]; then exit {_EXIT_NOT_FOUND}; fi; '
    f'if [ ! -r "$1" ]; then exit {_EXIT_DENIED}; fi; '
    'exec cat -- "$1"'
)
_WRITE_SCRIPT = (
    f'if [ -d "$1" ]; then exit {_EXIT_IS_DIRECTORY}; fi; '
    f'mkdir -p -- "$(dirname -- "$1")" 2>/dev/null || exit {_EXIT_DENIED}; '
    f'cat > "$1" 2>/dev/null || exit {_EXIT_DENIED}'
)
_TRANSFER_ERRORS: dict[int, FileOperationError] = {
    _EXIT_IS_DIRECTORY: "is_directory",
    _EXIT_NOT_FOUND: "file_not_found",
    _EXIT_DENIED: "permission_denied",
}


class DockerBackend(BaseSandbox):
    """Sandbox backend that executes commands inside a Docker container.

    The host's current working directory is mounted at /workspace inside the
    container, giving the agent read-write access to the project files.

    Attributes:
        _container_id: Docker container ID (short hash).
        _image: Docker image used for this container.
    """

    def __init__(self, container_id: str, *, image: str = _DEFAULT_IMAGE) -> None:
        """Initialise with a running container.

        Args:
            container_id: Running container ID or name.
            image: Image the container was started from.
        """
        self._container_id = container_id
        self._image = image

    @property
    def id(self) -> str:
        """Unique identifier for this sandbox (container ID)."""
        return self._container_id

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """Execute a shell command inside the container.

        Args:
            command: Shell command string to execute.
            timeout: Max seconds to wait (default: 300).

        Returns:
            ExecuteResponse with stdout and stderr merged and the exit code.
        """
        timeout = timeout or 300
        try:
            result = subprocess.run(
                ["docker", "exec", self._container_id, "bash", "-c", command],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            combined = result.stdout + (("\n" + result.stderr) if result.stderr else "")
            return ExecuteResponse(
                output=combined.strip(),
                exit_code=result.returncode,
            )
        except subprocess.TimeoutExpired:
            return ExecuteResponse(
                output=f"Command timed out after {timeout}s",
                exit_code=124,
            )
        except Exception as exc:
            return ExecuteResponse(
                output=f"docker exec failed: {exc}",
                exit_code=1,
            )

    def _transfer(
        self, script: str, path: str, *, data: bytes | None = None
    ) -> tuple[bytes | None, FileOperationError | None]:
        """Run one file-transfer script in the container.

        Args:
            script: `_READ_SCRIPT` or `_WRITE_SCRIPT`.
            path: Path inside the container (relative paths resolve against
                the container's working directory).
            data: Bytes to send on stdin for a write.

        Returns:
            `(stdout, None)` on success, `(None, error)` otherwise. A failure
            that is not one of the script's own exit codes (a stopped
            container, a timeout) is reported as `permission_denied`, the
            closest of the standard codes, with the detail in the debug log.
        """
        if not path or "\x00" in path:
            return None, "invalid_path"
        argv = ["docker", "exec"]
        if data is not None:
            argv.append("-i")
        argv += [self._container_id, "sh", "-c", script, "sh", path]
        try:
            result = subprocess.run(
                argv,
                input=data,
                capture_output=True,
                timeout=_FILE_TRANSFER_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("docker file transfer failed for %s: %s", path, exc)
            return None, "permission_denied"
        if result.returncode != 0:
            error = _TRANSFER_ERRORS.get(result.returncode)
            if error is None:
                logger.debug(
                    "docker file transfer for %s exited %d: %s",
                    path,
                    result.returncode,
                    result.stderr.decode("utf-8", "replace").strip(),
                )
                error = "permission_denied"
            return None, error
        return result.stdout, None

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Read files out of the container.

        Args:
            paths: Paths inside the container.

        Returns:
            One response per path, in order. A file that cannot be read gets
            an error code instead of content; the others are still returned.
        """
        responses: list[FileDownloadResponse] = []
        for path in paths:
            content, error = self._transfer(_READ_SCRIPT, path)
            responses.append(
                FileDownloadResponse(path=path, content=content, error=error)
            )
        return responses

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Write files into the container, creating parent directories.

        Args:
            files: `(path, content)` pairs; paths are inside the container.

        Returns:
            One response per file, in order. A file that cannot be written
            gets an error code; the others are still written.
        """
        responses: list[FileUploadResponse] = []
        for path, content in files:
            _out, error = self._transfer(_WRITE_SCRIPT, path, data=content)
            responses.append(FileUploadResponse(path=path, error=error))
        return responses


class DockerProvider(SandboxProvider):
    """Lifecycle manager for Docker sandbox containers.

    Creates containers with the host working directory mounted, installs
    common Python tooling, and stops/removes them on cleanup.

    Attributes:
        _image: Docker image to use.
        _memory: Container memory limit.
        _cpus: Container CPU quota.
        _cwd: Host directory to mount at /workspace.
    """

    def __init__(
        self,
        *,
        image: str | None = None,
        memory: str | None = None,
        cpus: str | None = None,
        cwd: str | None = None,
    ) -> None:
        """Initialise the provider.

        Args:
            image: Docker image name (defaults to BOG_DOCKER_IMAGE env or python:3.11-slim).
            memory: Memory limit string e.g. '2g' (defaults to BOG_DOCKER_MEMORY env).
            cpus: CPU quota string e.g. '2.0' (defaults to BOG_DOCKER_CPUS env).
            cwd: Host directory to mount (defaults to current working directory).
        """
        self._image = image or os.environ.get("BOG_DOCKER_IMAGE", _DEFAULT_IMAGE)
        self._memory = memory or os.environ.get("BOG_DOCKER_MEMORY", _DEFAULT_MEMORY)
        self._cpus = cpus or os.environ.get("BOG_DOCKER_CPUS", _DEFAULT_CPUS)
        self._cwd = cwd or str(Path.cwd())

    def get_or_create(
        self,
        *,
        sandbox_id: str | None = None,
        **kwargs: Any,  # noqa: ARG002
    ) -> DockerBackend:
        """Return an existing container or start a new one.

        Args:
            sandbox_id: Existing container name or ID to reuse.
            **kwargs: Ignored (for interface compatibility).

        Returns:
            DockerBackend wrapping the container.
        """
        if sandbox_id:
            return self._attach(sandbox_id)
        return self._start_new()

    def delete(self, *, sandbox_id: str, **kwargs: Any) -> None:  # noqa: ARG002,PLR6301
        """Stop and remove a container.

        Args:
            sandbox_id: Container name or ID to remove.
            **kwargs: Ignored.

        Raises:
            SandboxError: If Docker remove command fails.
        """
        try:
            subprocess.run(
                ["docker", "rm", "-f", sandbox_id],
                capture_output=True,
                check=False,
                timeout=30,
            )
        except Exception as exc:
            msg = f"Failed to remove Docker container {sandbox_id}"
            raise SandboxError(msg) from exc

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _check_docker() -> None:
        """Raise SandboxError if docker CLI is not available.

        Raises:
            SandboxError: When docker is not installed or its daemon is not running.
        """
        try:
            result = subprocess.run(
                ["docker", "info"],
                capture_output=True,
                timeout=10,
                check=False,
            )
            if result.returncode != 0:
                msg = "Docker daemon is not running. Start Docker and try again."
                raise SandboxError(msg)
        except FileNotFoundError as exc:
            msg = "Docker CLI not found. Install Docker: https://docs.docker.com/get-docker/"
            raise SandboxError(msg) from exc

    def _start_new(self) -> DockerBackend:
        """Start a fresh container and return a DockerBackend for it.

        Returns:
            DockerBackend wrapping the new container.

        Raises:
            SandboxError: If the container fails to start.
        """
        self._check_docker()

        name = f"bog-agents-{uuid.uuid4().hex[:8]}"
        host_dir = str(Path(self._cwd).resolve())

        cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--memory",
            self._memory,
            "--cpus",
            self._cpus,
            "-v",
            f"{host_dir}:{_CONTAINER_WORKDIR}",
            "-w",
            _CONTAINER_WORKDIR,
            "--rm",
            self._image,
            "tail",
            "-f",
            "/dev/null",  # keep alive
        ]

        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120, check=False
            )
        except Exception as exc:
            msg = f"Failed to start Docker container: {exc}"
            raise SandboxError(msg) from exc

        if result.returncode != 0:
            msg = f"Docker container failed to start:\n{result.stderr.strip()}"
            raise SandboxError(msg)

        container_id = result.stdout.strip()[:12]
        try:
            backend = DockerBackend(container_id, image=self._image)
            # Bootstrap: install pip if missing (slim images often omit it)
            backend.execute(
                "which pip3 || "
                "(apt-get update -qq && apt-get install -y -qq python3-pip)"
            )
        except BaseException:
            # The container is already running; do not leave it behind.
            self.delete(sandbox_id=container_id)
            raise
        return backend

    def _attach(self, sandbox_id: str) -> DockerBackend:
        """Attach to an existing running container.

        Args:
            sandbox_id: Container name or ID.

        Returns:
            DockerBackend wrapping the existing container.

        Raises:
            SandboxError: If the container is not running.
        """
        self._check_docker()
        try:
            result = subprocess.run(
                ["docker", "inspect", "--format", "{{.State.Running}}", sandbox_id],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except Exception as exc:
            msg = f"Cannot inspect Docker container {sandbox_id}"
            raise SandboxError(msg) from exc

        if result.stdout.strip() != "true":
            msg = f"Container '{sandbox_id}' is not running. Start it first or omit --sandbox-id."
            raise SandboxError(msg)
        return DockerBackend(sandbox_id, image=self._image)

    @staticmethod
    def is_available() -> bool:
        """Return True if the docker CLI is on PATH and the daemon responds.

        Returns:
            True when Docker is usable, False otherwise.
        """
        try:
            result = subprocess.run(
                ["docker", "info"], capture_output=True, timeout=5, check=False
            )
            return result.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False

    @staticmethod
    def detect_devcontainer(repo_path: str = ".") -> dict[str, str] | None:
        """Detect a devcontainer configuration in *repo_path*.

        Looks for `.devcontainer/devcontainer.json` or `.devcontainer.json`.
        Returns a dict with ``image`` and ``name`` keys if found.

        Args:
            repo_path: Directory to search.

        Returns:
            Dict with detected config, or None if no devcontainer found.
        """
        import json

        candidates = [
            Path(repo_path) / ".devcontainer" / "devcontainer.json",
            Path(repo_path) / ".devcontainer.json",
        ]
        for candidate in candidates:
            if candidate.exists():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                    image = data.get("image", _DEFAULT_IMAGE)
                    name = data.get("name", "devcontainer")
                    return {"image": image, "name": name}
                except Exception:
                    return None
        return None


def get_docker_provider(*, cwd: str | None = None) -> DockerProvider:
    """Convenience factory respecting devcontainer.json image selection.

    Args:
        cwd: Project directory (defaults to cwd).

    Returns:
        DockerProvider configured with the devcontainer image (if found) or
        the default image.
    """
    cwd = cwd or str(Path.cwd())
    devcontainer = DockerProvider.detect_devcontainer(cwd)
    image = devcontainer["image"] if devcontainer else None
    return DockerProvider(image=image, cwd=cwd)
