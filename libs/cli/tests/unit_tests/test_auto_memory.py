"""Tests for agent-written auto-memories (ROADMAP #13)."""

from __future__ import annotations

from pathlib import Path

import pytest

from bog_agents_cli.auto_memory import (
    _SECTION,
    append_memory,
    auto_memory_tools,
)


class TestAppendMemory:
    def test_creates_file_and_section(self, tmp_path: Path) -> None:
        p = tmp_path / "AGENTS.md"
        assert (
            append_memory(p, "Tests live under tests/unit_tests", "convention") is True
        )
        text = p.read_text(encoding="utf-8")
        assert _SECTION in text
        assert "auto-memories" in text  # provenance marker
        assert "(convention) Tests live under tests/unit_tests" in text

    def test_dedup_no_duplicate(self, tmp_path: Path) -> None:
        p = tmp_path / "AGENTS.md"
        assert append_memory(p, "Use uv for deps", "note") is True
        assert append_memory(p, "Use uv for deps", "note") is False  # already there
        assert p.read_text(encoding="utf-8").count("Use uv for deps") == 1

    def test_appends_into_existing_section(self, tmp_path: Path) -> None:
        p = tmp_path / "AGENTS.md"
        append_memory(p, "first fact", "note")
        append_memory(p, "second fact", "gotcha")
        text = p.read_text(encoding="utf-8")
        assert "(note) first fact" in text
        assert "(gotcha) second fact" in text
        assert text.count(_SECTION) == 1  # one managed section

    def test_preserves_existing_content_and_following_headings(
        self, tmp_path: Path
    ) -> None:
        p = tmp_path / "AGENTS.md"
        p.write_text(
            "# Project\n\nSome user notes.\n\n## Other Section\nkeep me\n",
            encoding="utf-8",
        )
        append_memory(p, "remembered thing", "decision")
        text = p.read_text(encoding="utf-8")
        assert "Some user notes." in text
        assert "## Other Section" in text
        assert "keep me" in text
        assert "(decision) remembered thing" in text

    def test_collapses_multiline_fact(self, tmp_path: Path) -> None:
        p = tmp_path / "AGENTS.md"
        append_memory(p, "line one\n   line two", "note")
        assert "(note) line one line two" in p.read_text(encoding="utf-8")


