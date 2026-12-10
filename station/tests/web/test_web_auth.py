"""The web page's password, sessions and the checks every request passes."""

from __future__ import annotations

import pytest

from laserstation.web.auth import (
    LoginThrottle,
    Sessions,
    hash_password,
    host_allowed,
    origin_ok,
    password_problem,
    verify_password,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_password_verifies_and_a_wrong_one_does_not() -> None:
    stored = hash_password("correct horse")
    assert stored.startswith("scrypt$16384$8$1$")
    assert verify_password("correct horse", stored) is True
    assert verify_password("correct horsE", stored) is False


def test_the_same_password_hashes_differently_each_time() -> None:
    assert hash_password("correct horse") != hash_password("correct horse")


@pytest.mark.parametrize("stored", ["", "plain", "scrypt$1$2", "scrypt$x$8$1$aa$bb", "md5$aa$bb"])
def test_a_damaged_hash_never_verifies(stored: str) -> None:
    assert verify_password("anything", stored) is False


def test_short_passwords_are_refused() -> None:
    assert password_problem("1234567") is not None
    assert password_problem("12345678") is None


def test_a_session_ends_when_idle_or_old() -> None:
    clock = Clock()
    sessions = Sessions(clock=clock, idle_s=100.0, max_age_s=1000.0)
    token = sessions.new()
    assert sessions.valid(token) is True
    clock.now += 99.0
    assert sessions.valid(token) is True  # and that use counts as activity
    clock.now += 99.0
    assert sessions.valid(token) is True
    clock.now += 101.0
    assert sessions.valid(token) is False
    other = sessions.new()
    for _ in range(11):
        clock.now += 95.0
        sessions.valid(other)
    assert sessions.valid(other) is False  # over 1000 s old, however active


def test_a_dropped_or_unknown_session_is_not_valid() -> None:
    sessions = Sessions(clock=Clock())
    token = sessions.new()
    sessions.drop(token)
    assert sessions.valid(token) is False
    assert sessions.valid("made-up") is False
    assert sessions.valid("") is False


def test_clear_invalidates_every_active_session() -> None:
    sessions = Sessions(clock=Clock())
    first = sessions.new()
    second = sessions.new()
    sessions.clear()
    assert sessions.valid(first) is False
    assert sessions.valid(second) is False
    fresh = sessions.new()
    assert sessions.valid(fresh) is True


def test_the_oldest_session_goes_when_there_are_too_many() -> None:
    clock = Clock()
    sessions = Sessions(clock=clock, max_sessions=2)
    first = sessions.new()
    clock.now += 1
    second = sessions.new()
    clock.now += 1
    third = sessions.new()
    assert [sessions.valid(t) for t in (first, second, third)] == [False, True, True]


def test_five_wrong_passwords_in_a_minute_lock_logins_for_a_minute() -> None:
    clock = Clock()
    throttle = LoginThrottle(clock=clock)
    for _ in range(4):
        assert throttle.allowed() is True
        throttle.failed()
    assert throttle.allowed() is True
    throttle.failed()
    assert throttle.allowed() is False
    clock.now += 59.0
    assert throttle.allowed() is False
    clock.now += 2.0
    assert throttle.allowed() is True


def test_wrong_passwords_spread_out_never_lock() -> None:
    clock = Clock()
    throttle = LoginThrottle(clock=clock)
    for _ in range(20):
        throttle.failed()
        clock.now += 15.0
    assert throttle.allowed() is True


@pytest.mark.parametrize(
    "host",
    [
        "laser-pi.local",
        "laser-pi.local:80",
        "LASER.local.",
        "192.168.1.50",
        "192.168.1.50:8080",
        "[::1]:8080",
        "[fe80::1]",
        "localhost:8080",
        "laser.lan",
    ],
)
def test_hosts_the_page_answers_to(host: str) -> None:
    assert host_allowed(host, extra=("laser.lan",)) is True


@pytest.mark.parametrize(
    "host",
    [None, "", "attacker.example", "attacker.example:80", "local", ".local", "a b.local", "x:y:z"],
)
def test_hosts_the_page_refuses(host: str | None) -> None:
    assert host_allowed(host, extra=("laser.lan",)) is False


@pytest.mark.parametrize(
    ("origin", "host", "ok"),
    [
        (None, "laser-pi.local", True),
        ("http://laser-pi.local", "laser-pi.local", True),
        ("http://laser-pi.local", "laser-pi.local:80", True),
        ("http://laser-pi.local:8080", "laser-pi.local:8080", True),
        ("http://[::1]:8080", "[::1]:8080", True),
        ("http://laser-pi.local:8080", "laser-pi.local", False),
        ("http://attacker.example", "laser-pi.local", False),
        ("https://laser-pi.local", "laser-pi.local", False),
        ("null", "laser-pi.local", False),
        ("garbage", "laser-pi.local", False),
    ],
)
def test_origins(origin: str | None, host: str, ok: bool) -> None:
    assert origin_ok(origin, host) is ok
