"""BeautySpot コアモジュール。

タスク管理、シリアライズ、キャッシュとストレージを含むリソース管理を行うメインクラス群を提供します。
"""
# src/beautyspot/core.py

import atexit
import asyncio
import contextvars
import copy
import dataclasses
import enum
import hashlib
import logging
import functools
import inspect
import os
import random
import sys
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
from beautyspot.limiter import LimiterProtocol, consume_all, consume_all_async
from beautyspot.types import SaveErrorContext
from beautyspot.lifecycle import (
    RetentionSpec,
    _ForeverSentinel,
    parse_retention,
)
from beautyspot.db import TaskDBCore, Flushable, Shutdownable
from beautyspot.serializer import SerializerProtocol, TypeRegistryProtocol
from beautyspot.cachekey import KeyGen, KeyGenPolicy, canonicalize
from beautyspot.restore import HIDES_CAUSE, Restorer
from beautyspot.exceptions import (
    ArgumentBindingError,
    AmbiguousFunctionIdentityWarning,
    CacheBypassWarning,
    IncompatibleProviderError,
    KeyGenerationError,
    SerializationError,
    UntypedResultWarning,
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


# スクリプトとして実行されたモジュールに付く名前。`__mp_main__` は、
# multiprocessing の spawn / forkserver で起動した子プロセスが、親の
# メインモジュールを読み込み直すときに使う名前。
_MAIN_MODULE_NAMES = ("__main__", "__mp_main__")


def _stable_module_name(module: str) -> str:
    """関数の識別子に使うモジュール名を返す (ADR-063)。

    スクリプトとして実行されたモジュールの名前は、どのファイルでも
    ``__main__`` になる。そのまま識別子に使うと、同じディレクトリにある別々の
    スクリプトが定義した同名の関数が、同じキャッシュを共有して誤った結果を
    返す。そこで ``__main__`` のときは、import したときと同じ名前を復元する。

    * ``python -m pkg.mod`` → ``pkg.mod`` (``__spec__.name``)
    * ``python path/to/script.py`` → ``script`` (ファイル名)
    * ``python dir/`` (``__main__.py`` を実行) → ``dir.__main__``

    これにより、``python a.py`` で作ったキャッシュを ``import a`` した側からも
    利用できる。ノートブックや REPL、``python -c`` のようにファイルを持たない
    場合は区別する手がかりが無いため、``__main__`` のままにする。
    """
    if module not in _MAIN_MODULE_NAMES:
        return module
    main = sys.modules.get(module)
    spec_name = getattr(getattr(main, "__spec__", None), "name", None)
    if isinstance(spec_name, str) and spec_name not in ("", *_MAIN_MODULE_NAMES):
        return spec_name
    file = getattr(main, "__file__", None)
    # 標準入力から実行した場合の `<stdin>` などは、ファイルではない。
    if isinstance(file, str) and file and not file.startswith("<"):
        stem = os.path.splitext(os.path.basename(file))[0]
        if stem == "__main__":
            parent = os.path.basename(os.path.dirname(os.path.abspath(file)))
            stem = f"{parent}.__main__" if parent else ""
        if stem:
            return stem
    return "__main__"


_NO_OWNER: Any = object()

_CONSUME_CHAIN = "__beautyspot_consume__"


def _loggable(err: BaseException) -> Any:
    """ログに出す例外情報を返す (``logger.error(..., exc_info=...)`` に渡す)。

    型への復元の失敗は、原因 (pydantic の検証エラーなど) の文面に、入力された値が
    入りうる。その場合は、原因を連鎖させない写しを渡して、ログに値が出ないように
    する。呼び出し元へ送出される例外そのものは変えない (原因は残る)。
    """
    if not getattr(err, HIDES_CAUSE, False):
        return (type(err), err, err.__traceback__)
    shown = copy.copy(err)
    shown.__traceback__ = err.__traceback__
    shown.__cause__ = None
    shown.__suppress_context__ = True
    return (type(shown), shown, shown.__traceback__)


class _ConsumeChain(NamedTuple):
    """``consume`` のラッパーが持つ、何を消費するかの情報。

    ``functools.wraps`` は関数の属性を外側のラッパーへ複製する。``mark`` のラッパーに
    複製されたものを「consume のラッパーだ」と取り違えないよう、``wrapper`` に
    この情報の持ち主を記録しておき、本人かどうかを確かめる。
    """

    wrapper: Any  # この情報を持つラッパー自身
    target: Callable  # 包まれている元の関数
    limits: tuple  # (リミッターを返す関数, cost) の組


class _HerdShared:
    """同じキーを待っている呼び出しへ、実行者が渡すもの。

    ``data`` (保存用のバイト列) があれば、待機者はそこから各自の値を読み戻す。
    無ければ (保存できない値だった場合)、``value`` をそのまま受け取る。
    """

    __slots__ = ("value", "data", "serializer")

    def __init__(self, value: Any, data: Optional[bytes], serializer: Any):
        self.value = value
        self.data = data
        self.serializer = serializer

# いま実行中のキー (キャッシュの識別子, cache_key) の集合。
#
# mark 済みの関数をもう一度 mark する (`spot.mark(marked)`、`cached_run(marked)`、
# `spot.mark(obj.marked_method)` など) と、外側と内側が同じキーになる。内側は
# 「同じキーを実行中の呼び出し」= 自分自身の完了を待ってしまい、止まる。
# 実行中のキーの内側から同じキーが呼ばれた場合は、待たずに関数を直接実行する
# (保存は外側が行う)。
#
# ContextVar なので、スレッドごと・asyncio のタスクごとに独立している。
# 実行中に作られたタスクは値を引き継ぐが、その場合も「キャッシュせずに実行する」
# だけで、結果は正しい。
_executing: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "beautyspot_executing", default=frozenset()
)


