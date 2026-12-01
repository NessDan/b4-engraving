"""The pedal monitor: example waveforms, properties over any waveform, and a real foot
on a real loop. Contract: docs/superpowers/specs/contracts/interlock.md, tests 1 to 3
and the pedal half of test 7.

Times in the example cases are whole milliseconds on a regular grid, so that every
threshold is hit or missed by a clear margin and never by floating-point luck.
"""

from __future__ import annotations

import itertools
import random
from dataclasses import replace

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from laserstation.errors import ConfigError
from laserstation.interlock.pedal import (
    SLOW_READINGS_S,
    SLOW_SILENCES,
    TAP_QUIET_S,
    Level,
    PedalConfig,
    PedalEvent,
    PedalEventKind,
    PedalMonitor,
    level_of,
)

U, D, X = Level.UP, Level.DOWN, Level.UNKNOWN
K = PedalEventKind

# The most likely B4 wiring: pedal on bit 15, resting high, pressed low; the word at
# rest as EZCAD2's capture shows it.
CFG = PedalConfig(bit=15, pressed_level=0, idle_word=0xFFFA)

Sample = tuple[float, Level]


def sampled(pieces: list[tuple[Level, float]], period_ms: float = 5.0) -> list[Sample]:
    """Sample a waveform, given as (level, duration in ms) pieces, on a regular grid."""
    out: list[Sample] = []
    total = sum(duration for _, duration in pieces)
    for k in range(round(total / period_ms)):
        t_ms = k * period_ms
        end = 0.0
        for level, duration in pieces:
            end += duration
            if t_ms < end:
                out.append((t_ms / 1000.0, level))
                break
    return out


def feed(monitor: PedalMonitor, samples: list[Sample]) -> list[PedalEvent]:
    events: list[PedalEvent] = []
    for t, level in samples:
        events.extend(monitor.sample(level, t))
    return events


def run(pieces: list[tuple[Level, float]], period_ms: float = 5.0) -> list[PedalEvent]:
    return feed(PedalMonitor(CFG), sampled(pieces, period_ms))


def kinds(events: list[PedalEvent]) -> list[PedalEventKind]:
    return [e.kind for e in events]


def only(events: list[PedalEvent], kind: PedalEventKind) -> list[PedalEvent]:
    return [e for e in events if e.kind is kind]


# ------------------------------------------------------------------------- level_of


def test_level_of_reads_the_pedal_bit():
    assert level_of(0xFFFA, CFG) is U
    assert level_of(0x7FFA, CFG) is D


def test_level_of_follows_the_configured_polarity():
    active_high = PedalConfig(bit=14, pressed_level=1, idle_word=0xBFFA)
    assert level_of(0xBFFA, active_high) is U
    assert level_of(0xFFFA, active_high) is D


def test_level_of_ignores_the_laser_status_lines():
    # The low four bits are the source's status lines; they may change during a job.
    assert level_of(0xFFF0, CFG) is U
    assert level_of(0x7FF5, CFG) is D


def test_level_of_a_word_with_other_bits_changed_is_unknown():
    assert level_of(0xFFDA, CFG) is X  # bit 5 dropped
    assert level_of(0x3FFA, CFG) is X  # bit 14 dropped together with the pedal bit
    assert level_of(0x0000, CFG) is X


def test_level_of_all_ones_is_unknown_for_either_polarity():
    # All ones is what a failed read looks like. With an active-high pedal it would
    # otherwise be exactly the pressed word.
    assert level_of(0xFFFF, CFG) is X
    assert level_of(0xFFFF, PedalConfig(bit=14, pressed_level=1, idle_word=0xBFFA)) is X


def test_level_of_a_word_that_is_not_sixteen_bits_is_unknown():
    assert level_of(-1, CFG) is X
    assert level_of(0x1_7FFA, CFG) is X


# ------------------------------------------------------------ example cases (test 1)


