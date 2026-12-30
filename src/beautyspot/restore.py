# src/beautyspot/restore.py
"""戻り値アノテーションに基づく、キャッシュ値の復元 (ADR-059)。

保存形式 (MessagePack) は型情報を持たない素のデータである。dataclass や
pydantic モデルは map として、tuple / set は array として保存される。

読み出した素のデータをどの型に戻すかは、**関数の戻り値アノテーション**から
決める。キャッシュデータにクラスの場所を書き込まず、データを根拠に型を
import することもしない。これにより、

* キャッシュを読むことで、データが指定した任意のクラスが構築されることがない
* クラスを移動・改名しても、過去のキャッシュを読める

という pickle 不採用 (ADR-008) の利点を保ったまま、型登録なしで構造化された
戻り値を扱える。

アノテーションが無い場合や、構造化された型の候補が複数あって一意に
決められない場合 (``A | B``) は、素のデータのまま返す。別の型として
復元してしまうくらいなら、復元しない。
"""

from __future__ import annotations

import collections.abc as cabc
import dataclasses
import enum
import inspect
import logging
import types
import typing
from typing import Any, Callable, Optional

from beautyspot.exceptions import SerializationError

logger = logging.getLogger(__name__)

Converter = Callable[[Any], Any]

_NoneType = type(None)
_EMPTY = inspect.Signature.empty


class _Ambiguous(Exception):
    """復元先の型を一意に決められないアノテーション。"""


def is_pydantic_model_type(tp: Any) -> bool:
    """pydantic v2 の BaseModel 互換クラスかを、pydantic を import せずに判定する。"""
    return (
        isinstance(tp, type)
        and callable(getattr(tp, "model_validate", None))
        and callable(getattr(tp, "model_dump", None))
    )


def _is_namedtuple_type(tp: Any) -> bool:
    return (
        isinstance(tp, type)
        and issubclass(tp, tuple)
        and isinstance(getattr(tp, "_fields", None), tuple)
    )


def _type_name(tp: Any) -> str:
    return getattr(tp, "__qualname__", None) or repr(tp)


# --- pydantic の計算フィールド (computed_field) -----------------------------
#
# 保存時の `model_dump(mode="json")` は、計算フィールドの値も書き出す。読み戻す
# ときにそれをそのまま検証へ渡すと、モデルの設定によって次のようになる。
#
#   extra="forbid" : 「余分な入力」として拒否され、保存はできても読み戻せない
#   extra="allow"  : 余分なフィールドとして取り込まれ、元のモデルと等しくならない
#   extra="ignore" : 無視される (問題なし)
#
# 計算フィールドは、読み戻したモデルが自分で計算し直す値である。検証の前に
# 取り除く。保存形式は変えない (型ヒントなしで dict として受け取る利用者には、
# これまでどおり計算フィールドの値も見える)。

Stripper = Callable[[Any], Any]

_SEQUENCE_ORIGINS = (list, set, frozenset, cabc.Sequence, cabc.MutableSequence, cabc.Set)
_MAPPING_ORIGINS = (dict, cabc.Mapping, cabc.MutableMapping)


def _is_union(origin: Any) -> bool:
    return origin is typing.Union or origin is types.UnionType


def _computed_stripper(annotation: Any, memo: dict[Any, Optional[Stripper]]) -> Optional[Stripper]:
    """``annotation`` の型の保存データから、計算フィールドを取り除く関数を返す。

    取り除くものが無い型では ``None`` を返す (大半の型はこちらで、読み戻しの
    コストは増えない)。入力は変更せず、変更が必要な階層だけコピーする。
    """
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return _computed_stripper(typing.get_args(annotation)[0], memo)

    if is_pydantic_model_type(annotation):
        return _model_stripper(annotation, memo)

    args = typing.get_args(annotation)
    if _is_union(origin):
        # 取り除くのは、型が 1 つに決まる場合 (`Model | None`) だけ。
        # `Cat | Dog` のように候補が複数あると、どの型として保存されたかは
        # 分からない。`Cat` の計算フィールドと同じ名前の、`Dog` の通常の
        # フィールドを消すと、`Dog` を `Cat` として読み戻してしまう。
        members = [a for a in args if a is not type(None)]
        if len(members) != 1:
            return None
        only = _computed_stripper(members[0], memo)
        if only is None:
            return None
        return lambda value: value if value is None else only(value)

    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            item = _computed_stripper(args[0], memo)
            return None if item is None else _each(item)
        per_position = [_computed_stripper(a, memo) for a in args]
        if not any(per_position):
            return None

        def strip_tuple(value: Any) -> Any:
            if not isinstance(value, (list, tuple)) or len(value) != len(per_position):
                return value
            return [st(v) if st else v for st, v in zip(per_position, value)]

        return strip_tuple

    if origin in _SEQUENCE_ORIGINS and args:
        item = _computed_stripper(args[0], memo)
        return None if item is None else _each(item)

    if origin in _MAPPING_ORIGINS and len(args) == 2:
        item = _computed_stripper(args[1], memo)
        if item is None:
            return None
        return lambda value: (
            {k: item(v) for k, v in value.items()}
            if isinstance(value, cabc.Mapping)
            else value
        )

    return None


