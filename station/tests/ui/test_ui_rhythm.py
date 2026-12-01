"""lamp_is_lit: each rhythm sampled over time, as a person would see it."""

from __future__ import annotations

import pytest

from laserstation.ui.indicator import Blink, buzzer_is_on, lamp_is_lit

STEP_MS = 1


def lit_runs(blink: Blink, start_ms: int, end_ms: int, count: int = 0) -> list[tuple[int, int]]:
    """The lit stretches between start and end, as (first lit ms, first dark ms) pairs."""
    runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for ms in range(start_ms, end_ms, STEP_MS):
        lit = lamp_is_lit(blink, ms / 1000.0, count)
        if lit and run_start is None:
            run_start = ms
        if not lit and run_start is not None:
            runs.append((run_start, ms))
            run_start = None
    if run_start is not None:
        runs.append((run_start, end_ms))
    return runs


def test_off_is_never_lit() -> None:
    assert lit_runs(Blink.OFF, 0, 10_000) == []


def test_on_is_always_lit() -> None:
    assert lit_runs(Blink.ON, 0, 10_000) == [(0, 10_000)]


def test_slow_is_one_hertz_half_on() -> None:
    assert lit_runs(Blink.SLOW, 0, 3_000) == [(0, 500), (1_000, 1_500), (2_000, 2_500)]


def test_fast_is_four_hertz_half_on() -> None:
    assert lit_runs(Blink.FAST, 0, 1_000) == [(0, 125), (250, 375), (500, 625), (750, 875)]


def test_heartbeat_is_one_80_ms_flash_every_4_s() -> None:
    assert lit_runs(Blink.HEARTBEAT, 0, 12_000) == [(0, 80), (4_000, 4_080), (8_000, 8_080)]


def test_double_heartbeat_is_two_short_flashes_every_4_s() -> None:
    runs = lit_runs(Blink.HEARTBEAT2, 0, 8_000)
    assert runs == [(0, 80), (400, 480), (4_000, 4_080), (4_400, 4_480)]


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 6])
def test_counted_flashes_can_be_counted(count: int) -> None:
    period_ms = count * 500 + 1_500
    runs = lit_runs(Blink.OFF, 0, 2 * period_ms, count)
    expected_one = [(i * 500, i * 500 + 250) for i in range(count)]
    expected = expected_one + [(a + period_ms, b + period_ms) for a, b in expected_one]
    assert runs == expected


@pytest.mark.parametrize("count", [1, 3, 6])
def test_counted_flashes_end_with_a_long_dark_pause(count: int) -> None:
    last_flash_ends = (count - 1) * 500 + 250
    next_group_starts = count * 500 + 1_500
    assert next_group_starts - last_flash_ends == 1_750
    assert lit_runs(Blink.OFF, last_flash_ends, next_group_starts, count) == []


def test_a_count_overrides_the_blink() -> None:
    assert lit_runs(Blink.ON, 0, 2_000, 1) == [(0, 250)]


def test_every_blinking_rhythm_starts_lit_at_zero() -> None:
    for blink in (Blink.ON, Blink.SLOW, Blink.FAST, Blink.HEARTBEAT, Blink.HEARTBEAT2):
        assert lamp_is_lit(blink, 0.0)
    assert lamp_is_lit(Blink.OFF, 0.0, 4)


def test_rhythm_repeats_far_from_zero() -> None:
    hour = 3_600_000
    assert lit_runs(Blink.SLOW, hour, hour + 1_000) == [(hour, hour + 500)]
    assert lit_runs(Blink.HEARTBEAT, hour, hour + 4_000) == [(hour, hour + 80)]


def test_blink_values_are_the_contract_strings() -> None:
    assert [b.value for b in Blink] == ["off", "on", "slow", "fast", "heartbeat", "heartbeat2"]


def buzz_runs(beep: str, end_ms: int) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for ms in range(end_ms):
        on = buzzer_is_on(beep, ms / 1000.0)
        if on and start is None:
            start = ms
        if not on and start is not None:
            runs.append((start, ms))
            start = None
    return runs


def test_beeps_sound_once_and_tick_repeats() -> None:
    assert buzz_runs("", 3_000) == []
    assert buzz_runs("short", 3_000) == [(0, 100)]
    assert buzz_runs("double", 3_000) == [(0, 100), (200, 300)]
    assert buzz_runs("long", 3_000) == [(0, 800)]
    assert buzz_runs("tick", 1_600) == [(0, 50), (500, 550), (1_000, 1_050), (1_500, 1_550)]
    assert buzz_runs("anything else", 3_000) == []