def test_a_tap():
    events = run([(U, 1000), (D, 200), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.UP, K.TAP]
    _, down, up, tap = events
    assert down.at == 1.0
    assert down.clean
    assert up.at == 1.2
    assert up.held_s == pytest.approx(0.2)
    assert tap.at == up.at
    assert tap.held_s == pytest.approx(0.2)


def test_the_tap_comes_after_its_up_once_the_pedal_has_stayed_quietly_up():
    # Changed after review (PED-1): the contract reports the TAP with its UP. Noise that
    # looks like a press and a release then carries on, so the TAP now waits until the
    # pedal has stayed quietly up for TAP_QUIET_S, and carries the UP's own time.
    monitor = PedalMonitor(CFG)
    samples = sampled([(U, 1000), (D, 200), (U, 500)])
    batches = [(t, monitor.sample(level, t)) for t, level in samples]
    ups = [(t, b) for t, b in batches if any(e.kind is K.UP for e in b) and t > 1.0]
    taps = [(t, b) for t, b in batches if any(e.kind is K.TAP for e in b)]
    assert len(ups) == 1
    assert len(taps) == 1
    (_, up_batch), (tap_t, tap_batch) = ups[0], taps[0]
    assert [e.kind for e in up_batch] == [K.UP]
    assert [e.kind for e in tap_batch] == [K.TAP]
    assert tap_batch[0].at == up_batch[0].at == 1.2
    assert tap_t == pytest.approx(1.2 + TAP_QUIET_S)


def test_a_second_press_before_the_quiet_is_over_cancels_the_tap():
    events = run([(U, 1000), (D, 200), (U, 250), (D, 200), (U, 1000)])
    assert kinds(events) == [K.UP, K.DOWN, K.UP, K.DOWN, K.UP]
    assert not only(events, K.DOWN)[1].clean


def test_noise_after_a_release_cancels_the_tap():
    events = run([(U, 1000), (D, 200), (U, 100), (D, 5), (U, 1000)])
    assert K.TAP not in kinds(events)


def test_a_press_of_59_ms_is_not_a_tap():
    # Sampled four times a millisecond, so the samples show the length exactly.
    events = run([(U, 1000), (D, 59), (U, 500)], period_ms=0.25)
    assert kinds(events) == [K.UP, K.DOWN, K.UP]
    assert events[2].held_s == pytest.approx(0.059)


def test_a_press_of_61_ms_is_a_tap():
    events = run([(U, 1000), (D, 61), (U, 500)], period_ms=0.25)
    assert kinds(events) == [K.UP, K.DOWN, K.UP, K.TAP]


def test_on_a_10_ms_loop_a_press_of_35_ms_is_never_a_tap():
    # Between samples the pedal is not seen, so the limit moves by up to two sample
    # periods. Whatever the alignment, 35 ms cannot have been 60.
    for offset_ms in range(10):
        events = run([(U, 1000 + offset_ms), (D, 35), (U, 500)], period_ms=10.0)
        assert K.TAP not in kinds(events), offset_ms


def test_a_spike_of_30_ms_is_a_glitch_and_reports_nothing():
    events = run([(U, 1000), (D, 30), (U, 500)])
    assert kinds(events) == [K.UP]


def test_a_press_of_50_ms_reports_down_and_up_but_no_tap():
    events = run([(U, 1000), (D, 50), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.UP]


def test_a_press_of_800_ms_is_neither_a_tap_nor_a_hold():
    events = run([(U, 1000), (D, 800), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.UP]
    assert events[2].held_s == pytest.approx(0.8)


def test_a_hold_of_2500_ms_reports_hold_at_2_s_and_then_up():
    events = run([(U, 1000), (D, 2500), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD, K.UP]
    _, down, hold, up = events
    assert down.at == 1.0
    assert hold.at == 3.0  # the sample where the press reaches hold_s
    assert hold.clean
    assert up.held_s == pytest.approx(2.5)


def test_hold_is_not_reported_on_a_sample_that_already_reads_up():
    # Released 5 ms before the two seconds are over: the sample at 2.000 s reads UP.
    events = run([(U, 1000), (D, 1995), (U, 500)])
    assert K.HOLD not in kinds(events)


def test_a_hold_broken_at_1900_ms_and_pressed_again_is_not_a_hold():
    events = run([(U, 1000), (D, 1900), (U, 60), (D, 1900), (U, 500)])
    assert K.HOLD not in kinds(events)
    assert K.TAP not in kinds(events)
    assert kinds(events) == [K.UP, K.DOWN, K.UP, K.DOWN, K.UP]
    assert events[1].clean
    assert not events[3].clean


def test_a_flicker_inside_a_press_is_not_a_release_but_voids_the_hold():
    # Changed after review (PED-2). This test once expected the HOLD: by the contract a
    # flicker shorter than the debounce does not break a press. But hum on a floating
    # input after a tap reads mostly pressed with short openings, and the HOLD it gave
    # fired the laser through the real gate with no foot on the pedal. A foot holding a
    # pedal bounces only at the edges, so any UP reading inside a press now means no HOLD.
    # The flicker is still not a release: one DOWN, one UP, no TAP, and the press still
    # stops the laser. HOLD_LOST added for the verifiers' start attack D6 of 2026-11-17: the
    # monitor now says, debounce_s after the flicker, that this press can no longer hold.
    events = run([(U, 1000), (D, 1000), (U, 10), (D, 1490), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD_LOST, K.UP]
    assert events[3].held_s == pytest.approx(2.5)


def test_a_hold_needs_every_reading_down():
    # The same press with no flicker holds at 3.0 s.
    events = run([(U, 1000), (D, 2500), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD, K.UP]
    # A flicker after the hold has been reported changes nothing that was reported.
    events = run([(U, 1000), (D, 2100), (U, 10), (D, 390), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD, K.UP]


def test_the_release_of_a_hold_with_no_disturbance_after_it_is_clean():
    # Added for the verifiers' start attack D5 of 2026-11-17: the release of a completed hold
    # is what fires the laser, so its cleanliness now speaks for the time after the HOLD too.
    events = run([(U, 1000), (D, 2500), (U, 500)])
    up = only(events, K.UP)[-1]
    assert up.clean


@pytest.mark.parametrize("opening_at_ms", [2100, 2400, 2900])
def test_contact_chatter_after_the_hold_makes_its_release_not_clean(opening_at_ms):
    # Added for the verifiers' start attack D5 of 2026-11-17 (probe_chatter.py). One opening
    # of the contact shorter than debounce_s after the HOLD, then the release: the release
    # fired, although the same opening inside the hold would have refused the HOLD. A failing
    # cable that shorts cleanly for two seconds and then chatters before it opens is the
    # failure the owner's decision of 2026-11-16 targets. The release is now not clean, and
    # the gate cancels it ("lift, then hold again").
    pieces = [(U, 1000), (D, opening_at_ms), (U, 25), (D, 3200 - opening_at_ms - 25), (U, 500)]
    events = run(pieces)
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD, K.UP]
    assert not events[-1].clean


@pytest.mark.parametrize("phase_ms", [-0.5, -0.2, 0.3, 4.7, 8.1])
@pytest.mark.parametrize("pattern", [[1, 19], [1, 8, 1, 10], [1, 3, 1, 9, 1], [20], [10, 10]])
def test_a_twenty_ms_bounce_at_the_release_is_clean_with_the_shortest_debounce(pattern, phase_ms):
    # Start attack probe_bounce.py, with the release rule of D5: at debounce_s 0.02 (the
    # floor) a bounce of 20 ms, read on the loop's paired readings about 12 ms apart, puts the
    # last opening it breaks up to 23 ms before the release's first reading up. That is still
    # the release's own bounce: the contact was never seen closed again for debounce_s.
    cfg = replace(CFG, debounce_s=0.02)
    monitor = PedalMonitor(cfg)
    contact: list[tuple[float, Level]] = [(0.0, U), (1.0, D)]
    t = 3.504 + phase_ms / 1000  # 3.504 s is a reading: a phase just before it reads the
    level = U  # bounce's first opening, then its re-closure a millisecond later
    for ms in pattern:
        contact.append((t, level))
        t += ms / 1000
        level = D if level is U else U
    contact.append((t, U))

    def at(when: float) -> Level:
        return [lvl for start, lvl in contact if start <= when][-1]

    events: list[PedalEvent] = []
    now = 0.0
    while now < 4.5:
        for read in (now, now + 0.001):
            events.extend(monitor.sample(at(read), round(read, 6)))
        now = round(now + 0.012, 6)
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD, K.UP], pattern
    assert events[-1].clean, pattern


def test_three_openings_after_the_hold_make_its_release_not_clean():
    pieces = [(U, 1000), (D, 2200), (U, 25), (D, 375), (U, 25), (D, 275), (U, 25), (D, 275)]
    events = run([*pieces, (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD, K.UP]
    assert not events[-1].clean


def test_a_silence_over_debounce_s_after_the_hold_makes_its_release_not_clean():
    # Added for the verifiers' start attack D5 of 2026-11-17: an opening could have hidden in
    # it, so the release is not believed.
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))
    events = feed(monitor, [(1.0 + t, level) for t, level in sampled([(D, 2400)])])
    assert kinds(events) == [K.DOWN, K.HOLD]
    events = feed(monitor, [(3.46, D), *[(3.465 + t, level) for t, level in sampled([(D, 200)])]])
    events += feed(monitor, [(3.7 + t, level) for t, level in sampled([(U, 500)])])
    assert kinds(events) == [K.UP]
    assert not events[0].clean


@pytest.mark.parametrize("bounce_ms", [1, 3, 8, 12, 17, 20])
@pytest.mark.parametrize("period_ms", [1.0, 5.0])
def test_the_releases_own_bounce_leaves_it_clean(bounce_ms, period_ms):
    # The other side of start attack D5: a switch bounces as it opens. Bounce up to 20 ms at
    # the release itself is the release, not chatter after the hold: the release stays clean
    # and is reported once (ruling 8 of the owner's decision of 2026-11-16).
    for phase in range(int(period_ms)):
        bounce = []
        for k in range(bounce_ms):
            bounce.append((U if k % 2 == 0 else D, 1))
        pieces = [(U, 1000 + phase), (D, 2400), *bounce, (U, 500)]
        events = run(pieces, period_ms=period_ms)
        assert kinds(events) == [K.UP, K.DOWN, K.HOLD, K.UP], (bounce_ms, phase)
        assert events[-1].clean, (bounce_ms, phase)


# ------------------------------------- a hold that can no longer complete (2026-11-17)
#
# Added for the verifiers' start attack D6 of 2026-11-17 (probe_keep_holding.py). A silence
# over debounce_s, or one reading up, inside a clean press means its HOLD can never come
# (rules 2 and 4); the gate stayed in HOLDING, the screen said "Keep holding: 1 s" and the
# buzzer ticked until the pedal faulted as stuck at 10 s. The monitor now says HOLD_LOST, once
# the break is sure: at the first reading down more than debounce_s after it. A break that the
# release follows within debounce_s is the release's own bounce: that press is released early.


def test_a_silence_inside_a_clean_press_says_the_hold_is_lost():
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))
    events = feed(monitor, [(1.0 + t, level) for t, level in sampled([(D, 500)])])
    assert kinds(events) == [K.DOWN]
    assert events[0].clean
    later = [(1.56 + t, level) for t, level in sampled([(D, 3000)])]  # a 65 ms silence first
    events = feed(monitor, later)
    assert kinds(events)[0] is K.HOLD_LOST
    assert K.HOLD not in kinds(events)
    # The first reading debounce_s or more after the break (1.6 s, or 1.605 s by rounding).
    assert 1.56 + CFG.debounce_s - 1e-9 <= events[0].at <= 1.56 + CFG.debounce_s + 0.005 + 1e-9
    assert kinds(events).count(K.HOLD_LOST) == 1


def test_one_reading_up_inside_a_clean_press_says_the_hold_is_lost():
    events = run([(U, 1000), (D, 800), (U, 5), (D, 2000), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD_LOST, K.UP]
    lost = events[2]
    assert lost.at >= 1.805 + CFG.debounce_s


@pytest.mark.parametrize("bounce_ms", [3, 8, 12, 20])
def test_an_early_release_with_bounce_is_released_early_not_a_lost_hold(bounce_ms):
    # The honest early release keeps its own words ("released early"): its bounce is the
    # release, not a break in the hold.
    for phase in range(5):
        bounce = [(U if k % 2 == 0 else D, 1) for k in range(bounce_ms)]
        events = run([(U, 1000 + phase), (D, 1200), *bounce, (U, 600)])
        assert kinds(events) == [K.UP, K.DOWN, K.UP], (bounce_ms, phase)


def test_a_press_that_is_not_clean_never_says_the_hold_is_lost():
    events = run([(U, 300), (D, 800), (U, 5), (D, 2000), (U, 500)])
    assert K.HOLD_LOST not in kinds(events)


def test_after_the_hold_a_break_is_not_a_lost_hold():
    # After the HOLD the release rule takes over (rule 10): the release is then not clean.
    events = run([(U, 1000), (D, 2300), (U, 5), (D, 500), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD, K.UP]
    assert not events[-1].clean


def test_bounce_on_both_edges():
    bounce = [(D, 1), (U, 1), (D, 1), (U, 1), (D, 1), (U, 1)]
    release = [(U, 1), (D, 1), (U, 1), (D, 1), (U, 1), (D, 1)]
    events = run([(U, 1000), *bounce, (D, 200), *release, (U, 500)], period_ms=1.0)
    assert kinds(events) == [K.UP, K.DOWN, K.UP, K.TAP]
    assert events[1].clean
    assert events[1].at == 1.006  # the first sample of the run that lasted
    assert events[2].at == 1.212


def test_a_press_with_less_than_half_a_second_of_up_before_it_is_not_clean():
    # 400 ms between the presses (this was 300 ms): long enough for the first TAP to
    # settle (TAP_QUIET_S), too short for the second press to be clean.
    events = run([(U, 1000), (D, 200), (U, 400), (D, 3000), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.UP, K.TAP, K.DOWN, K.UP]
    assert events[1].clean
    assert not events[4].clean  # no TAP and no HOLD came from it


def test_a_pedal_down_at_start_up_and_released_later():
    events = run([(D, 3000), (U, 1000)])
    assert kinds(events) == [K.DOWN, K.UP]
    assert not events[0].clean
    assert events[1].held_s == pytest.approx(3.0)


def test_a_clean_press_of_12_s_reports_hold_then_stuck():
    events = run([(U, 1000), (D, 12000), (U, 500)])
    assert kinds(events) == [K.UP, K.DOWN, K.HOLD, K.STUCK, K.UP]
    assert events[2].at == 3.0
    assert events[3].at == 11.0


def test_a_pedal_down_from_the_start_for_12_s_reports_stuck_and_no_hold():
    events = run([(D, 12000), (U, 500)])
    assert kinds(events) == [K.DOWN, K.STUCK, K.UP]
    assert events[1].at == 10.0


def test_inverted_polarity_taps_never_report_tap_or_hold():
    # Read with the wrong polarity, the pedal is DOWN at rest and UP while the foot is
    # on it. Taps then look like short breaks in one long press.
    rest_and_tap = [(D, 3000), (U, 150), (D, 4000), (U, 300), (D, 11000), (U, 200), (D, 3000)]
    events = run(rest_and_tap)
    assert K.TAP not in kinds(events)
    assert K.HOLD not in kinds(events)
    assert K.STUCK in kinds(events)
    assert not any(e.clean for e in only(events, K.DOWN))


def test_a_pedal_that_reads_pressed_at_start_up_is_not_believed_until_reset():
    # Changed after review (PED-4). This test once documented a limit: with the wrong
    # polarity (a pedal rewired to its normally closed contact after commissioning), a
    # foot that rests on the pedal for 0.8 s and then lifts looks like a clean press,
    # and 2 s after the foot has gone it looked like a HOLD. Such a pedal reads pressed
    # when the monitor starts, as does a foot left on the pedal at arming (research
    # hazard H4: "active at arming is a stuck fault"). So when the first level after
    # reset() is DOWN, no press is clean until the next reset().
    events = run([(D, 3000), (U, 800), (D, 2500)])
    assert kinds(events) == [K.DOWN, K.UP, K.DOWN]
    assert not any(e.clean for e in only(events, K.DOWN))

    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(D, 3000), (U, 800), (D, 2500)]))
    monitor.reset(6.5)
    again = [(6.5 + t, level) for t, level in sampled([(U, 1000), (D, 200), (U, 500)])]
    assert kinds(feed(monitor, again)) == [K.UP, K.DOWN, K.UP, K.TAP]


def test_a_resting_word_that_contradicts_the_polarity_is_refused():
    with pytest.raises(ConfigError, match="polarity"):
        PedalConfig(bit=15, pressed_level=1, idle_word=0xFFFA)
    with pytest.raises(ConfigError, match="polarity"):
        PedalConfig(bit=14, pressed_level=0, idle_word=0xBFFA)


def test_a_wrong_bit_that_never_changes_reports_nothing():
    # A constant level: one UP when the level is first known, then nothing, ever.
    events = run([(U, 30000)], period_ms=10.0)
    assert kinds(events) == [K.UP]


def test_a_wrong_bit_while_the_real_pedal_moves_another_bit_never_reports_a_press():
    wrong_bit = PedalConfig(bit=14, pressed_level=0, idle_word=0xFFFA)
    monitor = PedalMonitor(wrong_bit)
    events: list[PedalEvent] = []
    t = 0.0
    for word, steps in [(0xFFFA, 200), (0x7FFA, 40), (0xFFFA, 200), (0x7FFA, 500), (0xFFFA, 100)]:
        for _ in range(steps):
            events.extend(monitor.sample(level_of(word, wrong_bit), t))
            t = round(t + 0.005, 3)
    assert not {K.DOWN, K.TAP, K.HOLD} & set(kinds(events))
    assert K.LOST in kinds(events)


def test_a_noisy_line_reports_unstable():
    # A 5 ms spike every 2 s: no press, and after the tenth glitch in a minute, UNSTABLE.
    # (Spikes this far apart are below the one-second burst rule, tested next.)
    pieces = [(U, 1000)] + [(D, 5), (U, 1995)] * 12
    events = run(pieces)
    assert kinds(events) == [K.UP, K.UNSTABLE, K.UNSTABLE]
    assert events[1].at == pytest.approx(1.0 + 10 * 2.0 + 0.005)


def test_a_burst_of_four_glitches_in_a_second_is_unstable_at_once():
    # Changed after review (PED-6): this test once fed ten spikes 100 ms apart as
    # "tolerated". Ten glitches a second is a floating or noisy line, not a foot, and
    # waiting for the eleventh let a flickering line go two seconds without UNSTABLE.
    # A bouncing switch gives at most one or two glitches per edge.
    events = run([(U, 1000)] + [(D, 5), (U, 95)] * 4)
    assert kinds(events) == [K.UP, K.UNSTABLE]
    assert events[1].at == pytest.approx(1.0 + 3 * 0.1 + 0.005)
    # Three in a second are tolerated.
    assert kinds(run([(U, 1000)] + [(D, 5), (U, 95)] * 3 + [(U, 1000)])) == [K.UP]


def test_ten_glitches_in_a_minute_are_tolerated():
    events = run([(U, 1000)] + [(D, 5), (U, 1995)] * 10)
    assert kinds(events) == [K.UP]


def test_glitches_older_than_a_minute_are_forgotten():
    spikes = [(D, 5), (U, 1995)] * 10
    pieces = [(U, 1000), *spikes, (U, 61000), *spikes]
    assert kinds(run(pieces)) == [K.UP]


def test_stuck_counts_across_lost_when_the_pedal_is_still_down_afterwards():
    # Found in review (PED-7). A pedal held down on a loop that stalls for 150 ms every
    # 4 s: each stall is LOST, and a count that starts again after every LOST would
    # never reach STUCK, so a foot left on the pedal would never stop the laser as a
    # pedal fault. The count goes on as long as the first level after the LOST is DOWN.
    monitor = PedalMonitor(CFG)
    events = feed(monitor, sampled([(U, 1000)], period_ms=10.0))
    t = 1.0
    stalls = 0
    while t < 13.0:
        events.extend(monitor.sample(D, t))
        if round(t * 1000) % 4000 == 0:
            t = round(t + 0.15, 3)  # the loop stalls
            stalls += 1
        else:
            t = round(t + 0.01, 3)
    stuck = only(events, K.STUCK)
    assert kinds(events).count(K.LOST) == stalls == 3
    assert len(stuck) == 1
    assert stuck[0].at == pytest.approx(11.0, abs=0.011)
    # The press was clean and held before the first stall; nothing after a LOST is clean.
    assert [e.at for e in only(events, K.HOLD)] == [pytest.approx(3.0)]
    assert [d.clean for d in only(events, K.DOWN)] == [True, False, False, False]


def test_stuck_starts_again_once_the_pedal_is_seen_up_after_a_lost():
    monitor = PedalMonitor(CFG)
    events = feed(monitor, sampled([(U, 1000), (D, 6000)], period_ms=10.0))
    # The loop stalls; when it comes back the pedal is up, then down again.
    after = [(7.2 + t, level) for t, level in sampled([(U, 500), (D, 11000)], period_ms=10.0)]
    events.extend(feed(monitor, after))
    stuck = only(events, K.STUCK)
    assert len(stuck) == 1
    assert stuck[0].at == pytest.approx(7.7 + 10.0, abs=0.011)


def test_a_gap_of_150_ms_in_the_middle_of_a_hold_reports_lost_and_no_hold():
    monitor = PedalMonitor(CFG)
    before = sampled([(U, 1000), (D, 1000)])
    events = feed(monitor, before)
    assert kinds(events) == [K.UP, K.DOWN]
    resume = before[-1][0] + 0.150
    after = [(resume + t, level) for t, level in sampled([(D, 3000), (U, 500)])]
    events = feed(monitor, after)
    # The press goes on after the gap, but it is no longer a clean one.
    assert kinds(events) == [K.LOST, K.DOWN, K.UP]
    assert not events[1].clean
    assert events[0].at == resume


def test_a_gap_at_the_limit_is_not_lost():
    monitor = PedalMonitor(CFG)
    # SLOW added for the verifiers' defect D1 of 2026-11-17: three silences of more than
    # debounce_s in a quarter of a second fail to cover the pedal (rule 9). Not LOST.
    assert kinds(feed(monitor, [(0.0, U), (0.05, U), (0.15, U), (0.25, U)])) == [K.UP, K.SLOW]


def test_an_unknown_reading_reports_lost_once_and_forgets_the_press():
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000), (D, 1000)]))
    assert monitor.level is D
    events = feed(monitor, [(2.0, X), (2.005, X), (2.01, X)])
    assert kinds(events) == [K.LOST]
    assert monitor.level is X


