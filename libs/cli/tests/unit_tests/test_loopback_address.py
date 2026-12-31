"""A `localhost` server is reached at `127.0.0.1` once it has answered there, and never otherwise."""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING

import pytest

from bog_agents_cli import local_provider, local_runtime
from bog_agents_cli.local_runtime import ipv4_loopback_url, prefer_ipv4_loopback

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@pytest.fixture(autouse=True)
def _forget_ports() -> Iterator[None]:
    local_runtime._ipv4_loopback_ports.clear()
    yield
    local_runtime._ipv4_loopback_ports.clear()


def _answers(*ports: int) -> Callable[[int], bool]:
    return lambda port: port in ports


class TestSpelling:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://localhost:11434", "http://127.0.0.1:11434"),
            ("http://localhost:1234/v1", "http://127.0.0.1:1234/v1"),
            ("http://LocalHost:8080/v1", "http://127.0.0.1:8080/v1"),
            ("http://localhost", "http://127.0.0.1"),
            ("http://localhost:8000/v1?x=1", "http://127.0.0.1:8000/v1?x=1"),
        ],
    )
    def test_plain_http_to_localhost_is_rewritten(
        self, url: str, expected: str
    ) -> None:
        assert ipv4_loopback_url(url) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "https://localhost:8443/v1",  # the certificate names `localhost`
            "http://user:secret@localhost:8000/v1",
            "http://127.0.0.1:11434",
            "http://[::1]:11434",
            "http://localhost.example.com:8000/v1",
            "http://my-localhost:8000",
            "http://10.0.0.7:8000/v1",
            "http://localhost:notaport/v1",
            "localhost:8000",
            "",
        ],
    )
    def test_anything_else_is_left_alone(self, url: str) -> None:
        assert ipv4_loopback_url(url) is None
        assert prefer_ipv4_loopback(url, accepts=lambda _port: True) == url


class TestPreference:
    def test_a_server_answering_on_ipv4_gets_the_address(self) -> None:
        assert (
            prefer_ipv4_loopback("http://localhost:11434", accepts=_answers(11434))
            == "http://127.0.0.1:11434"
        )

    def test_a_server_not_answering_on_ipv4_keeps_its_name(self) -> None:
        """IPv6 only, or not started yet: the user's spelling is the one that can still work."""
        assert (
            prefer_ipv4_loopback("http://localhost:11434", accepts=_answers())
            == "http://localhost:11434"
        )

    def test_the_default_port_is_checked_when_none_is_written(self) -> None:
        asked: list[int] = []

        def accepts(port: int) -> bool:
            asked.append(port)
            return True

        assert (
            prefer_ipv4_loopback("http://localhost/v1", accepts=accepts)
            == "http://127.0.0.1/v1"
        )
        assert asked == [80]

    def test_a_port_is_asked_about_once(self) -> None:
        asked: list[int] = []

        def accepts(port: int) -> bool:
            asked.append(port)
            return True

        for _ in range(3):
            prefer_ipv4_loopback("http://localhost:1234/v1", accepts=accepts)

        assert asked == [1234]

    def test_a_server_that_was_down_is_asked_about_again(self) -> None:
        up = {"now": False}
        accepts = lambda _port: up["now"]  # noqa: E731

        assert (
            prefer_ipv4_loopback("http://localhost:1234/v1", accepts=accepts)
            == "http://localhost:1234/v1"
        )
        up["now"] = True
        assert (
            prefer_ipv4_loopback("http://localhost:1234/v1", accepts=accepts)
            == "http://127.0.0.1:1234/v1"
        )

    def test_a_failing_probe_leaves_the_url_alone(self) -> None:
        def accepts(_port: int) -> bool:
            msg = "sockets are not available here"
            raise RuntimeError(msg)

        assert (
            prefer_ipv4_loopback("http://localhost:1234/v1", accepts=accepts)
            == "http://localhost:1234/v1"
        )

    def test_the_probe_reports_what_the_connection_attempt_did(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[tuple[tuple[str, int], float]] = []

        class _Connection:
            def close(self) -> None:
                pass

        def connects(address: tuple[str, int], timeout: float) -> _Connection:
            asked.append((address, timeout))
            return _Connection()

        def refused(address: tuple[str, int], timeout: float) -> _Connection:
            raise ConnectionRefusedError

        def blocked(address: tuple[str, int], timeout: float) -> _Connection:
            msg = "sockets are disabled"  # what pytest-socket and some sandboxes raise
            raise RuntimeError(msg)

        monkeypatch.setattr(local_runtime.socket, "create_connection", connects)
        assert local_runtime._ipv4_loopback_accepts(1234) is True
        assert asked == [(("127.0.0.1", 1234), local_runtime.LOOPBACK_PROBE_SECONDS)]

        monkeypatch.setattr(local_runtime.socket, "create_connection", refused)
        assert local_runtime._ipv4_loopback_accepts(1234) is False

        monkeypatch.setattr(local_runtime.socket, "create_connection", blocked)
        assert local_runtime._ipv4_loopback_accepts(1234) is False

    def test_the_real_probe_finds_a_listening_port_and_not_a_closed_one(self) -> None:
        try:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        except (
            RuntimeError
        ):  # pytest-socket, on the cells that run with --disable-socket
            pytest.skip("sockets are disabled in this run")
        with server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]

            assert (
                prefer_ipv4_loopback(f"http://localhost:{port}/v1")
                == f"http://127.0.0.1:{port}/v1"
            )

        local_runtime._ipv4_loopback_ports.clear()
        assert (
            prefer_ipv4_loopback(f"http://localhost:{port}/v1")
            == f"http://localhost:{port}/v1"
        )


class TestWhereItApplies:
    def test_the_local_providers_configured_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(local_runtime, "_ipv4_loopback_ports", {1234})

        assert (
            local_provider.configured_base_url("local", "localhost:1234")
            == "http://127.0.0.1:1234/v1"
        )

    def test_the_local_providers_environment_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(local_runtime, "_ipv4_loopback_ports", {8080})
        monkeypatch.setenv("BOG_AGENTS_LOCAL_BASE_URL", "http://localhost:8080")

        assert local_provider.configured_base_url("local") == "http://127.0.0.1:8080/v1"

    def test_a_remote_server_is_untouched(self) -> None:
        assert (
            local_provider.configured_base_url("local", "http://10.0.0.7:8000/v1")
            == "http://10.0.0.7:8000/v1"
        )

    def test_any_providers_configured_base_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A proxy such as LiteLLM on `localhost` is the same case as a local runtime."""
        from bog_agents_cli import config

        monkeypatch.setattr(local_runtime, "_ipv4_loopback_ports", {4000})

        assert (
            config._loopback_base_url("http://localhost:4000")
            == "http://127.0.0.1:4000"
        )
        assert (
            config._loopback_base_url("https://api.example.com/v1")
            == "https://api.example.com/v1"
        )

    def test_ollama_host_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bog_agents_cli import config

        monkeypatch.setattr(local_runtime, "_ipv4_loopback_ports", {11434})
        monkeypatch.setenv("OLLAMA_HOST", "localhost:11434")

        assert (
            config._get_provider_kwargs("ollama").get("base_url")
            == "http://127.0.0.1:11434"
        )

    def test_ollama_host_already_an_address_is_left_to_the_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bog_agents_cli import config

        monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")

        assert "base_url" not in config._get_provider_kwargs("ollama")
