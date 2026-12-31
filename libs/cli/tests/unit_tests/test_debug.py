"""Tests for _debug.configure_debug_logging."""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

import pytest

import bog_agents_cli._debug as _debug_mod
from bog_agents_cli._debug import configure_debug_logging


def _reset_shared_handler() -> None:
    """Reset the module-level shared handler so tests start clean."""
    if _debug_mod._shared_handler is not None:
        _debug_mod._shared_handler.close()
        _debug_mod._shared_handler = None
    _debug_mod._shared_handler_unavailable = False
    _debug_mod._active_log_path = None


class TestConfigureDebugLogging:
    def test_always_attaches_handler(self, tmp_path) -> None:
        """A rotating file handler is always attached (even without BOG_AGENTS_DEBUG)."""
        _reset_shared_handler()
        logger = logging.getLogger("test.debug.always_on")
        log_file = tmp_path / "test.log"
        with patch.dict(
            os.environ, {"BOG_AGENTS_DEBUG_FILE": str(log_file)}, clear=True
        ):
            configure_debug_logging(logger)
        rotating = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
        assert len(rotating) == 1
        assert rotating[0].level == logging.WARNING
        # Cleanup
        _reset_shared_handler()
        for h in rotating:
            logger.removeHandler(h)

    def test_debug_env_lowers_level(self, tmp_path) -> None:
        """When BOG_AGENTS_DEBUG is set, handler level drops to DEBUG."""
        _reset_shared_handler()
        logger = logging.getLogger("test.debug.debug_level")
        log_file = tmp_path / "debug.log"
        with patch.dict(
            os.environ,
            {"BOG_AGENTS_DEBUG": "1", "BOG_AGENTS_DEBUG_FILE": str(log_file)},
        ):
            configure_debug_logging(logger)
        rotating = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
        assert len(rotating) == 1
        assert rotating[0].level == logging.DEBUG
        assert logger.level == logging.DEBUG
        # Cleanup
        _reset_shared_handler()
        for h in rotating:
            logger.removeHandler(h)

    def test_custom_path_used(self, tmp_path) -> None:
        _reset_shared_handler()
        logger = logging.getLogger("test.debug.custom_path")
        log_file = tmp_path / "custom.log"
        with patch.dict(
            os.environ,
            {"BOG_AGENTS_DEBUG": "1", "BOG_AGENTS_DEBUG_FILE": str(log_file)},
        ):
            configure_debug_logging(logger)
        rotating = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
        assert len(rotating) >= 1
        assert str(log_file) in rotating[-1].baseFilename
        # Cleanup
        _reset_shared_handler()
        for h in rotating:
            logger.removeHandler(h)

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="/dev/null is not a blocking device on Windows; mkdir C:\\dev\\null\\impossible may succeed under admin",
    )
    def test_bad_path_prints_warning_no_crash(self, capsys) -> None:
        """Invalid log path should print warning to stderr, not crash."""
        _reset_shared_handler()
        logger = logging.getLogger("test.debug.bad_path")
        original_count = len(logger.handlers)
        # Use /dev/null as a directory (can't mkdir inside a file)
        with patch.dict(
            os.environ,
            {"BOG_AGENTS_DEBUG_FILE": "/dev/null/impossible/debug.log"},
            clear=True,
        ):
            configure_debug_logging(logger)
        assert len(logger.handlers) == original_count
        captured = capsys.readouterr()
        assert "Warning" in captured.err
        _reset_shared_handler()

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="/dev/null is not a blocking device on Windows; mkdir C:\\dev\\null may succeed under admin",
    )
    def test_default_path_falls_back_without_warning(self, tmp_path, capsys) -> None:
        """Default logging should quietly fall back when home path is unavailable."""
        _reset_shared_handler()
        logger = logging.getLogger("test.debug.default_fallback")
        fallback_log = tmp_path / "bog-agents" / "logs" / "bog_agents.log"

        with (
            patch.object(
                _debug_mod, "_DEFAULT_LOG_FILE", Path("/dev/null/impossible.log")
            ),
            patch(
                "bog_agents_cli._debug.tempfile.gettempdir", return_value=str(tmp_path)
            ),
            patch.dict(os.environ, {}, clear=True),
        ):
            configure_debug_logging(logger)

        rotating = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
        assert len(rotating) == 1
        assert rotating[0].baseFilename == str(fallback_log)
        assert capsys.readouterr().err == ""

        _reset_shared_handler()
        for h in rotating:
            logger.removeHandler(h)

    def test_idempotent(self, tmp_path) -> None:
        """Calling configure_debug_logging twice doesn't add duplicate handlers."""
        _reset_shared_handler()
        logger = logging.getLogger("test.debug.idempotent")
        log_file = tmp_path / "idem.log"
        with patch.dict(
            os.environ, {"BOG_AGENTS_DEBUG_FILE": str(log_file)}, clear=True
        ):
            configure_debug_logging(logger)
            configure_debug_logging(logger)
        rotating = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
        assert len(rotating) == 1
        # Cleanup
        _reset_shared_handler()
        for h in rotating:
            logger.removeHandler(h)