@contextmanager
def _mark_executing(key: tuple[int, str]) -> Iterator[None]:
    token = _executing.set(_executing.get() | {key})
    try:
        yield
    finally:
        _executing.reset(token)

# partial(partial(method)) のような入れ子を辿る上限 (自己参照による無限ループの防止)
_MAX_UNBIND_DEPTH = 32


class _Unbound(NamedTuple):
    """callable を「元の関数」と「あらかじめ束縛されている値」に分解したもの。

    ``func(*a, **k)`` は ``target(*pre_args, *a, **{**pre_kwargs, **k})`` と等しい。
    """

    target: Any  # 識別子・シグネチャ・戻り値アノテーションの基準になる関数
    pre_args: tuple
    pre_kwargs: dict
    owner: Any  # C 実装の束縛メソッド (`"abc".upper` など) の対象。無ければ _NO_OWNER


def _unbind(func: Any) -> _Unbound:
    """束縛メソッド・``functools.partial``・callable インスタンスを分解する (ADR-066)。

    束縛されている値は「見えない引数」である。``client_a.fetch`` と
    ``client_b.fetch`` は同じ関数 (``Client.fetch``) だが、結果は ``self`` に
    依存する。これをキーに含めないと、別のインスタンスの結果が返る。そこで、
    束縛された値を通常の引数と同じに扱う。

    * ``obj.method``            → ``Class.method`` に ``obj`` を第 1 引数として渡した呼び出し
    * ``partial(f, 1, k=2)``    → ``f`` に ``1`` と ``k=2`` を渡した呼び出し
    * ``obj`` (``__call__`` 持ち) → ``Class.__call__`` に ``obj`` を渡した呼び出し

    その結果、``@spot.mark`` をメソッド定義に付けた場合と、
    ``spot.cached_run(obj.method)`` とが、同じ識別子・同じキーになる。
    """
    target = func
    pre_args: tuple = ()
    pre_kwargs: dict = {}
    for _ in range(_MAX_UNBIND_DEPTH):
        if isinstance(target, functools.partial):
            pre_args = tuple(target.args) + pre_args
            pre_kwargs = {**target.keywords, **pre_kwargs}
            target = target.func
        elif isinstance(target, types.MethodType):
            pre_args = (target.__self__,) + pre_args
            target = target.__func__
        elif isinstance(target, (types.FunctionType, types.BuiltinFunctionType, type)):
            break
        else:
            # `functools.update_wrapper` を使ったクラス製のデコレータは、包んでいる
            # 関数として振る舞う (名前・シグネチャ・アノテーションを引き継ぐ)。
            # 関数で書いたデコレータと同じく、そのまま関数として扱う。
            if hasattr(target, "__wrapped__"):
                break
            call = getattr(type(target), "__call__", None)
            if not isinstance(call, types.FunctionType):
                break
            pre_args = (target,) + pre_args
            target = call

    owner = _NO_OWNER
    if isinstance(target, types.BuiltinFunctionType):
        bound_to = getattr(target, "__self__", None)
        # モジュールの関数 (`math.sqrt`) の __self__ はモジュール自身なので除く
        if bound_to is not None and not isinstance(bound_to, types.ModuleType):
            owner = bound_to
    return _Unbound(target, pre_args, pre_kwargs, owner)


