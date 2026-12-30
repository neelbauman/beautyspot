# src/beautyspot/serializer.py

import dataclasses
import enum
import threading
import msgpack
from collections import OrderedDict
from typing import (
    Any,
    Callable,
    Dict,
    Type,
    TypeVar,
    Tuple,
    Protocol,
    runtime_checkable,
)
from beautyspot._data import NOT_DATA, RESERVED_EXT_CODES, decode_data, encode_data
from beautyspot.exceptions import SerializationError

T = TypeVar("T")


@runtime_checkable
class SerializerProtocol(Protocol):
    def dumps(self, obj: Any, /) -> bytes: ...
    def loads(self, data: bytes, /) -> Any: ...


@runtime_checkable
class TypeRegistryProtocol(Protocol):
    def register(
        self,
        type_class: Type[Any],
        code: int,
        encoder: Callable[[Any], Any],
        decoder: Callable[[Any], Any],
    ) -> None: ...


_NOT_BUILTIN: Any = object()


def _encode_builtin(obj: Any) -> Any:
    """型登録なしで保存できる値を、MessagePack で表現できる素のデータへ変換する。

    変換後のデータに型情報は含めない。どの型へ復元するかは、関数の戻り値
    アノテーションから決まる (``beautyspot.restore``)。ネストした値は、
    msgpack がこの関数を再帰的に呼び出して処理する。
    """
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    if isinstance(obj, enum.Enum):
        return obj.value
    obj_type = type(obj)
    if dataclasses.is_dataclass(obj_type):
        return {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}
    # pydantic v2 のモデル。pydantic を import せずに判定する。
    if callable(getattr(obj_type, "model_validate", None)) and callable(
        getattr(obj_type, "model_dump", None)
    ):
        # JSON 互換の形にする (datetime -> str など)。LLM SDK の応答はもともと
        # JSON 由来であり、model_validate でそのまま読み戻せる。
        return obj.model_dump(mode="json")
    # NumPy 配列 / pandas の DataFrame・Series (ADR-062)。こちらは素のデータでは
    # 忠実に表せないため、標準のバイナリ形式を拡張型として埋め込む。
    data = encode_data(obj)
    if data is not NOT_DATA:
        return data
    return _NOT_BUILTIN


