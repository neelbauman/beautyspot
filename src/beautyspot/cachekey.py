# src/beautyspot/cachekey.py

import datetime as _dt
import decimal
import fractions
import functools
import hashlib
import logging
import os
import re
import types
import uuid
import msgpack
import inspect
from collections import deque, OrderedDict, defaultdict
from enum import Enum, auto
from functools import singledispatch
from pathlib import PurePath
from typing import Any, Union, Callable, Dict, ParamSpec

from beautyspot.exceptions import (
    ArgumentBindingError,
    KeyGenerationError,
    ValidationError,
)

logger = logging.getLogger(__name__)

ReadableBuffer = Union[bytes, bytearray, memoryview]

P = ParamSpec("P")

# msgpack が整数として表現できる範囲 (int64 の下限 〜 uint64 の上限)
_MSGPACK_INT_MIN = -(2**63)
_MSGPACK_INT_MAX = 2**64 - 1

# Py_TPFLAGS_IMMUTABLETYPE: C で実装された型 (静的型および標準ライブラリの
# ヒープ型) に立つフラグ。``class`` 文で定義した Python のクラスには立たない。
_TPFLAGS_IMMUTABLETYPE = 1 << 8


def _unkeyable(obj: Any, reason: str) -> KeyGenerationError:
    """同一性を判定できない値に対する ``KeyGenerationError`` を組み立てる。"""
    obj_type = type(obj)
    detail = (
        f"Cannot derive a stable cache key from a value of type "
        f"'{obj_type.__module__}.{obj_type.__qualname__}': {reason}"
    )
    err = KeyGenerationError(
        f"{detail} "
        "Exclude the argument with `keygen=KeyGen.ignore(...)`, pass a custom "
        "`keygen=` function, define `__beautyspot_key__()` on your class, or "
        "register a canonicalizer via "
        "`beautyspot.cachekey.canonicalize.register(<type>)`."
    )
    # 対処方法を除いた本文。引数の役割 (`self` など) に応じた案内へ差し替えるために使う。
    err._detail = detail  # type: ignore[attr-defined]
    return err


#: クラスが「このインスタンスを識別する値」を宣言するためのメソッド名 (ADR-066)。
KEY_METHOD = "__beautyspot_key__"

_INSTANCE_ADVICE = (
    "This argument is the instance the method is bound to. If the result "
    "depends on the instance, define `__beautyspot_key__(self)` on its class "
    "and return the values that identify it, e.g. "
    "`return (self.model, self.base_url)`. If the result does not depend on "
    "the instance, exclude it with `keygen=KeyGen.ignore({name!r})`."
)


def _canonicalize_declared_key(obj: Any, key_method: Any) -> tuple:
    """``__beautyspot_key__()`` が返した値で、インスタンスを識別する。

    クラス名を含めるので、別のクラスが同じ値を返しても衝突しない。
    """
    obj_type = type(obj)
    try:
        declared = key_method(obj)
    except KeyGenerationError:
        raise
    except Exception as e:
        raise _unkeyable(
            obj, f"its {KEY_METHOD}() raised {type(e).__name__}: {e}."
        ) from e
    return (
        "__keyed__",
        obj_type.__module__,
        obj_type.__qualname__,
        canonicalize(declared),
    )


def _safe_sort_key(obj: Any):
    """
    Helper for sorting mixed types.
    Returns a tuple (priority, type_name, str_repr) to ensure consistent ordering
    even across different types that are not natively comparable in Python 3.
    """
    if obj is None:
        return (0, "", "")
    return (1, str(type(obj)), str(obj))


# ---------------------------------------------------------------------------
# Canonicalization helpers (extracted to reduce CC of the default handler)
# ---------------------------------------------------------------------------


def _canonicalize_ndarray(obj: Any) -> tuple:
    """Numpy-like array → tagged tuple with raw bytes (efficient & exact)."""
    if getattr(obj.dtype, "hasobject", False):
        # object 配列の tobytes() は要素へのポインタ列であり、内容を表さない。
        raise _unkeyable(
            obj,
            "arrays of dtype=object expose pointers rather than contents.",
        )
    return ("__numpy__", obj.shape, str(obj.dtype), obj.tobytes())


