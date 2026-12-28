from __future__ import annotations

import pytest

from voicebridge.commands.dedup import MessageDeduplicator


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_check_and_add_detects_duplicates() -> None:
    dedup = MessageDeduplicator()
    assert dedup.check_and_add("m1") is False
    assert dedup.check_and_add("m1") is True
    assert dedup.check_and_add("m2") is False
    assert dedup.is_duplicate("m1") is True
    assert len(dedup) == 2


def test_ttl_expiry() -> None:
    clock = FakeClock()
    dedup = MessageDeduplicator(ttl_s=60.0, clock=clock)
    assert dedup.check_and_add("m1") is False
    clock.advance(59.0)
    assert dedup.check_and_add("m1") is True
    clock.advance(2.0)  # refreshed on duplicate, still alive
    assert dedup.is_duplicate("m1") is True
    clock.advance(60.0)
    assert dedup.is_duplicate("m1") is False
    assert dedup.check_and_add("m1") is False
    assert len(dedup) == 1


def test_max_size_evicts_oldest() -> None:
    dedup = MessageDeduplicator(max_size=2)
    dedup.add("m1")
    dedup.add("m2")
    dedup.add("m3")
    assert len(dedup) == 2
    assert not dedup.is_duplicate("m1")
    assert dedup.is_duplicate("m2")
    assert dedup.is_duplicate("m3")


def test_discard_and_clear() -> None:
    dedup = MessageDeduplicator()
    dedup.add("m1")
    dedup.add("m2")
    dedup.discard("m1")
    assert not dedup.is_duplicate("m1")
    assert dedup.is_duplicate("m2")
    dedup.clear()
    assert len(dedup) == 0


def test_constructor_validation() -> None:
    with pytest.raises(ValueError):
        MessageDeduplicator(ttl_s=0)
    with pytest.raises(ValueError):
        MessageDeduplicator(max_size=0)
