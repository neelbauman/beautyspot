# src/beautyspot/__init__.py

import logging
import warnings
from importlib.metadata import version, PackageNotFoundError
from pathlib import Path
from typing import Any, Optional, Callable

from beautyspot.core import Spot as _Spot, _UNSET
from beautyspot.cache import CacheManager as _CacheManager

from beautyspot.types import (
    SaveErrorContext,
    PreExecuteContext,
    CacheHitContext,
    CacheMissContext,
)
from beautyspot.cachekey import KeyGen
from beautyspot.lifecycle import LifecyclePolicy, Rule, Retention
from beautyspot.limiter import Gcra, LimiterProtocol
from beautyspot.content_types import ContentType
from beautyspot.db import TaskDBBase, TaskDBCore, TaskDBMaintenable, SQLiteTaskDB
from beautyspot.exceptions import (
    BeautySpotError,
    CacheCorruptedError,
    SerializationError,
    ConfigurationError,
    ValidationError,
    IncompatibleProviderError,
    KeyGenerationError,
    CacheBypassWarning,
    UntypedResultWarning,
    AmbiguousFunctionIdentityWarning,
)
from beautyspot._fs import default_workspace
from beautyspot.storage import (
    BlobStorageBase,
    BlobStorageCore,
    BlobStorageMaintenable,
    LocalStorage,
    StoragePolicyProtocol,
    default_blob_dir,
    WarningOnlyPolicy,
    ThresholdStoragePolicy,
    AlwaysBlobPolicy,
)
from beautyspot.serializer import SerializerProtocol, MsgpackSerializer
from beautyspot.hooks import HookBase, ThreadSafeHookBase

try:
    __version__ = version("beautyspot")
except PackageNotFoundError:
    __version__ = "0.0.0+unknown"


def _resolve_renamed(
    new_val: Any,
    old_val: Any,
    new_name: str,
    old_name: str,
    default: Any,
) -> Any:
    """新旧パラメータ名を解決するヘルパー。旧名使用時は DeprecationWarning を発行する。"""
    if new_val is not _UNSET and old_val is not _UNSET:
        raise IncompatibleProviderError(
            f"Cannot specify both '{new_name}' and deprecated '{old_name}'."
        )
    if old_val is not _UNSET:
        warnings.warn(
            f"'{old_name}' is deprecated, use '{new_name}' instead.",
            DeprecationWarning,
            stacklevel=3,
        )
        return old_val
    if new_val is not _UNSET:
        return new_val
    return default