def _has_hidden_state(obj_type: type) -> bool:
    """型の MRO に C 実装のクラス (``object`` を除く) が含まれるかを判定する。

    C 実装の型はインスタンスの状態を ``__dict__`` / ``__slots__`` の外側
    (C 構造体の中) に持てるため、属性を走査しても同一性を判定できない。
    例: ``io.BytesIO``、``functools.partial``、``torch.Tensor``、
    pandas の ``BlockManager``。
    """
    for klass in obj_type.__mro__:
        if klass is object:
            continue
        if klass.__flags__ & _TPFLAGS_IMMUTABLETYPE:
            return True
    return False


def _canonicalize_instance(obj: Any) -> Any:
    """Custom object instance → canonical form via __dict__ and/or __slots__.

    型名 (module + qualname) を含めることで、同じ属性構造を持つ
    異なる型のインスタンス同士のキャッシュ衝突を防ぐ。

    Raises:
        KeyGenerationError: 型の MRO に C 実装のクラスが含まれ、属性の走査では
            状態を捉えきれない場合。以前はこの場合も ``__dict__`` だけを見て
            キーを作っていたため、内容の異なるオブジェクトが同じキーになり、
            誤ったキャッシュヒットを起こしていた (ADR-055)。
    """
    obj_type = type(obj)
    if _has_hidden_state(obj_type):
        raise _unkeyable(
            obj,
            "its state lives outside __dict__/__slots__ (C-implemented type), "
            "so two different objects could not be told apart.",
        )
    type_tag = ("__instance__", obj_type.__module__, obj_type.__qualname__)

    attrs = {}
    if hasattr(obj, "__dict__"):
        attrs.update(obj.__dict__)

    # __slots__ path: MRO を辿って全階層の __slots__ を収集する
    all_slots: list[str] = []
    for klass in obj_type.__mro__:
        cls_slots = getattr(klass, "__slots__", [])
        if isinstance(cls_slots, str):
            cls_slots = [cls_slots]
        else:
            try:
                cls_slots = list(cls_slots)
            except TypeError:
                cls_slots = []
        all_slots.extend(cls_slots)

    # __slots__ の値を収集（__dict__ スロット自体は既に上で処理済み。
    # __weakref__ は同一性と無関係で、弱参照の有無によって値が変わるため除外する）
    for s in all_slots:
        if s in ("__dict__", "__weakref__"):
            continue
        if hasattr(obj, s):
            attrs[s] = getattr(obj, s)

    return (
        *type_tag,
        [
            [k, canonicalize(v)]
            for k, v in sorted(attrs.items(), key=lambda i: _safe_sort_key(i[0]))
        ],
    )


def _is_ndarray_like(obj: Any) -> bool:
    """Duck-type check for numpy-like arrays (avoids hard dependency)."""
    return hasattr(obj, "shape") and hasattr(obj, "dtype") and hasattr(obj, "tobytes")


# ---------------------------------------------------------------------------
# singledispatch canonicalize
# ---------------------------------------------------------------------------


