"""Middleware providing browser automation and web interaction.

Feature #24: Browser agent — headless browsing, testing, debugging.
Feature #25: Live preview server.
Feature #26: API testing tool.
Feature #27: Authenticated web fetching.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import shlex
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

from langchain.agents.middleware.types import (
    AgentMiddleware,
    ContextT,
    ResponseT,
)
from langchain.tools import ToolRuntime
from langchain_core.tools import BaseTool, StructuredTool
from typing_extensions import TypedDict

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# P0-C: SSRF + local-file-read gate
# ---------------------------------------------------------------------------
#
# ``urllib.request`` happily follows ``file://``, ``ftp://``,
# ``http://169.254.169.254/...`` (cloud metadata), RFC1918 ranges, and
# loopback. A model that's been steered by adversarial content (poisoned
# README, hostile MCP tool description, prompt-injected web search result)
# could fetch AWS creds from the IMDS endpoint and exfil them through a
# second call. We gate every URL passed to ``web_fetch`` / ``api_request``
# unless the caller explicitly opts in via ``allow_private_ips=True``.
# See P0-C in REVIEW.md.
_SAFE_SCHEMES = frozenset({"http", "https"})

_MAX_PREVIEW_SERVERS = 5
"""Cap on simultaneously-running preview servers per middleware instance.

