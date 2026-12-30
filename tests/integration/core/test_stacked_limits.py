"""`@spot.consume(limiter=...)` と、重ねたリミッター (リクエスト数とトークン数など)。"""

import asyncio
import threading
from unittest.mock import patch

import pytest

import beautyspot as bs
from beautyspot.limiter import Gcra, consume_all, reserve_together


class _FakeClock:
    """time.monotonic / time.sleep の代わり。sleep した分だけ時刻が進む。"""

    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    fake = _FakeClock()
    with patch("time.monotonic", fake.monotonic), patch("time.sleep", fake.sleep):
        yield fake


def _spot(tmp_path, name="limits", **options):
    return bs.Spot(
        name,
        db=bs.SQLiteTaskDB(tmp_path / f"{name}.db"),
        storage_backend=bs.LocalStorage(tmp_path / f"{name}-blobs"),
        **options,
    )


def _max_in_window(times, span=60.0):
    times = sorted(times)
    best = start = 0
    for i, t in enumerate(times):
        while times[start] < t - span + 1e-9:
            start += 1
        best = max(best, i - start + 1)
    return best


# --- limiter= ----------------------------------------------------------------


def test_consume_uses_the_given_limiter_instead_of_the_spots(tmp_path, clock):
    spot = _spot(tmp_path, tokens_per_minute=6000)
    requests = Gcra(60)

    @spot.consume(cost=1, limiter=requests)
    def call(i: int) -> int:
        return i

    spot_tat = spot.limiter.tat
    assert [call(i) for i in range(3)] == [0, 1, 2]

    assert clock.sleeps == [1.0, 1.0]  # 毎分 60 のリミッターで待っている
    assert spot.limiter.tat == spot_tat  # Spot のリミッターは使っていない
    spot.shutdown()


def test_one_limiter_can_be_shared_by_functions_and_spots(tmp_path, clock):
    shared = Gcra(60)
    a, b = _spot(tmp_path, "a"), _spot(tmp_path, "b")

    @a.consume(limiter=shared)
    def from_a() -> str:
        return "a"

    @b.consume(limiter=shared)
    def from_b() -> str:
        return "b"

    from_a(), from_b(), from_a()

    assert clock.sleeps == [1.0, 1.0]  # 3 回とも同じ予算から引かれる
    a.shutdown()
    b.shutdown()


@pytest.mark.parametrize("bad", [60, "requests", object()])
def test_limiter_must_be_a_limiter(tmp_path, bad):
    spot = _spot(tmp_path)
    with pytest.raises(bs.ValidationError, match="limiter"):
        spot.consume(cost=1, limiter=bad)
    spot.shutdown()


# --- 重ねたリミッター ----------------------------------------------------------


def test_stacked_limiters_wait_once_for_the_stricter_one(tmp_path, clock):
    spot = _spot(tmp_path)
    requests, tokens = Gcra(60), Gcra(6000)  # 1 秒に 1 回 / 1 秒に 100 トークン

    @spot.consume(cost=1, limiter=requests)
    @spot.consume(cost=lambda prompt: len(prompt), limiter=tokens)
    def ask(prompt: str) -> int:
        return len(prompt)

    ask("x" * 500)  # すぐ実行。リクエストは 1 秒後、トークンは 5 秒後まで埋まる
    ask("x" * 10)   # トークンのほうが厳しい: 5 秒待つ
    ask("x" * 10)   # リクエストのほうが厳しい: 1 秒待つ

    assert clock.sleeps == [pytest.approx(5.0), pytest.approx(1.0)]
    spot.shutdown()


def test_stacked_limiters_keep_both_limits_under_a_mixed_load(clock):
    """大きな呼び出しの後ろに並んだ小さな呼び出しが、まとめて流れないこと。

    毎分 60 リクエスト / 毎分 100,000 トークン。1000 件を同時に投入する
    (asyncio.gather 相当)。順番に待つ実装では、60 秒間に 904 件が実行された。
    """
    requests, tokens = Gcra(60), Gcra(100_000)
    costs = [20_000] * 100 + [10] * 900

    starts = [
        reserve_together([(requests, 1), (tokens, cost)]) for cost in costs
    ]  # 時計は進めていないので、待ち時間がそのまま実行時刻

    assert _max_in_window(starts) <= 60

    spent = sorted(zip(starts, costs))
    for i, (t, _) in enumerate(spent):  # どの 60 秒間でも、トークンは上限 + 1 件分まで
        window = sum(c for s, c in spent[i:] if s < t + 60 - 1e-9)
        assert window <= 100_000 + 20_000


def test_stacked_consume_is_one_wrapper_around_the_function(tmp_path):
    spot = _spot(tmp_path)
    requests, tokens = Gcra(60), Gcra(6000)

    def raw(prompt: str) -> str:
        return prompt

    stacked = spot.consume(limiter=requests)(spot.consume(limiter=tokens)(raw))

    assert stacked.__wrapped__ is raw
    assert stacked.__name__ == "raw"
    spot.shutdown()


