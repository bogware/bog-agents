"""Token and timing stats for a turn or a session, and the usage table printed from them.

Kept apart from `textual_adapter` so that a headless run (`-p` / `-n`) can
count and print usage without importing Textual, which costs about a third of
a second at startup and is never drawn there.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rich.console import Console


@dataclass
class ModelStats:
    """Token stats for a single model within a session.

    Attributes:
        request_count: Number of LLM API requests made to this model.
        input_tokens: Cumulative input tokens sent to this model, cached
            ones included.
        output_tokens: Cumulative output tokens received from this model.
        cache_read_tokens: How many of the input tokens were read from the
            provider's cache.
        cache_write_tokens: How many of the input tokens were written to it.
        usd: Dollars at list price, added up request by request (a provider
            prices each request on its own); `None` when the counts were not
            recorded through `SessionStats.record_request`.
    """

    request_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    usd: float | None = None


@dataclass
class SessionStats:
    """Stats accumulated over a single agent turn (or full session).

    Attributes:
        request_count: Total LLM API requests made (each chunk with
            usage_metadata counts as one completed request).
        input_tokens: Cumulative input tokens across all LLM requests.
        output_tokens: Cumulative output tokens across all LLM requests.
        wall_time_seconds: Wall-clock duration from stream start to end.
        per_model: Per-model breakdown keyed by model name.
            Populated only when `record_request` receives a non-empty
            `model_name`. Empty dict means no named-model requests were
            recorded; `print_usage_table` omits the model table in that case and
            shows only the wall-time line (if applicable).
    """

    request_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    wall_time_seconds: float = 0.0
    per_model: dict[str, ModelStats] = field(default_factory=dict)
    # ROADMAP #66: the turn's file operation records (live reference to the
    # tracker's completed list), consumed by the changes tray at turn end.
    file_records: list[Any] = field(default_factory=list)

    def record_request(
        self,
        model_name: str,
        input_toks: int,
        output_toks: int,
        *,
        cache_read: int = 0,
        cache_write: int = 0,
    ) -> None:
        """Accumulate token counts for one completed LLM request.

        Updates both the session totals and the per-model breakdown.

        Args:
            model_name: The model that served this request (used as the
                per-model key). Pass an empty string to skip the per-model
                breakdown for this request.
            input_toks: Input tokens for this request, cached ones included.
            output_toks: Output tokens for this request.
            cache_read: How many of the input tokens were read from the
                provider's cache.
            cache_write: How many of the input tokens were written to it.
        """
        self.request_count += 1
        self.input_tokens += input_toks
        self.output_tokens += output_toks
        if model_name:
            entry = self.per_model.setdefault(model_name, ModelStats())
            entry.request_count += 1
            entry.input_tokens += input_toks
            entry.output_tokens += output_toks
            entry.cache_read_tokens += cache_read
            entry.cache_write_tokens += cache_write
            entry.usd = (entry.usd or 0.0) + _request_usd(
                model_name, input_toks, output_toks, cache_read, cache_write
            )

    def merge(self, other: SessionStats) -> None:
        """Merge another `SessionStats` into this one (mutates *self*).

        Used to accumulate per-turn stats into a session-level total.

        Args:
            other: The stats to fold in.
        """
        self.request_count += other.request_count
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.wall_time_seconds += other.wall_time_seconds
        for model, ms in other.per_model.items():
            entry = self.per_model.setdefault(model, ModelStats())
            entry.request_count += ms.request_count
            entry.input_tokens += ms.input_tokens
            entry.output_tokens += ms.output_tokens
            entry.cache_read_tokens += ms.cache_read_tokens
            entry.cache_write_tokens += ms.cache_write_tokens
            if ms.usd is not None:
                entry.usd = (entry.usd or 0.0) + ms.usd


def _request_usd(
    model_name: str,
    input_toks: int,
    output_toks: int,
    cache_read: int,
    cache_write: int,
) -> float:
    """Price one request at list price; an unpriced model costs `0`."""
    from bog_agents.middleware.cost_tracker import request_cost_usd

    cached = cache_read + cache_write
    uncached = input_toks - cached if input_toks >= cached else input_toks
    usd = request_cost_usd(
        model_name,
        input_tokens=uncached,
        output_tokens=output_toks,
        cache_read=cache_read,
        cache_write=cache_write,
    )
    return usd or 0.0


def cache_counts(usage: Mapping[str, Any]) -> tuple[int, int]:
    """`(cache_read, cache_write)` from a LangChain `usage_metadata` dict."""
    details = usage.get("input_token_details") or {}
    return (
        int(details.get("cache_read") or 0),
        int(details.get("cache_creation") or details.get("cache_write") or 0),
    )


def format_token_count(count: int) -> str:
    """Format a token count into a human-readable short string.

    Args:
        count: Number of tokens.

    Returns:
        Formatted string like `"12.5K"`, `"1.2M"`, or `"500"`.
    """
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1000:
        return f"{count / 1000:.1f}K"
    return str(count)


def print_usage_table(
    stats: SessionStats,
    wall_time: float,
    console: Console,
) -> None:
    """Print a model-usage stats table to a Rich console.

    When the session spans multiple models each gets its own row with a
    totals row appended; single-model sessions show one row.

    Args:
        stats: Cumulative session stats.
        wall_time: Total wall-clock time in seconds.
        console: Rich console for output.
    """
    from rich.table import Table

    has_time = wall_time >= 0.1
    if not (stats.request_count or stats.input_tokens or has_time):
        return

    if stats.per_model:
        multi_model = len(stats.per_model) > 1

        table = Table(
            show_header=True,
            header_style="bold",
            box=None,
            padding=(0, 2, 0, 0),
            show_edge=False,
        )
        table.add_column("Model", style="dim")
        table.add_column("Reqs", justify="right", style="dim")
        table.add_column("InputTok", justify="right", style="dim")
        table.add_column("OutputTok", justify="right", style="dim")

        if multi_model:
            for model_name, ms in stats.per_model.items():
                table.add_row(
                    model_name,
                    str(ms.request_count),
                    format_token_count(ms.input_tokens),
                    format_token_count(ms.output_tokens),
                )
            table.add_row(
                "Total",
                str(stats.request_count),
                format_token_count(stats.input_tokens),
                format_token_count(stats.output_tokens),
            )
        else:
            model_label = next(iter(stats.per_model))
            table.add_row(
                model_label,
                str(stats.request_count),
                format_token_count(stats.input_tokens),
                format_token_count(stats.output_tokens),
            )

        console.print()
        console.print("[bold]Usage Stats[/bold]")
        console.print(table)
    if has_time:
        console.print()
        console.print(f"[dim]Agent active  {wall_time:.1f}s[/dim]")
