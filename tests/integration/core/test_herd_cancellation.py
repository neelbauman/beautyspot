# tests/integration/core/test_herd_cancellation.py
"""Thundering Herd: 実行者の中断 (キャンセル等) が待機者へ伝染しないこと。

通常の例外は待機者と共有するが、CancelledError / KeyboardInterrupt のような
「実行者が中断された」ことを表す BaseException は関数の結果ではない。
これを共有すると、Web アプリでクライアント 1 件が切断しただけで、同じキーを
待っている無関係なリクエストがすべて CancelledError で失敗する。
"""

import asyncio
import threading
import time

import pytest

import beautyspot as bs


def _make_spot(tmp_path, name):
    return bs.Spot(
        name=name,
        db=bs.SQLiteTaskDB(tmp_path / f"{name}.db"),
        storage_backend=bs.LocalStorage(tmp_path / f"{name}_blobs"),
    )


@pytest.mark.asyncio
async def test_cancelling_executor_does_not_cancel_waiters(tmp_path):
    spot = _make_spot(tmp_path, "herd_cancel")
    calls = 0

    @spot.mark
    async def slow(x):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.3)
        return x * 2

    executor_task = asyncio.create_task(slow(21))
    await asyncio.sleep(0.05)
    waiter_task = asyncio.create_task(slow(21))  # 同じキーを待つ無関係な呼び出し
    await asyncio.sleep(0.05)

    executor_task.cancel()  # 例: クライアントの切断

    with pytest.raises(asyncio.CancelledError):
        await executor_task

    # 待機者はキャンセルされず、自分で再実行して結果を得る。
    # (HERD_TIMEOUT=300s を待たずに速やかに起床すること)
    result = await asyncio.wait_for(waiter_task, timeout=5.0)
    assert result == 42
    assert calls == 2

    spot.shutdown()


@pytest.mark.asyncio
async def test_ordinary_exception_is_still_shared_with_async_waiters(tmp_path):
    """通常の例外は従来どおり待機者に共有され、関数は 1 回しか実行されないこと。"""
    spot = _make_spot(tmp_path, "herd_exc_async")
    calls = 0

    class TaskError(Exception):
        pass

    @spot.mark
    async def failing(x):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.2)
        raise TaskError("boom")

    t1 = asyncio.create_task(failing(1))
    await asyncio.sleep(0.05)
    t2 = asyncio.create_task(failing(1))

    results = await asyncio.gather(t1, t2, return_exceptions=True)
    assert all(isinstance(r, TaskError) for r in results)
    assert calls == 1

    spot.shutdown()


def test_interrupt_in_sync_executor_is_not_shared_with_waiting_threads(tmp_path):
    """同期実行者の KeyboardInterrupt 相当が、待機スレッドに伝播しないこと。"""
    spot = _make_spot(tmp_path, "herd_interrupt")

    class Interrupt(BaseException):
        """KeyboardInterrupt / SystemExit と同じく Exception ではない中断。"""

    calls = 0
    lock = threading.Lock()
    started = threading.Event()

    @spot.mark
    def work(x):
        nonlocal calls
        with lock:
            calls += 1
            first = calls == 1
        if first:
            started.set()
            time.sleep(0.3)
            raise Interrupt()
        return x * 2

    outcomes: dict[str, object] = {}

    def run(name):
        try:
            outcomes[name] = work(5)
        except BaseException as e:  # noqa: BLE001 - 中断も記録する
            outcomes[name] = e

    executor = threading.Thread(target=run, args=("executor",))
    executor.start()
    assert started.wait(timeout=5)
    waiter = threading.Thread(target=run, args=("waiter",))
    waiter.start()

    executor.join(timeout=10)
    waiter.join(timeout=10)

    assert isinstance(outcomes["executor"], Interrupt)
    assert outcomes["waiter"] == 10  # 中断を受け取らず、自分で実行した
    assert calls == 2