@singledispatch
def canonicalize(obj: Any) -> Any:
    """
    Recursively converts an object into a canonical form suitable for stable
    Msgpack serialization.

    Dispatch order for unregistered types:
    1. Primitives        → return as-is
    2. ``__beautyspot_key__()`` → the value the class declares as its identity
    3. Numpy-like arrays → tagged tuple via duck typing
    4. pandas objects    → content hash (lazy; only when pandas is in use)
    5. Object instances  → via __dict__ / __slots__ (pure-Python classes only)
    6. Otherwise         → ``KeyGenerationError`` (fail closed)

    ``__beautyspot_key__`` は、この既定のハンドラが扱う型 (通常のクラス、
    dataclass、pydantic モデルなど) で有効。``dict`` / ``tuple`` / ``Enum`` の
    ように専用のハンドラが登録されている型を継承したクラスでは使われない。

    同一性を確実に判定できない値を ``str()`` 等で代用することはしない。
    誤ったキャッシュヒットよりも、キャッシュしないことを選ぶ (ADR-055)。

    独自の型に対応させるには ``canonicalize.register(MyType)`` で
    正規化関数を登録する。
    """
    if obj is None:
        return obj
    # bool は int のサブクラスなので、先に判定して型タグを付与する。
    # これにより f(True) と f(1) が異なるキャッシュキーを生成する。
    if isinstance(obj, bool):
        return ("__bool__", obj)
    if isinstance(obj, int):
        # msgpack は 64bit を超える整数を表現できない。
        if _MSGPACK_INT_MIN <= obj <= _MSGPACK_INT_MAX:
            return obj
        return ("__bigint__", str(int(obj)))
    if isinstance(obj, (float, str, bytes)):
        return obj

    # クラスが同一性を宣言している場合は、それだけをキーにする (ADR-066)。
    # 属性をすべて辿る方法は「全属性が同一性を表す」という推測であり、
    # クライアントを保持するオブジェクト (識別できない) や、呼び出しのたびに
    # 変わる属性を持つオブジェクト (毎回キーが変わる) では外れる。
    key_method = getattr(type(obj), KEY_METHOD, None)
    if key_method is not None:
        return _canonicalize_declared_key(obj, key_method)

    if _is_ndarray_like(obj):
        try:
            return _canonicalize_ndarray(obj)
        except KeyGenerationError:
            raise
        except Exception as e:
            raise _unkeyable(obj, f"failed to read its raw bytes ({e}).") from e

    pandas_form = _canonicalize_pandas(obj)
    if pandas_form is not None:
        return pandas_form

    if hasattr(obj, "__dict__") or hasattr(obj, "__slots__"):
        return _canonicalize_instance(obj)

    raise _unkeyable(obj, "the type is not supported and exposes no attributes.")


def _canonicalize_pandas(obj: Any) -> Any:
    """pandas の DataFrame / Series / Index を内容ハッシュで正規化する。

    pandas を import していないプロセスに import コストを払わせないため、
    型のモジュール名で判定してから遅延 import する。該当しなければ ``None``。
    """
    obj_type = type(obj)
    if not (obj_type.__module__ or "").startswith("pandas."):
        return None
    try:
        import pandas as pd
    except ImportError:  # pragma: no cover - 型が pandas 由来なら import できるはず
        return None

    if not isinstance(obj, (pd.DataFrame, pd.Series, pd.Index)):
        return None

    try:
        hasher: Any = getattr(pd, "util").hash_pandas_object
        row_hashes = hasher(obj, index=True).to_numpy().tobytes()
    except TypeError as e:
        # object 列にリストなどハッシュ不能な値が入っている場合
        raise _unkeyable(obj, f"it contains unhashable cells ({e}).") from e

    if isinstance(obj, pd.DataFrame):
        return (
            "__pandas_dataframe__",
            [canonicalize(c) for c in obj.columns.tolist()],
            [str(t) for t in obj.dtypes.tolist()],
            row_hashes,
        )
    kind = "__pandas_series__" if isinstance(obj, pd.Series) else "__pandas_index__"
    return (kind, canonicalize(obj.name), str(obj.dtype), row_hashes)


@canonicalize.register(dict)
def _canonicalize_dict(obj: dict) -> list:
    """Dict → List of [k, v], sorted by key."""
    canonical_items = [(canonicalize(k), canonicalize(v)) for k, v in obj.items()]
    return [
        [k, v] for k, v in sorted(canonical_items, key=lambda i: _safe_sort_key(i[0]))
    ]


@canonicalize.register(list)
def _canonicalize_list(obj: list) -> tuple:
    """List → type-tagged recursive canonicalization.

    Note:
        型タグ ``"__list__"`` を付与することで ``tuple`` との衝突を防ぐ。
        既存キャッシュとの互換性は意図的に切る（list/tuple の混同はバグ）。
    """
    return ("__list__", [canonicalize(x) for x in obj])