class TestRolloverOfASharedFile:
    """Another process holding the log must not turn rotation into an error."""

    @staticmethod
    def _handler(
        path: Path, max_bytes: int = 200
    ) -> _debug_mod._SharedRotatingFileHandler:
        handler = _debug_mod._SharedRotatingFileHandler(
            str(path), maxBytes=max_bytes, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        return handler

    @staticmethod
    def _record(text: str) -> logging.LogRecord:
        return logging.LogRecord("t", logging.WARNING, __file__, 1, text, None, None)

    def test_a_refused_rename_keeps_logging_and_prints_nothing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        log = tmp_path / "bog_agents.log"
        log.write_text("x" * 400 + "\n", encoding="utf-8")
        handler = self._handler(log)

        def _refuse(source: str, dest: str) -> None:
            raise PermissionError(
                32,
                "The process cannot access the file because it is being used by another process",
                source,
                None,
                dest,
            )

        monkeypatch.setattr(handler, "rotate", _refuse)
        try:
            handler.handle(self._record("first after the limit"))
            handler.handle(self._record("second after the limit"))
        finally:
            handler.close()

        assert capsys.readouterr().err == ""
        text = log.read_text(encoding="utf-8")
        assert "first after the limit" in text
        assert "second after the limit" in text
        assert not (tmp_path / "bog_agents.log.1").exists()

    def test_rotation_is_not_retried_on_every_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = tmp_path / "bog_agents.log"
        log.write_text("x" * 400 + "\n", encoding="utf-8")
        handler = self._handler(log)
        attempts: list[str] = []

        def _refuse(source: str, dest: str) -> None:
            attempts.append(source)
            raise PermissionError

        monkeypatch.setattr(handler, "rotate", _refuse)
        try:
            for index in range(5):
                handler.handle(self._record(f"record {index}"))
        finally:
            handler.close()

        assert len(attempts) == 1

    def test_rotation_resumes_once_the_file_is_free(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = tmp_path / "bog_agents.log"
        log.write_text("x" * 400 + "\n", encoding="utf-8")
        handler = self._handler(log)
        original = handler.rotate
        monkeypatch.setattr(
            handler, "rotate", lambda *_: (_ for _ in ()).throw(PermissionError())
        )
        try:
            handler.handle(self._record("while held"))
            monkeypatch.setattr(handler, "rotate", original)
            handler._retry_rollover_at = 0.0  # the cooling-off period has passed
            handler.handle(self._record("after release"))
        finally:
            handler.close()

        assert "while held" in (tmp_path / "bog_agents.log.1").read_text(
            encoding="utf-8"
        )
        assert log.read_text(encoding="utf-8") == "after release\n"

    def test_a_file_under_the_limit_is_untouched(self, tmp_path: Path) -> None:
        log = tmp_path / "bog_agents.log"
        handler = self._handler(log, max_bytes=10_000)
        try:
            handler.handle(self._record("small"))
        finally:
            handler.close()

        assert log.read_text(encoding="utf-8") == "small\n"
        assert list(tmp_path.iterdir()) == [log]

    @pytest.mark.skipif(
        sys.platform != "win32", reason="only Windows refuses to rename an open file"
    )
    def test_a_second_open_handle_on_windows_is_survived(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        log = tmp_path / "bog_agents.log"
        log.write_text("x" * 400 + "\n", encoding="utf-8")
        handler = self._handler(log)
        with log.open("a", encoding="utf-8"):  # stands in for the other process
            try:
                handler.handle(self._record("written anyway"))
            finally:
                handler.close()

        assert capsys.readouterr().err == ""
        assert "written anyway" in log.read_text(encoding="utf-8")

    def test_the_shared_handler_is_the_tolerant_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_shared_handler()
        monkeypatch.setenv("BOG_AGENTS_DEBUG_FILE", str(tmp_path / "bog_agents.log"))
        try:
            assert isinstance(
                _debug_mod._ensure_shared_handler(),
                _debug_mod._SharedRotatingFileHandler,
            )
        finally:
            _reset_shared_handler()


class TestLogLocation:
    """The log lives under the bog-agents home, wherever that is."""

    def test_it_follows_the_configured_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BOG_AGENTS_DEBUG_FILE", raising=False)
        monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "elsewhere"))

        assert (
            _debug_mod._get_log_path()
            == tmp_path / "elsewhere" / "logs" / "bog_agents.log"
        )

    def test_the_default_home_is_used_without_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BOG_AGENTS_DEBUG_FILE", raising=False)
        monkeypatch.delenv("BOG_AGENTS_HOME", raising=False)

        assert (
            _debug_mod._get_log_path()
            == Path.home() / ".bog-agents" / "logs" / "bog_agents.log"
        )

    def test_an_explicit_file_still_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "elsewhere"))
        monkeypatch.setenv("BOG_AGENTS_DEBUG_FILE", str(tmp_path / "mine.log"))

        assert _debug_mod._get_log_path() == tmp_path / "mine.log"

    def test_the_handler_opens_the_file_under_the_configured_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_shared_handler()
        monkeypatch.delenv("BOG_AGENTS_DEBUG_FILE", raising=False)
        monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "elsewhere"))
        try:
            handler = _debug_mod._ensure_shared_handler()

            assert handler is not None
            assert (
                Path(handler.baseFilename)
                == tmp_path / "elsewhere" / "logs" / "bog_agents.log"
            )
        finally:
            _reset_shared_handler()