A script that runs ``start_preview`` in a loop without ever calling
``stop_preview`` would otherwise pin every port the model picks and
leak subprocesses for the lifetime of the agent. The cap is per-
instance; restart the agent or call ``stop_all_preview_servers`` to
reset the slot count.
"""


def _is_url_safe(url: str, *, allow_private_ips: bool = False) -> tuple[bool, str]:
    """Return ``(is_safe, reason)`` for a URL about to be fetched.

    Args:
        url: The URL the model is requesting.
        allow_private_ips: When True (caller opt-in for legit internal
            services), private + loopback IPs and ``.local`` hostnames
            are permitted. Cloud metadata IPs are always rejected.

    Rejects, in order:

    1. ``file://``, ``ftp://``, ``data:``, ``gopher://`` and any other
       non-``http(s)`` scheme — these read disk or route through
       unexpected handlers in ``urllib.request``.
    2. URLs whose host is a link-local IPv4 (``169.254.0.0/16``) or the
       IPv6 equivalent — cloud metadata endpoints (AWS/GCP/Azure).
    3. Unless ``allow_private_ips``: loopback (``127.0.0.0/8``, ``::1``),
       RFC1918 (``10/8``, ``172.16/12``, ``192.168/16``), unique-local
       IPv6 (``fc00::/7``), site-local IPv6 (``fec0::/10``), and the
       reserved ``0.0.0.0/8`` block.

    Returns:
        ``(True, "")`` when the URL is safe to fetch, else
        ``(False, "<reason for caller / model>")``.
    """
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _SAFE_SCHEMES:
        return (False, f"refusing non-http(s) scheme {scheme!r} (URL: {url!r})")

    host = parsed.hostname
    if not host:
        return (False, f"refusing URL with no host: {url!r}")

    # Strip IPv6 brackets if any.
    host_stripped = host.strip("[]")

    # Resolve the hostname to its address set; we evaluate every resolved
    # address so a hostname that resolves to multiple addresses (some
    # private, some public) is still blocked when ANY is private.
    addresses: list[ipaddress._BaseAddress] = []
    try:
        ip = ipaddress.ip_address(host_stripped)
        addresses.append(ip)
    except ValueError:
        # Not a literal IP — resolve.
        try:
            for family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(host_stripped, None):
                if family in (socket.AF_INET, socket.AF_INET6):
                    # ``sockaddr[0]`` is typed broadly as ``str | int``
                    # by typeshed across address families. For AF_INET
                    # and AF_INET6 it's always a string in practice,
                    # but we narrow explicitly to keep ``ty`` happy and
                    # to guard against an exotic address family slipping
                    # past the filter above.
                    raw = sockaddr[0]
                    if not isinstance(raw, str):
                        continue
                    addr_str: str = raw
                    # Strip IPv6 scope id (``fe80::1%eth0`` → ``fe80::1``).
                    if "%" in addr_str:
                        addr_str = addr_str.split("%", 1)[0]
                    try:
                        addresses.append(ipaddress.ip_address(addr_str))
                    except ValueError:
                        continue
        except socket.gaierror as exc:
            # Hostname doesn't resolve — let urllib raise its own DNS error
            # (we're not the right layer to swallow this).
            return (False, f"DNS lookup failed for {host_stripped!r}: {exc}")

    if not addresses:
        return (False, f"could not resolve {host_stripped!r}")

    for addr in addresses:
        if addr.is_link_local:
            # Always blocked — covers AWS/GCP/Azure cloud-metadata IMDS.
            return (
                False,
                f"refusing link-local address {addr} (cloud-metadata IMDS endpoints are blocked unconditionally)",
            )
        if addr.is_multicast:
            return (False, f"refusing multicast address {addr}")
        if addr.is_unspecified:
            return (False, f"refusing unspecified address {addr}")
        if not allow_private_ips:
            if addr.is_loopback:
                return (
                    False,
                    (
                        f"refusing loopback address {addr} for {url!r}. "
                        "Pass ``allow_private_ips=True`` on BrowserAgentMiddleware "
                        "if you intend to talk to a local server."
                    ),
                )
            if addr.is_private:
                return (
                    False,
                    (
                        f"refusing private address {addr} for {url!r}. "
                        "Pass ``allow_private_ips=True`` on BrowserAgentMiddleware "
                        "if you intend to talk to an internal service."
                    ),
                )
            if addr.is_reserved:
                return (False, f"refusing reserved address {addr}")
    return (True, "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirect handler that refuses to follow — we re-vet each hop manually."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def safe_urlopen(
    req: urllib.request.Request,
    *,
    allow_private_ips: bool,
    timeout: float = 30.0,
    max_redirects: int = 5,
) -> Any:
    """Urlopen that re-validates EVERY redirect hop against the SSRF gate.

    The default opener follows 3xx redirects transparently, so a public URL
    that 302-redirects to ``http://169.254.169.254/...`` (cloud metadata) or
    an RFC1918 host would bypass the one-shot ``_is_url_safe`` check. This
    opener refuses automatic redirects and re-runs the gate on each Location
    before following it. (REVIEW.md v2 P1-6 / P1-74.)

    Raises:
        PermissionError: if any hop (initial or redirect target) is unsafe.
        urllib.error.HTTPError / URLError: as urlopen would, for non-3xx errors.
    """
    opener = urllib.request.build_opener(_NoRedirect)
    current = req
    for _ in range(max_redirects + 1):
        url = current.full_url
        safe, reason = _is_url_safe(url, allow_private_ips=allow_private_ips)
        if not safe:
            raise PermissionError(reason)
        try:
            return opener.open(current, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and "location" in {k.lower() for k in exc.headers}:
                location = exc.headers["Location"] or exc.headers["location"]
                target = urllib.parse.urljoin(url, location)
                # 303 (and commonly 301/302) downgrade to GET; 307/308 preserve method/body.
                method = "GET" if exc.code in (301, 302, 303) else current.get_method()
                data = None if exc.code in (301, 302, 303) else current.data
                current = urllib.request.Request(target, method=method, data=data)
                for key, value in (req.headers or {}).items():
                    current.add_header(key, value)
                continue
            raise
    msg = f"too many redirects (> {max_redirects})"
    raise PermissionError(msg)


class BrowserAgentState(TypedDict):
    """State for the browser agent middleware."""


class BrowserAgentMiddleware(AgentMiddleware[BrowserAgentState, ContextT, ResponseT]):
    """Middleware for browser automation and web interaction.

    Provides tools for headless browsing, API testing, and web fetching.

    Args:
        working_dir: Working directory.
        allowed_domains: List of allowed domains for browsing.
    """

    state_schema = BrowserAgentState

    def __init__(
        self,
        *,
        working_dir: Path | None = None,
        allowed_domains: list[str] | None = None,
        allow_private_ips: bool = False,
    ) -> None:
        self._working_dir = working_dir or Path.cwd()
        self._allowed_domains = set(allowed_domains) if allowed_domains else None
        # Opt-in: when True the SSRF gate permits loopback / RFC1918 / ULA
        # so this middleware can talk to a developer-local server or an
        # internal API. Cloud-metadata link-local addresses are always
        # rejected regardless. See P0-C in REVIEW.md.
        self._allow_private_ips = bool(allow_private_ips)
        self._preview_processes: dict[int, subprocess.Popen[str]] = {}
        self.tools = self._build_tools()

    def _is_domain_allowed(self, url: str) -> bool:
        """Check if URL domain is allowed.

        Args:
            url: URL to check.

        Returns:
            True if allowed.
        """
        if self._allowed_domains is None:
            return True
        parsed = urlparse(url)
        return parsed.hostname in self._allowed_domains if parsed.hostname else False

    def _build_tools(self) -> list[BaseTool]:
        """Build browser and API tools."""
        middleware = self

        def web_fetch(
            runtime: ToolRuntime[None, BrowserAgentState],
            url: Annotated[str, "URL to fetch"],
            method: Annotated[str, "HTTP method: GET, POST, PUT, DELETE, PATCH"] = "GET",
            headers: Annotated[dict[str, str] | None, "Optional HTTP headers"] = None,
            body: Annotated[str | None, "Optional request body"] = None,
            extract_text: Annotated[bool, "Extract readable text from HTML"] = True,
        ) -> str:
            """Fetch a URL with optional authentication headers.

            Supports various HTTP methods for API testing.
            """
            if not middleware._is_domain_allowed(url):
                return f"Error: Domain not in allowed list for URL: {url}"

            safe, reason = _is_url_safe(url, allow_private_ips=middleware._allow_private_ips)
            if not safe:
                logger.warning("browser_agent.web_fetch SSRF gate: %s", reason)
                return f"Error: {reason}"

            try:
                req = urllib.request.Request(url, method=method)
                if headers:
                    for key, value in headers.items():
                        req.add_header(key, value)
                if body:
                    req.data = body.encode("utf-8")

                with safe_urlopen(req, allow_private_ips=middleware._allow_private_ips, timeout=30) as response:
                    content = response.read().decode("utf-8", errors="replace")
                    status = response.status
                    resp_headers = dict(response.headers)

                    result = f"HTTP {status} {method} {url}\n"
                    result += f"Headers: {json.dumps(resp_headers, indent=2)[:500]}\n"
                    if extract_text and "text/html" in resp_headers.get("Content-Type", ""):
                        # Basic HTML text extraction
                        import re

                        text = re.sub(r"<[^>]+>", " ", content)
                        text = re.sub(r"\s+", " ", text).strip()
                        result += f"Content (text): {text[:2000]}"
                    else:
                        result += f"Content: {content[:2000]}"
                    return result
            except Exception as e:
                return f"Error fetching {url}: {e}"

        def api_request(
            runtime: ToolRuntime[None, BrowserAgentState],
            url: Annotated[str, "API endpoint URL"],
            method: Annotated[str, "HTTP method"] = "GET",
            headers: Annotated[dict[str, str] | None, "Request headers (e.g., Authorization)"] = None,
            json_body: Annotated[dict[str, Any] | None, "JSON request body"] = None,
        ) -> str:
            """Send an API request and return the response with timing info."""
            import time

            start = time.monotonic()

            if not middleware._is_domain_allowed(url):
                return f"Error: Domain not in allowed list for URL: {url}"

            safe, reason = _is_url_safe(url, allow_private_ips=middleware._allow_private_ips)
            if not safe:
                logger.warning("browser_agent.api_request SSRF gate: %s", reason)
                return f"Error: {reason}"

            try:
                req = urllib.request.Request(url, method=method)
                req.add_header("Content-Type", "application/json")
                req.add_header("Accept", "application/json")
                if headers:
                    for key, value in headers.items():
                        req.add_header(key, value)
                data = json.dumps(json_body).encode("utf-8") if json_body else None
                if data:
                    req.data = data

                with safe_urlopen(req, allow_private_ips=middleware._allow_private_ips, timeout=30) as response:
                    elapsed = (time.monotonic() - start) * 1000
                    content = response.read().decode("utf-8", errors="replace")
                    status = response.status

                    result = f"HTTP {status} {method} {url} ({elapsed:.0f}ms)\n"
                    try:
                        parsed = json.loads(content)
                        result += json.dumps(parsed, indent=2)[:3000]
                    except json.JSONDecodeError:
                        result += content[:3000]
                    return result
            except Exception as e:
                elapsed = (time.monotonic() - start) * 1000
                return f"Error: {method} {url} ({elapsed:.0f}ms): {e}"

        def start_preview_server(
            runtime: ToolRuntime[None, BrowserAgentState],
            command: Annotated[str, "Command to start dev server (e.g., 'npm run dev')"],
            port: Annotated[int, "Expected port number"] = 3000,
        ) -> str:
            """Start a local dev server for previewing changes."""
            # Use shlex so quoted args (``npm run dev -- --port 3001``)
            # and embedded whitespace parse the way a human shell would,
            # not the way naive ``command.split()`` would. Refuse to
            # spawn a server if the model passed shell metacharacters
            # we can't safely interpret — pipes/redirects/backticks
            # belong in the LocalShellBackend ``execute`` path, not in
            # a tool that's supposed to start one process.
            try:
                argv = shlex.split(command, posix=True)
            except ValueError as exc:
                return f"Error: could not parse command ({exc})."
            if not argv:
                return "Error: empty command."
            for token in argv:
                if any(ch in token for ch in (";", "|", "&", "`", "$(", ">", "<")):
                    return (
                        "Error: refusing to start preview server with shell "
                        "metacharacters in command. Use the shell execute "
                        "tool instead for piped or redirected commands."
                    )
            # Reap completed processes so a script that started + stopped
            # many servers gets the slot back. ``poll()`` is None while
            # alive; any other value means the process exited.
            for stale_port in list(middleware._preview_processes):
                stale = middleware._preview_processes[stale_port]
                if stale.poll() is not None:
                    middleware._preview_processes.pop(stale_port, None)
            if len(middleware._preview_processes) >= _MAX_PREVIEW_SERVERS:
                ports = sorted(middleware._preview_processes)
                return (
                    f"Error: already running {len(ports)} preview server(s) "
                    f"(cap {_MAX_PREVIEW_SERVERS}). Call stop_preview / "
                    "stop_all_preview_servers before starting another. "
                    f"Active ports: {ports}."
                )
            if port in middleware._preview_processes:
                return f"Error: port {port} already has a running preview server; stop it first or pick a different port."
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=middleware._working_dir,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,  # interactive prompts must not block the agent
                    text=True,
                )
                middleware._preview_processes[port] = process
                return f"Started preview server (PID={process.pid}) on port {port}.\nURL: http://localhost:{port}"
            except (OSError, FileNotFoundError) as e:
                return f"Error starting server: {e}"

        def stop_preview_server(
            runtime: ToolRuntime[None, BrowserAgentState],
            port: Annotated[int, "Port of server to stop"] = 3000,
        ) -> str:
            """Stop a running preview server."""
            process = middleware._preview_processes.pop(port, None)
            if process is None:
                return f"No server running on port {port}"
            process.terminate()
            return f"Stopped server on port {port}"

        def stop_all_preview_servers(
            runtime: ToolRuntime[None, BrowserAgentState],
        ) -> str:
            """Stop every preview server this middleware is tracking.

            Useful as a cleanup step at the end of a multi-server
            workflow, or before starting a fresh set when the cap has
            been hit.
            """
            if not middleware._preview_processes:
                return "No preview servers are running."
            stopped: list[int] = []
            for port, process in list(middleware._preview_processes.items()):
                try:
                    process.terminate()
                except OSError as exc:
                    logger.warning("preview server on port %d would not terminate: %s", port, exc)
                stopped.append(port)
                middleware._preview_processes.pop(port, None)
            return f"Stopped {len(stopped)} preview server(s) on port(s): {sorted(stopped)}"

        return [
            StructuredTool.from_function(name="web_fetch", description="Fetch a URL with auth support.", func=web_fetch),
            StructuredTool.from_function(name="api_request", description="Send an API request with timing.", func=api_request),
            StructuredTool.from_function(name="start_preview", description="Start a local dev server.", func=start_preview_server),
            StructuredTool.from_function(name="stop_preview", description="Stop a preview server.", func=stop_preview_server),
            StructuredTool.from_function(
                name="stop_all_preview_servers", description="Stop every tracked preview server.", func=stop_all_preview_servers
            ),
        ]