_RESULT_NOTE = (
    "beautyspot: the function had already returned when saving failed; "
    "its return value is available as `.result` on this exception."
)


def _attach_result(err: BaseException, result: Any) -> None:
    """保存の失敗を表す例外に、関数の戻り値を ``result`` 属性として持たせる。

    例外の種類は問わない (保存できない値の `SerializationError` も、DB への
    書き込みに失敗した `sqlite3.OperationalError` も同じ)。同じ例外が複数の
    経路を通っても、最初に付けた値を保つ。
    """
    if getattr(err, "_beautyspot_has_result", False):
        return
    try:
        setattr(err, "result", result)
        setattr(err, "_beautyspot_has_result", True)
        err.add_note(_RESULT_NOTE)
    except Exception:
        # 属性を持てない例外 (__slots__ など)。元の例外をそのまま送出する。
        pass


def _lost_structure(raw: Any, value: Any) -> Optional[type]:
    """``raw`` が構造化された値で、``value`` がプレーンなデータになっていれば、元の型を返す。

    対象は pydantic モデル・dataclass・NamedTuple・Enum。`tuple` → `list` や
    `set` → `list` は対象にしない (どの関数でも起きるため、警告が読まれなくなる)。
    pydantic は import せず、属性で判定する。
    """
    if type(raw) is type(value):
        return None
    tp = type(raw)
    structured = (
        isinstance(raw, enum.Enum)
        or (dataclasses.is_dataclass(raw) and not isinstance(raw, type))
        or (isinstance(raw, tuple) and hasattr(tp, "_fields"))
        or (hasattr(tp, "model_fields") and hasattr(tp, "model_validate"))
    )
    if not structured:
        return None
    # アノテーションが基底クラスを指している場合など、別の構造化された型に
    # 復元されているなら、利用者が選んだ結果なので知らせない。
    if not isinstance(
        value, (dict, list, str, bytes, int, float, bool, type(None))
    ) or isinstance(value, enum.Enum):
        return None
    return tp


