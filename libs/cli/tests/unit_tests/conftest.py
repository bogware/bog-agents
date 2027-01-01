"""Shared fixtures for CLI unit tests."""

import contextlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

# Some of the package resolves the bog-agents home while it is being imported
# (the shared log handler, module-level path constants). That happens during
# collection, before the per-test `_isolated_bog_home` fixture below, so those
# captured the developer's real `~/.bog-agents`: a full run appended to the
# real log there. Set a home for the whole run before anything is imported.
# `tempfile.gettempdir()` is the per-session root `tests/conftest.py` set up.
os.environ["BOG_AGENTS_HOME"] = str(Path(tempfile.gettempdir()) / "bog-home")


@pytest.fixture(autouse=True, scope="session")
def _mock_ollama_http() -> Iterator[None]:
    """Block Ollama HTTP discovery during unit tests.

    ``_fetch_ollama_models_via_http`` hits ``localhost/api/tags`` which fails
    under ``--disable-socket``.  Returning an empty tuple is the correct
    no-daemon fallback and keeps tests hermetic.
    """
    with (
        patch(
            "bog_agents_cli.provider_catalog._fetch_ollama_models_via_http",
            return_value=(),
        ),
        patch(
            "bog_agents_cli.doctor._get_ollama_version",
            return_value=None,
        ),
        # `create_model` asks Ollama what window it serves; a developer's
        # running daemon must not change what a unit test sees.
        patch(
            "bog_agents_cli.local_runtime.fetch_ollama_show",
            return_value=None,
        ),
    ):
        yield


@pytest.fixture(autouse=True, scope="session")
def _warm_model_caches() -> None:
    """Pre-populate model-config caches once per xdist worker.

    Tests like the model-selector UI tests call `get_available_models()` and
    `get_model_profiles()` during widget init.  Without a warm cache the first
    invocation in each worker process pays ~800-1200 ms of disk I/O to discover
    provider profiles via `importlib.util`.  Paying that cost once per session
    instead of once per test shaves significant time off the overall run.

    Tests that explicitly need a clean cache (e.g. `test_model_config.py`) use
    their own function-scoped `clear_caches()` fixture which overrides this.
    """
    with contextlib.suppress(Exception):
        from bog_agents_cli.model_config import get_available_models, get_model_profiles

        get_available_models()
        get_model_profiles()


@pytest.fixture(autouse=True)
def _clear_langsmith_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent LangSmith env vars loaded from .env from leaking into tests.

    ``dotenv.load_dotenv()`` runs at ``bog_agents_cli.config`` import time and
    may inject ``LANGSMITH_*`` variables from a local ``.env`` file.  These
    cause spurious failures in unit tests that run with ``--disable-socket``
    because the LangSmith client attempts real HTTP requests.

    Each test that *needs* LangSmith variables should set them explicitly via
    ``monkeypatch.setenv`` or ``patch.dict("os.environ", ...)``.
    """
    for key in (
        "LANGSMITH_API_KEY",
        "LANGCHAIN_API_KEY",
        "LANGSMITH_TRACING",
        "LANGCHAIN_TRACING_V2",
        "LANGSMITH_PROJECT",
        "BOG_AGENTS_LANGSMITH_PROJECT",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _isolated_bog_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point `bog_agents_home()` at a per-test directory.

    Sessions, the spend ledger, team mailboxes and the vault otherwise land in
    the developer's real `~/.bog-agents` during a test run (CI runners start
    with an empty home, so this only makes local runs match them). A test that
    needs a specific home still wins by setting `BOG_AGENTS_HOME` itself.
    """
    monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "bog-home"))


@pytest.fixture(autouse=True)
def _no_startup_update_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a mounted app from asking PyPI for the latest release.

    Every `app.run_test()` started the background update check. Where sockets
    are allowed (the Windows CI cells, a local run) that is a request to PyPI
    per test, and once PyPI is ahead of the checkout the "Update available"
    notice it raises fails any test that counts notifications. The update
    functions themselves are tested directly, with the fetch mocked.
    """
    monkeypatch.setenv("BOG_AGENTS_NO_UPDATE_CHECK", "1")
