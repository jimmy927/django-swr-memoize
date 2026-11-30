from __future__ import annotations

import threading
from typing import Any

import pytest
from conftest import Clock, join_refreshes

from swr_memoize import REFRESH_THREAD_NAME, Memoizer, delete_memoized, memoize


class Counter:
    """A function body that returns how often it has run."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return self.calls


def test_a_value_is_computed_once_and_then_served() -> None:
    body = Counter()

    @memoize(timeout=100)
    def f() -> int:
        return body()

    assert (f(), f(), f()) == (1, 1, 1)
    assert body.calls == 1


def test_arguments_key_the_cache_however_they_are_passed() -> None:
    body = Counter()

    @memoize(timeout=100)
    def f(a: int, b: int = 2) -> tuple[int, int, int]:
        return a, b, body()

    assert f(1) == f(1, 2) == f(a=1, b=2) == (1, 2, 1)
    assert f(2) == (2, 2, 2)


def lock_attempts(memoizer: Memoizer, n: int) -> threading.Event:
    """An Event set once ``n`` refresh threads have tried to take a lock."""
    reached = threading.Event()
    original = memoizer.add
    count = 0
    guard = threading.Lock()

    def counting_add(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        nonlocal count
        won = original(*args, **kwargs)
        with guard:
            count += 1
            if count >= n:
                reached.set()
        return won

    memoizer.add = counting_add  # type: ignore[method-assign]
    return reached


def test_a_stale_value_is_served_at_once_and_refreshed_in_the_background(
    clock: Clock,
) -> None:
    body = Counter()

    @memoize(timeout=100)
    def f() -> int:
        return body()

    assert f() == 1
    clock.advance(60)  # past fresh_for (50), inside max_age (100)

    assert f() == 1
    join_refreshes()
    assert f() == 2


def test_a_value_older_than_max_age_is_never_served(clock: Clock) -> None:
    body = Counter()

    @memoize(timeout=100)
    def f() -> int:
        return body()

    assert f() == 1
    clock.advance(101)

    assert f() == 2


def test_only_one_refresh_runs_however_many_callers_find_the_value_stale(
    clock: Clock,
) -> None:
    memoizer = Memoizer()
    started = threading.Event()
    release = threading.Event()
    body = Counter()

    @memoizer.memoize(timeout=100)
    def f() -> int:
        n = body()
        if n > 1:
            started.set()
            release.wait(timeout=5)
        return n

    f()
    clock.advance(60)
    attempts = lock_attempts(memoizer, 10)
    for _ in range(10):
        assert f() == 1
    started.wait(timeout=5)
    attempts.wait(timeout=5)  # every thread has tried the lock; the winner holds it
    release.set()
    join_refreshes()

    assert body.calls == 2
    assert f() == 2


def test_a_failed_refresh_keeps_the_stale_value_and_the_next_caller_retries(
    clock: Clock,
) -> None:
    outcomes = iter([1, RuntimeError("backend down"), 3])

    @memoize(timeout=100)
    def f() -> int:
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    f()
    clock.advance(60)
    assert f() == 1
    join_refreshes()

    assert f() == 1  # still stale; this call retries the refresh
    join_refreshes()
    assert f() == 3


def test_fresh_for_equal_to_max_age_behaves_like_django_memoize(clock: Clock) -> None:
    body = Counter()

    @memoize(timeout=100, fresh_for=100)
    def f() -> int:
        return body()

    f()
    clock.advance(99)
    assert f() == 1
    join_refreshes()
    assert body.calls == 1


def test_fresh_for_defaults_to_half_of_timeout() -> None:
    @memoize(timeout=3600)
    def f() -> None:
        return None

    assert (f.fresh_for, f.cache_timeout) == (1800, 3600)  # type: ignore[attr-defined]


def test_timeout_and_max_age_are_one_setting() -> None:
    with pytest.raises(TypeError):
        memoize(timeout=10, max_age=10)


def test_fresh_for_cannot_exceed_max_age() -> None:
    with pytest.raises(ValueError):
        memoize(max_age=10, fresh_for=11)


def test_delete_memoized_forgets_every_value_of_the_function() -> None:
    body = Counter()

    @memoize(timeout=100)
    def f(a: int) -> int:
        return body()

    f(1), f(2)
    delete_memoized(f)

    assert (f(1), f(2)) == (3, 4)


def test_delete_memoized_with_arguments_forgets_only_that_value() -> None:
    body = Counter()

    @memoize(timeout=100)
    def f(a: int) -> int:
        return body()

    f(1), f(2)
    delete_memoized(f, 1)

    assert (f(1), f(2)) == (3, 2)


def test_methods_are_cached_per_instance() -> None:
    body = Counter()

    class Thing:
        def __init__(self, pk: int) -> None:
            self.pk = pk

        def __repr__(self) -> str:
            return f"Thing({self.pk})"

        @memoize(timeout=100)
        def value(self) -> int:
            return body()

    one, two = Thing(1), Thing(2)
    assert (one.value(), two.value(), one.value()) == (1, 2, 1)


def test_unless_bypasses_the_cache() -> None:
    body = Counter()

    @memoize(timeout=100, unless=lambda: True)
    def f() -> int:
        return body()

    assert (f(), f()) == (1, 2)


def test_the_original_function_stays_reachable() -> None:
    body = Counter()

    @memoize(timeout=100)
    def f() -> int:
        return body()

    f()
    assert f.uncached() == 2  # type: ignore[attr-defined]


def test_a_background_refresh_outlives_the_first_max_age(clock: Clock) -> None:
    """The version key must not lapse with the first value: django-memoize's
    did, which made every value of the function unreachable once an hour."""
    body = Counter()

    @memoize(timeout=100)
    def f() -> int:
        return body()

    f()
    clock.advance(60)
    f()  # stale: refreshed in the background at t=60
    join_refreshes()
    clock.advance(50)  # t=110: past the first value's max_age

    assert f() == 2


def test_on_miss_answers_at_once_and_computes_in_the_background() -> None:
    body = Counter()

    @memoize(timeout=100, on_miss=None)
    def f() -> int:
        return body()

    assert f() is None
    join_refreshes()
    assert f() == 1
    assert body.calls == 1


def test_on_miss_computes_once_however_many_callers_miss() -> None:
    started = threading.Event()
    release = threading.Event()
    body = Counter()

    @memoize(timeout=100, on_miss=None)
    def f() -> int:
        started.set()
        release.wait(timeout=5)
        return body()

    for _ in range(10):
        assert f() is None
    started.wait(timeout=5)
    release.set()
    join_refreshes()

    assert body.calls == 1
    assert f() == 1


def test_on_miss_applies_past_max_age_too(clock: Clock) -> None:
    body = Counter()

    @memoize(timeout=100, on_miss=None)
    def f() -> int:
        return body()

    f()
    join_refreshes()
    clock.advance(101)

    assert f() is None
    join_refreshes()
    assert f() == 2


def test_wait_on_miss_waits_and_fills_the_same_cache() -> None:
    body = Counter()

    @memoize(timeout=100, on_miss=None)
    def f(a: int) -> int:
        return body()

    assert f.wait_on_miss(7) == 1  # type: ignore[attr-defined]
    assert f(7) == 1
    assert body.calls == 1


class WriteSpy:
    """Records which thread makes each cache write on a Memoizer."""

    def __init__(self, memoizer: Memoizer) -> None:
        self.writes: list[tuple[str, str]] = []
        for name in ("add", "set", "delete", "set_many"):
            self._wrap(memoizer, name)

    def _wrap(self, memoizer: Memoizer, name: str) -> None:
        original = getattr(memoizer, name)

        def spy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            self.writes.append((name, threading.current_thread().name))
            return original(*args, **kwargs)

        setattr(memoizer, name, spy)

    def names(self, since: int = 0) -> list[tuple[str, str]]:
        return self.writes[since:]


def test_the_callers_thread_makes_no_cache_write_on_a_stale_hit(clock: Clock) -> None:
    memoizer = Memoizer()
    body = Counter()

    @memoizer.memoize(timeout=100)
    def f() -> int:
        return body()

    f()
    clock.advance(60)
    spy = WriteSpy(memoizer)

    assert f() == 1
    join_refreshes()

    assert spy.writes  # the refresh did write: lock, value, lock removal
    assert {thread for _, thread in spy.writes} == {REFRESH_THREAD_NAME}
    assert f() == 2


def test_the_callers_thread_makes_no_cache_write_on_an_on_miss_miss() -> None:
    memoizer = Memoizer()
    body = Counter()

    @memoizer.memoize(timeout=100, on_miss=None)
    def f() -> int:
        return body()

    # warm the version keys, which the caller's thread legitimately writes
    memoizer._memoize_version(f.uncached)  # type: ignore[attr-defined]
    spy = WriteSpy(memoizer)

    assert f() is None
    join_refreshes()

    assert spy.writes
    assert {thread for _, thread in spy.writes} == {REFRESH_THREAD_NAME}
    assert f() == 1


def test_two_concurrent_stale_reads_compute_once(clock: Clock) -> None:
    memoizer = Memoizer()
    started = threading.Event()
    release = threading.Event()
    body = Counter()

    @memoizer.memoize(timeout=100)
    def f() -> int:
        n = body()
        if n > 1:
            started.set()
            release.wait(timeout=5)
        return n

    f()
    clock.advance(60)
    attempts = lock_attempts(memoizer, 2)
    results: list[int] = []
    readers = [threading.Thread(target=lambda: results.append(f())) for _ in range(2)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(timeout=5)
    started.wait(timeout=5)
    attempts.wait(timeout=5)  # both refresh threads have tried the lock
    release.set()
    join_refreshes()

    assert results == [1, 1]
    assert body.calls == 2


def test_a_thread_that_loses_the_lock_leaves_the_winners_lock_in_place(
    clock: Clock,
) -> None:
    memoizer = Memoizer()
    body = Counter()

    @memoizer.memoize(timeout=100)
    def f() -> int:
        return body()

    f()
    cache_key = f.make_cache_key(f.uncached)  # type: ignore[attr-defined]
    lock_key = memoizer._refresh_lock_key(cache_key)
    assert memoizer.add(lock_key, True, timeout=300)  # another process won
    clock.advance(60)

    assert f() == 1
    join_refreshes()

    assert memoizer.cache.get(lock_key) is True
    assert body.calls == 1
