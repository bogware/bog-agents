"""When the server's stall watchdog should dump stacks.

The watchdog dumps every thread's stack when the server has produced no log
activity for a while, which is what a wedged run looks like. An idle server
looks the same, so dumping on every quiet interval fills the log while nobody
is using the session. One quiet period therefore gets a bounded number of
dumps at doubling gaps: the first arrives as early as before, and a server
left idle overnight writes a handful of dumps instead of hundreds.

Pure: the caller supplies the clock.
"""

from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_MAX_DUMPS = 4
"""Dumps written during one quiet period before the watchdog goes silent."""

BACKOFF_FACTOR = 2.0


@dataclass
class StallDumpSchedule:
    """Decides, per poll, whether a stack dump is due.

    Args:
        interval: Seconds of silence before the first dump, and the base gap.
        max_dumps: Dumps allowed in one quiet period. Activity resets the count.
        start: Clock value at creation.
    """

    interval: float
    max_dumps: int = DEFAULT_MAX_DUMPS
    start: float = 0.0
    _last_activity: float = field(init=False)
    _last_dump: float = field(init=False)
    _dumps: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        """Start the first quiet period at `start`."""
        self._last_activity = self.start
        self._last_dump = self.start

    @property
    def dumps_in_quiet_period(self) -> int:
        """Dumps written since the last activity."""
        return self._dumps

    def activity(self, now: float) -> None:
        """Record real progress: the quiet period, and its dump budget, start over."""
        self._last_activity = now
        self._dumps = 0

    def quiet_for(self, now: float) -> float:
        """Seconds since the last activity."""
        return now - self._last_activity

    def next_gap(self) -> float:
        """Seconds that must pass after the previous dump before the next one."""
        return self.interval * (BACKOFF_FACTOR**self._dumps)

    def due(self, now: float) -> bool:
        """Whether to dump now. Records the dump when it returns `True`."""
        if self._dumps >= self.max_dumps:
            return False
        reference = self._last_activity if self._dumps == 0 else self._last_dump
        gap = self.interval if self._dumps == 0 else self.next_gap()
        if now - reference < gap:
            return False
        self._dumps += 1
        self._last_dump = now
        return True

    def exhausted(self) -> bool:
        """Whether this quiet period has used its dump budget."""
        return self._dumps >= self.max_dumps