def test_a_press_straight_after_a_gap_still_reports_down_but_not_clean():
    # "Any press stops the laser" must work straight after a gap.
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))
    events = feed(monitor, [(1.3 + t, level) for t, level in sampled([(D, 200), (U, 200)])])
    # SLOW added for the verifiers' defect D1 of 2026-11-17: a silence of 305 ms covers more
    # than half of the last half second (rule 9). It comes before the LOST, as it always did.
    assert kinds(events) == [K.SLOW, K.LOST, K.DOWN, K.UP]
    assert not events[2].clean


def test_one_down_reading_straight_after_a_gap_is_not_a_press():
    # Nothing was known before the gap, so the gap itself is not counted as down time.
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))
    events = feed(monitor, [(1.3, D), *[(1.305 + t, level) for t, level in sampled([(U, 200)])]])
    # SLOW added for the verifiers' defect D1 of 2026-11-17, as in the test above.
    assert kinds(events) == [K.SLOW, K.LOST, K.UP]


def test_one_down_reading_after_a_slow_sample_is_only_a_glitch():
    # Changed after review (PED-1). This test once pinned the opposite: after 90 ms
    # without a sample, one DOWN reading was taken as a whole tap. The same reading is
    # what a 1 ms spike on a damaged cable gives, and through the real gate that tap was
    # the first half of a firing path with nobody at the machine. One reading never
    # counts as a press.
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))
    events = feed(monitor, [(1.085, D), *[(1.095 + t, level) for t, level in sampled([(U, 600)])]])
    assert events == []


