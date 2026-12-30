# src/beautyspot/cache.py

import hashlib
import logging
import threading
import time
import asyncio
import contextlib
import msgpack
from datetime import datetime, timezone
from typing import Any, Callable, Optional, NamedTuple, Generator, AsyncGenerator

from beautyspot.db import TaskDBMaintenable
from beautyspot.storage import BlobStorageMaintenable, StoragePolicyProtocol
from beautyspot.serializer import SerializerProtocol
from beautyspot.lifecycle import (
    LifecyclePolicy,
    RetentionSpec,
    parse_retention,
    _ForeverSentinel,
    _FOREVER,
)
from beautyspot.cachekey import KeyGen
from beautyspot.exceptions import CacheCorruptedError
from beautyspot.content_types import ContentType

logger = logging.getLogger(__name__)

# --- キャッシュミスを表す番兵オブジェクト ---
CACHE_MISS = object()

# --- 実行者が結果を残さずに中断したことを非同期待機者へ伝える番兵 ---
# (キャンセルや KeyboardInterrupt など。待機者は起床して自分で再試行する)
_HERD_RETRY = object()


class HerdWaitResult(NamedTuple):
    """Thundering Herd 待機フェーズの結果。"""

    is_executor: bool  # True: 自分が実行者になった
    result: Any  # is_executor=False のときの結果 or 例外
    event: threading.Event | None  # is_executor=True のときのイベント
    result_box: list  # is_executor=True のときの共有リスト
    is_error: bool  # result が例外の場合 True


class _HerdClock:
    """同じキーの実行を待っている時間を見て、警告と時間切れを判断する。

    ``timeout`` が None なら、時間切れにはならない (実行者が終わるまで待つ)。
    実行者が動き続けている限り待機者だけを失敗させる理由がないため、これが既定。
    待機が長引いていることは ``warn_interval`` ごとの警告ログで知らせる。
    """

    __slots__ = ("timeout", "warn_interval", "label", "started", "deadline", "next_warn")

    def __init__(
        self, timeout: Optional[float], warn_interval: float, label: Optional[str]
    ):
        self.timeout = timeout
        self.warn_interval = warn_interval
        self.label = label
        self.started = time.monotonic()
        self.deadline = None if timeout is None else self.started + timeout
        self.next_warn = self.started + warn_interval

    def step(self, poll: float = float("inf")) -> float:
        """次に :meth:`check` を呼ぶまで待ってよい秒数。"""
        limit = self.next_warn
        if self.deadline is not None:
            limit = min(limit, self.deadline)
        return max(0.0, min(poll, limit - time.monotonic()))

    def check(self) -> None:
        """時間切れなら ``TimeoutError`` を送出し、長引いていれば警告を出す。"""
        now = time.monotonic()
        target = f" of {self.label}" if self.label else ""
        if self.deadline is not None and now >= self.deadline:
            raise TimeoutError(
                f"Waited {self.timeout:g}s for another call{target} with the same "
                "arguments to finish, but it is still running. Increase "
                "`herd_timeout`, or leave it unset to wait until that call finishes."
            )
        if now >= self.next_warn:
            logger.warning(
                "Still waiting for another call%s with the same arguments to "
                "finish (%.0fs so far).",
                target,
                now - self.started,
            )
            self.next_warn = now + self.warn_interval


def _retrieve_future_exception(fut: asyncio.Future) -> None:
    """待機者がいなくなった Future の例外を受け取っておく。

    待機をやめた (時間切れ・キャンセル) 後に実行者が例外で終わると、誰も
    受け取らない例外として asyncio が警告を出すため。
    """
    if not fut.cancelled():
        fut.exception()