class Spot(_Spot):
    """
    beautyspot の入口。既定の部品を組み立てて、すぐに使える ``Spot`` を作る。

    ``bs.Spot("my_app")`` だけで、SQLite・ローカルディスク・Msgpack・GCRA を使う
    ``Spot`` になる。部品はどれも引数で差し替えられる。

    キャッシュの本体は :class:`beautyspot.core.Spot` で、このクラスはそれを継承し、
    **既定の部品の組み立てだけ**を受け持つ (``core.py`` が SQLite などの具体的な
    実装を知らずに済むようにするため。ADR-026 / ADR-068)。クラスなので、
    ``isinstance(spot, bs.Spot)`` と、型ヒントの ``spot: bs.Spot`` に使える。

    Args:
        name: Spot の名前。既定の DB の場所 ``.beautyspot/{name}.db`` の決定に使われる
            （実行時のカレントディレクトリからの相対パス）。
            大きな結果を置くディレクトリは、**DB の場所から**決まる:
            ``<DB のディレクトリ>/blobs/<DB の名前>/``（既定では
            ``.beautyspot/blobs/{name}/``）。``db=`` でファイルの場所を変えると、
            このディレクトリも一緒に移る。
        db / serializer / limiter / storage_backend / storage_policy: 差し替える
            コンポーネント。省略時は SQLite / Msgpack / GCRA / ローカルディスクを使う。
            ``db`` を渡した場合、そのライフサイクル（``shutdown()``）は呼び出し側の責務。
        cache: 組み立て済みの ``CacheManager``。渡した場合は ``db`` などの既定
            コンポーネントは生成されない。
        save_blob: None（既定）は結果のサイズで自動判定し、``blob_threshold`` バイトを
            超える結果を blob ストレージへ、それ以下を DB へ保存する。True は常に
            blob、False は常に DB。
        save_sync: True（既定）なら保存完了を待ってから結果を返す。False なら
            バックグラウンドで保存する（``with spot:`` または ``spot.flush()`` で同期）。
        strict_keys: 引数から安定したキャッシュキーを作れない場合の動作。
            False（既定）はその呼び出しをキャッシュせず ``CacheBypassWarning`` を出す。
            True は ``KeyGenerationError`` を送出する。
        burst: ``@spot.consume`` で、しばらく使っていなかったときに待たずに使える量
            （``cost`` と同じ単位）。既定（None）は 1 で、最初の 1 回だけがすぐに
            実行され、以降は均等な間隔になる。``burst=10`` なら、コスト 10 までを
            一度に使える。使い切った後は均等な間隔に戻る。長い目で見た消費量は
            ``tokens_per_minute`` を超えないが、まとめて使った直後の 1 分間は
            ``tokens_per_minute + burst`` まで消費しうる。
        herd_timeout: 同じ引数の呼び出しが実行中のとき、その結果を待つ上限（秒）。
            None（既定）では、実行中の呼び出しが終わるまで待つ。上限を超えると、
            待っていた側が ``TimeoutError`` を送出する（実行中の呼び出しは止まらない）。
    """

    def __init__(
        self,
        name: str,
        db: Optional[TaskDBMaintenable] = None,
        serializer: Optional[SerializerProtocol] = None,
        limiter: Optional[LimiterProtocol] = None,
        storage_backend: Optional[BlobStorageMaintenable] = None,
        storage_policy: Optional[StoragePolicyProtocol] = None,
        cache: Optional[_CacheManager] = None,
        # --- Configuration Options ---
        lifecycle_policy: Optional[LifecyclePolicy] = None,
        gc_probability: float = 0.0,
        blob_threshold: int = 1024 * 1024,
        save_blob: Optional[bool] = None,
        tokens_per_minute: int = 10000,
        save_sync: bool = True,
        flush_timeout: float = 5.0,
        flush_poll_interval: float = 0.5,
        on_save_error: Optional[Callable[[BaseException, SaveErrorContext], None]] = None,
        strict_keys: bool = False,
        herd_timeout: Optional[float] = None,
        burst: Optional[float] = None,
        # --- Deprecated aliases (backward compat) ---
        blob_warning_threshold: Any = _UNSET,
        default_wait: Any = _UNSET,
        eviction_rate: Any = _UNSET,
        tpm: Any = _UNSET,
        drain_timeout: Any = _UNSET,
        drain_poll_interval: Any = _UNSET,
        on_background_error: Any = _UNSET,
    ) -> None:
        # 0. 非推奨パラメータの解決
        effective_gc_prob: float = _resolve_renamed(
            gc_probability if gc_probability != 0.0 else _UNSET,
            eviction_rate, "gc_probability", "eviction_rate", 0.0,
        )
        effective_tpm: int = _resolve_renamed(
            tokens_per_minute if tokens_per_minute != 10000 else _UNSET,
            tpm, "tokens_per_minute", "tpm", 10000,
        )
        effective_flush_timeout: float = _resolve_renamed(
            flush_timeout if flush_timeout != 5.0 else _UNSET,
            drain_timeout, "flush_timeout", "drain_timeout", 5.0,
        )
        effective_flush_poll: float = _resolve_renamed(
            flush_poll_interval if flush_poll_interval != 0.5 else _UNSET,
            drain_poll_interval, "flush_poll_interval", "drain_poll_interval", 0.5,
        )
        effective_on_save_error = _resolve_renamed(
            on_save_error if on_save_error is not None else _UNSET,
            on_background_error, "on_save_error", "on_background_error", None,
        )
        effective_blob_threshold: int = _resolve_renamed(
            blob_threshold if blob_threshold != 1024 * 1024 else _UNSET,
            blob_warning_threshold, "blob_threshold", "blob_warning_threshold", 1024 * 1024,
        )
        # default_wait は save_sync の旧名 (v2.6 以前)。
        effective_save_sync: bool = _resolve_renamed(
            save_sync if save_sync is not True else _UNSET,
            default_wait, "save_sync", "default_wait", True,
        )

        if limiter is not None:
            if burst is not None:
                # 黙って無視すると、設定したつもりのバーストが効かない。
                raise IncompatibleProviderError(
                    "`burst` configures the default limiter and has no effect when "
                    "`limiter=` is given. Configure the limiter you pass instead "
                    "(for example `bs.Gcra(tokens_per_minute=..., burst=...)`)."
                )
            resolved_limiter = limiter
        else:
            resolved_limiter = Gcra(
                tokens_per_minute=effective_tpm,
                burst=1 if burst is None else burst,
            )

        owns_db = False
        created_db: Optional[SQLiteTaskDB] = None
        if cache is not None:
            # 組み立て済みの CacheManager が渡された場合、既定コンポーネントは生成しない。
            # (生成すると使われない .beautyspot/{name}.db とライタースレッドが残る)
            resolved_cache = cache
        else:
            # 1. デフォルトパス使用時のみワークスペースをセットアップ
            # カレントディレクトリの .beautyspot、または環境変数 BEAUTYSPOT_DIR の場所
            _default_workspace = default_workspace()

            # 2. コンポーネントの解決 (DI)
            # `x or default` ではなく `is None` で判定する。__len__ / __bool__ を持つ
            # カスタム実装が偽と評価されて既定値に差し替わるのを防ぐ。
            owns_db = db is None
            resolved_db: TaskDBMaintenable
            if db is not None:
                resolved_db = db
            else:
                created_db = SQLiteTaskDB(_default_workspace / f"{name}.db")
                resolved_db = created_db
            resolved_ser = serializer if serializer is not None else MsgpackSerializer()
            if storage_backend is not None:
                resolved_stg = storage_backend
            else:
                # 置き場所は、Spot の名前ではなく DB の場所から決める (ADR-067)。
                # CLI と gc も同じ規則 (`default_blob_dir`) を使うので、食い違わない。
                db_file = getattr(resolved_db, "db_path", None)
                if isinstance(db_file, (str, Path)):
                    resolved_stg = LocalStorage(default_blob_dir(db_file))
                else:
                    # ファイルを持たない DB (独自の TaskDB 実装など)。CLI は開けないので、
                    # gc が持ち主を探す `blobs/` の外に置く。
                    resolved_stg = LocalStorage(_default_workspace / "unmanaged" / name)

            # 3. Storage Policy の解決
            resolved_policy: StoragePolicyProtocol
            if storage_policy is not None:
                resolved_policy = storage_policy
            elif save_blob is True:
                resolved_policy = AlwaysBlobPolicy()
            elif save_blob is False:
                # 明示的に「blob を使わない」と指定された場合。大きなデータには警告のみ。
                logger = logging.getLogger("beautyspot")
                resolved_policy = WarningOnlyPolicy(
                    warning_threshold=effective_blob_threshold, logger=logger
                )
            else:
                # 既定: サイズで自動判定する (ADR-059)。小さな結果は DB に、
                # しきい値を超える結果は blob ストレージに保存する。
                resolved_policy = ThresholdStoragePolicy(threshold=effective_blob_threshold)

            # 4. CacheManager の組み立て (Composition)
            resolved_cache = _CacheManager(
                db=resolved_db,
                storage=resolved_stg,
                serializer=resolved_ser,
                storage_policy=resolved_policy,
                lifecycle_policy=lifecycle_policy,
            )

        # 5. Core Spot の初期化
        # _owns_db: ここで内部的に DB を生成した場合のみ True。
        # GC 時のファイナライザが DB シャットダウンするかを決定する。
        # コンストラクタ引数で渡すことで、ファイナライザのキャプチャタイミング問題を防ぐ。
        try:
            super().__init__(
                name=name,
                cache=resolved_cache,
                limiter=resolved_limiter,
                # その他のオプション
                save_sync=effective_save_sync,
                gc_probability=effective_gc_prob,
                flush_timeout=effective_flush_timeout,
                flush_poll_interval=effective_flush_poll,
                on_save_error=effective_on_save_error,
                _owns_db=owns_db,
                strict_keys=strict_keys,
                herd_timeout=herd_timeout,
            )
        except BaseException:
            # 引数の検証で失敗した場合、ここで作った DB (書き込みスレッドを持つ) を
            # 残さない。呼び出し側は Spot を受け取っていないので、閉じる手段がない。
            if created_db is not None:
                created_db.shutdown()
            raise


