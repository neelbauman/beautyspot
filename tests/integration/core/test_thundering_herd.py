import asyncio
import threading
import time
import pytest
import beautyspot as bs
from beautyspot.core import Spot


@pytest.mark.asyncio
async def test_thundering_herd_sync():
    spot = bs.Spot("test_herd_sync", save_sync=True)
    execution_count = [0]
    lock = threading.Lock()

    @spot.mark
    def heavy_task(x):
        with lock:
            execution_count[0] += 1
        time.sleep(0.5)
        return x * 2

    spot.maintenance.clear()
    loop = asyncio.get_running_loop()
    results = await asyncio.gather(
        *(loop.run_in_executor(None, heavy_task, 10) for _ in range(5))
    )

    assert execution_count[0] == 1
    assert results == [20] * 5


@pytest.mark.asyncio
async def test_thundering_herd_async():
    spot = bs.Spot("test_herd_async", save_sync=True)
    execution_count = [0]
    lock = threading.Lock()

    @spot.mark
    async def heavy_task_async(x):
        with lock:
            execution_count[0] += 1
        await asyncio.sleep(0.5)
        return x * 2

    spot.maintenance.clear()
    results = await asyncio.gather(*(heavy_task_async(10) for _ in range(5)))

    assert execution_count[0] == 1
    assert results == [20] * 5


@pytest.mark.asyncio
async def test_thundering_herd_cross_sync_async():
    """
    同じ（名前を持つ）関数が同期と非同期のコンテキストから同時に呼ばれても、
    サンダリングハーフ対策が有効であることを検証する。
    """
    spot = bs.Spot("test_herd_cross", save_sync=True)
    execution_count = [0]
    lock = threading.Lock()

    # 同じ identifier を持たせるために同じ名前を使用
    # (別関数だが keygen で同じ key を生成するように強制する)
    @spot.mark(version="v1")
    def heavy_task(x):
        with lock:
            execution_count[0] += 1
        time.sleep(0.5)
        return x * 2

    @spot.mark(version="v1")
    async def heavy_task_async(x):
        with lock:
            execution_count[0] += 1
        await asyncio.sleep(0.5)
        return x * 2

    # [FIX] identifier を手動でモックし、同じキーを生成させる。
    # 通常のユーザーコードでは推奨されませんが、テストのために
    # _get_func_identifier をパッチします。
    original_get_id = Spot._get_func_identifier
    Spot._get_func_identifier = lambda self, func: "shared_task"  # type: ignore

    try:
        spot.maintenance.clear()
        loop = asyncio.get_running_loop()

        # 同期と非同期を同時に走らせる
        results = await asyncio.gather(
            loop.run_in_executor(None, heavy_task, 10), heavy_task_async(10)
        )

        assert execution_count[0] == 1
        assert results == [20, 20]
    finally:
        # パッチを戻す
        Spot._get_func_identifier = original_get_id


# --- 待っていた呼び出しは、それぞれ別のコピーを受け取る -----------------------


def _herd_spot(tmp_path, name, **options):
    db = bs.SQLiteTaskDB(tmp_path / f"{name}.db")
    spot = bs.Spot(
        name,
        db=db,
        storage_backend=bs.LocalStorage(tmp_path / f"{name}-blobs"),
        **options,
    )
    return spot, db


def _call_concurrently(fn, n):
    """n 本のスレッドから同時に呼び出し、結果を返す。"""
    start = threading.Barrier(n)
    results: list = [None] * n

    def worker(i):
        start.wait()
        results[i] = fn()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert not any(t.is_alive() for t in threads)
    return results


def test_concurrent_callers_get_independent_copies(tmp_path):
    """1 人が結果を書き換えても、同時に呼び出した他の人の結果は変わらないこと。"""
    spot, db = _herd_spot(tmp_path, "copies")
    calls = []

    @spot.mark
    def fetch(x: int) -> dict:
        calls.append(x)
        time.sleep(0.3)  # 他の呼び出しが待機に入るまで実行を続ける
        return {"items": [1, 2, 3], "meta": {"x": x}}

    results = _call_concurrently(lambda: fetch(1), 5)

    assert calls == [1]
    assert results == [{"items": [1, 2, 3], "meta": {"x": 1}}] * 5
    assert len({id(r) for r in results}) == 5
    assert len({id(r["items"]) for r in results}) == 5

    results[0]["items"].append(99)
    results[1]["meta"]["x"] = "changed"
    assert results[2] == {"items": [1, 2, 3], "meta": {"x": 1}}
    assert fetch(1) == {"items": [1, 2, 3], "meta": {"x": 1}}  # 保存された値も無傷

    spot.shutdown()
    db.shutdown()