@canonicalize.register(tuple)
def _canonicalize_tuple(obj: tuple) -> tuple:
    """Tuple → type-tagged recursive canonicalization.

    Note:
        型タグ ``"__tuple__"`` を付与することで ``list`` との衝突を防ぐ。
    """
    return ("__tuple__", [canonicalize(x) for x in obj])


@canonicalize.register(set)
def _canonicalize_set(obj: set) -> tuple:
    """Set → type-tagged sorted list.

    Note:
        型タグ ``"__set__"`` を付与することで ``frozenset`` との衝突を防ぐ。
        ``{1,2,3}`` と ``frozenset({1,2,3})`` が異なるキャッシュキーを生成する。

    .. warning::
        v2.7.x 以前のキャッシュとは非互換（型タグなしから変更）。
    """
    normalized_items = [canonicalize(x) for x in obj]
    return ("__set__", sorted(normalized_items, key=_safe_sort_key))


@canonicalize.register(frozenset)
def _canonicalize_frozenset(obj: frozenset) -> tuple:
    """Frozenset → type-tagged sorted list.

    Note:
        型タグ ``"__frozenset__"`` を付与することで ``set`` との衝突を防ぐ。

    .. warning::
        v2.7.x 以前のキャッシュとは非互換（型タグなしから変更）。
    """
    normalized_items = [canonicalize(x) for x in obj]
    return ("__frozenset__", sorted(normalized_items, key=_safe_sort_key))


@canonicalize.register(deque)
def _canonicalize_deque(obj: deque) -> tuple:
    """Deque → type-tagged recursive canonicalization.

    Note:
        型タグ ``"__deque__"`` を付与することで ``list`` / ``tuple`` との衝突を防ぐ。
    """
    return ("__deque__", [canonicalize(x) for x in obj])


@canonicalize.register(defaultdict)
def _canonicalize_defaultdict(obj: defaultdict) -> tuple:
    """defaultdict → type-tagged canonical dict.

    Note:
        型タグ ``"__defaultdict__"`` を付与することで通常の ``dict`` との衝突を防ぐ。
        ``default_factory`` は非決定的（lambda 等）な場合があるため、ハッシュには含めない。
    """
    return ("__defaultdict__", _canonicalize_dict(obj))


@canonicalize.register(OrderedDict)
def _canonicalize_ordereddict(obj: OrderedDict) -> tuple:
    """OrderedDict → order-preserving representation with type tag.

    Note:
        ``OrderedDict`` の意味的本質は挿入順序であるため、
        キーをソートせず挿入順のまま保持する。
        型タグ ``"__ordered_dict__"`` で通常の ``dict`` と区別する。
    """
    return (
        "__ordered_dict__",
        [[canonicalize(k), canonicalize(v)] for k, v in obj.items()],
    )


@canonicalize.register(Enum)
def _canonicalize_enum(obj: Enum) -> Any:
    """Enum member → canonical value (stable across sessions)."""
    return (
        "__enum__",
        type(obj).__module__,
        type(obj).__qualname__,
        canonicalize(obj.value),
    )


@canonicalize.register(type)
def _canonicalize_type(obj: type) -> Any:
    """Type / Class handling (structure awareness)."""
    # Pydantic v2
    if hasattr(obj, "model_json_schema"):
        try:
            return ("__pydantic_v2__", canonicalize(obj.model_json_schema()))
        except Exception:
            pass
    # Pydantic v1 (schema + __fields__ で誤検出を防ぐ)
    if hasattr(obj, "schema") and hasattr(obj, "__fields__"):
        try:
            return ("__pydantic_v1__", canonicalize(obj.schema()))
        except Exception:
            pass

    # Generic class (structure-based)
    # クラスの同一性は module + qualname が基本。加えて、単純なデータ属性と
    # アノテーションを含めることで定義の変更を検知する。メソッドやプロパティ等の
    # ディスクリプタはデータではないので対象外とし、正規化できない属性は
    # 読み飛ばす (クラスの同一性そのものは名前で担保されている)。
    class_attrs: dict[str, Any] = {}
    annotations: dict[str, Any] = {}
    try:
        for k, v in obj.__dict__.items():
            if k == "__annotations__" and isinstance(v, dict):
                for name, ann in v.items():
                    annotations[str(name)] = (
                        f"{ann.__module__}.{ann.__qualname__}"
                        if isinstance(ann, type)
                        else repr(ann)
                    )
                continue
            if k.startswith("__"):
                continue
            if callable(v) or hasattr(type(v), "__get__"):
                continue
            try:
                class_attrs[k] = canonicalize(v)
            except (KeyGenerationError, RecursionError):
                continue
    except AttributeError:
        pass

    return (
        "__class__",
        obj.__module__,
        obj.__qualname__,
        [[k, class_attrs[k]] for k in sorted(class_attrs)],
        [[k, annotations[k]] for k in sorted(annotations)],
    )