def test_a_press_read_more_than_debounce_s_apart_never_becomes_a_hold():
    # Changed after review (PED-3). Samples 90 ms apart are inside max_sample_gap_s, so
    # nothing is LOST, but a release of up to 90 ms could hide between two of them; this
    # test once expected a HOLD here. A press with a silence longer than debounce_s in it
    # can still stop the laser (DOWN), but it is never a HOLD.
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))
    times = [1.085 + 0.09 * k for k in range(40)]
    events = feed(monitor, [(t, D) for t in times])
    # SLOW added for the owner's ruling 9 of 2026-11-16: the readings stay more than
    # debounce_s apart. Changed for the verifiers' defects D1 and D2 of 2026-11-17: SLOW
    # comes at the third silence over debounce_s within half a second (1.265 s), not after
    # half a second of them, and it is said again every half second while it lasts, so a
    # stretch that runs on into an engraving is still seen there.
    assert kinds(events)[0] is K.DOWN
    assert set(kinds(events)[1:]) == {K.SLOW}
    assert not events[0].clean  # the silence before it hides the end of the rest
    slow = only(events, K.SLOW)
    assert slow[0].at == pytest.approx(1.085 + 0.09 * 2)
    assert all(b.at - a.at >= SLOW_READINGS_S for a, b in itertools.pairwise(slow))
    assert len(slow) == 7  # 1.265 s to 4.595 s: about every half second


