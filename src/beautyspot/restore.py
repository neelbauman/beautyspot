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


def _fail(tp: Any, value: Any, reason: str) -> SerializationError:
    return SerializationError(
        f"Cannot restore a cached value of type '{type(value).__name__}' "
        f"to '{_type_name(tp)}': {reason}"
    )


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
        def convert(value: Any) -> Any:
            if isinstance(value, tp):
                return value
            try:
                # 保存時は JSON 互換の形 (model_dump(mode="json")) にしているため、
                # strict なモデルでも読み戻せるよう lax モードで検証する。
                return tp.model_validate(value, strict=False)
            except Exception as e:
                raise _fail(tp, value, str(e)) from e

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
                raise _fail(tp, value, str(e)) from e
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
                raise _fail(tp, value, str(e)) from e

        return convert

    @staticmethod
    def _enum_converter(tp: Any) -> Converter:
        def convert(value: Any) -> Any:
            if isinstance(value, tp):
                return value
            try:
                return tp(value)
            except Exception as e:
                raise _fail(tp, value, str(e)) from e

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