# ---------------------------------------------------------------------------
# Standard-library value types
#
# これらは ``__dict__`` を持たない、または内部スロットが遅延的に埋まる
# (pathlib.Path) ため、属性の走査では安定したキーにならない。
# 値としての意味を表す形式を明示的に定義する。
# ---------------------------------------------------------------------------


@canonicalize.register(bytearray)
@canonicalize.register(memoryview)
def _canonicalize_bytes_like(obj: Any) -> tuple:
    return ("__bytes_like__", type(obj).__name__, bytes(obj))


@canonicalize.register(complex)
def _canonicalize_complex(obj: complex) -> tuple:
    return ("__complex__", obj.real, obj.imag)


@canonicalize.register(PurePath)
def _canonicalize_path(obj: PurePath) -> tuple:
    """Path → パス文字列。

    ``pathlib.Path`` は ``str()`` や ``hash()`` の結果を内部スロットにキャッシュ
    するため、属性を走査すると「使う前」と「使った後」でキーが変わってしまう。
    """
    return ("__path__", obj.as_posix())


@canonicalize.register(_dt.datetime)
def _canonicalize_datetime(obj: _dt.datetime) -> tuple:
    return ("__datetime__", obj.isoformat())


@canonicalize.register(_dt.date)
def _canonicalize_date(obj: _dt.date) -> tuple:
    return ("__date__", obj.isoformat())


@canonicalize.register(_dt.time)
def _canonicalize_time(obj: _dt.time) -> tuple:
    return ("__time__", obj.isoformat())


@canonicalize.register(_dt.timedelta)
def _canonicalize_timedelta(obj: _dt.timedelta) -> tuple:
    return ("__timedelta__", obj.days, obj.seconds, obj.microseconds)


@canonicalize.register(decimal.Decimal)
def _canonicalize_decimal(obj: decimal.Decimal) -> tuple:
    return ("__decimal__", str(obj))


@canonicalize.register(fractions.Fraction)
def _canonicalize_fraction(obj: fractions.Fraction) -> tuple:
    return (
        "__fraction__",
        canonicalize(obj.numerator),
        canonicalize(obj.denominator),
    )


@canonicalize.register(uuid.UUID)
def _canonicalize_uuid(obj: uuid.UUID) -> tuple:
    return ("__uuid__", str(obj))


@canonicalize.register(range)
def _canonicalize_range(obj: range) -> tuple:
    return (
        "__range__",
        canonicalize(obj.start),
        canonicalize(obj.stop),
        canonicalize(obj.step),
    )


@canonicalize.register(re.Pattern)
def _canonicalize_pattern(obj: re.Pattern) -> tuple:
    return ("__regex__", canonicalize(obj.pattern), obj.flags)


@canonicalize.register(types.SimpleNamespace)
def _canonicalize_namespace(obj: types.SimpleNamespace) -> tuple:
    return ("__namespace__", _canonicalize_dict(vars(obj)))


@canonicalize.register(types.MappingProxyType)
def _canonicalize_mappingproxy(obj: types.MappingProxyType) -> tuple:
    return ("__mappingproxy__", _canonicalize_dict(dict(obj)))


# ---------------------------------------------------------------------------
# Callables
#
# 関数オブジェクトは ``__dict__`` が空なので、属性の走査では「すべての関数が
# 同じキー」になる。モジュールレベルで定義された関数は module + qualname で
# 識別できるが、lambda とローカル関数には安定した名前がない。
# ---------------------------------------------------------------------------