def test_slow_samples_never_shorten_a_hold():
    # Samples 35 ms apart, the slowest normal loop. HOLD needs a DOWN reading 2 s after
    # the first DOWN reading; the time before the first one is not counted.
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))
    times = [1.03 + 0.035 * k for k in range(62)]
    events = feed(monitor, [(t, D) for t in times])
    assert kinds(events) == [K.DOWN, K.HOLD]
    assert events[0].at == pytest.approx(1.03)
    assert events[1].at == pytest.approx(1.03 + 58 * 0.035)  # 2.03 s after, not 1.995


def test_after_lost_the_pedal_must_be_up_for_half_a_second_before_a_press_is_clean():
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))
    pieces = [(U, 400), (D, 200), (U, 800), (D, 200), (U, 400)]  # the last U lets the TAP settle
    late = [(1.3 + t, level) for t, level in sampled(pieces)]
    events = feed(monitor, late)
    downs = only(events, K.DOWN)
    assert [d.clean for d in downs] == [False, True]
    assert kinds(events).count(K.TAP) == 1


def test_reset_forgets_everything():
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000), (D, 1000)]))
    monitor.reset(2.0)
    assert monitor.level is X
    events = feed(monitor, [(2.0 + t, level) for t, level in sampled([(D, 3000), (U, 100)])])
    assert kinds(events) == [K.DOWN, K.UP]
    assert not events[0].clean


def test_time_going_backwards_raises():
    monitor = PedalMonitor(CFG)
    monitor.sample(U, 1.0)
    monitor.sample(U, 1.0)  # the same instant is allowed
    with pytest.raises(ValueError, match="backwards"):
        monitor.sample(U, 0.999)
    with pytest.raises(ValueError, match="backwards"):
        monitor.reset(0.5)


def test_a_time_that_is_not_a_number_raises():
    monitor = PedalMonitor(CFG)
    with pytest.raises(ValueError, match="finite"):
        monitor.sample(U, float("nan"))


# ----------------------------------------------- a slow loop and a short tap (design)


def test_two_down_readings_8_ms_apart_are_not_a_press():
    # Changed after review (PED-1). This test once expected a TAP: an 80 ms tap on a
    # loop at its slowest can show as two DOWN readings 8 ms apart, and the builder
    # counted the whole time from the UP reading before to the UP reading after. But a
    # 10 ms spike shows exactly the same two readings. The contract's debounce counts a
    # level only once readings of it have lasted debounce_s; so does the monitor now.
    # The price: on a loop as slow as 35 ms a tap needs about 120 ms of contact (see
    # below); on the 10 ms loop the station runs, 80 ms taps are still recognised.
    ms = [900, 930, 960, 980, 1007.9, 1042.9, 1050.9, 1080.5, 1100, 1120, 1140, 1160, 1180]
    levels = [U, U, U, U, U, D, D, U, U, U, U, U, U]
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 900)]))
    events = feed(monitor, [(t / 1000.0, level) for t, level in zip(ms, levels, strict=True)])
    assert events == []


@pytest.mark.parametrize(
    ("length", "periods"),
    [(0.120, (0.008, 0.013, 0.021, 0.0349, 0.035)), (0.080, (0.008, 0.009, 0.010, 0.011))],
    ids=["120 ms taps, loops up to 35 ms", "80 ms taps, loops of about 10 ms"],
)
def test_every_tap_is_recognised_at_every_alignment_of_a_loop(length, periods):
    # Constant periods, every offset in half milliseconds, and each bounce read both
    # ways. Changed after review (PED-1): the slow loops are now tried with 120 ms taps
    # (the shortest that two readings debounce_s apart are sure to see whole at 35 ms:
    # 2 x 35 ms + 8 ms of bounce + 40 ms), and 80 ms taps on loops of about 10 ms.
    press, release, bounce = 2.0, 2.0 + length, 0.008
    for period in periods:
        for half_ms in range(int(period * 2000) + 1):
            for press_reads, release_reads in ((U, U), (U, D), (D, U), (D, D)):
                monitor = PedalMonitor(CFG)
                events: list[PedalEvent] = []
                t = half_ms / 2000.0
                while t < 3.0:
                    if press <= t < press + bounce:
                        level = press_reads
                    elif release <= t < release + bounce:
                        level = release_reads
                    else:
                        level = D if press <= t < release else U
                    events.extend(monitor.sample(level, t))
                    t += period
                where = (period, half_ms, press_reads, release_reads)
                assert kinds(events) == [K.UP, K.DOWN, K.UP, K.TAP], where


# --------------------------------------------------- a real foot on a real loop (test 3)


