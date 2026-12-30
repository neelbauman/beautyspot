# tests/unit/test_limiter.py

import pytest
import time
import threading
from unittest.mock import patch
from beautyspot.limiter import Gcra


def test_init_validation():
    """不正なTPM値の検出"""
    with pytest.raises(ValueError):
        Gcra(0)
    with pytest.raises(ValueError):
        Gcra(-100)


def test_max_cost_validation():
    """TPMを超えるコストのリクエストは即死させる"""
    # TPM=60 -> 最大コストも60
    bucket = Gcra(60)
    with pytest.raises(ValueError):
        bucket._consume_reservation(61)


def test_gcra_actual_waiting():
    """
    【修正版】計算だけでなく、実際に指定時間待機(sleep)しているか検証する。
    TPM=60 -> 1 request / 1.0 sec (Rate=1.0)
    """
    # time.sleep もモック化して、引数を検証する
    with patch("time.monotonic") as mock_time, patch("time.sleep") as mock_sleep:
        # T=0 でスタート
        mock_time.return_value = 0.0

        # Patch内でインスタンス化 (self.tat = 0.0 になる)
        bucket = Gcra(60)

        # 1. コスト3 (3秒分) のリクエスト
        # 待機なしで通るが、TAT（理論到達時刻）は 0.0 -> 3.0 に進む
        bucket.consume(3)

        # 検証: 1回目は待機していないはず
        mock_sleep.assert_not_called()
        assert bucket.tat == 3.0

        # 2. 直後 (T=0.0のまま) に次のリクエスト
        # 「3秒分の借金」がある状態なので、きっちり 3.0秒 待たされるはず
        bucket.consume(1)

        # 検証: "3秒" 待ったか？
        mock_sleep.assert_called_with(3.0)

        # 待機分とコスト分が加算され、TAT は 4.0 になっているはず
        assert bucket.tat == 4.0


def test_gcra_idle_reset_mocked():
    """
    アイドル後の挙動確認
    長時間放置しても、TATが現在時刻にリセットされ、バーストしないことを確認。
    """
    with patch("time.monotonic") as mock_time, patch("time.sleep") as mock_sleep:
        # T=0
        mock_time.return_value = 0.0
        bucket = Gcra(60)  # 1 req / sec

        bucket.consume(1)  # TAT -> 1.0

        # 1時間経過させる (T=3600.0)
        # 通常のトークンバケットなら「トークン満タン」でバーストするが、
        # GCRA では「ペースを守る」ためリセットされるべき。
        mock_time.return_value = 3600.0

        # アイドル明けの1発目
        bucket.consume(1)
        mock_sleep.assert_not_called()
        # TATは 1.0 + increment ではなく、Now(3600.0) + increment にリセットされる
        assert bucket.tat == 3601.0

        # アイドル明けの2発目 (連打)
        # 1秒の間隔を空けるために待機が発生する
        bucket.consume(1)
        mock_sleep.assert_called_with(1.0)
        assert bucket.tat == 3602.0


def test_thread_safety():
    """マルチスレッドで同時に叩いても整合性が壊れないか"""
    bucket = Gcra(60000)

    def worker():
        for _ in range(100):
            bucket.consume(1)

    threads = [threading.Thread(target=worker) for _ in range(10)]

    start_time = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    end_time = time.time()

    duration = end_time - start_time
    assert duration > 0


def test_cost_proportionality():
    """
    トークン数（コスト）に応じて、待機時間が正しく比例計算されているか検証する。
    TPM=60 -> 1 token = 1.0 sec
    """
    with patch("time.monotonic") as mock_time, patch("time.sleep") as mock_sleep:
        mock_time.return_value = 0.0
        bucket = Gcra(60)

        # --- Case A: Heavy Task (Cost=10) ---
        # 実行: 即時実行されるが、TATは +10.0秒 進むはず
        bucket.consume(10)
        mock_sleep.assert_not_called()
        assert bucket.tat == 10.0

        # --- Case B: Light Task (Cost=2) ---
        # 直後に実行: 前回のコスト分 (10秒) 待たされるはず
        bucket.consume(2)
        mock_sleep.assert_called_with(10.0)  # <--- ここで計算の正確性を確認

        # TATは 待機分(10.0) + 今回のコスト(2.0) = 12.0 になっているはず
        # ※ 実装上は bucket.tat (10.0) += 2.0 なので 12.0
        assert bucket.tat == 12.0

        # --- Case C: Medium Task (Cost=5) ---
        # 直後に実行: 前回のコスト分 (2秒) ではなく、
        # "現在のTAT(12.0) - 現在時刻(0.0)" = 12.0秒 待たされる
        bucket.consume(5)
        mock_sleep.assert_called_with(12.0)
        assert bucket.tat == 17.0


def test_fractional_cost():
    """
    小数点以下のコストやレート計算の精度確認
    TPM=600 -> 10 req/sec -> 1 token = 0.1 sec
    """
    with patch("time.monotonic") as mock_time, patch("time.sleep") as mock_sleep:
        mock_time.return_value = 0.0
        bucket = Gcra(600)

        # Cost=5 -> 0.5秒分の負債
        bucket.consume(5)
        assert bucket.tat == 0.5

        # 次のリクエスト -> 0.5秒待機
        bucket.consume(1)
        mock_sleep.assert_called_with(0.5)