class TestAtomicWrite:
    """append_memory must write durable memory files atomically (S33).

    A crash/disk-full mid-write must not corrupt or truncate the existing
    user-editable memory file, and must not leave a stray ``.tmp`` sibling.
    """

    def test_no_stray_tmp_file_left_behind(self, tmp_path: Path) -> None:
        p = tmp_path / "AGENTS.md"
        append_memory(p, "first fact", "note")
        append_memory(p, "second fact", "gotcha")
        siblings = {child.name for child in tmp_path.iterdir()}
        assert siblings == {"AGENTS.md"}  # no AGENTS.md.tmp

    def test_uses_atomic_write_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[Path] = []
        real = __import__(
            "bog_agents_cli.io_utils", fromlist=["atomic_write_text"]
        ).atomic_write_text

        def _spy(path: Path, content: str, **kwargs: object) -> None:
            calls.append(path)
            real(path, content, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr("bog_agents_cli.auto_memory.atomic_write_text", _spy)
        p = tmp_path / "AGENTS.md"
        append_memory(p, "new section fact", "note")  # create-section path
        append_memory(p, "existing section fact", "gotcha")  # append-in-section path
        assert calls == [p, p]

    def test_failing_write_preserves_original_and_no_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        p = tmp_path / "AGENTS.md"
        append_memory(p, "durable fact", "note")
        original = p.read_text(encoding="utf-8")

        def _boom(self: Path, target: Path) -> None:
            raise OSError("disk full")

        # Simulate a failure during the rename step of the atomic write.
        monkeypatch.setattr(Path, "replace", _boom)
        with pytest.raises(OSError):
            append_memory(p, "second fact", "gotcha")
        assert p.read_text(encoding="utf-8") == original  # untouched
        assert not (tmp_path / "AGENTS.md.tmp").exists()  # cleaned up


class TestRememberTool:
    def test_remember_writes_project_agents_md(self, tmp_path: Path) -> None:
        (remember,) = auto_memory_tools(working_dir=tmp_path)
        out = remember.invoke(
            {"fact": "Prefer pathlib over os.path", "category": "convention"}
        )
        assert "Recorded" in out
        assert (tmp_path / "AGENTS.md").exists()
        assert "Prefer pathlib over os.path" in (tmp_path / "AGENTS.md").read_text(
            encoding="utf-8"
        )

    def test_remember_empty_fact_is_noop(self, tmp_path: Path) -> None:
        (remember,) = auto_memory_tools(working_dir=tmp_path)
        out = remember.invoke({"fact": "   "})
        assert "Nothing recorded" in out
        assert not (tmp_path / "AGENTS.md").exists()

    def test_remember_dedup_message(self, tmp_path: Path) -> None:
        (remember,) = auto_memory_tools(working_dir=tmp_path)
        remember.invoke({"fact": "X is true", "category": "note"})
        out = remember.invoke({"fact": "X is true", "category": "note"})
        assert "Already remembered" in out

    def test_invalid_scope_defaults_to_project(self, tmp_path: Path) -> None:
        (remember,) = auto_memory_tools(working_dir=tmp_path)
        out = remember.invoke({"fact": "scoped fact", "scope": "bogus"})
        assert "this project" in out
        assert (tmp_path / "AGENTS.md").exists()


class TestCredentialsAreRefused:
    @pytest.mark.parametrize(
        ("fact", "what"),
        [
            ("The deploy key is sk-test-8842-QQXZ", "an API key"),
            ("Anthropic key: sk-ant-api03-AbCdEf0123456789", "an API key"),
            ("Stripe uses sk_live_51Hxyz0123456789abcdef", "an API key"),
            ("CI token ghp_abcdefghijklmnopqrstuvwxyz0123456789", "a GitHub token"),
            ("Slack bot xoxb-123456789012-abcdefghijkl", "a Slack token"),
            ("AWS id AKIAIOSFODNN7EXAMPLE for the bucket", "an AWS access key"),
            ("Send Authorization: Bearer abcdef0123456789abcdef", "a bearer token"),
            (
                "JWT eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
                "a JSON web token",
            ),
            ("-----BEGIN OPENSSH PRIVATE KEY-----", "a private key"),
            ("The staging password is hunter2hunter", "a password, token or key value"),
            ("db token = a8f3c9e17b2d", "a password, token or key value"),
        ],
    )
    def test_a_credential_is_named(self, fact: str, what: str) -> None:
        from bog_agents_cli.auto_memory import credential_reason

        assert credential_reason(fact) == what

    @pytest.mark.parametrize(
        "fact",
        [
            "Tests run with `python -m unittest -q`, never pytest",
            "The API key is read from ANTHROPIC_API_KEY",
            "The deploy key lives in the CI secret store, not in the repo",
            "The context window is 16384 tokens; the token limit is 16384",
            "Use scikit-learn (sk-learn) for the baseline model",
            "Password resets go through the admin console",
            "Commit 8613d52a9f fixed the liveness check",
        ],
    )
    def test_an_ordinary_fact_is_not_a_credential(self, fact: str) -> None:
        from bog_agents_cli.auto_memory import credential_reason

        assert credential_reason(fact) is None

    @pytest.mark.parametrize("scope", ["project", "global"])
    def test_the_tool_refuses_and_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str
    ) -> None:
        from bog_agents_cli import auto_memory

        global_file = tmp_path / "home" / "memory.md"
        monkeypatch.setattr(auto_memory, "_GLOBAL_MEMORY", global_file)
        (remember,) = auto_memory_tools(working_dir=tmp_path)

        reply = remember.invoke(
            {"fact": "The deploy key is sk-test-8842-QQXZ", "scope": scope}
        )

        assert reply.startswith("Not recorded: this looks like it contains an API key")
        assert "sk-test-8842-QQXZ" not in reply
        assert not (tmp_path / "AGENTS.md").exists()
        assert not global_file.exists()

    def test_where_a_credential_lives_can_still_be_recorded(
        self, tmp_path: Path
    ) -> None:
        (remember,) = auto_memory_tools(working_dir=tmp_path)

        reply = remember.invoke(
            {"fact": "The deploy key lives in the CI secret store as DEPLOY_KEY"}
        )

        assert reply.startswith("Recorded")
        assert "DEPLOY_KEY" in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