def foot_run(
    seed: int, shortest_tap: float = 0.120, loop: tuple[float, float] = (0.008, 0.035)
) -> tuple[list[PedalEventKind], list[PedalEvent]]:
    """One seeded session: a few taps and holds by a foot, sampled by a jittery loop.

    Changed after review (PED-1): the contract's test 3 asks for taps from 80 ms on a
    loop of 8 to 35 ms. No debounce that refuses a 10 ms spike can promise that: such a
    tap can show as two readings 8 ms apart. Taps from 120 ms are certain on that loop;
    80 ms taps are certain on the 10 ms loop the station actually runs (both tested)."""
    rng = random.Random(seed)
    script: list[PedalEventKind] = []
    presses: list[tuple[float, float, float, float]] = []  # press, release, bounce, bounce
    t = 0.0
    for _ in range(4):
        t += rng.uniform(0.7, 1.5)
        if rng.random() < 0.7:
            script.append(K.TAP)
            length = rng.uniform(shortest_tap, 0.600)
        else:
            script.append(K.HOLD)
            length = rng.uniform(2.2, 4.0)
        presses.append((t, t + length, rng.uniform(0.003, 0.008), rng.uniform(0.003, 0.008)))
        t += length
    end = t + 0.5

    monitor = PedalMonitor(CFG)
    events: list[PedalEvent] = []
    now = rng.uniform(0.0, 0.03)
    index = 0
    while now < end:
        while index < len(presses) and now >= presses[index][1] + presses[index][3]:
            index += 1
        level = U
        if index < len(presses):
            press, release, bounce_down, _ = presses[index]
            if press <= now < press + bounce_down or release <= now:
                level = rng.choice((U, D))  # the contact is chattering
            elif press + bounce_down <= now < release:
                level = D
        events.extend(monitor.sample(level, now))
        now += rng.uniform(*loop)
    return script, events


@pytest.mark.parametrize(
    ("shortest_tap", "loop"),
    [(0.120, (0.008, 0.035)), (0.080, (0.008, 0.012))],
    ids=["taps from 120 ms, loop 8 to 35 ms", "taps from 80 ms, loop 8 to 12 ms"],
)
def test_a_real_foot_on_a_real_loop_every_gesture_is_recognised_exactly_once(shortest_tap, loop):
    runs = 3000
    gestures = 0
    for seed in range(runs):
        script, events = foot_run(seed, shortest_tap, loop)
        seen = [e.kind for e in events if e.kind in (K.TAP, K.HOLD)]
        assert seen == script, f"seed {seed}"
        assert not {K.LOST, K.STUCK, K.UNSTABLE} & set(kinds(events)), f"seed {seed}"
        downs = only(events, K.DOWN)
        assert len(downs) == len(script), f"seed {seed}"
        assert all(d.clean for d in downs), f"seed {seed}"
        gestures += len(script)
    assert gestures == runs * 4


# ------------------------------------------------------------- properties (test 2)

# The smallest timings the floors allow, so that short random waveforms reach every rule.
SMALL = PedalConfig(
    bit=15,
    pressed_level=0,
    idle_word=0xFFFA,
    debounce_s=0.02,
    max_sample_gap_s=0.25,
    up_before_s=0.2,
    tap_min_s=0.03,
    tap_max_s=0.5,
    hold_s=1.0,
    stuck_s=3.0,
)

# A waveform as runs of equal samples: (level, how many, milliseconds between samples).
runs_of_samples = st.lists(
    st.tuples(
        st.sampled_from([U, U, U, D, D, D, X]),
        st.integers(min_value=1, max_value=40),
        st.sampled_from([2, 5, 10, 20, 40, 100, 240, 260]),
    ),
    min_size=1,
    max_size=10,
)

A_TAP = [(U, 30, 10), (D, 10, 10), (U, 10, 10)]
A_HOLD = [(U, 30, 10), (D, 40, 40), (U, 10, 10)]
TAP_HOLD_AND_NOISE = [(U, 30, 10), (D, 12, 10), (U, 1, 5), (D, 1, 2), (U, 40, 10), (D, 30, 40)]
A_HOLD_AFTER_A_GAP = [(U, 30, 10), (D, 5, 10), (D, 1, 260), (D, 40, 40), (U, 30, 10), (D, 40, 40)]


def expand(runs: list[tuple[Level, int, int]]) -> list[Sample]:
    out: list[Sample] = []
    t_ms = 0
    for level, count, step_ms in runs:
        for _ in range(count):
            t_ms += step_ms
            out.append((t_ms / 1000.0, level))
    return out


def trace(samples: list[Sample]) -> list[tuple[int, Level, Level, tuple[PedalEvent, ...]]]:
    """Feed a fresh monitor; per sample: index, level before, level after, events."""
    monitor = PedalMonitor(SMALL)
    out = []
    for i, (t, level) in enumerate(samples):
        before = monitor.level
        events = monitor.sample(level, t)
        out.append((i, before, monitor.level, events))
    return out


# The three functions below read the raw samples in the plainest way, without the
# monitor's bookkeeping. They are deliberately a little more generous than the monitor
# at every threshold (EPS), so a failure always means the monitor reported a gesture
# that the samples do not contain, never a rounding difference.
EPS = 1e-9


def stretch_start(samples: list[Sample], last: int, breaker: Level) -> int:
    """Walk back from sample `last` while nothing is lost and no run of `breaker`
    readings spans the debounce time. Returns the first index of that stretch."""
    run_end: float | None = None
    first = last + 1
    for a in range(last, -1, -1):
        t, level = samples[a]
        if level is X:
            break
        if a < last and samples[a + 1][0] - t > SMALL.max_sample_gap_s + EPS:
            break
        if level is breaker:
            run_end = t if run_end is None else run_end
            if run_end - t >= SMALL.debounce_s + EPS:
                break
        else:
            run_end = None
        first = a
    return first


def a_clean_press_starts_at(samples: list[Sample], j: int) -> bool:
    """Sample j reads DOWN, sample j-1 reads UP, and before that the pedal read UP, bar
    flickers shorter than the debounce, for at least up_before_s with nothing lost."""
    if j < 1 or samples[j][1] is not D or samples[j - 1][1] is not U:
        return False
    last_up = samples[j - 1][0]
    return any(
        samples[a][1] is U and last_up - samples[a][0] >= SMALL.up_before_s - EPS
        for a in range(stretch_start(samples, j - 1, breaker=D), j)
    )


def raw_samples_contain_a_clean_hold(samples: list[Sample], i: int) -> bool:
    """UP for up_before_s, then DOWN from some sample j until sample i, hold_s or more
    later, with nothing lost and no break as long as the debounce."""
    t_i, level_i = samples[i]
    if level_i is not D:
        return False
    return any(
        t_i - samples[j][0] >= SMALL.hold_s - EPS and a_clean_press_starts_at(samples, j)
        for j in range(stretch_start(samples, i, breaker=U), i + 1)
    )


def raw_samples_contain_a_clean_tap(samples: list[Sample], released_at: float, i: int) -> bool:
    """UP for up_before_s, then DOWN from sample j, then UP from the sample taken at
    `released_at`; the pedal may have been down for tap_min_s and was not seen down for
    more than tap_max_s; nothing lost up to sample i, where the tap was reported."""
    k = next(n for n, (t, _) in enumerate(samples) if t == released_at)
    if k < 2 or samples[k][1] is not U or samples[k - 1][1] is not D:
        return False
    if stretch_start(samples, i, breaker=X) > k:
        return False
    return any(
        released_at - samples[j - 1][0] >= SMALL.tap_min_s - EPS
        and released_at - samples[j][0] <= SMALL.tap_max_s + EPS
        and a_clean_press_starts_at(samples, j)
        for j in range(max(stretch_start(samples, k - 1, breaker=U), 1), k)
    )