class MsgpackSerializer(SerializerProtocol, TypeRegistryProtocol):
    """
    A secure and extensible serializer based on MessagePack.

    Allows registering custom types via `register()`.
    Automatically handles packing/unpacking of custom type payloads.

    Thread Safety (No-GIL Compatible):
        This class is entirely thread-safe and avoids lock contention on the critical
        path (during serialization/deserialization). It achieves this by using:
        1.  **Copy-on-Write (CoW)** for the shared type registry (`_encoders`, `_decoders`).
            Registrations are rare, but reads happen per-node. CoW ensures readers always
            see a consistent, immutable snapshot of the registry without locking.
        2.  **Thread-Local Storage** for the LRU subclass cache (`_local.subclass_cache`).
            This eliminates lock contention completely when traversing deep object trees
            concurrently across multiple threads.

    Note:
        To prevent memory leaks in environments where types are generated dynamically
        (e.g., namedtuples, dynamic Pydantic models), subclass resolution results
        are cached using an LRU strategy with a configurable maximum size per thread.
    """

    def __init__(self, max_cache_size: int = 1024):
        # 共有レジストリ（Copy-on-Write）
        self._encoders: Dict[Type, Tuple[int, Callable[[Any], Any]]] = {}
        self._decoders: Dict[int, Callable[[Any], Any]] = {}

        self._max_cache_size = max_cache_size

        # スレッドローカルなLRUキャッシュ
        self._local = threading.local()

        # 書き込み（register）を直列化するためのロック
        self._write_lock = threading.Lock()

        # レジストリ世代カウンタ: register() のたびにインクリメントされ、
        # スレッドローカルキャッシュの無効化に使用する。
        self._registry_generation = 0

    def _get_local_cache(
        self,
    ) -> OrderedDict[Type, Tuple[int, Callable[[Any], Any]] | None]:
        """現在のスレッド固有のLRUキャッシュを取得（必要なら初期化）する。

        register() によりレジストリ世代が進んでいた場合、
        キャッシュをクリアして stale エントリの参照を防ぐ。
        """
        gen = self._registry_generation
        if (
            not hasattr(self._local, "subclass_cache")
            or getattr(self._local, "_cache_generation", -1) != gen
        ):
            self._local.subclass_cache = OrderedDict()
            self._local._cache_generation = gen
        return self._local.subclass_cache

    def _enforce_cache_size(self, cache: OrderedDict):
        """スレッドローカルキャッシュのサイズを制限する"""
        while len(cache) > self._max_cache_size:
            cache.popitem(last=False)

    def register(
        self,
        type_class: Type,
        code: int,
        encoder: Callable[[Any], Any],
        decoder: Callable[[Any], Any],
    ):
        if not (0 <= code <= 127):
            raise ValueError(f"ExtCode must be between 0 and 127, got {code}.")
        if code in RESERVED_EXT_CODES:
            raise ValueError(
                f"ExtCode {code} is reserved for beautyspot's built-in formats "
                f"({RESERVED_EXT_CODES.start}-{RESERVED_EXT_CODES.stop - 1}). "
                f"Use a code between 0 and {RESERVED_EXT_CODES.start - 1}."
            )

        with self._write_lock:
            if code in self._decoders:
                raise ValueError(f"ExtCode {code} is already registered.")
            if type_class in self._encoders:
                existing_code = self._encoders[type_class][0]
                raise ValueError(
                    f"Type '{type_class.__name__}' is already registered "
                    f"(code={existing_code}). "
                    "Registering the same type twice would silently overwrite the "
                    "encoder while leaving the old decoder orphaned."
                )

            # Copy-on-Write (CoW)
            # 現在の辞書のコピーを作成し、新しい要素を追加
            new_encoders = self._encoders.copy()
            new_decoders = self._decoders.copy()

            new_encoders[type_class] = (code, encoder)
            new_decoders[code] = decoder

            # PEP 703 (free-threading) 対応: 世代カウンタを参照差し替えの**前**に
            # インクリメントする。リーダーが新しい世代番号を見た時点で古いキャッシュを
            # 破棄するが、参照はまだ旧レジストリを指している可能性がある。
            # この順序であれば、リーダーは旧レジストリで安全に動作し、
            # 次回のアクセスで新レジストリを取得する。
            # 逆順（差し替え→インクリメント）だと、リーダーが新世代番号を見て
            # キャッシュを破棄した後、旧レジストリを参照して新しい型を見つけられない
            # 問題が生じる。
            self._registry_generation += 1
            self._encoders = new_encoders
            self._decoders = new_decoders

    # src/beautyspot/serializer.py

    def _default_packer(self, obj: Any) -> Any:
        obj_type = type(obj)
        target_code = None
        target_encoder = None

        # Lock-free read: スナップショットへの参照を取得
        current_encoders = self._encoders
        local_cache = self._get_local_cache()

        if obj_type in current_encoders:
            target_code, target_encoder = current_encoders[obj_type]
        elif obj_type in local_cache:
            cached = local_cache[obj_type]
            local_cache.move_to_end(obj_type)
            if cached is not None:
                target_code, target_encoder = cached
        else:
            # MROをスキャンして登録済みの基底クラスを探す
            for base in obj_type.__mro__:
                if base in current_encoders:
                    target_code, target_encoder = current_encoders[base]
                    local_cache[obj_type] = (target_code, target_encoder)
                    self._enforce_cache_size(local_cache)
                    break
            else:
                local_cache[obj_type] = None
                self._enforce_cache_size(local_cache)

        # Execute & Wrap
        if target_encoder:
            try:
                intermediate = target_encoder(obj)
            except Exception as e:
                raise SerializationError(
                    f"Error occurred within the custom encoder for type '{obj_type.__name__}'."
                ) from e

            try:
                payload = msgpack.packb(
                    intermediate, default=self._default_packer, use_bin_type=True
                )
                return msgpack.ExtType(target_code, payload)
            except (TypeError, SerializationError) as e:
                raise SerializationError(
                    f"Encoder for '{obj_type.__name__}' returned a value that msgpack cannot serialize.\n"
                    f"Hint: Ensure your encoder returns a primitive type (dict, list, str, int, bytes, etc.).\n"
                    f"      returned type: {type(intermediate).__name__}"
                ) from e

        # 登録が無い場合は、設定なしで扱える型かを確認する (ADR-059)。
        builtin = _encode_builtin(obj)
        if builtin is not _NOT_BUILTIN:
            return builtin

        # 値の中身 (str / repr) はメッセージに含めない。保存できない値は、API
        # クライアントや接続のように秘密を持つものが多く、例外のメッセージは
        # ログやエラー監視サービスへ流れるため。型の名前で原因は特定できる。
        raise SerializationError(
            f"Object of type '{obj_type.__name__}' is not serializable.\n"
            "Hint: dataclasses, pydantic models, enums, sets, numpy arrays and pandas "
            "DataFrames are supported out of the box. For other types, use "
            "`spot.register(...)`.\n"
            "The value itself is not shown here, because it may contain secrets."
        )

    def _ext_hook(self, code: int, data: bytes) -> Any:
        # Lock-free read: スナップショットへの参照を取得
        decoder = self._decoders.get(code)

        if decoder is not None:
            try:
                intermediate = msgpack.unpackb(
                    data, ext_hook=self._ext_hook, raw=False, strict_map_key=False
                )
                return decoder(intermediate)
            except SerializationError:
                # Bug Fix (Bug7): 再帰的な _ext_hook から来た SerializationError を
                # 再度ラップすると、元のエラーメッセージが「CRITICAL:...」で上書きされ
                # 根本原因が隠れてしまう。そのままチェーンを保持して再送出する。
                raise
            except Exception as e:
                raise SerializationError(
                    f"CRITICAL: Failed to decode custom type (ExtCode={code}).\n"
                    "The cached data might be corrupted or incompatible with the current decoder."
                ) from e
        if code in RESERVED_EXT_CODES:
            return decode_data(code, data)
        raise SerializationError(
            f"Received ExtType with unregistered code={code}. "
            "The cache may have been created with a different serializer configuration."
        )

    def dumps(self, obj: Any) -> bytes:
        try:
            result = msgpack.packb(obj, default=self._default_packer, use_bin_type=True)
            if result is None:
                raise SerializationError("msgpack.packb returned None unexpectedly.")
            return result
        except Exception as e:
            if isinstance(e, SerializationError):
                raise e
            raise SerializationError("Failed to serialize object tree.") from e

    def loads(self, data: bytes) -> Any:
        # strict_map_key=False: int などをキーに持つ dict を復元できるようにする。
        # 既定 (True) のままだと、そのような戻り値は「保存は成功するが読み出しで
        # 必ず失敗する」ため、永久にキャッシュミスになる (ADR-057)。
        try:
            return msgpack.unpackb(
                data, ext_hook=self._ext_hook, raw=False, strict_map_key=False
            )
        except Exception as e:
            if isinstance(e, SerializationError):
                raise e
            raise SerializationError("Failed to deserialize data.") from e
