# src/beautyspot/limiter.py

import time
import asyncio
import threading
from contextlib import ExitStack
from typing import Any, Protocol, Sequence, runtime_checkable


@runtime_checkable
class LimiterProtocol(Protocol):
    def consume(self, cost: int) -> None: ...

    async def consume_async(self, cost: int) -> None: ...


# 浮動小数点の誤差で生じる、意味のない待ち時間 (秒)。これ未満は待たない。
_NEGLIGIBLE_WAIT = 1e-9


class Gcra(LimiterProtocol):
    """
    A smooth rate limiter based on the GCRA (Generic Cell Rate Algorithm).

    Features:
    - Strict pacing by default: no burst after long idle (``burst=1``).
    - Optional burst: up to ``burst`` tokens may be spent at once after idling;
      once they are used up, calls are paced evenly again.
    - No start-up delay for the very first request.
    - Fails fast if a task cost exceeds the TPM limit.
    - Thread-safe and Async-compatible.
    - Uses monotonic clock.

    Args:
        tokens_per_minute: Long-run budget, in the same unit as ``cost``.
        burst: How much of the budget may be spent without waiting after the
            limiter has been idle, in the same unit as ``cost``. The default,
            1, runs only the first call immediately and paces the rest. The
            allowance refills at the normal rate, so the long-run rate never
            exceeds ``tokens_per_minute``; within the first minute after a
            burst, up to ``tokens_per_minute + burst`` can be spent. A call is
            admitted as long as the allowance is not used up, so calls with
            ``cost > 1`` may overshoot it by at most one call's cost.
    """

    def __init__(self, tokens_per_minute: int, burst: float = 1):
        if tokens_per_minute <= 0:
            raise ValueError("tokens_per_minute must be positive")
        if (
            isinstance(burst, bool)
            or not isinstance(burst, (int, float))
            or not 1 <= burst <= tokens_per_minute
        ):
            raise ValueError(
                "burst must be a number between 1 and tokens_per_minute "
                f"({tokens_per_minute}), got {burst!r}"
            )

        # Rate: tokens per second
        self.rate = float(tokens_per_minute) / 60.0

        # Maximum allowed cost per task.
        # A single task consuming more than the TPM limit is physically impossible
        # to process within the rate window, so it should be forbidden.
        self.max_cost = int(tokens_per_minute)

        # Burst tolerance (seconds): how far the reservations may run ahead of
        # the clock before a call has to wait. 0 with burst=1 (strict pacing).
        self.burst = burst
        self._tolerance = (burst - 1) / self.rate

        # Theoretical Arrival Time (TAT)
        self.tat = time.monotonic()
        self.lock = threading.Lock()

    def _check_cost(self, cost: float) -> None:
        # Guard: Prevent requests that exceed the rate limit capacity entirely
        if cost > self.max_cost:
            raise ValueError(
                f"Requested cost ({cost}) exceeds the maximum limit of {self.max_cost} tokens per minute. "
                "This task cannot be processed within the defined rate limit."
            )

    def _consume_reservation(self, cost: int) -> float:
        """
        Calculates wait time and updates TAT.
        Returns seconds to wait.
        """
        return reserve_together([(self, cost)])

    def consume(self, cost: int):
        """
        Acquire tokens from the bucket, blocking if necessary.

        If the bucket does not have enough tokens, this method sleeps (blocks the thread)
        until the tokens become available based on the refill rate.

        Args:
            cost (int): Number of tokens to consume.

        Raises:
            ValueError: If `cost` exceeds the bucket's total capacity (`tokens_per_minute`).
                        (i.e., the request is too expensive to ever be processed)
        """
        wait_time = self._consume_reservation(cost)
        if wait_time > 0:
            time.sleep(wait_time)

    async def consume_async(self, cost: int):
        """
        Acquire tokens asynchronously.

        If the bucket does not have enough tokens, this method awaits (non-blocking sleep)
        until the tokens become available.

        Args:
            cost (int): Number of tokens to consume.

        Raises:
            ValueError: If `cost` exceeds the bucket's total capacity.
        """
        wait_time = self._consume_reservation(cost)
        if wait_time > 0:
            await asyncio.sleep(wait_time)