def test_same_limiter_stacked_twice_adds_the_costs(tmp_path, clock):
    spot = _spot(tmp_path)
    budget = Gcra(60)

    @spot.consume(cost=2, limiter=budget)
    @spot.consume(cost=3, limiter=budget)
    def call() -> None:
        return None

    call()
    call()

    assert clock.sleeps == [pytest.approx(5.0)]  # 2 + 3 = 5 秒分 (デッドロックもしない)
    spot.shutdown()


def test_cost_over_a_limit_raises_before_any_budget_is_spent(tmp_path, clock):
    spot = _spot(tmp_path)
    requests, tokens = Gcra(60), Gcra(100)

    @spot.consume(cost=1, limiter=requests)
    @spot.consume(cost=lambda n: n, limiter=tokens)
    def ask(n: int) -> int:
        return n

    before = (requests.tat, tokens.tat)
    with pytest.raises(ValueError, match="exceeds the maximum limit"):
        ask(101)

    assert (requests.tat, tokens.tat) == before
    spot.shutdown()


def test_stacked_limiters_with_mark_only_charge_real_executions(tmp_path, clock):
    spot = _spot(tmp_path)
    requests, tokens = Gcra(60), Gcra(6000)
    calls = []

    @spot.mark
    @spot.consume(cost=1, limiter=requests)
    @spot.consume(cost=100, limiter=tokens)
    def ask(prompt: str) -> str:
        calls.append(prompt)
        return prompt.upper()

    assert ask("a") == "A"
    assert ask("a") == "A"  # キャッシュヒット: 消費しない
    assert ask("a") == "A"
    assert ask("b") == "B"

    assert calls == ["a", "b"]
    assert clock.sleeps == [pytest.approx(1.0)]
    spot.shutdown()


def test_consume_outside_mark_is_not_mistaken_for_a_stacked_consume(tmp_path, clock):
    """mark のラッパーには consume の情報が複製されるが、それを重ね掛けと取り違えないこと。"""
    spot = _spot(tmp_path)
    outer, inner = Gcra(60), Gcra(60)
    calls = []

    @spot.consume(limiter=outer)  # 誤った順序 (ヒット時も消費する) だが、動作は保つ
    @spot.mark
    @spot.consume(limiter=inner)
    def ask(prompt: str) -> str:
        calls.append(prompt)
        return prompt.upper()

    assert ask("a") == "A"
    assert ask("a") == "A"

    assert calls == ["a"]  # mark が飛ばされていない (2 回目はキャッシュから返る)
    assert clock.sleeps == [pytest.approx(1.0)]  # 外側は 2 回とも消費している
    spot.shutdown()


def test_custom_limiter_can_be_stacked_with_gcra(tmp_path, clock):
    class Counting:
        def __init__(self):
            self.costs = []

        def consume(self, cost):
            self.costs.append(cost)

        async def consume_async(self, cost):
            self.costs.append(cost)

    spot = _spot(tmp_path)
    counting, requests, tokens = Counting(), Gcra(60), Gcra(6000)

    @spot.consume(cost=7, limiter=counting)
    @spot.consume(cost=1, limiter=requests)
    @spot.consume(cost=300, limiter=tokens)
    def call() -> None:
        return None

    call()
    call()

    assert counting.costs == [7, 7]
    assert clock.sleeps == [pytest.approx(3.0)]
    spot.shutdown()


def test_stacked_limiters_on_generators_and_async(tmp_path):
    spot = _spot(tmp_path)
    requests, tokens = Gcra(6000), Gcra(600_000)

    @spot.consume(limiter=requests)
    @spot.consume(cost=10, limiter=tokens)
    def stream(n: int):
        yield from range(n)

    @spot.consume(limiter=requests)
    @spot.consume(cost=10, limiter=tokens)
    async def fetch(n: int) -> int:
        return n * 2

    @spot.consume(limiter=requests)
    @spot.consume(cost=10, limiter=tokens)
    async def astream(n: int):
        for i in range(n):
            yield i

    async def collect():
        return await fetch(4), [i async for i in astream(3)]

    before = tokens.tat
    assert list(stream(3)) == [0, 1, 2]
    assert asyncio.run(collect()) == (8, [0, 1, 2])
    assert tokens.tat == pytest.approx(before + 3 * 10 / tokens.rate, abs=0.5)
    spot.shutdown()


def test_reserving_together_from_many_threads_does_not_deadlock():
    a, b = Gcra(6_000_000), Gcra(6_000_000)
    errors = []

    def worker(first, second):
        try:
            for _ in range(300):
                consume_all([(first, 1), (second, 1)])
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [
        threading.Thread(target=worker, args=pair)
        for pair in ((a, b), (b, a), (a, b), (b, a))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)

    assert not any(t.is_alive() for t in threads)
    assert errors == []