# --- burst -------------------------------------------------------------------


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


def test_default_burst_is_strict_pacing(clock):
    """burst を指定しなければ、これまでと同じ (最初の 1 回だけがすぐに実行される)。"""
    explicit, default = Gcra(60, burst=1), Gcra(60)
    for limiter in (explicit, default):
        clock.now, clock.sleeps = 0.0, []
        limiter.tat = 0.0
        for _ in range(4):
            limiter.consume(1)
        assert clock.sleeps == [1.0, 1.0, 1.0]


def test_burst_runs_that_many_calls_at_once_then_paces(clock):
    limiter = Gcra(60, burst=10)  # 毎分 60 = 1 秒に 1 回

    for _ in range(10):
        limiter.consume(1)
    assert clock.sleeps == []  # 10 回は待たない

    for _ in range(3):
        limiter.consume(1)
    assert clock.sleeps == [1.0, 1.0, 1.0]  # 使い切った後は均等な間隔


def test_burst_never_exceeds_the_long_run_rate(clock):
    """どの時点でも、消費量が「経過時間 × 速度 + burst」を超えないこと。"""
    limiter = Gcra(600, burst=50)  # 1 秒に 10
    spent = 0
    for _ in range(500):
        limiter.consume(1)
        spent += 1
        assert spent <= clock.now * 10 + 50 + 1e-6

    # まとめて使えたのは最初の 50 だけで、残りは速度どおり
    assert clock.now == pytest.approx((500 - 50) / 10)


def test_burst_refills_while_idle_and_is_capped(clock):
    limiter = Gcra(60, burst=5)
    for _ in range(5):
        limiter.consume(1)
    assert clock.sleeps == []

    clock.now += 2.0  # 2 回分だけ回復する
    for _ in range(3):
        limiter.consume(1)
    assert clock.sleeps == [1.0]  # 2 回はすぐ、3 回目は 1 秒待つ

    clock.sleeps.clear()
    clock.now += 3600.0  # 長く休んでも、貯まるのは burst まで
    for _ in range(6):
        limiter.consume(1)
    assert clock.sleeps == [1.0]


def test_burst_is_in_cost_units(clock):
    limiter = Gcra(6000, burst=2000)  # 1 秒に 100

    for _ in range(4):
        limiter.consume(500)  # 合計 2000 までは待たない
    assert clock.sleeps == []

    limiter.consume(500)
    assert clock.sleeps == [pytest.approx(0.01)]  # 許容量を 1 でも下回れば実行される
    limiter.consume(500)
    assert clock.sleeps[-1] == pytest.approx(5.0)  # 以降は 500 / 100 = 5 秒ごと


@pytest.mark.asyncio
async def test_burst_applies_to_async_consume():
    limiter = Gcra(60, burst=3)
    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    with patch("time.monotonic", return_value=0.0), patch("asyncio.sleep", fake_sleep):
        limiter.tat = 0.0
        for _ in range(4):
            await limiter.consume_async(1)

    assert waits == [1.0]


@pytest.mark.parametrize("bad", [0, 0.5, -1, True, "5", float("nan"), 61])
def test_burst_validation(bad):
    with pytest.raises(ValueError, match="burst"):
        Gcra(60, burst=bad)


def test_spot_burst_option(tmp_path):
    import beautyspot as bs

    db = bs.SQLiteTaskDB(tmp_path / "b.db")
    stg = bs.LocalStorage(tmp_path / "blobs")

    spot = bs.Spot("burst", db=db, storage_backend=stg, tokens_per_minute=60, burst=10)
    assert isinstance(spot.limiter, Gcra)
    assert spot.limiter.burst == 10
    spot.shutdown()

    plain = bs.Spot("plain", db=db, storage_backend=stg)
    assert plain.limiter.burst == 1  # 既定はこれまでと同じ
    plain.shutdown()

    with pytest.raises(ValueError, match="burst"):
        bs.Spot("bad", db=db, storage_backend=stg, tokens_per_minute=60, burst=100)

    # 自前のリミッターを渡した場合、burst は効かないので、黙って無視しない
    with pytest.raises(bs.IncompatibleProviderError, match="burst"):
        bs.Spot("both", db=db, storage_backend=stg, limiter=Gcra(60), burst=10)

    db.shutdown()


def test_burst_lets_parallel_calls_through(tmp_path):
    """実際の時計で: 毎分 60 の上限でも、burst=10 なら 10 件がすぐに実行されること。"""
    import time as real_time

    import beautyspot as bs

    db = bs.SQLiteTaskDB(tmp_path / "p.db")
    spot = bs.Spot(
        "parallel",
        db=db,
        storage_backend=bs.LocalStorage(tmp_path / "blobs"),
        tokens_per_minute=60,
        burst=10,
    )

    @spot.consume(cost=1)
    def call(i: int) -> int:
        return i

    started = real_time.monotonic()
    assert [call(i) for i in range(10)] == list(range(10))
    assert real_time.monotonic() - started < 0.5  # burst なしなら 9 秒かかる

    spot.shutdown()
    db.shutdown()