@settings(max_examples=400, deadline=None)
@given(runs_of_samples)
@example(A_TAP)
@example(A_HOLD)
@example(TAP_HOLD_AND_NOISE)
@example(A_HOLD_AFTER_A_GAP)
def test_tap_and_hold_are_reported_only_for_a_clean_press_in_the_raw_samples(runs):
    samples = expand(runs)
    for i, _, _, events in trace(samples):
        for event in events:
            if event.kind is K.HOLD:
                assert event.at == samples[i][0]
                assert raw_samples_contain_a_clean_hold(samples, i)
            if event.kind is K.TAP:
                assert raw_samples_contain_a_clean_tap(samples, event.at, i)


@settings(max_examples=400, deadline=None)
@given(runs_of_samples)
@example(A_TAP)
@example(A_HOLD)
@example(TAP_HOLD_AND_NOISE)
def test_at_most_one_tap_and_one_hold_per_physical_press_and_never_both(runs):
    since_down: list[PedalEventKind] = []
    for _, _, _, events in trace(expand(runs)):
        for event in events:
            if event.kind is K.DOWN:
                since_down = []
            elif event.kind in (K.TAP, K.HOLD):
                since_down.append(event.kind)
                assert len(since_down) == 1, since_down


@settings(max_examples=400, deadline=None)
@given(runs_of_samples)
@example(A_HOLD_AFTER_A_GAP)
def test_no_tap_or_hold_within_up_before_s_of_the_start_or_of_lost(runs):
    samples = expand(runs)
    forgotten_at = samples[0][0]
    for _, _, _, events in trace(samples):
        for event in events:
            if event.kind is K.LOST:
                forgotten_at = event.at
            if event.kind in (K.TAP, K.HOLD):
                assert event.at - forgotten_at >= SMALL.up_before_s


@settings(max_examples=200, deadline=None)
@given(
    st.sampled_from([U, D]),
    st.lists(st.sampled_from([2, 5, 10, 40, 100, 240, 260, 3000]), min_size=1, max_size=400),
)
def test_a_constant_level_never_yields_tap_or_hold(level, steps_ms):
    monitor = PedalMonitor(SMALL)
    t_ms = 0
    for step_ms in steps_ms:
        t_ms += step_ms
        for event in monitor.sample(level, t_ms / 1000.0):
            assert event.kind not in (K.TAP, K.HOLD, K.UNSTABLE)


@settings(max_examples=400, deadline=None)
@given(runs_of_samples)
@example(A_TAP)
@example(TAP_HOLD_AND_NOISE)
@example(A_HOLD_AFTER_A_GAP)
def test_every_debounced_edge_yields_exactly_one_down_or_up(runs):
    for _, before, after, events in trace(expand(runs)):
        edges = [e.kind for e in events if e.kind in (K.DOWN, K.UP)]
        lost = [e for e in events if e.kind is K.LOST]
        if after is before:
            assert edges == []
            assert lost == []
        elif after is D:
            assert edges == [K.DOWN]
        elif after is U:
            assert edges == [K.UP]
        else:
            assert edges == []
            assert len(lost) == 1


@settings(max_examples=200, deadline=None)
@given(runs_of_samples)
def test_event_times_and_flags_are_consistent(runs):
    samples = expand(runs)
    times = {t for t, _ in samples}
    for i, _, _, events in trace(samples):
        for event in events:
            assert event.at in times
            assert event.at <= samples[i][0]
            assert event.held_s >= 0.0
            if event.kind in (K.TAP, K.HOLD):
                assert event.clean


# ---------------------------------------------------- configuration floors (test 7)

FLOOR = PedalConfig(
    bit=15,
    pressed_level=0,
    idle_word=0xFFFA,
    debounce_s=0.02,
    max_sample_gap_s=0.25,
    up_before_s=0.2,
    tap_min_s=0.03,
    tap_max_s=0.5,
    hold_s=1.0,
    stuck_s=3.0,
)


def test_the_defaults_and_the_floors_themselves_are_accepted():
    assert CFG.hold_s == 2.0
    assert FLOOR.hold_s == 1.0


@pytest.mark.parametrize(
    "change",
    [
        {"hold_s": 0.99, "tap_max_s": 0.4, "stuck_s": 10.0},
        {"tap_max_s": 0.51},  # more than hold_s - 0.5
        {"tap_min_s": 0.029},
        {"debounce_s": 0.019},
        {"up_before_s": 0.19},
        {"stuck_s": 2.99},  # less than hold_s + 2
        {"max_sample_gap_s": 0.26},
    ],
    ids=["hold_s", "tap_max_s", "tap_min_s", "debounce_s", "up_before_s", "stuck_s", "gap"],
)
def test_each_pedal_floor_raises_config_error(change):
    with pytest.raises(ConfigError):
        replace(FLOOR, **change)


@pytest.mark.parametrize(
    "change",
    [
        {"bit": 16},
        {"bit": -1},
        {"pressed_level": 2},
        {"idle_word": 0x1FFFF},
        {"check_mask": -1},
        {"idle_word": 0x7FFA},  # the resting word shows the pedal pressed
        {"idle_word": 0xFFFF},  # cannot be told from a failed read
        {"hold_s": float("nan")},
        {"debounce_s": float("inf")},
        {"max_sample_gap_s": 0.0},
        {"tap_min_s": 0.6},  # above tap_max_s
        {"max_glitches_per_minute": -1},
    ],
)
def test_nonsense_pedal_settings_raise_config_error(change):
    with pytest.raises(ConfigError):
        replace(FLOOR, **change)


# Ceilings added after review (interlock D8): settings that would switch a safety rule off.
# A debounce longer than a tap, or than 0.1 s, shortens the warning and swallows a stop press;
# a stuck time over 30 s leaves a pedal stuck down unnoticed; a check mask that leaves out
# input bits above the laser source's four status lines lets a reply swapped with another
# command's read as a press (level_of's guard).


@pytest.mark.parametrize(
    "change",
    [
        {"debounce_s": 0.07},  # longer than tap_min_s (0.06)
        {"debounce_s": 0.11, "tap_min_s": 0.2},  # longer than 0.1 s
        {"stuck_s": 30.01},
        {"check_mask": 0},
        {"check_mask": 0x0FF0},  # leaves out bits 12 to 15
        {"check_mask": 0xFFE0},  # leaves out bit 4
    ],
    ids=["debounce_tap", "debounce_0.1", "stuck_s", "mask_0", "mask_high", "mask_bit4"],
)
def test_each_pedal_ceiling_raises_config_error(change):
    with pytest.raises(ConfigError):
        replace(CFG, **change)