def _each(item: Stripper) -> Stripper:
    return lambda value: (
        [item(v) for v in value] if isinstance(value, (list, tuple)) else value
    )


def _model_stripper(tp: Any, memo: dict[Any, Optional[Stripper]]) -> Optional[Stripper]:
    if tp in memo:
        cached = memo[tp]
        if cached is not _PENDING:
            return cached
        # 自分自身を (直接または間接に) 含むモデル。組み立てが終わってから参照する。
        return lambda value: (memo[tp] or _identity)(value)

    memo[tp] = _PENDING
    computed = frozenset(getattr(tp, "model_computed_fields", None) or ())
    nested: dict[str, Stripper] = {}
    for name, info in (getattr(tp, "model_fields", None) or {}).items():
        sub = _computed_stripper(getattr(info, "annotation", None), memo)
        if sub is not None:
            nested[name] = sub

    if not computed and not nested:
        memo[tp] = None
        return None

    def strip_model(value: Any) -> Any:
        if not isinstance(value, cabc.Mapping):
            return value  # すでにモデルのインスタンス、または想定外の形
        out = {k: v for k, v in value.items() if k not in computed}
        for name, sub in nested.items():
            if name in out:
                out[name] = sub(out[name])
        return out

    memo[tp] = strip_model
    return strip_model


def _identity(value: Any) -> Any:
    return value


_PENDING: Any = _identity  # 組み立て中の目印 (memo の値として、本物の関数と区別できればよい)


_HIDDEN = (
    "(the message is not shown here, because it may contain the value; "
    "see the chained exception)"
)


def _reason(error: BaseException) -> str:
    """元の例外から、**値の中身を含まない**説明を作る。

    復元の失敗は、WARNING ログ (キャッシュヒット時) や例外のメッセージ (初回の
    実行時) になる。元の例外の文面には、入力された値がそのまま入ることがある
    (pydantic は既定で ``input_value=...`` を含める)。結果には秘密や個人情報が
    入りうるので、メッセージには「どこが、なぜ失敗したか」だけを出す。

    元の例外は ``__cause__`` として残る。値を見たい場合は、そちらを参照する。
    """
    describe = getattr(error, "errors", None)
    if callable(describe):  # pydantic の ValidationError
        try:
            details: Any = describe(
                include_url=False, include_context=False, include_input=False
            )
            lines = [
                "  {}: {}".format(
                    ".".join(str(part) for part in item.get("loc", ())) or "(root)",
                    item.get("msg", item.get("type", "invalid")),
                )
                for item in details
            ]
            count = len(lines)
            noun = "validation error" if count == 1 else "validation errors"
            return f"{count} {noun}:\n" + "\n".join(lines)
        except Exception:
            pass
    return f"{type(error).__name__} was raised while building the value {_HIDDEN}."


def _fail(tp: Any, value: Any, reason: str) -> SerializationError:
    return SerializationError(
        f"Cannot restore a cached value of type '{type(value).__name__}' "
        f"to '{_type_name(tp)}': {reason}"
    )


HIDES_CAUSE = "_beautyspot_hides_cause"


def _fail_hidden(tp: Any, value: Any, error: BaseException) -> SerializationError:
    """元の例外の文面を伏せた失敗を作る (``raise ... from error`` で使う)。

    元の例外は原因として残すが、その文面には値が入りうる。beautyspot 自身が
    この失敗をログに出すときに原因まで出力しないよう、目印を付けておく。
    """
    failure = _fail(tp, value, _reason(error))
    setattr(failure, HIDES_CAUSE, True)
    return failure