@canonicalize.register(types.FunctionType)
def _canonicalize_function(obj: types.FunctionType) -> tuple:
    qualname = obj.__qualname__
    if "<lambda>" in qualname or "<locals>" in qualname:
        raise _unkeyable(
            obj,
            f"'{qualname}' is a lambda or a locally defined function and has no "
            "stable identity; pass a module-level function instead.",
        )
    return ("__function__", obj.__module__, qualname)


@canonicalize.register(types.BuiltinFunctionType)
def _canonicalize_builtin(obj: types.BuiltinFunctionType) -> tuple:
    owner = getattr(obj, "__self__", None)
    if owner is not None and not isinstance(owner, types.ModuleType):
        # 束縛済みの組み込みメソッド (例: [].append) は対象オブジェクトに依存する
        return ("__builtin_method__", canonicalize(owner), obj.__name__)
    return ("__builtin__", getattr(obj, "__module__", None) or "", obj.__qualname__)


@canonicalize.register(types.MethodType)
def _canonicalize_method(obj: types.MethodType) -> tuple:
    return ("__method__", canonicalize(obj.__self__), canonicalize(obj.__func__))


@canonicalize.register(functools.partial)
def _canonicalize_partial(obj: functools.partial) -> tuple:
    return (
        "__partial__",
        canonicalize(obj.func),
        canonicalize(obj.args),
        canonicalize(obj.keywords),
    )


# NumPy 配列は、既定のハンドラがダックタイピング (shape / dtype / tobytes) で
# 処理する。ここで numpy を import して型を登録することはしない。インストール
# されているだけで `import beautyspot` のたびに numpy が読み込まれてしまうため
# (ADR-061: 任意の依存は、必要になったときにだけ参照する)。


# ---------------------------------------------------------------------------
# Strategy & Policy
# ---------------------------------------------------------------------------


class Strategy(Enum):
    """
    Defines the strategy for hashing a specific argument.
    """

    DEFAULT = auto()  # Recursively canonicalize and hash (Default behavior)
    IGNORE = auto()  # Exclude from hash calculation completely
    FILE_CONTENT = auto()  # Treat as file path and hash its content (Strict)
    PATH_STAT = (
        auto()
    )  # Treat as file path and hash its metadata (Fast: path+size+mtime)