class CacheManager:
    """
    キャッシュの読み書き、キー生成、および並行実行制御（Thundering Herd対策）を
    担当するコンポーネント。
    """

    HERD_POLL: float = 5.0
    # 待機が長引いていることを知らせる警告の間隔 (秒)。待機を打ち切る時間ではない。
    HERD_WARN_INTERVAL: float = 300.0

    def __init__(
        self,
        db: TaskDBMaintenable,
        storage: BlobStorageMaintenable,
        serializer: SerializerProtocol,
        storage_policy: StoragePolicyProtocol,
        lifecycle_policy: Optional[LifecyclePolicy] = None,
    ):
        self.db = db
        self.storage = storage
        self.serializer = serializer
        self.storage_policy = storage_policy

        if lifecycle_policy is not None:
            self.lifecycle_policy = lifecycle_policy
        else:
            self.lifecycle_policy = LifecyclePolicy.default()

        # サンダリングハード対策: 同一キーの並行実行を直列化する
        # tuple: (threading.Event, list[asyncio.Future], list[result])
        self._inflight: dict[
            str, tuple[threading.Event, list[asyncio.Future], list]
        ] = {}
        self._inflight_lock = threading.Lock()

    def make_cache_key(
        self,
        func_identifier: str,
        args: tuple,
        kwargs: dict,
        resolved_key_fn: Optional[Callable],
        version: str | None,
    ) -> tuple[str, str]:
        """キャッシュキーと入力IDを生成する。

        Raises:
            KeyGenerationError: 引数、または ``keygen`` 関数の戻り値から、安定した
                キーを作れない場合。
        """
        iid = (
            resolved_key_fn(*args, **kwargs)
            if resolved_key_fn
            else KeyGen._default(args, kwargs)
        )
        if not isinstance(iid, str):
            # 利用者の keygen 関数が文字列以外 (タプルや配列など) を返した場合。
            # str() で文字列にすると、巨大な配列の省略表示が一致して別々の入力が
            # 同じキーになる。引数と同じ規則で正規化してからハッシュする (ADR-063)。
            iid = KeyGen.from_custom_value(iid)

        if ":" not in iid:
            # 既定のキー (SHA-256 の 16 進文字列) は常にこちらを通る。
            # 関数の識別子は ':' を含まないので、この形式は一意に分解できる。
            key_source = f"{func_identifier}:{iid}"
            if version is not None:
                key_source += f":{version}"
            packed = key_source.encode()
        else:
            # 利用者の keygen 関数が ':' を含む文字列を返した場合、上の連結では
            # (iid="x:1", version なし) と (iid="x", version="1") を区別できない。
            # 要素の境界を保つ形式でハッシュする。msgpack の配列は UTF-8 の文字列の
            # 先頭には現れないバイトで始まるため、上の形式と衝突しない。
            packed = msgpack.packb(
                [func_identifier, iid, None if version is None else str(version)]
            )

        ck = hashlib.sha256(packed or b"").hexdigest()
        return iid, ck

    def calculate_expires_at(
        self,
        func_identifier: str,
        func_name: str,
        local_retention: RetentionSpec,
    ) -> Optional[datetime]:
        """有効期限を計算する。"""
        if local_retention is _FOREVER:
            return None

        if isinstance(local_retention, _ForeverSentinel):
            raise RuntimeError(
                "Internal Error: _ForeverSentinel reached calculate_expires_at."
            )

        retention = parse_retention(local_retention)

        if retention is None:
            retention = self.lifecycle_policy.resolve_with_fallback(
                func_identifier, func_name
            )

        if retention is None:
            return None

        return datetime.now(timezone.utc) + retention

    def get(
        self, cache_key: str, serializer: Optional[SerializerProtocol] = None
    ) -> Any:
        """同期的にキャッシュから値を取得する。"""
        use_serializer = serializer or self.serializer
        entry = self.db.get(cache_key)

        if not entry:
            return CACHE_MISS

        r_type = entry["result_type"]
        r_val = entry["result_value"]
        r_data = entry.get("result_data")

        try:
            if r_type == "DIRECT_BLOB":
                if r_data is None:
                    return CACHE_MISS
                return use_serializer.loads(r_data)

            elif r_type == "FILE":
                if r_val is None:
                    logger.warning(
                        f"Data corruption: 'FILE' record has no path for key `{cache_key}`"
                    )
                    return CACHE_MISS
                data_bytes = self.storage.load(r_val)
                return use_serializer.loads(data_bytes)

            else:
                logger.warning(
                    f"Unknown result_type '{r_type}' for cache_key `{cache_key}`"
                )
                return CACHE_MISS

        except CacheCorruptedError as e:
            logger.debug(f"Cache corrupted for {cache_key}: {e}")
            return CACHE_MISS
        except Exception as e:
            logger.error(
                f"Failed to deserialize cache for `{cache_key}`: {e}", exc_info=True
            )
            return CACHE_MISS

    def set(
        self,
        cache_key: str,
        func_name: str,
        func_identifier: str,
        input_id: str,
        version: str | None,
        result: Any,
        content_type: str | ContentType | None,
        save_blob: bool | None,
        expires_at: Optional[datetime] = None,
        serializer: Optional[SerializerProtocol] = None,
        data_bytes: Optional[bytes] = None,
    ) -> None:
        """同期的にキャッシュへ値を保存する。

        Args:
            data_bytes: シリアライズ済みのバイト列。Spot は呼び出し元へ返す値を
                このバイト列から復元している (ADR-059) ため、同じものをここへ渡す。
                省略時は ``result`` をシリアライズする。
        """
        if data_bytes is None:
            use_serializer = serializer or self.serializer
            data_bytes = use_serializer.dumps(result)

        should_use_blob = save_blob
        if should_use_blob is None:
            should_use_blob = self.storage_policy.should_save_as_blob(data_bytes)

        if should_use_blob:
            r_val = self.storage.save(cache_key, data_bytes)
            try:
                self.db.save(
                    cache_key=cache_key,
                    func_name=func_name,
                    func_identifier=func_identifier,
                    input_id=input_id,
                    version=version,
                    result_type="FILE",
                    content_type=content_type,
                    result_value=r_val,
                    result_data=None,
                    expires_at=expires_at,
                )
            except Exception:
                try:
                    self.storage.delete(r_val)
                except Exception as rollback_err:
                    logger.warning(f"Failed to rollback blob '{r_val}': {rollback_err}")
                raise
        else:
            self.db.save(
                cache_key=cache_key,
                func_name=func_name,
                func_identifier=func_identifier,
                input_id=input_id,
                version=version,
                result_type="DIRECT_BLOB",
                content_type=content_type,
                result_value=None,
                result_data=data_bytes,
                expires_at=expires_at,
            )

    # --- Thundering Herd Protection ---

    @contextlib.contextmanager
    def herd_sync(
        self,
        cache_key: str,
        serializer: Optional[SerializerProtocol] = None,
        *,
        timeout: Optional[float] = None,
        label: Optional[str] = None,
    ) -> Generator[HerdWaitResult, None, None]:
        """同期パスでの Thundering Herd 保護コンテキストマネージャ。

        Args:
            timeout: 同じキーの実行を待つ上限 (秒)。None (既定) なら、実行者が
                終わるまで待つ。超えると ``TimeoutError`` を送出する。
            label: ログとエラーメッセージに出す、関数の名前。
        """
        herd = self.wait_herd_sync(cache_key, serializer, timeout=timeout, label=label)
        try:
            yield herd
        finally:
            if herd.is_executor:
                self.notify_and_cleanup_inflight(cache_key, herd.event, herd.result_box)

    @contextlib.asynccontextmanager
    async def herd_async(
        self,
        cache_key: str,
        serializer: Optional[SerializerProtocol],
        loop: asyncio.AbstractEventLoop,
        executor: Any,
        *,
        timeout: Optional[float] = None,
        label: Optional[str] = None,
    ) -> AsyncGenerator[HerdWaitResult, None]:
        """非同期パスでの Thundering Herd 保護コンテキストマネージャ。

        ``timeout`` / ``label`` は :meth:`herd_sync` と同じ。
        """
        herd = await self.wait_herd_async(
            cache_key, serializer, loop, executor, timeout=timeout, label=label
        )
        try:
            yield herd
        finally:
            if herd.is_executor:
                self.notify_and_cleanup_inflight(cache_key, herd.event, herd.result_box)

    def wait_herd_sync(
        self,
        cache_key: str,
        serializer: Optional[SerializerProtocol] = None,
        *,
        timeout: Optional[float] = None,
        label: Optional[str] = None,
    ) -> HerdWaitResult:
        """同期パスでの Thundering Herd 待機。"""
        clock = _HerdClock(timeout, self.HERD_WARN_INTERVAL, label)
        while True:
            with self._inflight_lock:
                if cache_key not in self._inflight:
                    event = threading.Event()
                    result_box: list = []
                    self._inflight[cache_key] = (event, [], result_box)
                    return HerdWaitResult(True, None, event, result_box, False)

                wait_event, _, wait_box = self._inflight[cache_key]

            while not wait_event.wait(timeout=clock.step(self.HERD_POLL)):
                clock.check()

            if wait_box:
                success, val = wait_box[0]
                return HerdWaitResult(False, val, None, [], not success)

            # 実行者が結果を残さずに終わった (中断など)。保存だけは済んでいる
            # 場合に備えて確認し、無ければループ先頭で自分が実行者になる。
            cached = self.get(cache_key, serializer)
            if cached is not CACHE_MISS:
                return HerdWaitResult(False, cached, None, [], False)

    async def wait_herd_async(
        self,
        cache_key: str,
        serializer: Optional[SerializerProtocol],
        loop: asyncio.AbstractEventLoop,
        executor: Any,
        *,
        timeout: Optional[float] = None,
        label: Optional[str] = None,
    ) -> HerdWaitResult:
        """非同期パスでの Thundering Herd 待機。"""
        clock = _HerdClock(timeout, self.HERD_WARN_INTERVAL, label)
        while True:
            fut = None
            with self._inflight_lock:
                if cache_key not in self._inflight:
                    event = threading.Event()
                    result_box: list = []
                    self._inflight[cache_key] = (event, [], result_box)
                    return HerdWaitResult(True, None, event, result_box, False)

                wait_event, futs, wait_box = self._inflight[cache_key]
                
                # すでに結果がある場合は即座に返す
                if wait_box:
                    success, val = wait_box[0]
                    return HerdWaitResult(False, val, None, [], not success)

                # 同じループの既存の Future があれば再利用する（肥大化防止）
                for f in futs:
                    if f.get_loop() is loop and not f.done():
                        fut = f
                        break
                if fut is None:
                    fut = loop.create_future()
                    fut.add_done_callback(_retrieve_future_exception)
                    futs.append(fut)

            success, val = await self._await_herd_signal_async(
                fut, wait_event, wait_box, loop, executor, clock
            )
            if success and val is _HERD_RETRY:
                # 実行者が結果を残さずに中断した (キャンセル等)。
                # ループ先頭で自分が実行者になる。
                continue
            return HerdWaitResult(False, val, None, [], not success)

    async def _await_herd_signal_async(
        self,
        fut: Optional[asyncio.Future],
        wait_event: threading.Event,
        wait_box: list,
        loop: asyncio.AbstractEventLoop,
        executor: Any,
        clock: _HerdClock,
    ) -> tuple[bool, Any]:
        """実行者の終了を待ち、``(成功したか, 結果または例外)`` を返す。

        時間切れは ``clock`` が ``TimeoutError`` として送出する。実行者の関数が
        送出した ``TimeoutError`` は ``(False, 例外)`` として返るので、両者が
        混ざることはない (``asyncio.wait`` は時間切れで例外を送出しない)。
        """
        if fut is not None:
            while True:
                # asyncio.wait は fut をキャンセルしない (同じループの他の待機者と
                # 共有しているため、自分のキャンセルや時間切れを波及させない)。
                done, _ = await asyncio.wait([fut], timeout=clock.step())
                if not done:
                    clock.check()
                    continue
                if fut.cancelled():
                    return (True, _HERD_RETRY)
                exc = fut.exception()
                if exc is not None:
                    return (False, exc)
                return (True, fut.result())

        while not wait_box and not await loop.run_in_executor(
            executor, wait_event.wait, clock.step(self.HERD_POLL)
        ):
            clock.check()

        return wait_box[0] if wait_box else (True, _HERD_RETRY)

    def notify_and_cleanup_inflight(
        self,
        cache_key: str,
        event: Optional[threading.Event],
        result_box: list,
    ) -> None:
        """待機中のスレッド/タスクに通知し、管理情報を削除する。"""
        futs_to_notify: list = []
        with self._inflight_lock:
            val = self._inflight.get(cache_key)
            if val is not None and val[0] is event:
                _, futs_to_notify, _ = val
                del self._inflight[cache_key]

        if event is not None:
            event.set()
            if futs_to_notify:
                if result_box:
                    success, res_val = result_box[0]
                else:
                    # 実行者が結果を残さずに中断した。非同期待機者を起こして
                    # 再試行させる (起こさないと、いつまでも待ち続ける)。
                    success, res_val = True, _HERD_RETRY
                for fut in futs_to_notify:
                    if not fut.done():
                        self._notify_future(fut, success, res_val)

    def _notify_future(self, fut: asyncio.Future, success: bool, val: Any) -> None:
        def _set():
            if not fut.done():
                if success:
                    fut.set_result(val)
                elif isinstance(val, BaseException):
                    fut.set_exception(val)
                else:
                    fut.set_exception(RuntimeError(f"Non-Exception error: {repr(val)}"))

        fut.get_loop().call_soon_threadsafe(_set)