def _display_name(func: Any) -> str:
    """ログ・フック・DB の ``func_name`` に使う短い名前。

    ``functools.partial`` や callable インスタンスは ``__name__`` を持たないため、
    分解した先の関数の名前を使う。
    """
    name = getattr(_unbind(func).target, "__name__", None)
    return name if isinstance(name, str) and name else type(func).__name__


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
    通常は直接インスタンス化せず、既定の部品を組み立てる `bs.Spot(...)`（このクラスを継承した
    薄いクラス）を通じて使用することが推奨されます。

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
        herd_timeout (Optional[float], optional): 同じ引数の呼び出しが実行中のとき、
            その結果を待つ上限 (秒)。None (既定) では、実行中の呼び出しが終わるまで待つ。
            上限を超えると、待っていた側が ``TimeoutError`` を送出する (実行中の呼び出しは
            止まらない)。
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
        herd_timeout: Optional[float] = None,
    ) -> None:
        self.name = name
        self._strict_keys = strict_keys
        if herd_timeout is not None and (
            isinstance(herd_timeout, bool)
            or not isinstance(herd_timeout, (int, float))
            or not herd_timeout > 0
        ):
            raise ValueError(
                "herd_timeout must be a positive number of seconds, or None to "
                "wait until the running call finishes"
            )
        self._herd_timeout = herd_timeout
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
        self._untyped_warned: set[str] = set()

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

        スクリプトとして実行されたモジュール (``__main__``) は、import したときと
        同じ名前に読み替える (``_stable_module_name``)。別々のスクリプトの
        同名の関数が、同じキャッシュを共有しないようにするため (ADR-063)。

        lambda だけは例外で、名前がすべて ``<lambda>`` になり別々の lambda を
        区別できないため、バイトコードの要約を付加する。これにより、同じスコープで
        定義した 2 つの異なる lambda が同じキャッシュを共有して誤った結果を返す
        ことを防ぐ。

        束縛メソッド・``functools.partial``・callable インスタンスは、元の関数の
        識別子を使う (``_unbind``)。束縛されている値は、識別子ではなくキーに入る。
        """
        func = _unbind(func).target
        module = _stable_module_name(
            getattr(func, "__module__", None) or func.__class__.__module__
        )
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
        spec = keygen or input_key_fn
        if spec is not None and not isinstance(spec, KeyGenPolicy):
            # 利用者のキー関数。呼び出しの引数だけを受け取る (束縛されている値を
            # キーに含めるかどうかも含めて、利用者の責任になる)。
            return spec

        unbound = _unbind(func)
        inner: Optional[Callable]
        if spec is not None:
            inner = spec.bind(unbound.target)
        else:
            # 既定: 引数をシグネチャに束縛し、既定値を適用してからキーにする。
            # `f(3)` / `f(x=3)` / 既定値を省略した呼び出しが同じキーになる (ADR-059)。
            try:
                inner = KeyGenPolicy({}).bind(unbound.target)
            except (TypeError, ValueError):
                # シグネチャを取得できない callable (一部の組み込み関数など)。
                # 位置引数・キーワード引数をそのままキーにする方式へフォールバックする。
                inner = None

        pre_args, pre_kwargs, owner = unbound.pre_args, unbound.pre_kwargs, unbound.owner
        if not pre_args and not pre_kwargs and owner is _NO_OWNER:
            return inner  # 通常の関数 (None のときは make_cache_key が既定の方式を使う)

        # 束縛されている値を、通常の引数として渡す (ADR-066)
        def _with_bound_values(*args: Any, **kwargs: Any) -> str:
            all_args = pre_args + args
            all_kwargs = {**pre_kwargs, **kwargs} if pre_kwargs else kwargs
            if inner is not None:
                return inner(*all_args, **all_kwargs)
            return KeyGen._default(all_args, all_kwargs)

        if owner is _NO_OWNER:
            return _with_bound_values

        # C 実装の束縛メソッド (`pattern.match` など)。シグネチャに self が現れない
        # ため、対象のオブジェクトを別枠でキーに加える。
        def _with_owner(*args: Any, **kwargs: Any) -> str:
            try:
                owner_form = canonicalize(owner)
            except RecursionError as e:
                raise KeyGenerationError(
                    "Cannot derive a stable cache key: the object the method is "
                    "bound to contains a circular reference or is nested too deeply."
                ) from e
            except KeyGenerationError as e:
                raise KeyGenerationError(
                    f"The object the method is bound to: {e}"
                ) from e
            return KeyGen.hash_items(
                ["__bound__", owner_form, _with_bound_values(*args, **kwargs)]
            )

        return _with_owner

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
            func_identifier, _display_name(func), retention
        )
        return {
            "cache_key": cache_key,
            "func_name": _display_name(func),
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
                # beautyspot 自身のメッセージは値の中身を含まない。それ以外
                # (独自のデコーダが送出した例外など) は、文面に値が入りうるので
                # 種類の名前だけを出す。
                e if isinstance(e, SerializationError) else type(e).__name__,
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
        """Herd の待機者が受け取った値を、呼び出し元へ返す値にする。

        実行者が保存用のバイト列を共有している場合は、**待機者ごとに読み戻す**。
        キャッシュヒットのときと同じ経路になり、待機者はそれぞれ別のオブジェクトを
        受け取る。実行者の値をそのまま渡すと、同時に呼び出した全員が同じ
        オブジェクトを共有し、1 人の書き換えが他の全員に見える (キャッシュヒットの
        ときは毎回別のコピーが返るので、タイミングによって挙動が変わる)。
        """
        if isinstance(value, _HerdShared):
            if value.data is not None:
                try:
                    fresh = value.serializer.loads(value.data)
                    restored = self._restore_or_miss(restorer, fresh, func_identifier)
                    if restored is not CACHE_MISS:
                        return restored
                except Exception as e:
                    logger.debug(
                        "Could not rebuild a shared result for %s: %s", func_identifier, e
                    )
            # 保存できない値だった場合など。共有できるバイト列が無いので、
            # 実行者が受け取ったのと同じオブジェクトを渡す。
            return value.value
        restored = self._restore_or_miss(restorer, value, func_identifier)
        return value if restored is CACHE_MISS else restored

    def _herd_share(
        self,
        res: Any,
        save_kwargs: Optional[dict],
        serializer: Optional[SerializerProtocol],
    ) -> "_HerdShared":
        """実行者が、同じキーを待っている呼び出しへ渡すものを作る。"""
        data = save_kwargs.get("data_bytes") if save_kwargs is not None else None
        return _HerdShared(res, data, serializer or self.cache.serializer)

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
            "func_name": _display_name(func),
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
                    # 通知は下の except で 1 回だけ行う。
                    raise RuntimeError(
                        f"Cache save for '{save_kwargs.get('func_name')}' "
                        "was discarded because the background loop is shutting down."
                    )
                else:
                    await asyncio.wrap_future(future)
            except Exception as e:
                # `_save_result_async(safe=False)` は通知せずに送出するので、
                # 1 件の失敗につき `on_save_error` が呼ばれるのはここでの 1 回だけ。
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

    def _warn_if_untyped(
        self,
        func_identifier: str,
        raw: Any,
        value: Any,
        *,
        verb: str = "returned",
        stacklevel: int = 4,
    ) -> None:
        """構造化された値がプレーンなデータになって返ることを、関数ごとに 1 度だけ知らせる。

        結果はクラス名を付けずに保存し、戻り値アノテーションが指す型に復元する
        (ADR-059)。アノテーションがその型を指していないと、利用者は pydantic
        モデルを返したつもりで dict を受け取る。初回とキャッシュヒットで同じ値を
        返す原則は変えず、黙って型が変わる状態だけをなくす。
        """
        if type(raw) is type(value):
            # 型が保たれている (プリミティブ・dict・復元済みの値)。大半はここで終わる。
            if not (type(raw) in (list, tuple) and raw and value):
                return
            lost, hint = _lost_structure(raw[0], value[0]), "list[{}]"
        else:
            lost, hint = _lost_structure(raw, value), "{}"
        if lost is None:
            return
        with self._closure_lock:
            if func_identifier in self._untyped_warned:
                return
            self._untyped_warned.add(func_identifier)
        name = lost.__name__
        in_list = hint != "{}"
        annotation = hint.format(name)
        if verb == "yielded":
            annotation = f"Iterator[{annotation}]"
        got = type(value[0] if in_list else value).__name__
        message = (
            f"'{func_identifier}' {verb} "
            f"{'a ' + type(raw).__name__ + ' of ' + name if in_list else 'an instance of ' + name}"
            f", but no return annotation identifies that type (it is missing, "
            f"could not be resolved, or allows several types), so the value "
            f"is returned as plain data ({'list of ' + got if in_list else got}), "
            f"on this call and on every cache hit. Annotate the return type "
            f"(`-> {annotation}`) to get {name} back. "
            "This is reported once per function."
        )
        logger.warning(message)
        warnings.warn(message, UntypedResultWarning, stacklevel=stacklevel)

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
        executing_key = (id(self.cache), ctx.cache_key)
        if executing_key in _executing.get():
            # 同じキーの実行の内側からの呼び出し (二重の mark)。待つと止まる。
            return func(*args, **kwargs)
        self._dispatch_hooks(
            hooks,
            "pre_execute",
            PreExecuteContext(
                _display_name(func), str(ctx.input_id), ctx.cache_key, args, ctx.hook_kwargs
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
                    _display_name(func),
                    ctx.input_id,
                    ctx.cache_key,
                    args,
                    ctx.hook_kwargs,
                    cached,
                    ctx.version,
                ),
            )
            return cached

        with self.cache.herd_sync(
            ctx.cache_key,
            serializer,
            timeout=self._herd_timeout,
            label=_display_name(func),
        ) as herd:
            if not herd.is_executor:
                if herd.is_error:
                    raise herd.result
                shared = self._herd_result(restorer, herd.result, ctx.func_identifier)
                self._dispatch_hooks(
                    hooks,
                    "on_cache_hit",
                    self._build_cache_hit_context(
                        _display_name(func),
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
                with _mark_executing(executing_key):
                    raw = func(*args, **kwargs)
                # 保存形式から復元した値を返す。初回とキャッシュヒット時で
                # 同じ値になることを保証する (ADR-059)。
                res, save_kwargs = self._encode_for_save(
                    func, ctx, raw, serializer, retention, restorer
                )
                # stacklevel=4: _warn_if_untyped ← _execute_sync ← wrapper ← 呼び出し箇所
                self._warn_if_untyped(ctx.func_identifier, raw, res)
                self._dispatch_hooks(
                    hooks,
                    "on_cache_miss",
                    CacheMissContext(
                        _display_name(func),
                        str(ctx.input_id),
                        ctx.cache_key,
                        args,
                        ctx.hook_kwargs,
                        res,
                        ctx.version,
                    ),
                )
                herd.result_box.append(
                    (True, self._herd_share(res, save_kwargs, serializer))
                )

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
        except Exception as e:
            self._handle_save_error(
                e,
                {
                    "func_name": _display_name(func),
                    "cache_key": ctx.cache_key,
                    "input_id": str(ctx.input_id),
                    "version": ctx.version,
                    "result": raw,
                },
            )
            if ctx.save_sync:
                raise
            return raw, False
        # ジェネレータの内側なので、呼び出し箇所は指せない (stacklevel=2)。
        self._warn_if_untyped(
            ctx.func_identifier, raw, value, verb="yielded", stacklevel=2
        )
        return value, True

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
                _display_name(func), str(ctx.input_id), ctx.cache_key, args, ctx.hook_kwargs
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
                    _display_name(func),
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
                    _display_name(func),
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
                _display_name(func), str(ctx.input_id), ctx.cache_key, args, ctx.hook_kwargs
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
                    _display_name(func),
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
                    _display_name(func),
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
        executing_key = (id(self.cache), ctx.cache_key)
        if executing_key in _executing.get():
            # 同じキーの実行の内側からの呼び出し (二重の mark)。待つと止まる。
            return await func(*args, **kwargs)
        loop = asyncio.get_running_loop()
        _, executor = self._ensure_bg_resources()
        await self._dispatch_hooks_async(
            hooks,
            "pre_execute",
            PreExecuteContext(
                _display_name(func), str(ctx.input_id), ctx.cache_key, args, ctx.hook_kwargs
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
                    _display_name(func),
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
            ctx.cache_key,
            serializer,
            loop,
            executor,
            timeout=self._herd_timeout,
            label=_display_name(func),
        ) as herd:
            if not herd.is_executor:
                if herd.is_error:
                    raise herd.result
                # 読み戻しは CPU 処理なので、イベントループを塞がないようにする
                shared = await loop.run_in_executor(
                    executor,
                    self._herd_result,
                    restorer,
                    herd.result,
                    ctx.func_identifier,
                )
                await self._dispatch_hooks_async(
                    hooks,
                    "on_cache_hit",
                    self._build_cache_hit_context(
                        _display_name(func),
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
                with _mark_executing(executing_key):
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
                self._warn_if_untyped(ctx.func_identifier, raw, res)
                await self._dispatch_hooks_async(
                    hooks,
                    "on_cache_miss",
                    CacheMissContext(
                        _display_name(func),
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
                herd.result_box.append(
                    (True, self._herd_share(res, save_kwargs, serializer))
                )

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
        # 関数は実行済み (課金済み) なので、戻り値を例外に持たせる。`save_sync=True`
        # では、この例外が呼び出し元へ送出される。結果を捨てずに済むようにする。
        if "result" in save_kwargs:
            _attach_result(err, save_kwargs["result"])
        logger.error(
            f"Cache save failed for '{save_kwargs.get('func_name')}': {err}",
            exc_info=_loggable(err),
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
            if not safe and not isinstance(e, asyncio.CancelledError):
                # 呼び出し元 (`_persist_result_async`) が通知する。ここでも通知すると
                # `on_save_error` が同じ失敗に対して 2 回呼ばれる。
                # (CancelledError は呼び出し元の `except Exception` に掛からないため、
                #  下で通知してから送出する)
                raise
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
        self,
        cost: Union[int, Callable] = 1,
        *,
        limiter: Optional[LimiterProtocol] = None,
    ) -> Callable[[Callable[P, R]], Callable[P, R]]:
        """関数実行前にレートリミッターのトークンを消費するデコレータ。

        Args:
            cost (Union[int, Callable], optional): 消費するコスト。整数、または実行時の引数を受け取りコストを計算する関数を指定可能。デフォルトは1。
            limiter (Optional[LimiterProtocol], optional): 消費するリミッター。省略すると、
                この Spot のリミッター (``tokens_per_minute``) を使う。複数の上限
                (リクエスト数とトークン数など) を守るには、``consume`` を重ねて、
                それぞれに別のリミッターを渡す。重ねた ``consume`` は 1 回の予約に
                まとめられ、すべての上限を満たす時刻まで 1 度だけ待つ。

        Returns:
            Callable: デコレートされた関数。
        """
        if limiter is not None and not (
            callable(getattr(limiter, "consume", None))
            and callable(getattr(limiter, "consume_async", None))
        ):
            raise ValidationError(
                "`limiter` must provide consume(cost) and consume_async(cost) "
                f"(for example bs.Gcra(60)), got {type(limiter).__name__}"
            )

        def resolve() -> Any:
            # Spot のリミッターは、呼び出しのたびに見る (後から差し替えられるように)
            return limiter if limiter is not None else self.limiter

        def decorator(func: Any) -> Any:
            limits: tuple[tuple[Callable[[], Any], Any], ...] = ((resolve, cost),)

            # 重ねられた consume は、1 つにまとめる。別々のラッパーのまま順番に
            # 待つと、内側のリミッターに待たされた呼び出しが、外側のリミッターが
            # 割り当てた時刻より後に実行され、後ろに並んだ呼び出しがまとめて流れる
            # (外側の上限を守れない)。まとめておけば、全部を同じ瞬間に予約できる。
            chain = getattr(func, _CONSUME_CHAIN, None)
            if isinstance(chain, _ConsumeChain) and chain.wrapper is func:
                limits = limits + chain.limits
                func = chain.target

            def charges(args: tuple, kwargs: dict) -> list[tuple[Any, Any]]:
                return [
                    (get(), c(*args, **kwargs) if callable(c) else c)
                    for get, c in limits
                ]

            wrapper: Any

            # ジェネレータ関数は、ラップ後もジェネレータ関数のままにする。
            # (`mark` がストリーミングとして扱えるように。トークンの消費は、
            #  最初の要素が要求された時点で行われる)
            if inspect.isgeneratorfunction(func):

                @functools.wraps(func)
                def gen_wrapper(*args, **kwargs):
                    consume_all(charges(args, kwargs))
                    yield from func(*args, **kwargs)

                wrapper = gen_wrapper

            elif inspect.isasyncgenfunction(func):

                @functools.wraps(func)
                async def agen_wrapper(*args, **kwargs):
                    await consume_all_async(charges(args, kwargs))
                    async with aclosing(func(*args, **kwargs)) as stream:
                        async for item in stream:
                            yield item

                wrapper = agen_wrapper

            elif inspect.iscoroutinefunction(func):

                @functools.wraps(func)
                async def async_wrapper(*args, **kwargs):
                    await consume_all_async(charges(args, kwargs))
                    return await func(*args, **kwargs)

                wrapper = async_wrapper

            else:

                @functools.wraps(func)
                def sync_wrapper(*args, **kwargs):
                    consume_all(charges(args, kwargs))
                    return func(*args, **kwargs)

                wrapper = sync_wrapper

            setattr(wrapper, _CONSUME_CHAIN, _ConsumeChain(wrapper, func, limits))
            return wrapper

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

        # 保持期間の指定ミス (`retention="1w"` など) は、ここで検出する。
        # 保存時まで検証を遅らせると、関数を実行した (課金された) 後で
        # 例外になり、得られた結果を失う。
        if retention is not None and not isinstance(retention, _ForeverSentinel):
            parse_retention(retention)

        def decorator(func):
            key_fn = self._resolve_key_fn(func, keygen, input_key_fn)
            # 束縛メソッド・partial・callable インスタンスは、元の関数を基準に
            # 種類 (async / ジェネレータ) と戻り値アノテーションを判定する。
            base_func = _unbind(func).target
            self._check_closure_ambiguity(base_func, version)
            is_async = inspect.iscoroutinefunction(base_func)
            is_gen = inspect.isgeneratorfunction(base_func)
            is_agen = inspect.isasyncgenfunction(base_func)
            # 戻り値アノテーションに従って、キャッシュ値を元の型へ復元する (ADR-059)。
            # ジェネレータ関数では、要素の型 (Iterator[T] の T) を使う。
            restorer = Restorer(base_func, elements=is_gen or is_agen)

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