class KeyGenPolicy:
    """
    A policy object that binds to a function signature to generate cache keys
    based on argument-specific strategies.
    """

    def __init__(
        self,
        strategies: Dict[str, Strategy],
        default_strategy: Strategy = Strategy.DEFAULT,
    ):
        self.strategies = strategies
        self.default_strategy = default_strategy

    def bind(self, func: Callable[P, Any]) -> Callable[P, str]:
        """
        Creates a key generation function bound to the specific signature of `func`.

        Raises:
            ValidationError: 戦略に指定した引数名が、関数の引数に存在しない場合。
                綴りを間違えた ``KeyGen.ignore("verbos")`` が黙って無視され、
                キャッシュが効かない原因に気づけなくなるのを防ぐ。関数が
                ``**kwargs`` を受け取る場合は、どの名前が渡されるかを事前に
                判定できないため検証しない。
        """
        sig = inspect.signature(func)

        accepts_var_keyword = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        unknown = sorted(name for name in self.strategies if name not in sig.parameters)
        if unknown and not accepts_var_keyword:
            raise ValidationError(
                f"keygen refers to {unknown}, which "
                f"{'is not a parameter' if len(unknown) == 1 else 'are not parameters'}"
                f" of '{getattr(func, '__qualname__', repr(func))}'. "
                f"Its parameters are {list(sig.parameters)}."
            )

        # 先頭の引数が `self` / `cls` なら、メソッドが束縛されているインスタンスと
        # みなす。この引数を識別できなかったときに、対処方法の案内を「ignore で
        # 除外する」から「クラスで同一性を宣言する」に変えるためだけに使う
        # (キーの作り方には影響しない)。
        first = next(iter(sig.parameters), None)
        instance_param = first if first in ("self", "cls") else None

        def _bound_keygen(*args: P.args, **kwargs: P.kwargs) -> str:
            # Bind arguments to names, applying defaults
            try:
                bound = sig.bind(*args, **kwargs)
            except TypeError as e:
                raise ArgumentBindingError(str(e)) from e
            bound.apply_defaults()

            items_to_hash = []

            # Iterate over arguments in definition order
            for name, val in bound.arguments.items():
                strategy = self.strategies.get(name, self.default_strategy)

                if strategy == Strategy.IGNORE:
                    continue

                elif strategy == Strategy.FILE_CONTENT:
                    # Expecting val to be a path-like string
                    items_to_hash.append(KeyGen.from_file_content(str(val)))

                elif strategy == Strategy.PATH_STAT:
                    items_to_hash.append(KeyGen.from_path_stat(str(val)))

                else:  # DEFAULT
                    try:
                        items_to_hash.append(canonicalize(val))
                    except RecursionError as e:
                        raise KeyGenerationError(
                            f"Cannot derive a stable cache key: argument '{name}' "
                            "contains a circular reference or is nested too deeply."
                        ) from e
                    except KeyGenerationError as e:
                        detail = getattr(e, "_detail", None)
                        if name == instance_param and detail:
                            # `self` を ignore で除外すると、インスタンスごとの違い
                            # (モデル名や接続先) がキーから消え、別のインスタンスの
                            # 結果が返る。まず同一性の宣言を案内する。
                            raise KeyGenerationError(
                                f"Argument '{name}': {detail} "
                                + _INSTANCE_ADVICE.format(name=name)
                            ) from e
                        raise KeyGenerationError(f"Argument '{name}': {e}") from e

            # Hash the accumulated list of canonical items
            return KeyGen.hash_items(items_to_hash)

        return _bound_keygen


