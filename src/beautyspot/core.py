"""BeautySpot コアモジュール。

タスク管理、シリアライズ、キャッシュとストレージを含むリソース管理を行うメインクラス群を提供します。
"""
# src/beautyspot/core.py

import atexit
import asyncio
import hashlib
import logging
import functools
import inspect
import random
import threading
import types
import warnings
import weakref
import time
from concurrent.futures import Executor, Future, ThreadPoolExecutor, wait
from contextlib import aclosing, contextmanager
from typing import (
    Any,
    AsyncGenerator,
    Coroutine,
    Callable,
    Iterator,
    NamedTuple,
    Optional,
    Union,
    Type,
    overload,
    TypeVar,
    TypeVarTuple,
    ParamSpec,
    Sequence,
    ContextManager,
)

from beautyspot.maintenance import MaintenanceService
from beautyspot.limiter import LimiterProtocol
from beautyspot.types import SaveErrorContext
from beautyspot.lifecycle import (
    RetentionSpec,
)
from beautyspot.db import TaskDBCore, Flushable, Shutdownable
from beautyspot.serializer import SerializerProtocol, TypeRegistryProtocol
from beautyspot.cachekey import KeyGenPolicy, canonicalize
from beautyspot.restore import Restorer
from beautyspot.exceptions import (
    ArgumentBindingError,
    AmbiguousFunctionIdentityWarning,
    CacheBypassWarning,
    IncompatibleProviderError,
    KeyGenerationError,
    ValidationError,
)
from beautyspot.hooks import HookBase
from beautyspot.types import PreExecuteContext, CacheHitContext, CacheMissContext
from beautyspot.content_types import ContentType
from beautyspot.cache import CacheManager, CACHE_MISS

# ジェネリクスの定義
P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")
Ts = TypeVarTuple("Ts")

# --- ロガー ---
# NullHandler は付けない。ロギング未設定のアプリケーションでも、保存失敗などの
# WARNING 以上が Python 標準の lastResort ハンドラ経由で stderr に出るようにする。
logger = logging.getLogger(__name__)

# 「未指定」を表す番兵 (非推奨エイリアスの検出用)
_UNSET: Any = object()

# クロージャ変数のうち、値の違いが関数の振る舞いの違いを強く示唆する型
_PRIMITIVE_TYPES = (bool, int, float, str, bytes, type(None))

# lambda のコード要約のキャッシュ (code オブジェクト → 16進ダイジェスト)
_code_digest_cache: "weakref.WeakKeyDictionary[types.CodeType, str]" = (
    weakref.WeakKeyDictionary()
)


def _code_fingerprint(code: types.CodeType) -> list:
    """code オブジェクトを、プロセスをまたいで安定な構造へ変換する。

    ``co_consts`` の frozenset は repr の順序がプロセスごとに変わりうるため、
    ``canonicalize`` を通して順序を固定する。行番号やファイル名は含めない
    (lambda を別の行へ移動しただけでキャッシュが無効化されるのを避ける)。
    """
    consts: list = []
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            consts.append(["__code__", _code_fingerprint(const)])
        elif const is Ellipsis:
            consts.append("__ellipsis__")
        else:
            consts.append(canonicalize(const))
    return [
        code.co_code,
        consts,
        list(code.co_names),
        list(code.co_varnames),
        list(code.co_freevars),
        code.co_argcount,
        code.co_kwonlyargcount,
        code.co_flags,
    ]


def _lambda_digest(code: types.CodeType) -> str:
    """lambda のバイトコードから短い安定ダイジェストを計算する (結果はキャッシュ)。"""
    digest = _code_digest_cache.get(code)
    if digest is None:
        import msgpack

        packed = msgpack.packb(_code_fingerprint(code))
        digest = hashlib.sha256(packed or b"").hexdigest()[:16]
        _code_digest_cache[code] = digest
    return digest


class _ExecutionContext(NamedTuple):
    """_execute_sync / _execute_async の初期化フェーズで共通する解決済み値。"""

    save_blob: bool | None
    version: str | None
    content_type: str | None
    save_sync: bool
    func_identifier: str
    input_id: str
    cache_key: str
    hook_kwargs: dict


class _BackgroundLoop:
    """バックグラウンドで非同期IOタスクを処理するイベントループ。

    明示的なタスク追跡とスレッドロックにより、シャットダウン時の競合状態を完全に排除します。

    Args:
        flush_timeout (float, optional): シャットダウン時のタスク完了待機タイムアウト（秒）。デフォルトは5.0。
    """

    def __init__(self, flush_timeout: float = 5.0):
        self._flush_timeout = flush_timeout

        # メインスレッドで loop オブジェクトを生成
        self._loop = asyncio.new_event_loop()

        self._lock = threading.Lock()
        self._is_shutting_down = False
        self._active_tasks = 0  # 実行中（またはスケジュール待ち）のタスク数

        # 新しい Thread を設定
        # daemon=True により、プロセス終了時の Python の無限ハングアップを防ぐ
        self._thread = threading.Thread(
            target=self._run_event_loop, daemon=True, name="BeautySpot-BGLoop"
        )

        # 設定した Thread を実行
        self._thread.start()

        # インスタンス自身が atexit を管理するため、グローバルな _active_loops 管理は不要
        atexit.register(self._shutdown)

    def _run_event_loop(self):
        """スレッドローカルでイベントループを実行する"""
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            self._loop.close()

    async def _task_wrapper(self, coro: Coroutine) -> Any:
        """タスクの完了を確実にフックし、必要ならループを停止するラッパー"""
        try:
            return await coro
        finally:
            with self._lock:
                self._active_tasks -= 1
                # シャットダウン中で、かつ最後のタスクが終わった瞬間ならループを止める
                if self._is_shutting_down and self._active_tasks == 0:
                    self._loop.call_soon_threadsafe(self._loop.stop)

    def submit(self, coro: Coroutine) -> Optional[Future[Any]]:
        """スレッドセーフにタスクを投入する"""
        with self._lock:
            # 実行時シャットダウンフラグをチェックすることで、タスクの異常タイミングでの追加を防止する
            if self._is_shutting_down:
                logger.debug("Background loop is shutting down. Task rejected.")
                try:
                    coro.close()
                except Exception:
                    # Best-effort cleanup; avoid raising during rejection.
                    pass
                return None

            # ロック内でカウンタを増やすことで、確実にインフライトとして追跡される
            self._active_tasks += 1

        try:
            # マルチスレッドのループで、タスクのスレッドセーフな実行をスケジュールする
            return asyncio.run_coroutine_threadsafe(
                self._task_wrapper(coro),
                self._loop,
            )
        except BaseException:
            # 万が一スケジュールに失敗した場合はカウンタを戻す
            try:
                coro.close()
            except Exception:
                pass
            with self._lock:
                self._active_tasks -= 1
                # シャットダウン中かつ最後のタスクだった場合、ループ停止を通知する
                if self._is_shutting_down and self._active_tasks == 0:
                    try:
                        self._loop.call_soon_threadsafe(self._loop.stop)
                    except RuntimeError:
                        pass  # ループは既に停止/クローズ済み
            raise

    def stop(self, save_sync: bool = True):
        """
        ループに対して新規タスクの受付停止を通知し、シャットダウンシーケンスを開始する。
        Spot.shutdown() や GCの _shutdown_resources() から呼び出される統一されたAPI。
        """
        # atexit ハンドラの蓄積を防止
        atexit.unregister(self._shutdown)

        with self._lock:
            # 既にシャットダウン中であれば二重実行を避ける
            if self._is_shutting_down:
                return

            # まずシャットダウンフラグを立てつつ、ループを止めたり、残タスクをjoinするのがメイン処理
            self._is_shutting_down = True

            # 現在アクティブなタスクがゼロなら、即座にループ停止をスケジュール
            if self._active_tasks == 0:
                self._loop.call_soon_threadsafe(self._loop.stop)

        if save_sync:
            # アクティブなタスクが残っている場合は、最後の _task_wrapper が stop() を呼ぶ
            # タイムアウト付きでスレッドの終了（＝ループの停止）を待つ
            self._thread.join(timeout=self._flush_timeout)

            if self._thread.is_alive():
                logger.warning(
                    f"BeautySpot background loop did not finish within {self._flush_timeout}s. "
                    "Pending IO tasks have been abruptly terminated."
                )

    def _shutdown(self):
        """
        [atexit フック]
        プロセス終了時に呼ばれる安全網。タイムアウト付きの待機を実行する。
        """
        self.stop(save_sync=True)


