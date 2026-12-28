# tests/scenarios/test_streaming.py
"""ストリーミング (ジェネレータ関数) のキャッシュ (ADR-060)。

* キャッシュミス時は、要素を流しながら蓄積し、最後まで読み切られたら保存する
* キャッシュヒット時は、保存した要素を順に再生する
* 途中で終わったストリーム (例外・打ち切り) は保存しない
"""

import asyncio
import threading
from typing import AsyncIterator, Iterator

import pytest
from pydantic import BaseModel

import beautyspot as bs
from beautyspot.hooks import HookBase


class Chunk(BaseModel):
    index: int
    delta: str


@pytest.fixture
def spot(tmp_path):
    db = bs.SQLiteTaskDB(tmp_path / "stream.db")
    s = bs.Spot(name="stream", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs"))
    yield s
    s.shutdown()
    db.shutdown()


def test_stream_is_replayed_from_cache(spot):
    calls = []

    @spot.mark
    def stream(prompt: str) -> Iterator[str]:
        calls.append(prompt)
        for token in ["Hello", ", ", "world"]:
            yield token

    assert list(stream("hi")) == ["Hello", ", ", "world"]
    assert list(stream("hi")) == ["Hello", ", ", "world"]
    assert calls == ["hi"]
    assert list(stream("other")) == ["Hello", ", ", "world"]
    assert calls == ["hi", "other"]


def test_items_are_delivered_while_the_source_is_still_running(spot):
    """初回は、全体の完了を待たずに 1 要素ずつ受け取れること。"""
    produced = []

    @spot.mark
    def stream() -> Iterator[int]:
        for i in range(3):
            produced.append(i)
            yield i

    it = stream()
    assert next(it) == 0
    assert produced == [0]  # 2 つ目以降はまだ生成されていない
    assert list(it) == [1, 2]


def test_structured_chunks_are_restored_from_the_element_annotation(spot):
    @spot.mark
    def stream(n: int) -> Iterator[Chunk]:
        for i in range(n):
            yield Chunk(index=i, delta=f"t{i}")

    first = list(stream(2))
    second = list(stream(2))

    assert first == second == [Chunk(index=0, delta="t0"), Chunk(index=1, delta="t1")]
    assert all(isinstance(c, Chunk) for c in second)


def test_abandoned_stream_is_not_cached(spot):
    """最後まで読み切らなかったストリームを、完全な応答として保存しないこと。"""
    calls = []
    closed = []

    @spot.mark
    def stream() -> Iterator[int]:
        calls.append(1)
        try:
            yield from range(5)
        finally:
            closed.append(1)

    for item in stream():
        if item == 1:
            break

    assert closed == [1]  # 元のジェネレータは確実に閉じられる
    assert list(stream()) == [0, 1, 2, 3, 4]
    assert len(calls) == 2  # 1 回目は保存されていないので再実行
    assert list(stream()) == [0, 1, 2, 3, 4]
    assert len(calls) == 2  # 読み切った 2 回目が保存された


def test_failed_stream_is_not_cached(spot):
    attempts = []

    @spot.mark
    def flaky() -> Iterator[int]:
        attempts.append(1)
        yield 1
        if len(attempts) == 1:
            raise ConnectionError("dropped")
        yield 2

    received = []
    with pytest.raises(ConnectionError):
        for item in flaky():
            received.append(item)

    assert received == [1]
    assert list(flaky()) == [1, 2]
    assert list(flaky()) == [1, 2]
    assert len(attempts) == 2


def test_empty_stream_is_cached(spot):
    calls = []

    @spot.mark
    def nothing() -> Iterator[str]:
        calls.append(1)
        return
        yield  # pragma: no cover

    assert list(nothing()) == []
    assert list(nothing()) == []
    assert len(calls) == 1


def test_hooks_see_the_complete_stream(spot):
    events = []

    class Recorder(HookBase):
        def on_cache_miss(self, context):
            events.append(("miss", context.result))

        def on_cache_hit(self, context):
            events.append(("hit", context.result))

    @spot.mark(hooks=[Recorder()])
    def stream() -> Iterator[str]:
        yield "a"
        yield "b"

    list(stream())
    list(stream())

    assert events == [("miss", ["a", "b"]), ("hit", ["a", "b"])]


def test_rate_limit_is_consumed_only_when_the_stream_actually_runs(tmp_path):
    consumed = []

    class CountingLimiter:
        def consume(self, cost):
            consumed.append(cost)

        async def consume_async(self, cost):
            consumed.append(cost)

    db = bs.SQLiteTaskDB(tmp_path / "limit.db")
    spot = bs.Spot(
        name="limit",
        db=db,
        storage_backend=bs.LocalStorage(tmp_path / "blobs"),
        limiter=CountingLimiter(),  # type: ignore[arg-type]
    )

    @spot.mark
    @spot.consume(cost=3)
    def stream(prompt: str) -> Iterator[str]:
        yield prompt

    try:
        assert list(stream("a")) == ["a"]
        assert list(stream("a")) == ["a"]  # キャッシュから再生: 消費しない
        assert consumed == [3]
    finally:
        spot.shutdown()
        db.shutdown()


def test_unkeyable_stream_runs_uncached_with_warning(spot):
    calls = []

    @spot.mark
    def stream(lock) -> Iterator[int]:
        calls.append(1)
        yield 1

    with pytest.warns(bs.CacheBypassWarning):
        assert list(stream(threading.Lock())) == [1]
    with pytest.warns(bs.CacheBypassWarning):
        assert list(stream(threading.Lock())) == [1]
    assert len(calls) == 2


def test_unserializable_item_is_reported_not_hidden(spot):
    class Opaque:
        pass

    @spot.mark
    def stream() -> Iterator[object]:
        yield Opaque()

    with pytest.raises(bs.SerializationError):
        list(stream())


# --- 非同期 -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_stream_is_replayed_from_cache(spot):
    calls = []

    @spot.mark
    async def stream(prompt: str) -> AsyncIterator[Chunk]:
        calls.append(prompt)
        for i, token in enumerate(["a", "b", "c"]):
            await asyncio.sleep(0)
            yield Chunk(index=i, delta=token)

    first = [c async for c in stream("hi")]
    second = [c async for c in stream("hi")]

    assert calls == ["hi"]
    assert first == second
    assert [c.delta for c in second] == ["a", "b", "c"]
    assert all(isinstance(c, Chunk) for c in second)


@pytest.mark.asyncio
async def test_abandoned_async_stream_is_not_cached(spot):
    calls = []
    closed = []

    @spot.mark
    async def stream() -> AsyncIterator[int]:
        calls.append(1)
        try:
            for i in range(5):
                yield i
        finally:
            closed.append(1)

    agen = stream()
    async for item in agen:
        if item == 1:
            break
    await agen.aclose()

    assert closed == [1]
    assert [i async for i in stream()] == [0, 1, 2, 3, 4]
    assert len(calls) == 2
    assert [i async for i in stream()] == [0, 1, 2, 3, 4]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_cancelled_async_stream_is_not_cached(spot):
    calls = []
    started = asyncio.Event()

    @spot.mark
    async def slow() -> AsyncIterator[int]:
        calls.append(1)
        yield 1
        started.set()
        await asyncio.sleep(10)
        yield 2

    async def consume():
        return [i async for i in slow()]

    task = asyncio.create_task(consume())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    async def quick_check():
        agen = slow()
        first = await agen.__anext__()
        await agen.aclose()
        return first

    assert await quick_check() == 1
    assert len(calls) == 2  # キャンセルされた 1 回目は保存されていない


def test_marked_generator_functions_remain_generator_functions(spot):
    import inspect

    @spot.mark
    def sync_stream() -> Iterator[int]:
        yield 1

    @spot.mark
    async def async_stream() -> AsyncIterator[int]:
        yield 1

    assert inspect.isgeneratorfunction(sync_stream)
    assert inspect.isasyncgenfunction(async_stream)