# `bs.Spot` がまだ関数だった頃の、型ヒントと isinstance のための名前。今は
# `bs.Spot` をそのまま使える。既存のコードのために残す (`bs.Spot` の基底クラス
# なので、`bs.Spot(...)` で作ったものはすべて `bs.SpotType` でもある)。
# 変数として注釈を付けると、型チェッカーは型式の中で使うことを認めない
# (`-> bs.SpotType` がエラーになる)。注釈なしの代入にして、型の別名にする。
SpotType = _Spot

__all__ = [
    # --- Core ---
    "Spot",
    "SpotType",
    "KeyGen",
    "ContentType",
    "SaveErrorContext",
    # --- Exceptions ---
    "BeautySpotError",
    "CacheCorruptedError",
    "SerializationError",
    "ConfigurationError",
    "ValidationError",
    "IncompatibleProviderError",
    "KeyGenerationError",
    "CacheBypassWarning",
    "UntypedResultWarning",
    "AmbiguousFunctionIdentityWarning",
    # --- Protocols & Base Classes (for custom implementations) ---
    "TaskDBCore",
    "TaskDBMaintenable",
    "TaskDBBase",
    "BlobStorageCore",
    "BlobStorageMaintenable",
    "BlobStorageBase",
    "SerializerProtocol",
    "StoragePolicyProtocol",
    "LimiterProtocol",
    # --- Default Implementations ---
    "SQLiteTaskDB",
    "LocalStorage",
    "MsgpackSerializer",
    "Gcra",
    "ThresholdStoragePolicy",
    "WarningOnlyPolicy",
    "AlwaysBlobPolicy",
    # --- Lifecycle ---
    "LifecyclePolicy",
    "Rule",
    "Retention",
    # --- Hooks ---
    "HookBase",
    "ThreadSafeHookBase",
    "PreExecuteContext",
    "CacheHitContext",
    "CacheMissContext",
]