class KeyGen:
    """
    Generates stable cache keys (SHA-256) for function inputs (Identity Layer).
    """

    # Constants for convenience usage in KeyGen.map()
    HASH = Strategy.DEFAULT
    IGNORE = Strategy.IGNORE
    FILE_CONTENT = Strategy.FILE_CONTENT
    PATH_STAT = Strategy.PATH_STAT

    @staticmethod
    def _stat_or_missing(filepath: str) -> os.stat_result | None:
        """ファイルの stat を返す。ファイルが**無いと確認できた**場合だけ ``None``。

        ``os.path.exists`` は、権限がなくて確認できない場合にも ``False`` を返す。
        「無い」と「分からない」を同じキーにすると、状態の違うファイルが同じ
        キーになる。分からない場合はキャッシュしない (ADR-055)。
        """
        try:
            return os.stat(filepath)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except (OSError, ValueError) as e:
            raise KeyGenerationError(
                f"Cannot derive a stable cache key: the file '{filepath}' could "
                f"not be inspected ({type(e).__name__}: {e})."
            ) from e

    @staticmethod
    def from_path_stat(filepath: str) -> str:
        """Fast: path + size + mtime (SHA-256)"""
        stat = KeyGen._stat_or_missing(filepath)
        if stat is None:
            return f"MISSING_{filepath}"
        identifier = f"{filepath}_{stat.st_size}_{stat.st_mtime}"
        return hashlib.sha256(identifier.encode()).hexdigest()

    @staticmethod
    def from_file_content(filepath: str) -> str:
        """Strict: file content hash (SHA-256)"""
        if KeyGen._stat_or_missing(filepath) is None:
            return f"MISSING_{filepath}"

        hasher = hashlib.sha256()
        # Include extension to distinguish format changes
        hasher.update(os.path.splitext(filepath)[1].lower().encode())

        try:
            with open(filepath, "rb") as f:
                while chunk := f.read(65536):
                    hasher.update(chunk)
        except OSError as e:
            # 読めなかったファイルに固定のキーを与えると、内容が変わっても同じ
            # キーになる。内容を識別できない以上、キャッシュしない (ADR-055)。
            raise KeyGenerationError(
                f"Cannot derive a stable cache key: the file '{filepath}' could "
                f"not be read ({type(e).__name__}: {e})."
            ) from e
        return hasher.hexdigest()

    @staticmethod
    def _default(args: tuple, kwargs: dict) -> str:
        """
        Generates a stable SHA-256 hash from function arguments using recursive canonicalization.
        This is the default legacy behavior sensitive to args/kwargs structure.

        Raises:
            KeyGenerationError: 引数から安定したキーを生成できない場合。
                ``str()`` へのフォールバックは行わない。巨大な配列の省略表示や
                アドレスを含む表現は、誤ったキャッシュヒットや永久的なミスの
                原因になるため (ADR-055)。
        """
        try:
            # 1. Normalize structure
            normalized = [canonicalize(args), canonicalize(kwargs)]
        except RecursionError as e:
            raise KeyGenerationError(
                "Cannot derive a stable cache key: the arguments contain a "
                "circular reference or are nested too deeply."
            ) from e

        return KeyGen._pack_and_hash(normalized)

    @staticmethod
    def _pack_and_hash(canonical: Any) -> str:
        """正規化済みの構造を msgpack でバイト列にし、SHA-256 を計算する。"""
        try:
            packed = msgpack.packb(canonical)
        except Exception as e:
            raise KeyGenerationError(
                f"Cannot derive a stable cache key: the canonical form of the "
                f"arguments could not be packed ({type(e).__name__}: {e})."
            ) from e
        if packed is None:  # pragma: no cover - msgpack は bytes を返す
            raise KeyGenerationError("msgpack.packb returned None unexpectedly.")
        return hashlib.sha256(packed).hexdigest()

    @staticmethod
    def hash_items(items: list) -> str:
        """Helper to hash a list of canonicalized items."""
        return KeyGen._pack_and_hash(items)

    @staticmethod
    def from_custom_value(value: Any) -> str:
        """利用者の ``keygen`` 関数が返した、文字列以外の値からキーを作る。

        引数と同じ規則 (``canonicalize``) で正規化してからハッシュする。
        ``str()`` での代用はしない (ADR-055 / ADR-063)。

        Raises:
            KeyGenerationError: 値から安定したキーを作れない場合。
        """
        try:
            canonical = canonicalize(value)
        except RecursionError as e:
            raise KeyGenerationError(
                "Cannot derive a stable cache key: the value returned by the "
                "`keygen` function contains a circular reference or is nested "
                "too deeply."
            ) from e
        except KeyGenerationError as e:
            raise KeyGenerationError(
                f"The value returned by the `keygen` function cannot be used as "
                f"a cache key. Return a string, or a tuple of plain values. ({e})"
            ) from e
        return KeyGen._pack_and_hash(["__keygen__", canonical])

    # --- Factory Methods for Policies ---

    @classmethod
    def ignore(cls, *arg_names: str) -> KeyGenPolicy:
        """
        Creates a policy that ignores specific arguments (e.g., 'verbose', 'logger').
        """
        strategies = {name: Strategy.IGNORE for name in arg_names}
        return KeyGenPolicy(strategies, default_strategy=Strategy.DEFAULT)

    @classmethod
    def map(cls, **arg_strategies: Strategy) -> KeyGenPolicy:
        """
        Creates a policy with explicit strategies for specific arguments.
        """
        return KeyGenPolicy(arg_strategies, default_strategy=Strategy.DEFAULT)

    @classmethod
    def file_content(cls, *arg_names: str) -> KeyGenPolicy:
        """
        Creates a policy that treats specified arguments as file paths and hashes their content.
        """
        strategies = {name: Strategy.FILE_CONTENT for name in arg_names}
        return KeyGenPolicy(strategies, default_strategy=Strategy.DEFAULT)

    @classmethod
    def path_stat(cls, *arg_names: str) -> KeyGenPolicy:
        """
        Creates a policy that treats specified arguments as file paths and hashes their metadata (stat).
        """
        strategies = {name: Strategy.PATH_STAT for name in arg_names}
        return KeyGenPolicy(strategies, default_strategy=Strategy.DEFAULT)