def test_the_pedal_ceilings_themselves_are_accepted():
    replace(CFG, debounce_s=0.06)
    replace(CFG, debounce_s=0.1, tap_min_s=0.2)
    replace(CFG, stuck_s=30.0)
    replace(CFG, check_mask=0xFFFF)
    replace(CFG, check_mask=0x7FF0)  # bit 15 is the pedal's own: it need not be checked


def test_config_error_messages_are_one_plain_sentence():
    with pytest.raises(ConfigError) as caught:
        replace(FLOOR, debounce_s=0.001)
    message = str(caught.value)
    assert message.endswith(".")
    assert "debounce_s" in message


# ================================ readings too far apart (added 2026-11-16, ruling 9)
#
# The owner's ruling 9 of 2026-11-16, built on the designer's recommendation: a job that
# cannot be stopped by the pedal must not keep running. The gate stops a running job on SLOW.
#
# Changed for the verifiers' defects D1 and D2 of 2026-11-17. SLOW was "every reading more
# than debounce_s after the one before, for over half a second", once per stretch, and one
# reading in time ended the stretch. The laser loop reads the pedal twice a turn while the
# link previews or engraves (its poll, then the pump's), so the readings came in pairs a
# millisecond apart: every pair ended the stretch, SLOW never came, and with turns of 45 to
# 99 ms a stop press of 80 ms went unseen. Slowness is now judged by the time the readings
# fail to cover: SLOW when, in the last SLOW_READINGS_S, there were SLOW_SILENCES (3) or more
# silences of more than debounce_s, or such silences covered more than half of it, whatever
# short gaps lie between. It is said again every SLOW_READINGS_S while it lasts, and
# ``slow`` holds it as a level.


def test_slow_readings_are_reported_at_the_third_silence_and_again_while_they_last():
    assert SLOW_READINGS_S == 0.5
    assert SLOW_SILENCES == 3
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))  # every 5 ms, the last at 0.995 s
    assert monitor.slow is False
    slow = [(1.05 + 0.05 * k, U) for k in range(30)]  # 50 ms apart, from 1.05 to 2.5 s
    events = feed(monitor, slow)
    assert set(kinds(events)) == {K.SLOW}
    # Silences end at 1.05, 1.10 and 1.15 s: the third is SLOW. Then again every half second.
    assert [e.at for e in events] == pytest.approx([1.15, 1.65, 2.15])
    assert monitor.slow is True
    # Readings in time again: SLOW stays while the last half second still holds three
    # silences (so it is said once more, at the first reading half a second after 2.15 s),
    # and is not said again once it no longer does.
    good = [(2.505 + 0.01 * k, U) for k in range(79)]
    assert [e.at for e in feed(monitor, good)] == pytest.approx([2.655])
    assert monitor.slow is False
    # A new stretch is said at its own third silence.
    again = feed(monitor, [(3.29 + 0.06 * k, U) for k in range(1, 12)])
    assert kinds(again)[0] is K.SLOW
    assert again[0].at == pytest.approx(3.29 + 0.18)


def test_silences_that_cover_more_than_half_of_half_a_second_are_slow():
    # Two silences of 130 ms each, inside max_sample_gap_s when it is 0.25 s: fewer than three,
    # but more than half of the last half second went unread.
    monitor = PedalMonitor(replace(CFG, max_sample_gap_s=0.25))
    feed(monitor, sampled([(U, 1000)]))
    events = feed(monitor, [(1.125, U), (1.13, U), (1.26, U)])
    assert kinds(events) == [K.SLOW]
    assert events[0].at == pytest.approx(1.26)


@pytest.mark.parametrize("turn_s", [0.045, 0.06, 0.08, 0.099])
def test_slow_turns_with_two_readings_close_together_are_slow(turn_s):
    # Changed for the verifiers' defect D1 of 2026-11-17. This was
    # test_two_readings_close_together_in_every_slow_turn_are_never_slow, which pinned the
    # defect: with the readings of a turn a few ms apart the old stretch never lasted. Such
    # turns leave a stop press of 80 ms unseen, so they are SLOW, and soon: within half a
    # second of the first slow turn, however the pair falls.
    for pair_s in (0.0, 0.0005, 0.003):
        monitor = PedalMonitor(CFG)
        feed(monitor, sampled([(U, 1000)]))
        times = sorted({round(1.0 + k * turn_s + d, 6) for k in range(1, 30) for d in (0, pair_s)})
        events = feed(monitor, [(t, U) for t in times])
        first = only(events, K.SLOW)[0]
        assert first.at - 1.0 <= SLOW_READINGS_S + 0.1, (turn_s, pair_s)


@pytest.mark.parametrize("pair_s", [0.0, 0.001, 0.003])
def test_ten_ms_turns_with_two_readings_each_are_never_slow(pair_s):
    # The other side of the defect D1 fix: the station's own 10 ms loop, reading twice a
    # turn, with an occasional late turn of up to 40 ms, never says SLOW. A false SLOW while
    # engraving would end the job and lose the blank.
    rng = random.Random(7)
    monitor = PedalMonitor(CFG)
    t, events = 0.0, []
    for _ in range(3000):
        t += 0.008 + rng.random() * 0.004 if rng.random() > 0.01 else 0.04
        events.extend(monitor.sample(U, round(t, 6)))
        events.extend(monitor.sample(U, round(t + pair_s, 6)))
        t += pair_s
    assert K.SLOW not in kinds(events)


def test_readings_just_under_debounce_s_apart_are_not_slow():
    monitor = PedalMonitor(CFG)
    events = feed(monitor, [(0.039 * k, U) for k in range(100)])
    assert K.SLOW not in kinds(events)


def test_one_silence_of_more_than_half_a_second_is_slow_and_lost():
    monitor = PedalMonitor(CFG)
    feed(monitor, sampled([(U, 1000)]))
    events = feed(monitor, [(1.6, U)])
    assert kinds(events) == [K.SLOW, K.LOST]
    assert {e.at for e in events} == {1.6}


@given(st.lists(st.floats(0.0005, 0.039), min_size=1, max_size=400))
@settings(max_examples=200, deadline=None)
def test_readings_never_more_than_debounce_s_apart_are_never_slow(gaps):
    monitor = PedalMonitor(CFG)
    t, events = 0.0, []
    for gap in gaps:
        t += gap
        events.extend(monitor.sample(U, t))
    assert K.SLOW not in kinds(events)


def test_a_reset_forgets_the_silences_before_it():
    # Changed for the verifiers' defect D1 of 2026-11-17 (SLOW is now judged on the last half
    # second): the silences before a reset never count after it; the time since the reset
    # counts like the time since a reading.
    monitor = PedalMonitor(CFG)
    feed(monitor, [(0.0, U), (0.05, U), (0.1, U)])  # two silences: not yet slow
    monitor.reset(0.11)
    assert monitor.slow is False
    events = feed(monitor, [(0.12, U), (0.17, U), (0.18, U)])  # one silence since the reset
    assert K.SLOW not in kinds(events)
    assert kinds(feed(monitor, [(0.23, U), (0.28, U)])) == [K.SLOW]  # the third since the reset