class _Compiler:
    """アノテーションを、素のデータから値を組み立てる関数へ変換する。

    変換が不要な型 (``str`` や ``dict`` など) に対しては None を返す。
    """

    def __init__(self) -> None:
        # 自己参照する型 (木構造の dataclass など) のためのメモ
        self._memo: dict[Any, Optional[Converter]] = {}
        self._in_progress: set[Any] = set()

    def compile(self, tp: Any) -> Optional[Converter]:
        if tp is Any or tp is _EMPTY or tp is None or tp is _NoneType or tp is object:
            return None

        origin = typing.get_origin(tp)
        args = typing.get_args(tp)

        if origin is typing.Annotated:
            return self.compile(args[0])

        supertype = getattr(tp, "__supertype__", None)  # typing.NewType
        if supertype is not None:
            return self.compile(supertype)

        if origin is typing.Union or origin is types.UnionType:
            return self._compile_union(args)

        if origin is None:
            return self._compile_class(tp)

        return self._compile_generic(tp, origin, args)

    # --- Union -----------------------------------------------------------

    def _compile_union(self, args: tuple) -> Optional[Converter]:
        members = [a for a in args if a is not _NoneType]
        converters = [self.compile(m) for m in members]
        needing = [c for c in converters if c is not None]
        if not needing:
            return None
        if len(members) > 1:
            # 例: `A | B`、`str | Model`。保存データには型の区別が無いため、
            # どちらとして復元すべきかを確実には決められない。
            raise _Ambiguous()

        inner = needing[0]
        return lambda v: None if v is None else inner(v)

    # --- クラス -----------------------------------------------------------

    def _compile_class(self, tp: Any) -> Optional[Converter]:
        if not isinstance(tp, type):
            return None  # TypeVar / Literal / 文字列のまま残った前方参照 など

        if tp in self._memo:
            return self._memo[tp]
        if tp in self._in_progress:
            # 自己参照。完成後のコンバータを呼び出し時に参照する。
            return lambda v, _tp=tp: self._call_memo(_tp, v)

        if is_pydantic_model_type(tp):
            return self._remember(tp, self._pydantic_converter(tp))

        if dataclasses.is_dataclass(tp):
            self._in_progress.add(tp)
            try:
                conv = self._dataclass_converter(tp)
            finally:
                self._in_progress.discard(tp)
            return self._remember(tp, conv)

        if _is_namedtuple_type(tp):
            self._in_progress.add(tp)
            try:
                conv = self._namedtuple_converter(tp)
            finally:
                self._in_progress.discard(tp)
            return self._remember(tp, conv)

        if issubclass(tp, enum.Enum):
            return self._remember(tp, self._enum_converter(tp))

        if tp is tuple:
            return self._sequence_converter(tp, tuple, None)
        if tp is set or tp is frozenset:
            return self._sequence_converter(tp, tp, None)

        return None

    def _remember(self, tp: Any, conv: Optional[Converter]) -> Optional[Converter]:
        self._memo[tp] = conv
        return conv

    def _call_memo(self, tp: Any, value: Any) -> Any:
        conv = self._memo.get(tp)
        return conv(value) if conv is not None else value

    @staticmethod
    def _pydantic_converter(tp: Any) -> Converter:
        # 保存したデータのキーは **フィールド名** である (model_dump の既定)。
        # 一方、alias を持つモデルの検証は、既定では alias しか受け付けない。
        # そのままでは `Field(alias="fooBar")` や `alias_generator=to_camel` を
        # 使うモデルを、保存はできても読み戻せない。フィールド名でも検証する
        # よう指定する (pydantic 2.11 以降。それより前には、この引数が無い)。
        validate_kwargs: dict[str, Any] = {"strict": False}
        try:
            if "by_name" in inspect.signature(tp.model_validate).parameters:
                validate_kwargs["by_name"] = True
        except (TypeError, ValueError):
            pass

        # 保存データに含まれる計算フィールドは、検証の前に取り除く (入れ子も含む)。
        strip = _computed_stripper(tp, {})

        def convert(value: Any) -> Any:
            if isinstance(value, tp):
                return value
            try:
                if strip is not None:
                    value = strip(value)
                # 保存時は JSON 互換の形 (model_dump(mode="json")) にしているため、
                # strict なモデルでも読み戻せるよう lax モードで検証する。
                return tp.model_validate(value, **validate_kwargs)
            except Exception as e:
                raise _fail_hidden(tp, value, e) from e

        return convert

    def _dataclass_converter(self, tp: Any) -> Converter:
        fields = dataclasses.fields(tp)
        try:
            hints = typing.get_type_hints(tp)
        except Exception:
            hints = {}
        field_converters = {
            f.name: self.compile(hints.get(f.name, Any)) for f in fields
        }
        names = {f.name for f in fields}
        required = [
            f.name
            for f in fields
            if f.init
            and f.default is dataclasses.MISSING
            and f.default_factory is dataclasses.MISSING
        ]

        def convert(value: Any) -> Any:
            if isinstance(value, tp):
                return value
            if not isinstance(value, cabc.Mapping):
                raise _fail(tp, value, "expected a mapping of field names to values.")
            unknown = [k for k in value if k not in names]
            if unknown:
                raise _fail(
                    tp, value, f"unknown fields {sorted(map(str, unknown))} "
                    "(the class definition may have changed since the value was cached)."
                )
            missing = [name for name in required if name not in value]
            if missing:
                raise _fail(
                    tp, value, f"missing fields {missing} "
                    "(the class definition may have changed since the value was cached)."
                )
            init_kwargs: dict[str, Any] = {}
            post_init: dict[str, Any] = {}
            for f in fields:
                if f.name not in value:
                    continue
                conv = field_converters[f.name]
                item = value[f.name]
                item = conv(item) if conv is not None else item
                (init_kwargs if f.init else post_init)[f.name] = item
            try:
                obj = tp(**init_kwargs)
                for name, item in post_init.items():
                    object.__setattr__(obj, name, item)
            except SerializationError:
                raise
            except Exception as e:
                raise _fail_hidden(tp, value, e) from e
            return obj

        return convert

    def _namedtuple_converter(self, tp: Any) -> Converter:
        try:
            hints = typing.get_type_hints(tp)
        except Exception:
            hints = {}
        converters = [self.compile(hints.get(name, Any)) for name in tp._fields]

        def convert(value: Any) -> Any:
            if isinstance(value, tp):
                return value
            if not isinstance(value, (list, tuple)):
                raise _fail(tp, value, "expected a sequence.")
            items = [
                conv(item) if conv is not None else item
                for conv, item in zip(converters, value)
            ]
            try:
                return tp(*items, *value[len(converters):])
            except Exception as e:
                raise _fail_hidden(tp, value, e) from e

        return convert

    @staticmethod
    def _enum_converter(tp: Any) -> Converter:
        def convert(value: Any) -> Any:
            if isinstance(value, tp):
                return value
            try:
                return tp(value)
            except ValueError as e:
                raise _fail(
                    tp, value, "the value is not a member of the enum "
                    "(the enum may have changed since the value was cached)."
                ) from e
            except Exception as e:
                raise _fail_hidden(tp, value, e) from e

        return convert

    # --- ジェネリクス -----------------------------------------------------

    def _compile_generic(self, tp: Any, origin: Any, args: tuple) -> Optional[Converter]:
        if origin is tuple:
            if len(args) == 2 and args[1] is Ellipsis:
                return self._sequence_converter(tp, tuple, self.compile(args[0]))
            if args == ((),) or not args:
                return self._sequence_converter(tp, tuple, None)
            return self._fixed_tuple_converter(tp, [self.compile(a) for a in args])

        if origin in (set, frozenset):
            return self._sequence_converter(
                tp, origin, self.compile(args[0]) if args else None
            )
        if origin in (cabc.Set, cabc.MutableSet):
            return self._sequence_converter(
                tp, set, self.compile(args[0]) if args else None
            )

        if origin in (
            list,
            cabc.Sequence,
            cabc.MutableSequence,
            cabc.Collection,
            cabc.Iterable,
        ):
            item = self.compile(args[0]) if args else None
            if item is None:
                return None
            return self._sequence_converter(tp, list, item)

        if origin in (dict, cabc.Mapping, cabc.MutableMapping):
            key = self.compile(args[0]) if args else None
            val = self.compile(args[1]) if len(args) > 1 else None
            if key is None and val is None:
                return None

            def convert_mapping(value: Any) -> Any:
                if not isinstance(value, cabc.Mapping):
                    raise _fail(tp, value, "expected a mapping.")
                return {
                    (key(k) if key is not None else k): (
                        val(v) if val is not None else v
                    )
                    for k, v in value.items()
                }

            return convert_mapping

        if isinstance(origin, type):
            # 型引数付きの dataclass など (例: `Page[Item]`)。型引数は使わず、
            # クラス自身の定義に従って復元する。
            return self._compile_class(origin)

        return None

    @staticmethod
    def _sequence_converter(
        tp: Any, factory: Callable[[Any], Any], item: Optional[Converter]
    ) -> Converter:
        def convert(value: Any) -> Any:
            if not isinstance(value, (list, tuple, set, frozenset)):
                raise _fail(tp, value, "expected a sequence.")
            if item is None:
                return factory(value)
            return factory(item(v) for v in value)

        return convert

    @staticmethod
    def _fixed_tuple_converter(
        tp: Any, items: list[Optional[Converter]]
    ) -> Converter:
        def convert(value: Any) -> Any:
            if not isinstance(value, (list, tuple)):
                raise _fail(tp, value, "expected a sequence.")
            if len(value) != len(items):
                raise _fail(
                    tp, value, f"expected {len(items)} items, got {len(value)}."
                )
            return tuple(
                conv(v) if conv is not None else v for conv, v in zip(items, value)
            )

        return convert