def test_concurrent_callers_get_independent_typed_copies(tmp_path):
    from pydantic import BaseModel

    class Answer(BaseModel):
        tags: list[str]

    spot, db = _herd_spot(tmp_path, "typed_copies")

    @spot.mark
    def ask(q: str) -> Answer:
        time.sleep(0.3)
        return Answer(tags=[q])

    # ローカルのクラスなので、アノテーションを実体に差し替える
    ask.__wrapped__.__annotations__["return"] = Answer
    results = _call_concurrently(lambda: ask("a"), 4)

    assert all(isinstance(r, Answer) and r.tags == ["a"] for r in results)
    assert len({id(r) for r in results}) == 4
    results[0].tags.append("mutated")
    assert results[1].tags == ["a"]

    spot.shutdown()
    db.shutdown()


@pytest.mark.asyncio
async def test_concurrent_async_callers_get_independent_copies(tmp_path):
    spot, db = _herd_spot(tmp_path, "async_copies")
    calls = []

    @spot.mark
    async def fetch(x: int) -> list:
        calls.append(x)
        await asyncio.sleep(0.3)
        return [{"x": x}]

    results = await asyncio.gather(*(fetch(1) for _ in range(5)))

    assert calls == [1]
    assert results == [[{"x": 1}]] * 5
    assert len({id(r) for r in results}) == 5
    results[0][0]["x"] = "changed"
    assert results[1] == [{"x": 1}]

    spot.shutdown()
    db.shutdown()


def test_unsavable_result_is_still_shared_with_waiters(tmp_path):
    """保存できない値は読み戻せないので、これまでどおり同じオブジェクトを渡すこと。"""
    spot, db = _herd_spot(tmp_path, "unsavable", save_sync=False)
    calls = []
    marker = threading.Lock()

    @spot.mark
    def make(x: int):
        calls.append(x)
        time.sleep(0.3)
        return {"lock": marker}

    results = _call_concurrently(lambda: make(1), 3)

    assert calls == [1]
    assert all(r["lock"] is marker for r in results)

    spot.shutdown()
    db.shutdown()


# --- 待機の上限 (herd_timeout) ----------------------------------------------


def test_waiter_gives_up_after_herd_timeout_but_the_call_still_completes(tmp_path):
    """上限を超えたら待っていた側だけが TimeoutError になり、実行は続くこと。"""
    spot, db = _herd_spot(tmp_path, "limit", herd_timeout=0.2)
    calls = []
    running = threading.Event()

    @spot.mark
    def slow(x: int) -> int:
        calls.append(x)
        running.set()
        time.sleep(1.0)
        return x * 2

    outcome: dict = {}
    first = threading.Thread(target=lambda: outcome.update(first=slow(1)))
    first.start()
    assert running.wait(5)

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="slow.*still running"):
        slow(1)
    assert time.monotonic() - started < 0.9  # 実行の終了 (1 秒) を待っていない

    first.join(10)
    assert outcome == {"first": 2}
    assert slow(1) == 2  # 実行した側の結果は保存されている
    assert calls == [1]

    spot.shutdown()
    db.shutdown()


@pytest.mark.asyncio
async def test_async_waiter_gives_up_after_herd_timeout(tmp_path):
    spot, db = _herd_spot(tmp_path, "async_limit", herd_timeout=0.2)
    calls = []

    @spot.mark
    async def slow(x: int) -> int:
        calls.append(x)
        await asyncio.sleep(1.0)
        return x * 2

    first = asyncio.create_task(slow(1))
    await asyncio.sleep(0.05)

    with pytest.raises(TimeoutError, match="slow.*still running"):
        await slow(1)

    assert await first == 2
    assert await slow(1) == 2
    assert calls == [1]

    spot.shutdown()
    db.shutdown()


@pytest.mark.asyncio
async def test_timeout_error_from_the_function_reaches_async_waiters_once(tmp_path):
    """関数が送出した TimeoutError を、待機の時間切れと取り違えて再実行しないこと。"""
    spot, db = _herd_spot(tmp_path, "api_timeout")
    calls = []

    @spot.mark
    async def call_api(x: int) -> int:
        calls.append(x)
        await asyncio.sleep(0.2)
        raise TimeoutError("the API timed out")

    results = await asyncio.gather(
        *(call_api(1) for _ in range(4)), return_exceptions=True
    )

    assert calls == [1]
    assert all(
        isinstance(r, TimeoutError) and str(r) == "the API timed out" for r in results
    )

    spot.shutdown()
    db.shutdown()


@pytest.mark.parametrize("bad", [0, -1, True, "5", float("nan")])
def test_herd_timeout_must_be_a_positive_number(tmp_path, bad):
    with pytest.raises(ValueError, match="herd_timeout"):
        bs.Spot(
            "bad_limit",
            db=bs.SQLiteTaskDB(tmp_path / "bad.db"),
            storage_backend=bs.LocalStorage(tmp_path / "bad-blobs"),
            herd_timeout=bad,
        )
