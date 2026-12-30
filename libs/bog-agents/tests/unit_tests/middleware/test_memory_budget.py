"""`MemoryMiddleware(max_total_chars=...)`: fitting instruction files into a small context window."""

from __future__ import annotations

import pytest

from bog_agents.middleware.memory import MemoryMiddleware, fit_memory_sections


def _lines(label: str, count: int) -> str:
    return "\n".join(f"{label} rule {i:03d}" for i in range(count))


class TestFitMemorySections:
    def test_sections_within_budget_are_returned_untouched(self) -> None:
        sections = [("a.md", "alpha"), ("b.md", "beta")]

        assert fit_memory_sections(sections, 100) is sections

    def test_every_source_keeps_its_opening_and_none_disappears(self) -> None:
        sections = [("root/AGENTS.md", _lines("root", 400)), ("sub/AGENTS.md", _lines("sub", 100))]

        fitted = fit_memory_sections(sections, 1_000)

        assert [path for path, _ in fitted] == ["root/AGENTS.md", "sub/AGENTS.md"]
        assert fitted[0][1].startswith("root rule 000")
        assert fitted[1][1].startswith("sub rule 000")
        assert "root rule 399" not in fitted[0][1]

    def test_each_source_is_cut_to_the_same_share_of_its_length(self) -> None:
        big, small = _lines("big", 800), _lines("small", 200)

        fitted = dict(fit_memory_sections([("big.md", big), ("small.md", small)], (len(big) + len(small)) // 4))
        kept_big = fitted["big.md"].split("\n\n[truncated")[0]
        kept_small = fitted["small.md"].split("\n\n[truncated")[0]

        assert len(kept_big) / len(big) == pytest.approx(0.25, abs=0.02)
        assert len(kept_small) / len(small) == pytest.approx(0.25, abs=0.02)

    def test_kept_text_fits_the_budget_and_ends_on_a_whole_line(self) -> None:
        sections = [("a.md", _lines("a", 300)), ("b.md", _lines("b", 300))]

        fitted = fit_memory_sections(sections, 2_000)
        kept = [text.split("\n\n[truncated")[0] for _, text in fitted]

        assert sum(len(text) for text in kept) <= 2_000
        for text in kept:
            assert text.splitlines()[-1][-3:].isdigit()

    def test_the_marker_says_how_much_is_shown_and_where_the_rest_is(self) -> None:
        text = _lines("x", 300)

        ((_, fitted),) = fit_memory_sections([("x.md", text)], 500)

        assert f"of {len(text):,} characters" in fitted
        assert "read the file for the rest" in fitted

    def test_the_result_is_deterministic(self) -> None:
        sections = [("a.md", _lines("a", 300)), ("b.md", _lines("b", 50))]

        assert fit_memory_sections(sections, 700) == fit_memory_sections(sections, 700)


class TestMiddlewareBudget:
    def test_budget_is_applied_when_the_prompt_is_formatted(self) -> None:
        sources = ["/root/AGENTS.md", "/root/sub/AGENTS.md"]
        contents = {sources[0]: _lines("root", 400), sources[1]: _lines("sub", 100)}
        unbounded = MemoryMiddleware(backend=None, sources=sources)  # type: ignore[arg-type]
        bounded = MemoryMiddleware(backend=None, sources=sources, max_total_chars=1_000)  # type: ignore[arg-type]

        full = unbounded._format_agent_memory(contents)
        fitted = bounded._format_agent_memory(contents)

        assert len(fitted) < len(full)
        assert "[truncated" not in full
        assert fitted.count("[truncated") == 2
        assert "/root/AGENTS.md" in fitted
        assert "/root/sub/AGENTS.md" in fitted
        assert "sub rule 000" in fitted

    def test_small_files_are_not_touched_by_a_generous_budget(self) -> None:
        sources = ["/root/AGENTS.md"]
        contents = {sources[0]: "Use pytest."}
        unbounded = MemoryMiddleware(backend=None, sources=sources)  # type: ignore[arg-type]
        bounded = MemoryMiddleware(backend=None, sources=sources, max_total_chars=10_000)  # type: ignore[arg-type]

        assert bounded._format_agent_memory(contents) == unbounded._format_agent_memory(contents)

    @pytest.mark.parametrize("bad", [0, -1])
    def test_a_non_positive_budget_is_rejected(self, bad: int) -> None:
        with pytest.raises(ValueError, match="max_total_chars must be positive"):
            MemoryMiddleware(backend=None, sources=[], max_total_chars=bad)  # type: ignore[arg-type]