def compile_converter(annotation: Any) -> Optional[Converter]:
    """アノテーションから復元用の関数を作る。

    Returns:
        変換が不要なら None。

    Raises:
        _Ambiguous: 復元先の型を一意に決められない場合。
    """
    return _Compiler().compile(annotation)


def element_annotation(annotation: Any) -> Any:
    """ジェネレータ系の戻り値アノテーションから、要素の型を取り出す。

    ``Iterator[T]`` / ``Iterable[T]`` / ``Generator[T, S, R]`` /
    ``AsyncIterator[T]`` / ``AsyncIterable[T]`` / ``AsyncGenerator[T, S]``
    に対して ``T`` を返す。該当しなければ ``Any``。
    """
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin in (
        cabc.Iterator,
        cabc.Iterable,
        cabc.Generator,
        cabc.AsyncIterator,
        cabc.AsyncIterable,
        cabc.AsyncGenerator,
    ) and args:
        return args[0]
    return Any


class Restorer:
    """関数の戻り値アノテーションに従って、キャッシュ値を復元する。

    アノテーションの解決は最初の利用時まで遅延する。デコレーションの時点では、
    モジュールの後方で定義されるクラスへの参照をまだ解決できないことがあるため。

    復元は冪等である。すでに目的の型になっている値は、そのまま返す。
    """

    def __init__(self, func: Callable, *, elements: bool = False):
        self._func = func
        self._elements = elements
        self._resolved = False
        self._converter: Optional[Converter] = None

    def _resolve(self) -> Optional[Converter]:
        func = self._func
        name = getattr(func, "__qualname__", repr(func))
        annotation: Any = _EMPTY
        try:
            annotation = typing.get_type_hints(func).get("return", _EMPTY)
        except Exception as e:
            raw = getattr(func, "__annotations__", {}).get("return", _EMPTY)
            if raw is not _EMPTY:
                logger.warning(
                    "The return annotation of '%s' could not be resolved (%s); "
                    "cached results are returned as plain data (dict / list).",
                    name,
                    e,
                )

        if self._elements:
            annotation = element_annotation(annotation)

        try:
            return compile_converter(annotation)
        except _Ambiguous:
            logger.warning(
                "The return annotation of '%s' allows more than one structured "
                "type (%r), so cached data cannot be mapped back to a single "
                "type. Results are returned as plain data (dict / list). "
                "Annotate a single return type to get typed results.",
                name,
                annotation,
            )
            return None
        except Exception as e:  # 想定外のアノテーションでキャッシュ自体を壊さない
            logger.warning(
                "The return annotation of '%s' is not supported (%s); "
                "cached results are returned as plain data.",
                name,
                e,
            )
            return None

    def __call__(self, value: Any) -> Any:
        if not self._resolved:
            # 競合しても同じ結果になるだけなので、ロックは取らない
            self._converter = self._resolve()
            self._resolved = True
        converter = self._converter
        return converter(value) if converter is not None else value