class Spot:
    """タスク管理、シリアライズ、キャッシュとストレージを含むリソース管理を行うメインクラス。

    依存オブジェクト（CacheManagerやLimiterProtocolなど）を注入して初期化されます。
    通常は直接インスタンス化せず、`bs.Spot(...)` ファクトリ関数を通じて使用することが推奨されます。

    Args:
        name (str): Spotインスタンスの名前。
        cache (CacheManager): キャッシュマネージャーのインスタンス。
        limiter (LimiterProtocol): レートリミッターのインスタンス。
        save_sync (bool, optional): キャッシュ保存のデフォルト同期動作。デフォルトはTrue。
        gc_probability (float, optional): キャッシュの自動GCを実行する確率（0.0〜1.0）。デフォルトは0.0。
        flush_timeout (float, optional): バックグラウンドタスク完了待機のタイムアウト（秒）。デフォルトは5.0。
        flush_poll_interval (float, optional): バックグラウンドタスク待機時のポーリング間隔（秒）。デフォルトは0.5。
        on_save_error (Optional[Callable[[Exception, SaveErrorContext], None]], optional): キャッシュ保存時のエラーハンドラ（同期・非同期問わず発火）。
        strict_keys (bool, optional): 引数から安定したキャッシュキーを生成できない場合の動作。
            False（デフォルト）ではその呼び出しだけキャッシュをバイパスして関数を実行し、
            ``CacheBypassWarning`` を発行する。True では ``KeyGenerationError`` を送出する。
    """

    def __init__(
        self,
        name: str,
        cache: CacheManager,
        limiter: LimiterProtocol,
        save_sync: bool = True,
        gc_probability: float = 0.0,
        flush_timeout: float = 5.0,
        flush_poll_interval: float = 0.5,
        on_save_error: Optional[
            Callable[[Exception | BaseException, SaveErrorContext], None]
        ] = None,
        _owns_db: bool = False,
        strict_keys: bool = False,
    ) -> None:
        self.name = name
        self._strict_keys = strict_keys
        if not (0.0 <= gc_probability <= 1.0):
            raise ValueError("gc_probability must be between 0.0 and 1.0")
        self.gc_probability = gc_probability
        if flush_timeout <= 0:
            raise ValueError("flush_timeout must be positive")
        if flush_poll_interval <= 0:
            raise ValueError("flush_poll_interval must be positive")
        self._flush_timeout = flush_timeout
        self._flush_poll_interval = flush_poll_interval

        # --- コンポーネントの保持 ---
        self.cache = cache
        self.limiter = limiter

        # --- オプション設定の適用 ---
        self._save_sync = save_sync
        self.on_save_error = on_save_error

        # --- バックグラウンド IO 管理 ---
        self._bg_loop: _BackgroundLoop | None = None
        self._executor: Executor | None = None
        self._finalizer: weakref.finalize | None = None

        self._bg_init_lock = threading.Lock()
        self._shutdown_called = False

        self._owns_db = _owns_db
        # ファクトリが生成した DB は Spot が所有する (ADR-050 の所有権原則)。
        # バックグラウンド資源を一度も使わない同期利用でも、Spot が GC された
        # 時点で DB のライタースレッドを止められるよう、ここでファイナライザを張る。
        self._db_finalizer: weakref.finalize | None = None
        if _owns_db and isinstance(cache.db, Shutdownable):
            self._db_finalizer = weakref.finalize(self, cache.db.shutdown, False)
            self._db_finalizer.atexit = False

        # 同じ関数定義が異なるクロージャで再度 mark されたことを検知するための記録
        # (code オブジェクト, version) → プリミティブなクロージャ変数のスナップショット
        self._closure_snapshots: dict[tuple[types.CodeType, Any], dict[str, Any]] = {}
        self._closure_lock = threading.Lock()
        self._bypass_logged: set[str] = set()

        self._active_futures: set = set()
        self._futures_lock = threading.Lock()

        self.maintenance_service: MaintenanceService | None = None
        self._maintenance_lock = threading.Lock()
        self._eviction_guard_lock = threading.Lock()
        self._eviction_running = False
        # 「まだ一度も実行していない」を表す。0.0 にすると、time.monotonic() が
        # 小さい環境 (起動直後のマシン) で、最初の実行まで間引かれてしまう。
        self._last_eviction_time = float("-inf")

    def __enter__(self) -> "Spot":
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if not self.flush():
            logger.warning(
                "Spot '%s': background saves did not finish within flush_timeout "
                "(%.1fs) on leaving the `with` block. Some results may not be "
                "cached. Increase `flush_timeout` or call `spot.flush(timeout=...)`.",
                self.name,
                self._flush_timeout,
            )

    def _track_future(self, future: Any):
        if future is None:
            return
        with self._futures_lock:
            self._active_futures.add(future)

        def _on_done(f):
            with self._futures_lock:
                self._active_futures.discard(f)

        future.add_done_callback(_on_done)

    @property
    def maintenance(self) -> MaintenanceService:
        svc = self.maintenance_service
        if svc is None:
            with self._maintenance_lock:
                if self.maintenance_service is None:
                    self.maintenance_service = MaintenanceService(
                        db=self.cache.db,
                        storage=self.cache.storage,
                        serializer=self.cache.serializer,
                    )
                svc = self.maintenance_service
        assert svc is not None
        return svc

    def _ensure_bg_resources(self) -> tuple[_BackgroundLoop, Executor]:
        bg, ex = self._bg_loop, self._executor
        if bg is not None and ex is not None:
            return bg, ex

        with self._bg_init_lock:
            if self._shutdown_called:
                raise RuntimeError(
                    "Cannot submit background tasks after shutdown() has been called."
                )
            if self._bg_loop is None or self._executor is None:
                if self._bg_loop is None:
                    self._bg_loop = _BackgroundLoop(flush_timeout=self._flush_timeout)
                if self._executor is None:
                    self._executor = ThreadPoolExecutor()
                if self._finalizer is None:
                    self._finalizer = weakref.finalize(
                        self,
                        Spot._shutdown_resources,
                        self._bg_loop,
                        self._executor,
                        self.cache.db,
                        self._owns_db,
                    )
                    self._finalizer.atexit = False
            return self._bg_loop, self._executor

    @staticmethod
    def _shutdown_resources(
        bg_loop: _BackgroundLoop,
        executor: Executor,
        db: TaskDBCore,
        owns_db: bool,
    ) -> None:
        bg_loop.stop(save_sync=False)
        executor.shutdown(wait=False, cancel_futures=True)
        if owns_db and isinstance(db, Shutdownable):
            db.shutdown(wait=False)

    def shutdown(self, save_sync: bool = True, *, wait: Any = _UNSET):
        """Spotインスタンスをシャットダウンし、バックグラウンドリソースを解放する。

        ``bs.Spot()`` が既定の DB を生成した場合（``db=`` を渡していない場合）は、
        その DB もここで停止する。外部から注入した DB は呼び出し元の責務であり、
        停止しない（ADR-050）。シャットダウン後の Spot は再利用できない。

        Args:
            save_sync (bool, optional): 同期的に未完了の保存タスクを待機するかどうか。Trueの場合は完了を待つ。デフォルトはTrue。
            wait: 非推奨。``save_sync`` を使用すること。
        """
        if wait is not _UNSET:
            warnings.warn(
                "'wait' is deprecated, use 'save_sync' instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            save_sync = bool(wait)
        with self._bg_init_lock:
            self._shutdown_called = True
        if self._finalizer is not None and self._finalizer.alive:
            self._finalizer.detach()
        if save_sync:
            self.flush()

        if self._bg_loop is not None:
            self._bg_loop.stop(save_sync=save_sync)

        if self._executor is not None:
            self._executor.shutdown(wait=save_sync, cancel_futures=not save_sync)

        # 所有している DB のライタースレッドを停止する。
        if self._db_finalizer is not None and self._db_finalizer.alive:
            self._db_finalizer.detach()
        if self._owns_db and isinstance(self.cache.db, Shutdownable):
            self.cache.db.shutdown(wait=save_sync)

    def flush(self, timeout: Optional[float] = None) -> bool:
        """バックグラウンドで実行中のすべての保存タスクとDBの書き込みの完了を待機する。

        Args:
            timeout (Optional[float], optional): 待機する最大時間（秒）。指定しない場合は初期化時の `flush_timeout` が使用される。

        Returns:
            bool: すべての保存が時間内に完了した場合は True。タイムアウトにより
            未完了の保存が残っている場合は False（その結果はまだキャッシュされて
            いない可能性がある）。
        """
        timeout_val = timeout if timeout is not None else self._flush_timeout
        deadline = time.monotonic() + timeout_val

        drained = True
        while True:
            with self._futures_lock:
                snapshot = list(self._active_futures)
            if not snapshot:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                drained = False
                break
            wait_timeout = min(self._flush_poll_interval, remaining)
            wait(snapshot, timeout=wait_timeout)

        if not isinstance(self.cache.db, Flushable):
            return drained

        db_remaining = deadline - time.monotonic()
        if db_remaining <= 0:
            return False
        try:
            db_flushed = self.cache.db.flush(timeout=db_remaining)
        except RuntimeError:
            # DB が既にシャットダウン済みの場合など。保留中の書き込みは存在しない。
            return drained
        # 既にシャットダウン済みの DB は False を返すが、未完了の書き込みはない。
        # 判定できるのは Spot 側の未完了タスクだけなので、None/True は成功扱いとする。
        return drained and (db_flushed is not False or self._shutdown_called)

    def _get_func_identifier(self, func: Callable) -> str:
        """関数の同一性を表す文字列を返す。

        基本は ``モジュール名.qualname``。関数のソースはハッシュしない
        （ロジック変更時の無効化は ``version=`` で明示する設計）。

        lambda だけは例外で、名前がすべて ``<lambda>`` になり別々の lambda を
        区別できないため、バイトコードの要約を付加する。これにより、同じスコープで
        定義した 2 つの異なる lambda が同じキャッシュを共有して誤った結果を返す
        ことを防ぐ。
        """
        module = getattr(func, "__module__", None) or func.__class__.__module__
        qualname = getattr(func, "__qualname__", None) or func.__class__.__qualname__
        identifier = f"{module}.{qualname}"
        code = getattr(func, "__code__", None)
        if getattr(func, "__name__", "") == "<lambda>" and isinstance(
            code, types.CodeType
        ):
            try:
                identifier = f"{identifier}#{_lambda_digest(code)}"
            except Exception:
                # 定数を正規化できない等。区別できないので名前だけを使う。
                logger.debug("Failed to fingerprint lambda %s", identifier)
        return identifier

    def _check_closure_ambiguity(self, func: Callable, version: Any) -> None:
        """同じ関数定義が、異なるクロージャ変数の値で再度 mark されたら警告する。

        ``def make(scale): @spot.mark def f(x): return x * scale`` のような
        ファクトリでは、``make(2)`` と ``make(3)`` が同じ ``モジュール名.qualname``
        を持ち、キャッシュを共有してしまう。クロージャ変数は「隠れた引数」だが、
        クライアントやロガーなど正規化できない値を捕捉するのが普通なので、
        キーには含めない。代わりに、プリミティブ値が食い違う明白なケースだけを
        検知して警告する。
        """
        code = getattr(func, "__code__", None)
        closure = getattr(func, "__closure__", None)
        if not isinstance(code, types.CodeType) or not closure:
            return

        snapshot: dict[str, Any] = {}
        for name, cell in zip(code.co_freevars, closure):
            try:
                value = cell.cell_contents
            except ValueError:  # まだ値が束縛されていないセル
                continue
            if isinstance(value, _PRIMITIVE_TYPES):
                snapshot[name] = value

        key = (code, version)
        with self._closure_lock:
            previous = self._closure_snapshots.get(key)
            if previous is None:
                self._closure_snapshots[key] = snapshot
                return

        differing = sorted(
            name
            for name in snapshot.keys() & previous.keys()
            if type(snapshot[name]) is not type(previous[name])
            or snapshot[name] != previous[name]
        )
        if differing:
            warnings.warn(
                f"'{self._get_func_identifier(func)}' was marked more than once "
                f"with different closure values for {differing}. These functions "
                "share one cache entry per argument set because function identity "
                "is 'module.qualname' + version. Pass the value as an argument or "
                "use a distinct `version=` for each.",
                AmbiguousFunctionIdentityWarning,
                stacklevel=4,
            )

    def _trigger_auto_eviction(self) -> None:
        if self.gc_probability <= 0.0:
            return
        if random.random() >= self.gc_probability:
            return

        with self._eviction_guard_lock:
            if self._eviction_running:
                return
            now = time.monotonic()
            if now - self._last_eviction_time < 60.0:
                return
            self._eviction_running = True

        logger.debug(f"Triggering auto-eviction (gc_probability: {self.gc_probability})")

        with self._futures_lock:
            pending_futures = list(self._active_futures)

        def _run_clean_safe():
            try:
                self.maintenance.clean_garbage(orphan_grace_seconds=60.0)
            except Exception as e:
                logger.error(f"Auto-eviction failed: {e}", exc_info=True)

        def _clear_eviction_flag():
            with self._eviction_guard_lock:
                self._last_eviction_time = time.monotonic()
                self._eviction_running = False

        try:
            bg_loop, executor = self._ensure_bg_resources()

            async def _run_clean_coro():
                loop = asyncio.get_running_loop()
                if pending_futures:
                    await asyncio.wait(
                        [asyncio.wrap_future(f) for f in pending_futures],
                        timeout=self._flush_timeout,
                    )
                await loop.run_in_executor(executor, _run_clean_safe)

            future = bg_loop.submit(_run_clean_coro())
            if future:
                self._track_future(future)
                future.add_done_callback(lambda f: _clear_eviction_flag())
            else:
                _clear_eviction_flag()
        except BaseException:
            # KeyboardInterrupt 等でもフラグを確実にクリアし、
            # 以降の eviction がスキップされ続けるのを防ぐ。
            _clear_eviction_flag()

    def _resolve_key_fn(
        self,
        func: Callable,
        keygen: Optional[Union[Callable, KeyGenPolicy]] = None,
        input_key_fn: Optional[Union[Callable, KeyGenPolicy]] = None,
    ) -> Optional[Callable]:
        if keygen is not None and input_key_fn is not None:
            raise IncompatibleProviderError("Cannot specify both 'keygen' and 'input_key_fn'.")
        if input_key_fn is not None:
            warnings.warn("`input_key_fn` is deprecated, use `keygen` instead.", DeprecationWarning, stacklevel=3)
        target = keygen or input_key_fn
        if isinstance(target, KeyGenPolicy):
            return target.bind(func)
        if target is None:
            # 既定: 引数をシグネチャに束縛し、既定値を適用してからキーにする。
            # `f(3)` / `f(x=3)` / 既定値を省略した呼び出しが同じキーになる (ADR-059)。
            try:
                return KeyGenPolicy({}).bind(func)
            except (TypeError, ValueError):
                # シグネチャを取得できない callable (一部の組み込み関数など)。
                # 位置引数・キーワード引数をそのままキーにする方式へフォールバックする。
                return None
        return target

    def register(
        self,
        code: int,
        encoder: Callable[[T], Any],
        decoder: Optional[Callable[[Any], T]] = None,
        decoder_factory: Optional[Callable[[Type[T]], Callable[[Any], T]]] = None,
    ) -> Callable[[Type[T]], Type[T]]:
        """カスタム型をシリアライザに登録するためのデコレータ。

        `decoder` または `decoder_factory` のいずれかを必ず提供する必要があります。

        Args:
            code (int): カスタム型の一意な識別コード。
            encoder (Callable[[T], Any]): カスタム型オブジェクトからシリアライズ可能な形式（辞書など）に変換する関数。
            decoder (Optional[Callable[[Any], T]], optional): デシリアライズ時にデータをカスタム型オブジェクトに復元する関数。
            decoder_factory (Optional[Callable[[Type[T]], Callable[[Any], T]]], optional): 型に基づいてデコーダ関数を生成するファクトリ関数。

        Returns:
            Callable[[Type[T]], Type[T]]: クラスデコレータ。

        Raises:
            IncompatibleProviderError: `decoder` と `decoder_factory` の両方が未指定の場合に発生。
        """
        if decoder is None and decoder_factory is None:
            raise IncompatibleProviderError(
                "Must provide either `decoder` or `decoder_factory`."
            )

        def decorator(cls: Type) -> Type:
            actual_decoder = decoder
            if decoder_factory:
                actual_decoder = decoder_factory(cls)

            if actual_decoder is None:
                raise ValueError("Decoder resolution failed.")

            self.register_type(cls, code, encoder, actual_decoder)
            return cls

        return decorator

    def register_type(
        self,
        type_class: Type[T],
        code: int,
        encoder: Callable[[T], Any],
        decoder: Callable[[Any], T],
    ):
        """カスタム型を直接シリアライザに登録する。

        Args:
            type_class (Type[T]): 登録するカスタム型のクラス。
            code (int): カスタム型の一意な識別コード。
            encoder (Callable[[T], Any]): エンコーダ関数。
            decoder (Callable[[Any], T]): デコーダ関数。

        Raises:
            NotImplementedError: 現在のシリアライザが型登録をサポートしていない場合。
        """
        if isinstance(self.cache.serializer, TypeRegistryProtocol):
            self.cache.serializer.register(type_class, code, encoder, decoder)
        else:
            raise NotImplementedError(
                "Current serializer does not support type registration."
            )

    @staticmethod
    def _dispatch_hooks(
        hooks: Optional[Sequence[HookBase]], method_name: str, context: Any
    ) -> None:
        if not hooks:
            return
        for hook in hooks:
            try:
                getattr(hook, method_name)(context)
            except Exception as e:
                logger.error(
                    f"Error in hook '{type(hook).__name__}.{method_name}': {e}",
                    exc_info=True,
                )

    async def _dispatch_hooks_async(
        self,
        hooks: Optional[Sequence[HookBase]],
        method_name: str,
        context: Any,
        loop: asyncio.AbstractEventLoop,
        executor: Executor,
    ) -> None:
        if not hooks:
            return
        await loop.run_in_executor(
            executor, self._dispatch_hooks, hooks, method_name, context
        )

    # --- Core Logic ---

    def _resolve_settings(
        self,
        save_blob: bool | None,
        version: str | None,
        content_type: str | ContentType | None,
        save_sync: bool | None,
    ) -> tuple[bool | None, str | None, str | None, bool]:
        return (
            save_blob,
            version,
            content_type,
            (save_sync if save_sync is not None else self._save_sync),
        )

    def _prepare_execution(
        self,
        func: Callable,
        args: tuple,
        kwargs: dict,
        save_blob: bool | None,
        effective_key_fn: Optional[Callable],
        version: str | None,
        content_type: Optional[str | ContentType],
        save_sync: bool | None,
        hooks: Optional[Sequence[HookBase]],
    ) -> _ExecutionContext:
        s_blob, s_ver, s_ct, s_save_sync = self._resolve_settings(
            save_blob, version, content_type, save_sync
        )
        func_identifier = self._get_func_identifier(func)
        iid, ck = self.cache.make_cache_key(
            func_identifier, args, kwargs, effective_key_fn, s_ver
        )
        return _ExecutionContext(
            s_blob,
            s_ver,
            s_ct,
            s_save_sync,
            func_identifier,
            iid,
            ck,
            dict(kwargs) if hooks else kwargs,
        )

    def _build_cache_hit_context(
        self,
        func_name: str,
        input_id: str,
        cache_key: str,
        args: tuple,
        hook_kwargs: dict,
        result: Any,
        version: str | None,
    ) -> CacheHitContext:
        return CacheHitContext(
            func_name=func_name,
            input_id=str(input_id),
            cache_key=cache_key,
            args=args,
            kwargs=hook_kwargs,
            result=result,
            version=version,
        )

    def _build_save_kwargs(
        self,
        cache_key: str,
        func: Callable,
        func_identifier: str,
        input_id: str,
        version: str | None,
        result: Any,
        content_type: str | None,
        save_blob: bool | None,
        serializer: Optional[SerializerProtocol],
        retention: RetentionSpec,
    ) -> dict:
        expires_at = self.cache.calculate_expires_at(
            func_identifier, func.__name__, retention
        )
        return {
            "cache_key": cache_key,
            "func_name": func.__name__,
            "func_identifier": func_identifier,
            "input_id": str(input_id),
            "version": version,
            "result": result,
            "content_type": content_type,
            "save_blob": save_blob,
            "serializer": serializer,
            "expires_at": expires_at,
        }

    def _restore_or_miss(
        self, restorer: Optional[Restorer], value: Any, func_identifier: str
    ) -> Any:
        """キャッシュから読んだ値を、戻り値アノテーションの型へ復元する。

        復元できない場合 (保存後にクラス定義が変わった等) は CACHE_MISS を返し、
        呼び出し元に再実行させる。
        """
        if restorer is None or value is CACHE_MISS:
            return value
        try:
            return restorer(value)
        except Exception as e:
            logger.warning(
                "A cached value for '%s' could not be restored to its annotated "
                "return type and is treated as a cache miss: %s",
                func_identifier,
                e,
            )
            return CACHE_MISS

    def _get_cached(
        self,
        cache_key: str,
        func_identifier: str,
        serializer: Optional[SerializerProtocol],
        restorer: Optional[Restorer],
    ) -> Any:
        cached = self.cache.get(cache_key, serializer)
        return self._restore_or_miss(restorer, cached, func_identifier)

    def _herd_result(
        self, restorer: Optional[Restorer], value: Any, func_identifier: str
    ) -> Any:
        """Herd の待機者が受け取った値を復元する (復元は冪等)。"""
        restored = self._restore_or_miss(restorer, value, func_identifier)
        return value if restored is CACHE_MISS else restored

    def _encode_for_save(
        self,
        func: Callable,
        ctx: _ExecutionContext,
        res: Any,
        serializer: Optional[SerializerProtocol],
        retention: RetentionSpec,
        restorer: Optional[Restorer],
    ) -> tuple[Any, Optional[dict]]:
        """実行結果を保存形式へ変換し、(呼び出し元へ返す値, 保存用の引数) を返す。

        呼び出し元へ返す値は、**保存するバイト列から復元した値**である。
        初回の呼び出しと、2 回目以降 (キャッシュヒット) とで、同じ値が返る
        ことを保証するため (ADR-059)。

        保存できない値だった場合は保存エラーとして扱う。``save_sync=True`` なら
        例外を送出し、そうでなければ通知したうえで ``(res, None)`` を返す
        (保存はスキップされ、関数の戻り値がそのまま返る)。
        """
        save_kwargs: dict = {
            "func_name": func.__name__,
            "cache_key": ctx.cache_key,
            "input_id": str(ctx.input_id),
            "version": ctx.version,
            "result": res,
        }
        try:
            save_kwargs = self._build_save_kwargs(
                ctx.cache_key,
                func,
                ctx.func_identifier,
                ctx.input_id,
                ctx.version,
                res,
                ctx.content_type,
                ctx.save_blob,
                serializer,
                retention,
            )
            use_serializer = serializer or self.cache.serializer
            data = use_serializer.dumps(res)
            value = use_serializer.loads(data)
            if restorer is not None:
                value = restorer(value)
            save_kwargs["data_bytes"] = data
            return value, save_kwargs
        except Exception as e:
            self._handle_save_error(e, save_kwargs)
            if ctx.save_sync:
                raise
            return res, None

    def _persist_result_sync(self, save_sync: bool, save_kwargs: dict) -> None:
        if save_sync:
            try:
                self.cache.set(**save_kwargs)
            except Exception as e:
                self._handle_save_error(e, save_kwargs)
                raise
        else:
            try:
                self._submit_background_save(**save_kwargs)
            except Exception as e:
                self._handle_save_error(e, save_kwargs)
                raise

    async def _persist_result_async(self, save_sync: bool, save_kwargs: dict) -> None:
        if save_sync:
            try:
                bg_loop, exec_pool = self._ensure_bg_resources()
                coro = self._save_result_async(
                    executor=exec_pool, safe=False, **save_kwargs
                )
                future = bg_loop.submit(coro)
                if future is None:
                    self._notify_save_discarded(save_kwargs)
                    raise RuntimeError(
                        f"Cache save for '{save_kwargs.get('func_name')}' "
                        "was discarded because the background loop is shutting down."
                    )
                else:
                    await asyncio.wrap_future(future)
            except Exception as e:
                self._handle_save_error(e, save_kwargs)
                raise
        else:
            try:
                self._submit_background_save(**save_kwargs)
            except Exception as e:
                self._handle_save_error(e, save_kwargs)
                raise

    def _on_unkeyable(self, func: Callable, err: KeyGenerationError) -> None:
        """キャッシュキーを生成できなかった呼び出しの扱いを決める。

        誤った結果を返すくらいならキャッシュしない、という方針 (ADR-055)。
        ``strict_keys=True`` なら例外を送出し、そうでなければ警告を出して
        呼び出し元にキャッシュなしでの実行を続けさせる。フックと
        Thundering Herd 保護はキャッシュキーを前提とするため適用されない。
        """
        if self._strict_keys:
            raise err
        identifier = self._get_func_identifier(func)
        message = (
            f"Caching was bypassed for a call to '{identifier}' because no stable "
            f"cache key could be derived: {err}"
        )
        # ログは関数ごとに初回のみ WARNING とし、以降は DEBUG に落とす。
        # ループ内で繰り返し呼ばれたときにログを埋め尽くさないため。
        # (warnings.warn 側は Python の既定フィルタが呼び出し箇所ごとに重複を抑止する)
        with self._closure_lock:
            first_time = identifier not in self._bypass_logged
            self._bypass_logged.add(identifier)
        logger.log(logging.WARNING if first_time else logging.DEBUG, message)
        # stacklevel=4: _on_unkeyable ← _execute_* ← wrapper ← ユーザーの呼び出し箇所
        warnings.warn(message, CacheBypassWarning, stacklevel=4)

    def _execute_sync(
        self,
        func: Callable,
        args: tuple,
        kwargs: dict,
        save_blob: bool | None,
        effective_key_fn: Optional[Callable],
        version: str | None,
        content_type: Optional[str | ContentType],
        serializer: Optional[SerializerProtocol],
        retention: RetentionSpec,
        save_sync: bool | None,
        hooks: Optional[Sequence[HookBase]] = None,
        restorer: Optional[Restorer] = None,
    ) -> Any:
        try:
            ctx = self._prepare_execution(
                func,
                args,
                kwargs,
                save_blob,
                effective_key_fn,
                version,
                content_type,
                save_sync,
                hooks,
            )
        except ArgumentBindingError:
            # 引数の過不足など。元の関数に Python 本来の TypeError を出させる。
            return func(*args, **kwargs)
        except KeyGenerationError as e:
            self._on_unkeyable(func, e)
            return func(*args, **kwargs)
        self._dispatch_hooks(
            hooks,
            "pre_execute",
            PreExecuteContext(
                func.__name__, str(ctx.input_id), ctx.cache_key, args, ctx.hook_kwargs
            ),
        )
        cached = self._get_cached(
            ctx.cache_key, ctx.func_identifier, serializer, restorer
        )
        if cached is not CACHE_MISS:
            self._dispatch_hooks(
                hooks,
                "on_cache_hit",
                self._build_cache_hit_context(
                    func.__name__,
                    ctx.input_id,
                    ctx.cache_key,
                    args,
                    ctx.hook_kwargs,
                    cached,
                    ctx.version,
                ),
            )
            return cached

        with self.cache.herd_sync(ctx.cache_key, serializer) as herd:
            if not herd.is_executor:
                if herd.is_error:
                    raise herd.result
                shared = self._herd_result(restorer, herd.result, ctx.func_identifier)
                self._dispatch_hooks(
                    hooks,
                    "on_cache_hit",
                    self._build_cache_hit_context(
                        func.__name__,
                        ctx.input_id,
                        ctx.cache_key,
                        args,
                        ctx.hook_kwargs,
                        shared,
                        ctx.version,
                    ),
                )
                return shared

            try:
                raw = func(*args, **kwargs)
                # 保存形式から復元した値を返す。初回とキャッシュヒット時で
                # 同じ値になることを保証する (ADR-059)。
                res, save_kwargs = self._encode_for_save(
                    func, ctx, raw, serializer, retention, restorer
                )
                self._dispatch_hooks(
                    hooks,
                    "on_cache_miss",
                    CacheMissContext(
                        func.__name__,
                        str(ctx.input_id),
                        ctx.cache_key,
                        args,
                        ctx.hook_kwargs,
                        res,
                        ctx.version,
                    ),
                )
                herd.result_box.append((True, res))

                # 同期モード(save_sync=True)の場合はキャッシュ保存エラーを伝播させる
                if save_kwargs is not None:
                    try:
                        self._persist_result_sync(ctx.save_sync, save_kwargs)
                    except Exception as e:
                        if ctx.save_sync:
                            raise
                        logger.error(f"Failed to submit background cache save, but execution succeeded: {e}")

                return res

            except BaseException as e:
                # 待機者と共有するのは通常の例外 (Exception) だけ。
                # CancelledError / KeyboardInterrupt / SystemExit は「この実行者が
                # 中断された」ことを表すもので、関数の結果ではない。共有すると、
                # 1 件のキャンセルが同じキーを待つ無関係な呼び出しすべてに伝染する。
                # result_box を空のままにすると、待機者は起床して自分で再実行する。
                if not herd.result_box and isinstance(e, Exception):
                    herd.result_box.append((False, e))
                raise
            finally:
                self._trigger_auto_eviction()

    # --- Streaming (ADR-060) ---------------------------------------------

    def _get_cached_stream(
        self,
        cache_key: str,
        func_identifier: str,
        serializer: Optional[SerializerProtocol],
        restorer: Optional[Restorer],
    ) -> Any:
        """保存済みのストリーム (要素のリスト) を取得し、各要素を復元する。"""
        cached = self.cache.get(cache_key, serializer)
        if cached is CACHE_MISS:
            return CACHE_MISS
        if not isinstance(cached, list):
            logger.warning(
                "The cached value for stream '%s' is not a list of items and is "
                "treated as a cache miss.",
                func_identifier,
            )
            return CACHE_MISS
        if restorer is None:
            return cached
        items = []
        for item in cached:
            restored = self._restore_or_miss(restorer, item, func_identifier)
            if restored is CACHE_MISS:
                return CACHE_MISS
            items.append(restored)
        return items

    def _stream_item(
        self,
        raw: Any,
        func: Callable,
        ctx: _ExecutionContext,
        serializer: Optional[SerializerProtocol],
        restorer: Optional[Restorer],
    ) -> tuple[Any, bool]:
        """ストリームの 1 要素を、再生時と同じ値に揃える。

        Returns:
            (呼び出し元へ流す値, 保存可能か)。保存できない要素だった場合、
            ``save_sync=True`` なら例外を送出し、そうでなければ通知したうえで
            ``(raw, False)`` を返す (以降、このストリームは保存されない)。
        """
        try:
            use_serializer = serializer or self.cache.serializer
            value = use_serializer.loads(use_serializer.dumps(raw))
            if restorer is not None:
                value = restorer(value)
            return value, True
        except Exception as e:
            self._handle_save_error(
                e,
                {
                    "func_name": func.__name__,
                    "cache_key": ctx.cache_key,
                    "input_id": str(ctx.input_id),
                    "version": ctx.version,
                    "result": raw,
                },
            )
            if ctx.save_sync:
                raise
            return raw, False

    def _stream_save_kwargs(
        self,
        func: Callable,
        ctx: _ExecutionContext,
        raw_items: list,
        serializer: Optional[SerializerProtocol],
        retention: RetentionSpec,
    ) -> dict:
        save_kwargs = self._build_save_kwargs(
            ctx.cache_key,
            func,
            ctx.func_identifier,
            ctx.input_id,
            ctx.version,
            raw_items,
            ctx.content_type,
            ctx.save_blob,
            serializer,
            retention,
        )
        use_serializer = serializer or self.cache.serializer
        save_kwargs["data_bytes"] = use_serializer.dumps(raw_items)
        return save_kwargs

    def _execute_stream_sync(
        self,
        func: Callable,
        args: tuple,
        kwargs: dict,
        save_blob: bool | None,
        effective_key_fn: Optional[Callable],
        version: str | None,
        content_type: Optional[str | ContentType],
        serializer: Optional[SerializerProtocol],
        retention: RetentionSpec,
        save_sync: bool | None,
        hooks: Optional[Sequence[HookBase]] = None,
        restorer: Optional[Restorer] = None,
    ) -> Iterator[Any]:
        """ジェネレータ関数の実行エンジン。

        キャッシュミス時は、元のジェネレータの要素を呼び出し元へ流しながら蓄積し、
        **最後まで正常に読み切られた場合にのみ**保存する。例外や途中での打ち切り
        (break / close) では保存しない。不完全な応答を完全な応答として
        キャッシュしないため。キャッシュヒット時は、保存した要素を順に再生する。

        Thundering Herd 保護は適用しない (同時に来た同一の呼び出しは、それぞれ実行される)。
        """
        try:
            ctx = self._prepare_execution(
                func,
                args,
                kwargs,
                save_blob,
                effective_key_fn,
                version,
                content_type,
                save_sync,
                hooks,
            )
        except ArgumentBindingError:
            yield from func(*args, **kwargs)
            return
        except KeyGenerationError as e:
            self._on_unkeyable(func, e)
            yield from func(*args, **kwargs)
            return

        self._dispatch_hooks(
            hooks,
            "pre_execute",
            PreExecuteContext(
                func.__name__, str(ctx.input_id), ctx.cache_key, args, ctx.hook_kwargs
            ),
        )
        cached = self._get_cached_stream(
            ctx.cache_key, ctx.func_identifier, serializer, restorer
        )
        if cached is not CACHE_MISS:
            self._dispatch_hooks(
                hooks,
                "on_cache_hit",
                self._build_cache_hit_context(
                    func.__name__,
                    ctx.input_id,
                    ctx.cache_key,
                    args,
                    ctx.hook_kwargs,
                    cached,
                    ctx.version,
                ),
            )
            yield from cached
            return

        try:
            raw_items: list = []
            items: list = []
            saveable = True
            source = func(*args, **kwargs)
            try:
                for raw in source:
                    value = raw
                    if saveable:
                        value, saveable = self._stream_item(
                            raw, func, ctx, serializer, restorer
                        )
                    raw_items.append(raw)
                    items.append(value)
                    yield value
            finally:
                close = getattr(source, "close", None)
                if close is not None:
                    close()

            # ここに到達するのは、ストリームが最後まで正常に読み切られた場合のみ。
            self._dispatch_hooks(
                hooks,
                "on_cache_miss",
                CacheMissContext(
                    func.__name__,
                    str(ctx.input_id),
                    ctx.cache_key,
                    args,
                    ctx.hook_kwargs,
                    items,
                    ctx.version,
                ),
            )
            if saveable:
                try:
                    save_kwargs = self._stream_save_kwargs(
                        func, ctx, raw_items, serializer, retention
                    )
                    self._persist_result_sync(ctx.save_sync, save_kwargs)
                except Exception as e:
                    if ctx.save_sync:
                        raise
                    logger.error(f"Failed to save the stream to the cache, but it completed: {e}")
        finally:
            self._trigger_auto_eviction()

    async def _execute_stream_async(
        self,
        func: Callable,
        args: tuple,
        kwargs: dict,
        save_blob: bool | None,
        effective_key_fn: Optional[Callable],
        version: str | None,
        content_type: Optional[str | ContentType],
        serializer: Optional[SerializerProtocol],
        retention: RetentionSpec,
        save_sync: bool | None,
        hooks: Optional[Sequence[HookBase]] = None,
        restorer: Optional[Restorer] = None,
    ) -> AsyncGenerator[Any, None]:
        """非同期ジェネレータ関数の実行エンジン (`_execute_stream_sync` の非同期版)。"""
        try:
            ctx = self._prepare_execution(
                func,
                args,
                kwargs,
                save_blob,
                effective_key_fn,
                version,
                content_type,
                save_sync,
                hooks,
            )
        except (ArgumentBindingError, KeyGenerationError) as e:
            if isinstance(e, KeyGenerationError):
                self._on_unkeyable(func, e)
            async with aclosing(func(*args, **kwargs)) as passthrough:
                async for item in passthrough:
                    yield item
            return

        loop = asyncio.get_running_loop()
        _, executor = self._ensure_bg_resources()
        await self._dispatch_hooks_async(
            hooks,
            "pre_execute",
            PreExecuteContext(
                func.__name__, str(ctx.input_id), ctx.cache_key, args, ctx.hook_kwargs
            ),
            loop,
            executor,
        )
        cached = await loop.run_in_executor(
            executor,
            self._get_cached_stream,
            ctx.cache_key,
            ctx.func_identifier,
            serializer,
            restorer,
        )
        if cached is not CACHE_MISS:
            await self._dispatch_hooks_async(
                hooks,
                "on_cache_hit",
                self._build_cache_hit_context(
                    func.__name__,
                    ctx.input_id,
                    ctx.cache_key,
                    args,
                    ctx.hook_kwargs,
                    cached,
                    ctx.version,
                ),
                loop,
                executor,
            )
            for item in cached:
                yield item
            return

        try:
            raw_items: list = []
            items: list = []
            saveable = True
            async with aclosing(func(*args, **kwargs)) as source:
                async for raw in source:
                    value = raw
                    if saveable:
                        # 要素は小さい想定のため、ループ上でそのまま変換する
                        value, saveable = self._stream_item(
                            raw, func, ctx, serializer, restorer
                        )
                    raw_items.append(raw)
                    items.append(value)
                    yield value

            await self._dispatch_hooks_async(
                hooks,
                "on_cache_miss",
                CacheMissContext(
                    func.__name__,
                    str(ctx.input_id),
                    ctx.cache_key,
                    args,
                    ctx.hook_kwargs,
                    items,
                    ctx.version,
                ),
                loop,
                executor,
            )
            if saveable:
                try:
                    save_kwargs = await loop.run_in_executor(
                        executor,
                        self._stream_save_kwargs,
                        func,
                        ctx,
                        raw_items,
                        serializer,
                        retention,
                    )
                    await self._persist_result_async(ctx.save_sync, save_kwargs)
                except Exception as e:
                    if ctx.save_sync:
                        raise
                    logger.error(f"Failed to save the stream to the cache, but it completed: {e}")
        finally:
            self._trigger_auto_eviction()

    async def _execute_async(
        self,
        func: Callable,
        args: tuple,
        kwargs: dict,
        save_blob: bool | None,
        effective_key_fn: Optional[Callable],
        version: str | None,
        content_type: Optional[str | ContentType],
        serializer: Optional[SerializerProtocol],
        retention: RetentionSpec,
        save_sync: bool | None,
        hooks: Optional[Sequence[HookBase]] = None,
        restorer: Optional[Restorer] = None,
    ) -> Any:
        try:
            ctx = self._prepare_execution(
                func,
                args,
                kwargs,
                save_blob,
                effective_key_fn,
                version,
                content_type,
                save_sync,
                hooks,
            )
        except ArgumentBindingError:
            return await func(*args, **kwargs)
        except KeyGenerationError as e:
            self._on_unkeyable(func, e)
            return await func(*args, **kwargs)
        loop = asyncio.get_running_loop()
        _, executor = self._ensure_bg_resources()
        await self._dispatch_hooks_async(
            hooks,
            "pre_execute",
            PreExecuteContext(
                func.__name__, str(ctx.input_id), ctx.cache_key, args, ctx.hook_kwargs
            ),
            loop,
            executor,
        )
        cached = await loop.run_in_executor(
            executor,
            self._get_cached,
            ctx.cache_key,
            ctx.func_identifier,
            serializer,
            restorer,
        )
        if cached is not CACHE_MISS:
            await self._dispatch_hooks_async(
                hooks,
                "on_cache_hit",
                self._build_cache_hit_context(
                    func.__name__,
                    ctx.input_id,
                    ctx.cache_key,
                    args,
                    ctx.hook_kwargs,
                    cached,
                    ctx.version,
                ),
                loop,
                executor,
            )
            return cached

        async with self.cache.herd_async(
            ctx.cache_key, serializer, loop, executor
        ) as herd:
            if not herd.is_executor:
                if herd.is_error:
                    raise herd.result
                shared = self._herd_result(restorer, herd.result, ctx.func_identifier)
                await self._dispatch_hooks_async(
                    hooks,
                    "on_cache_hit",
                    self._build_cache_hit_context(
                        func.__name__,
                        ctx.input_id,
                        ctx.cache_key,
                        args,
                        ctx.hook_kwargs,
                        shared,
                        ctx.version,
                    ),
                    loop,
                    executor,
                )
                return shared

            try:
                raw = await func(*args, **kwargs)
                # シリアライズと復元は CPU 処理なので、イベントループを塞がないよう
                # エグゼキュータで行う。
                res, save_kwargs = await loop.run_in_executor(
                    executor,
                    self._encode_for_save,
                    func,
                    ctx,
                    raw,
                    serializer,
                    retention,
                    restorer,
                )
                await self._dispatch_hooks_async(
                    hooks,
                    "on_cache_miss",
                    CacheMissContext(
                        func.__name__,
                        str(ctx.input_id),
                        ctx.cache_key,
                        args,
                        ctx.hook_kwargs,
                        res,
                        ctx.version,
                    ),
                    loop,
                    executor,
                )
                herd.result_box.append((True, res))

                # 同期モード(save_sync=True)の場合はキャッシュ保存エラーを伝播させる
                if save_kwargs is not None:
                    try:
                        await self._persist_result_async(ctx.save_sync, save_kwargs)
                    except Exception as e:
                        if ctx.save_sync:
                            raise
                        logger.error(f"Failed to persist cache asynchronously, but execution succeeded: {e}")

                return res

            except BaseException as e:
                # 待機者と共有するのは通常の例外 (Exception) だけ。
                # CancelledError / KeyboardInterrupt / SystemExit は「この実行者が
                # 中断された」ことを表すもので、関数の結果ではない。共有すると、
                # 1 件のキャンセルが同じキーを待つ無関係な呼び出しすべてに伝染する。
                # result_box を空のままにすると、待機者は起床して自分で再実行する。
                if not herd.result_box and isinstance(e, Exception):
                    herd.result_box.append((False, e))
                raise
            finally:
                self._trigger_auto_eviction()

    def _handle_save_error(self, err: BaseException | Exception, save_kwargs: dict) -> None:
        logger.error(
            f"Cache save failed for '{save_kwargs.get('func_name')}': {err}",
            exc_info=True,
        )
        if self.on_save_error:
            try:
                import sys

                res = save_kwargs.get("result")
                self.on_save_error(
                    err,
                    SaveErrorContext(
                        func_name=save_kwargs.get("func_name", "unknown"),
                        cache_key=save_kwargs.get("cache_key", ""),
                        input_id=save_kwargs.get("input_id", ""),
                        version=save_kwargs.get("version"),
                        content_type=save_kwargs.get("content_type"),
                        save_blob=save_kwargs.get("save_blob"),
                        expires_at=save_kwargs.get("expires_at"),
                        result_type=type(res).__name__,
                        result_size=sys.getsizeof(res) if res is not None else None,
                    ),
                )
            except Exception:
                logger.error(
                    "Error occurred within the 'on_save_error' callback",
                    exc_info=True,
                )

    def _notify_save_discarded(self, save_kwargs: dict) -> None:
        msg = f"Background save for '{save_kwargs.get('func_name')}' discarded during shutdown."
        logger.warning(msg)
        warnings.warn(msg, ResourceWarning)
        self._handle_save_error(RuntimeError(msg), save_kwargs)

    def _submit_background_save(self, **save_kwargs) -> None:
        bg_loop, executor = self._ensure_bg_resources()
        coro = self._save_result_async(executor=executor, **save_kwargs)
        future = bg_loop.submit(coro)
        if future:
            self._track_future(future)
        else:
            self._notify_save_discarded(save_kwargs)

    async def _save_result_async(
        self, /, executor: Executor, safe: bool = True, **kwargs
    ) -> None:
        loop = asyncio.get_running_loop()
        target = (lambda **kw: self._save_result_safe(**kw)) if safe else self.cache.set
        try:
            await loop.run_in_executor(executor, functools.partial(target, **kwargs))
        except (asyncio.CancelledError, RuntimeError) as e:
            # Executor might be forcibly shut down during program exit or Spot.shutdown(save_sync=False)
            msg = f"Background save for '{kwargs.get('func_name')}' cancelled during shutdown."
            logger.warning(msg)
            self._handle_save_error(e, kwargs)
            if not safe:
                raise

    def _save_result_safe(self, **kwargs):
        try:
            self.cache.set(**kwargs)
        except Exception as e:
            self._handle_save_error(e, kwargs)

    def consume(
        self, cost: Union[int, Callable] = 1
    ) -> Callable[[Callable[P, R]], Callable[P, R]]:
        """関数実行前にレートリミッターのトークンを消費するデコレータ。

        Args:
            cost (Union[int, Callable], optional): 消費するコスト。整数、または実行時の引数を受け取りコストを計算する関数を指定可能。デフォルトは1。

        Returns:
            Callable: デコレートされた関数。
        """
        def decorator(func: Any) -> Any:
            is_async = inspect.iscoroutinefunction(func)

            # ジェネレータ関数は、ラップ後もジェネレータ関数のままにする。
            # (`mark` がストリーミングとして扱えるように。トークンの消費は、
            #  最初の要素が要求された時点で行われる)
            if inspect.isgeneratorfunction(func):

                @functools.wraps(func)
                def gen_wrapper(*args, **kwargs):
                    self.limiter.consume(
                        cost(*args, **kwargs) if callable(cost) else cost
                    )
                    yield from func(*args, **kwargs)

                return gen_wrapper

            if inspect.isasyncgenfunction(func):

                @functools.wraps(func)
                async def agen_wrapper(*args, **kwargs):
                    await self.limiter.consume_async(
                        cost(*args, **kwargs) if callable(cost) else cost
                    )
                    async with aclosing(func(*args, **kwargs)) as stream:
                        async for item in stream:
                            yield item

                return agen_wrapper

            @functools.wraps(func)
            def sync_wrapper(*args, **kwargs):
                self.limiter.consume(cost(*args, **kwargs) if callable(cost) else cost)
                return func(*args, **kwargs)

            @functools.wraps(func)
            async def async_wrapper(*args, **kwargs):
                await self.limiter.consume_async(
                    cost(*args, **kwargs) if callable(cost) else cost
                )
                return await func(*args, **kwargs)

            return async_wrapper if is_async else sync_wrapper

        return decorator

    @overload
    def mark(self, _func: Callable[P, R]) -> Callable[P, R]: ...

    @overload
    def mark(
        self,
        *,
        save_blob: Optional[bool] = None,
        keygen: Optional[Union[Callable, KeyGenPolicy]] = None,
        input_key_fn: Optional[Union[Callable, KeyGenPolicy]] = None,
        version: str | None = None,
        content_type: Optional[str | ContentType] = None,
        serializer: Optional[SerializerProtocol] = None,
        save_sync: Optional[bool] = None,
        retention: RetentionSpec = None,
        hooks: Optional[Sequence[HookBase]] = None,
    ) -> Callable[[Callable[P, R]], Callable[P, R]]: ...

    def mark(
        self,
        _func: Optional[Callable] = None,
        *,
        save_blob: Optional[bool] = None,
        keygen: Optional[Union[Callable, KeyGenPolicy]] = None,
        input_key_fn: Optional[Union[Callable, KeyGenPolicy]] = None,
        version: str | None = None,
        content_type: Optional[str | ContentType] = None,
        serializer: Optional[SerializerProtocol] = None,
        save_sync: Optional[bool] = None,
        retention: RetentionSpec = None,
        hooks: Optional[Sequence[HookBase]] = None,
        wait: Any = _UNSET,
    ) -> Any:
        """関数を修飾し、実行結果のキャッシュ機能とメタデータ管理を追加するデコレータ。

        関数の実行結果は、引数とその他の設定から計算されたキャッシュキーに基づいて保存・再利用されます。

        オプションはすべてキーワード専用で、未知の名前を渡すと ``TypeError`` になります
        （綴り間違いが黙って無視されることはありません）。

        Args:
            _func (Optional[Callable], optional): デコレート対象の関数。
            save_blob (Optional[bool], optional): 大きな戻り値をBlobストレージに保存するかどうか。
            keygen (Optional[Union[Callable, KeyGenPolicy]], optional): キャッシュキーの生成ロジックを指定する。
            input_key_fn (Optional[Union[Callable, KeyGenPolicy]], optional): 非推奨。`keygen` を使用すること。
            version (Optional[str], optional): 関数のキャッシュバージョン。ロジック変更時にインクリメントすることでキャッシュを無効化できる。
            content_type (Optional[Union[str, ContentType]], optional): 戻り値のMIMEタイプ。
            serializer (Optional[SerializerProtocol], optional): この関数に適用するカスタムシリアライザ。
            save_sync (Optional[bool], optional): 保存処理を同期的に行うかどうか。
            retention (RetentionSpec, optional): キャッシュの保持ポリシー。
            hooks (Optional[Sequence[HookBase]], optional): 実行前後やキャッシュヒット時に発火するフックのリスト。
            wait: 非推奨。`save_sync` を使用すること。

        Returns:
            Any: デコレートされた関数、またはデコレータ関数。
        """
        if wait is not _UNSET:
            if save_sync is not None:
                raise IncompatibleProviderError(
                    "Cannot specify both 'save_sync' and deprecated 'wait'."
                )
            warnings.warn(
                "'wait' is deprecated, use 'save_sync' instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            save_sync = bool(wait)

        def decorator(func):
            key_fn = self._resolve_key_fn(func, keygen, input_key_fn)
            self._check_closure_ambiguity(func, version)
            is_async = inspect.iscoroutinefunction(func)
            is_gen = inspect.isgeneratorfunction(func)
            is_agen = inspect.isasyncgenfunction(func)
            # 戻り値アノテーションに従って、キャッシュ値を元の型へ復元する (ADR-059)。
            # ジェネレータ関数では、要素の型 (Iterator[T] の T) を使う。
            restorer = Restorer(func, elements=is_gen or is_agen)

            # ストリーミング (ADR-060): 流しながら蓄積し、完了したら保存、ヒット時は再生
            if is_gen:

                @functools.wraps(func)
                def gen_wrapper(*args, **kw):
                    yield from self._execute_stream_sync(
                        func,
                        args,
                        kw,
                        save_blob,
                        key_fn,
                        version,
                        content_type,
                        serializer,
                        retention,
                        save_sync,
                        hooks,
                        restorer,
                    )

                return gen_wrapper

            if is_agen:

                @functools.wraps(func)
                async def agen_wrapper(*args, **kw):
                    async with aclosing(
                        self._execute_stream_async(
                            func,
                            args,
                            kw,
                            save_blob,
                            key_fn,
                            version,
                            content_type,
                            serializer,
                            retention,
                            save_sync,
                            hooks,
                            restorer,
                        )
                    ) as stream:
                        async for item in stream:
                            yield item

                return agen_wrapper

            @functools.wraps(func)
            def sync_wrapper(*args, **kw):
                return self._execute_sync(
                    func,
                    args,
                    kw,
                    save_blob,
                    key_fn,
                    version,
                    content_type,
                    serializer,
                    retention,
                    save_sync,
                    hooks,
                    restorer,
                )

            @functools.wraps(func)
            async def async_wrapper(*args, **kw):
                return await self._execute_async(
                    func,
                    args,
                    kw,
                    save_blob,
                    key_fn,
                    version,
                    content_type,
                    serializer,
                    retention,
                    save_sync,
                    hooks,
                    restorer,
                )

            return async_wrapper if is_async else sync_wrapper

        return decorator(_func) if _func else decorator

    @overload
    def cached_run(self, __func: Callable[P, R], **kwargs: Any) -> ContextManager[Callable[P, R]]: ...

    @overload
    def cached_run(self, *funcs: *Ts, **kwargs: Any) -> ContextManager[tuple[*Ts]]: ...

    @contextmanager
    def cached_run(self, *funcs: Any, **kwargs: Any) -> Iterator[Any]:
        """コンテキストマネージャ内で一時的に関数を `mark` し、キャッシュ機能を適用する。

        デコレータを直接付与できない外部ライブラリの関数などをキャッシュする際に使用します。

        Args:
            *funcs (Any): キャッシュ対象にする関数（複数可）。
            **kwargs: `mark` デコレータに渡すオプションパラメータ。

        Yields:
            Callable | tuple[Callable, ...]: キャッシュ機能が付与された関数。複数の場合はタプルで返る。

        Raises:
            ValidationError: 関数が1つも指定されなかった場合。
        """
        if not funcs:
            raise ValidationError(
                "At least one function must be provided to cached_run."
            )
        wrappers = [self.mark(**kwargs)(f) for f in funcs]
        yield wrappers[0] if len(wrappers) == 1 else tuple(wrappers)
