# tests/scenarios/test_zero_config.py
"""設定なしで「そのまま使える」ことの回帰テスト (ADR-059)。

* LLM SDK が返すような値 (pydantic モデル、dataclass) を、型登録なしでキャッシュできる
* 初回の呼び出しと、2 回目以降 (キャッシュヒット) で、同じ値が返る
* 同じ意味の呼び出しは、書き方が違っても同じキャッシュを使う
* 既定値が利用者を驚かせない (無期限保持)
"""

from __future__ import annotations

import dataclasses
import enum
import logging
from datetime import datetime, timezone
from typing import Literal, NamedTuple, Optional

import pytest
from pydantic import BaseModel

import beautyspot as bs


@pytest.fixture
def spot(tmp_path):
    db = bs.SQLiteTaskDB(tmp_path / "zero.db")
    s = bs.Spot(name="zero", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs"))
    yield s
    s.shutdown()
    db.shutdown()


# --- LLM SDK の応答を模したモデル -------------------------------------------


class Usage(BaseModel):
    prompt_tokens: int
    completion_tokens: int


class Message(BaseModel):
    role: Literal["assistant", "user"]
    content: Optional[str] = None


class Choice(BaseModel):
    index: int
    message: Message
    finish_reason: Optional[str] = None


class ChatCompletion(BaseModel):
    id: str
    created: datetime
    choices: list[Choice]
    usage: Optional[Usage] = None


def _completion(text: str) -> ChatCompletion:
    return ChatCompletion(
        id="cmpl-1",
        created=datetime(2026, 1, 1, tzinfo=timezone.utc),
        choices=[Choice(index=0, message=Message(role="assistant", content=text))],
        usage=Usage(prompt_tokens=3, completion_tokens=5),
    )


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


@dataclasses.dataclass
class Span:
    start: int
    end: int


@dataclasses.dataclass
class Extraction:
    text: str
    spans: list[Span]
    color: Color
    tags: frozenset[str]
    parent: Optional["Extraction"] = None


class Point(NamedTuple):
    x: int
    y: int


# --- 戻り値の自動対応 -------------------------------------------------------


def test_pydantic_response_is_cached_without_registration(spot):
    calls = []

    @spot.mark
    def ask(prompt: str) -> ChatCompletion:
        calls.append(prompt)
        return _completion(f"answer to {prompt}")

    first = ask("hi")
    second = ask("hi")

    assert calls == ["hi"]
    assert isinstance(first, ChatCompletion) and isinstance(second, ChatCompletion)
    assert first == second
    assert second.choices[0].message.content == "answer to hi"
    assert second.created == datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_dataclass_result_roundtrips_with_nested_types(spot):
    calls = []

    @spot.mark
    def extract(text: str) -> Extraction:
        calls.append(text)
        inner = Extraction("in", [Span(0, 1)], Color.BLUE, frozenset({"x"}))
        return Extraction(text, [Span(0, 2), Span(3, 5)], Color.RED, frozenset({"a", "b"}), inner)

    first = extract("doc")
    second = extract("doc")

    assert calls == ["doc"]
    assert first == second
    assert isinstance(second.spans[1], Span)
    assert second.color is Color.RED
    assert second.tags == frozenset({"a", "b"})
    assert isinstance(second.parent, Extraction) and second.parent.color is Color.BLUE


def test_tuple_and_container_annotations_are_restored(spot):
    @spot.mark
    def pair(x: int) -> tuple[int, str]:
        return x, str(x)

    @spot.mark
    def models(n: int) -> list[Message]:
        return [Message(role="user", content=str(i)) for i in range(n)]

    @spot.mark
    def by_name(n: int) -> dict[str, Span]:
        return {"a": Span(0, n)}

    @spot.mark
    def point(x: int) -> Point:
        return Point(x, x + 1)

    @spot.mark
    def maybe(flag: bool) -> Optional[Span]:
        return Span(1, 2) if flag else None

    for _ in range(2):  # 1 回目 = 実行、2 回目 = キャッシュ
        assert pair(1) == (1, "1") and isinstance(pair(1), tuple)
        assert models(2) == [Message(role="user", content="0"), Message(role="user", content="1")]
        assert by_name(3) == {"a": Span(0, 3)}
        assert point(1) == Point(1, 2) and isinstance(point(1), Point)
        assert maybe(True) == Span(1, 2)
        assert maybe(False) is None


@pytest.mark.asyncio
async def test_async_function_results_are_restored(spot):
    calls = []

    @spot.mark
    async def ask(prompt: str) -> ChatCompletion:
        calls.append(prompt)
        return _completion(prompt)

    first = await ask("q")
    second = await ask("q")

    assert calls == ["q"]
    assert isinstance(second, ChatCompletion) and first == second


# --- 初回とキャッシュヒット時の一致 -----------------------------------------


def test_first_call_and_cache_hit_return_equal_values_without_annotation(spot):
    """アノテーションが無ければ素のデータが返るが、初回から一貫していること。"""

    @spot.mark
    def untyped(x):
        return (x, {"s": {1, 2}}, Span(0, x), Message(role="user", content="c"))

    first = untyped(3)
    second = untyped(3)

    assert first == second
    assert type(first) is type(second) is list
    assert first[0] == 3
    assert sorted(first[1]["s"]) == [1, 2]
    assert first[2] == {"start": 0, "end": 3}
    assert first[3] == {"role": "user", "content": "c"}


def test_returned_value_is_independent_of_the_original_object(spot):
    """呼び出し元が受け取るのは保存形式から復元した値で、関数内のオブジェクトではない。"""
    original = {"items": [1, 2]}

    @spot.mark
    def build(x: int) -> dict:
        return original

    result = build(1)
    result["items"].append(3)

    assert original == {"items": [1, 2]}
    assert build(1) == {"items": [1, 2]}


def test_ambiguous_union_returns_plain_data_and_warns(spot, caplog):
    """`A | B` はどちらに復元すべきか決められないため、素のデータを返すこと。"""

    @spot.mark
    def either(kind: str) -> Span | Message:
        return Span(1, 2) if kind == "span" else Message(role="user")

    with caplog.at_level(logging.WARNING, logger="beautyspot.restore"):
        first = either("span")
        second = either("span")

    assert first == second == {"start": 1, "end": 2}
    assert "more than one structured type" in caplog.text


def test_stale_cache_entry_is_recomputed_when_the_class_changed(spot):
    """保存後にクラス定義が変わって復元できない場合は、再実行されること。"""
    calls = []

    def make(return_type, value):
        def load(x: int):
            calls.append(x)
            return value

        load.__annotations__["return"] = return_type
        load.__module__, load.__qualname__ = __name__, "load_versioned"
        return spot.mark(load)

    @dataclasses.dataclass
    class Old:
        a: int

    @dataclasses.dataclass
    class New:
        a: int
        b: int  # 必須フィールドの追加 → 古いデータからは構築できない

    assert make(Old, Old(1))(1) == Old(1)
    assert make(New, New(1, 2))(1) == New(1, 2)  # 古いエントリは使われず再実行
    assert calls == [1, 1]
    assert make(New, New(9, 9))(1) == New(1, 2)  # 以後はキャッシュヒット
    assert calls == [1, 1]


def test_unserializable_result_still_raises_with_helpful_hint(spot):
    class Opaque:
        pass

    @spot.mark
    def bad(x):
        return Opaque()

    with pytest.raises(bs.SerializationError, match="out of the box"):
        bad(1)


def test_unserializable_result_is_returned_as_is_when_saving_in_background(tmp_path):
    errors = []
    db = bs.SQLiteTaskDB(tmp_path / "bg.db")
    spot = bs.Spot(
        name="bg",
        db=db,
        storage_backend=bs.LocalStorage(tmp_path / "blobs"),
        save_sync=False,
        on_save_error=lambda err, ctx: errors.append((type(err).__name__, ctx.func_name)),
    )

    class Opaque:
        pass

    @spot.mark
    def bad(x):
        return Opaque()

    try:
        assert isinstance(bad(1), Opaque)  # 例外にはならず、結果は返る
        assert errors == [("SerializationError", "bad")]  # ただし失敗は通知される
    finally:
        spot.shutdown()
        db.shutdown()


def test_registered_types_still_take_precedence(spot):
    @spot.register(
        code=30,
        encoder=lambda s: [s.start, s.end],
        decoder=lambda v: RegisteredSpan(*v),
    )
    class RegisteredSpan(Span):
        pass

    @spot.mark
    def get(x: int) -> RegisteredSpan:
        return RegisteredSpan(x, x + 1)

    assert get(1) == RegisteredSpan(1, 2)
    assert isinstance(get(1), RegisteredSpan)


# --- キーのシグネチャ束縛 ---------------------------------------------------


def test_equivalent_call_styles_share_one_cache_entry(spot):
    calls = []

    @spot.mark
    def f(x, y=10, *, z=0):
        calls.append((x, y, z))
        return x + y + z

    assert f(3) == f(x=3) == f(3, 10) == f(3, y=10) == f(x=3, y=10, z=0) == 13
    assert calls == [(3, 10, 0)]

    assert f(3, 11) == 14  # 値が違えば別のエントリ
    assert len(calls) == 2


def test_var_args_and_kwargs_are_part_of_the_key(spot):
    calls = []

    @spot.mark
    def g(a, *rest, **opts):
        calls.append(1)
        return [a, list(rest), opts]

    g(1, 2, 3, k=1)
    g(1, 2, 3, k=1)
    g(1, 2, k=1)
    g(1, 2, 3, k=2)
    assert len(calls) == 3


def test_invalid_call_raises_the_functions_own_type_error(spot):
    """引数の過不足は、デコレータなしの場合と同じ TypeError になること。"""

    def plain(x, y):
        return x + y

    marked = spot.mark(plain)

    with pytest.raises(TypeError) as plain_err:
        plain(1)  # type: ignore[call-arg]
    with pytest.raises(TypeError) as marked_err:
        marked(1)  # type: ignore[call-arg]

    assert str(marked_err.value) == str(plain_err.value)
    assert not isinstance(marked_err.value, bs.BeautySpotError)


def test_builtin_callables_without_signature_can_still_be_cached(spot):
    with spot.cached_run(max) as cached_max:
        assert cached_max(1, 5, 3) == 5
        assert cached_max(1, 5, 3) == 5


# --- 既定値 -----------------------------------------------------------------


def test_results_are_kept_indefinitely_by_default(tmp_path, monkeypatch, inspect_db):
    monkeypatch.chdir(tmp_path)
    spot = bs.Spot("defaults")

    @spot.mark
    def paid_call(x):
        return x

    @spot.mark(retention="7d")
    def weekly(x):
        return x

    paid_call(1)
    weekly(1)
    spot.shutdown()

    rows = {r["func_name"]: r for r in inspect_db(tmp_path / ".beautyspot" / "defaults.db")}
    assert rows["paid_call"]["expires_at"] is None
    assert rows["weekly"]["expires_at"] is not None