def reserve_together(charges: Sequence[tuple[Gcra, float]]) -> float:
    """Reserve in several limiters **at the same instant**; return seconds to wait.

    The call may start once *every* limiter admits it, so the start time is the
    latest of their individual start times. Every limiter is then advanced from
    that common start time, i.e. each one records when the call really runs.

    Reserving one limiter after the other (wait for the first, then ask the
    second) does not keep the limits: a call delayed by the second limiter runs
    later than the slot the first one gave it, so calls queued behind an
    expensive call are released together. With 60 requests/min and 100,000
    tokens/min, 100 large calls followed by 900 small ones run 904 requests
    within 60 seconds that way; reserving together keeps it at 60.

    With a single limiter this is the ordinary GCRA step.
    """
    merged: dict[int, tuple[Gcra, float]] = {}
    for limiter, cost in charges:
        if cost <= 0:
            continue
        previous = merged.get(id(limiter))
        merged[id(limiter)] = (limiter, cost + (previous[1] if previous else 0))
    if not merged:
        return 0.0

    # ロックは常に同じ順序で取る (2 つの呼び出しが逆順に取ってデッドロックしないように)。
    ordered = [merged[key] for key in sorted(merged)]
    for limiter, cost in ordered:
        limiter._check_cost(cost)

    with ExitStack() as locks:
        for limiter, _ in ordered:
            locks.enter_context(limiter.lock)

        now = time.monotonic()
        start = now
        for limiter, _ in ordered:
            if now > limiter.tat:
                limiter.tat = now
            start = max(start, limiter.tat - limiter._tolerance)
        for limiter, cost in ordered:
            limiter.tat = max(limiter.tat, start) + cost / limiter.rate

    wait_time = start - now
    return 0.0 if wait_time < _NEGLIGIBLE_WAIT else wait_time


def _reserves_like_gcra(limiter: Any) -> bool:
    """``Gcra`` そのもの (待ち方を上書きしていない) かどうか。"""
    cls = type(limiter)
    return (
        isinstance(limiter, Gcra)
        and cls.consume is Gcra.consume
        and cls.consume_async is Gcra.consume_async
        and cls._consume_reservation is Gcra._consume_reservation
    )


def _split(
    charges: Sequence[tuple[Any, float]],
) -> tuple[list[tuple[Gcra, float]], list[tuple[Any, float]]]:
    together: list[tuple[Gcra, float]] = []
    others: list[tuple[Any, float]] = []
    for limiter, cost in charges:
        (together if _reserves_like_gcra(limiter) else others).append((limiter, cost))
    # 予約を進める前に、実行できないコストを弾く (他のリミッターの予算を無駄にしない)
    for limiter, cost in together:
        limiter._check_cost(cost)
    return together, others


def consume_all(charges: Sequence[tuple[Any, float]]) -> None:
    """Consume from every limiter, then return when the call may start.

    ``Gcra`` limiters are reserved together (:func:`reserve_together`). Limiters
    with their own ``consume`` cannot take part in that, so they are consumed
    first, one after the other.
    """
    if len(charges) == 1:
        limiter, cost = charges[0]
        limiter.consume(cost)
        return
    together, others = _split(charges)
    for limiter, cost in others:
        limiter.consume(cost)
    wait_time = reserve_together(together)
    if wait_time > 0:
        time.sleep(wait_time)


async def consume_all_async(charges: Sequence[tuple[Any, float]]) -> None:
    """Asynchronous version of :func:`consume_all`."""
    if len(charges) == 1:
        limiter, cost = charges[0]
        await limiter.consume_async(cost)
        return
    together, others = _split(charges)
    for limiter, cost in others:
        await limiter.consume_async(cost)
    wait_time = reserve_together(together)
    if wait_time > 0:
        await asyncio.sleep(wait_time)
