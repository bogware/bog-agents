"""The stall watchdog dumps a bounded number of times per quiet period."""

from __future__ import annotations

from bog_agents_cli._stall_schedule import DEFAULT_MAX_DUMPS, StallDumpSchedule


def _dump_times(
    schedule: StallDumpSchedule, *, until: float, step: float = 15.0
) -> list[float]:
    times: list[float] = []
    now = schedule.start
    while now <= until:
        if schedule.due(now):
            times.append(now)
        now += step
    return times


def test_nothing_is_dumped_before_the_interval_has_passed() -> None:
    schedule = StallDumpSchedule(interval=45)

    assert schedule.due(44.9) is False
    assert schedule.dumps_in_quiet_period == 0


def test_the_first_dump_comes_after_one_interval_of_silence() -> None:
    schedule = StallDumpSchedule(interval=45)

    assert schedule.due(45) is True
    assert schedule.dumps_in_quiet_period == 1


def test_gaps_double_and_the_dumps_stop_at_the_budget() -> None:
    schedule = StallDumpSchedule(interval=45)

    times = _dump_times(schedule, until=3 * 24 * 3600)

    # 45 s of silence, then 90 s, 180 s and 360 s after the previous dump.
    assert times == [45, 135, 315, 675]
    assert schedule.exhausted() is True
    assert len(times) == DEFAULT_MAX_DUMPS


def test_an_idle_weekend_costs_a_handful_of_dumps_not_thousands() -> None:
    schedule = StallDumpSchedule(interval=45)

    weekend = 3 * 24 * 3600
    dumps = len(_dump_times(schedule, until=weekend))

    assert dumps == DEFAULT_MAX_DUMPS
    assert weekend // 45 == 5760  # what dumping on every interval used to write


def test_activity_starts_a_new_quiet_period_with_a_fresh_budget() -> None:
    schedule = StallDumpSchedule(interval=45)
    assert len(_dump_times(schedule, until=10_000)) == DEFAULT_MAX_DUMPS

    schedule.activity(20_000)

    assert schedule.dumps_in_quiet_period == 0
    assert schedule.due(20_044) is False
    assert schedule.due(20_045) is True
    assert schedule.quiet_for(20_045) == 45


def test_activity_between_polls_prevents_any_dump() -> None:
    schedule = StallDumpSchedule(interval=45)

    for now in range(0, 3600, 30):
        schedule.activity(float(now))
        assert schedule.due(float(now) + 15) is False


def test_the_budget_is_configurable() -> None:
    schedule = StallDumpSchedule(interval=10, max_dumps=1)

    assert _dump_times(schedule, until=10_000, step=5) == [10]
