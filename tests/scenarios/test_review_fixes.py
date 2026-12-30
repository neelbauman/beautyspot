# tests/scenarios/test_review_fixes.py
"""リポジトリのレビューで見つかった、キー以外の不具合の回帰テスト。

* 設定の誤りが、関数を実行した (課金された) 後で見つかる
* alias を持つ pydantic モデルを保存できるが読み戻せない
* 任意の依存 (boto3 / numpy) が ``import beautyspot`` だけで読み込まれる
* 保存の失敗 1 件に対して ``on_save_error`` が 2 回呼ばれる
* CLI の ``--blob-dir s3://...`` がローカルのディレクトリとして扱われる
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Iterator

import pytest
from pydantic import BaseModel, ConfigDict, Field, computed_field
from pydantic.alias_generators import to_camel

import beautyspot as bs
from beautyspot.exceptions import ValidationError
from beautyspot.maintenance import MaintenanceService


@pytest.fixture
def spot(tmp_path):
    db = bs.SQLiteTaskDB(tmp_path / "fixes.db")
    s = bs.Spot(name="fixes", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs"))
    yield s
    s.shutdown()
    db.shutdown()


# --- 設定の誤りは、関数を実行する前に見つける ---------------------------------


def test_invalid_retention_is_rejected_at_decoration_time(spot):
    executed = []

    with pytest.raises(ValidationError, match="Invalid retention format"):

        @spot.mark(retention="1w")
        def paid_call(x):
            executed.append(x)
            return x

    assert executed == []


def test_invalid_retention_is_rejected_by_cached_run(spot):
    with pytest.raises(ValidationError, match="must be a positive number"):
        with spot.cached_run(len, retention=-5):
            pass


def test_forever_retention_is_still_accepted(spot):
    @spot.mark(retention=bs.Retention.FOREVER)
    def f(x):
        return x

    assert f(1) == 1


def test_invalid_rule_retention_is_rejected_when_the_policy_is_built():
    with pytest.raises(ValidationError, match="Invalid retention format"):
        bs.LifecyclePolicy(rules=[bs.Rule(pattern="*", retention="2 weeks")])


# --- alias を持つ pydantic モデル ----------------------------------------------


class Aliased(BaseModel):
    foo_bar: int = Field(alias="fooBar")


class CamelResponse(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel)

    request_id: str
    inner_item: Aliased


def test_pydantic_model_with_alias_roundtrips(spot):
    calls = []

    @spot.mark
    def fetch(x: int) -> CamelResponse:
        calls.append(x)
        return CamelResponse(requestId="r1", innerItem=Aliased(fooBar=x))

    first = fetch(1)
    second = fetch(1)

    assert isinstance(second, CamelResponse)
    assert first == second
    assert second.inner_item.foo_bar == 1
    assert calls == [1]


# --- 任意の依存は、必要になるまで読み込まない -----------------------------------


def test_import_does_not_load_optional_dependencies():
    """インストールされていても、`import beautyspot` だけでは読み込まないこと (ADR-061)。"""
    code = (
        "import sys, beautyspot;"
        "loaded = [m for m in ('numpy', 'pandas', 'pyarrow', 'boto3', 'botocore',"
        " 'streamlit', 'pydantic') if m in sys.modules];"
        "print(loaded)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


# --- 保存の失敗は 1 回だけ通知する ---------------------------------------------


@pytest.mark.asyncio
async def test_sync_save_failure_in_async_function_notifies_once(tmp_path):
    notified = []
    db = bs.SQLiteTaskDB(tmp_path / "once.db")
    spot = bs.Spot(
        name="once",
        db=db,
        storage_backend=bs.LocalStorage(tmp_path / "blobs"),
        on_save_error=lambda err, ctx: notified.append(err),
    )

    def failing_set(**kwargs):
        raise RuntimeError("disk is gone")

    spot.cache.set = failing_set  # type: ignore[method-assign]

    @spot.mark
    async def f(x):
        return x

    with pytest.raises(RuntimeError, match="disk is gone"):
        await f(1)

    assert len(notified) == 1
    spot.shutdown()
    db.shutdown()


# --- CLI / MaintenanceService と S3 --------------------------------------------


def test_from_path_keeps_s3_uri_intact(tmp_path, monkeypatch):
    """`s3://bucket/prefix` が `s3:/bucket/prefix` に潰れず、S3 として扱われること。"""
    targets = []

    def fake_create_storage(path, options=None):
        targets.append(path)
        return bs.LocalStorage(tmp_path / "unused")

    monkeypatch.setattr("beautyspot.storage.create_storage", fake_create_storage)

    with MaintenanceService.from_path(tmp_path / "s3.db", "s3://bucket/prefix"):
        pass
    with MaintenanceService.from_path(tmp_path / "local.db", tmp_path / "my_blobs"):
        pass

    assert targets == ["s3://bucket/prefix", str(Path(tmp_path / "my_blobs"))]


# --- 構造化された値がプレーンなデータになることを知らせる -----------------------


class _WarnBase(BaseModel):
    v: int


class _WarnChild(_WarnBase):
    pass


class _NeverRestorable(BaseModel):
    """保存はできるが、保存した値が検証を通らないモデル (検証を迂回して作った値)。"""

    v: int = Field(ge=0)


class _StrictWithComputed(BaseModel):
    """余分な入力を拒否し、計算フィールドを持つモデル。"""

    model_config = ConfigDict(extra="forbid")
    v: int

    @computed_field
    @property
    def double(self) -> int:
        return self.v * 2


def _spot(tmp_path, name="warn"):
    return bs.Spot(
        name=name,
        db=bs.SQLiteTaskDB(tmp_path / f"{name}.db"),
        storage_backend=bs.LocalStorage(tmp_path / f"{name}-blobs"),
    )


def test_unannotated_structured_result_warns_once_per_function(tmp_path):
    import dataclasses
    import enum
    import warnings as _warnings

    from pydantic import BaseModel

    class Out(BaseModel):
        v: int

    @dataclasses.dataclass
    class Point:
        x: int

    class Color(enum.Enum):
        RED = "red"

    spot = _spot(tmp_path)

    @spot.mark
    def model(x):
        return Out(v=x)

    @spot.mark
    def models(x):
        return [Out(v=x)]

    @spot.mark
    def point(x):
        return Point(x=x)

    @spot.mark
    def color(x):
        return Color.RED

    with pytest.warns(bs.UntypedResultWarning, match=r"`-> Out`") as caught:
        assert model(1) == {"v": 1}
    assert "instance of Out" in str(caught[0].message)
    assert caught[0].filename == __file__  # 呼び出し箇所を指す

    with _warnings.catch_warnings():
        _warnings.simplefilter("error", bs.UntypedResultWarning)
        assert model(2) == {"v": 2}  # 関数ごとに 1 度だけ
        assert model(1) == {"v": 1}  # キャッシュヒット

    with pytest.warns(bs.UntypedResultWarning, match=r"`-> list\[Out\]`"):
        assert models(1) == [{"v": 1}]
    with pytest.warns(bs.UntypedResultWarning, match=r"`-> Point`"):
        assert point(1) == {"x": 1}
    with pytest.warns(bs.UntypedResultWarning, match=r"`-> Color`"):
        assert color(1) == "red"
    spot.shutdown()


def test_annotated_and_plain_results_do_not_warn(tmp_path):
    import warnings as _warnings

    Base, Child = _WarnBase, _WarnChild
    spot = _spot(tmp_path)

    @spot.mark
    def typed(x) -> _WarnBase:
        return Base(v=x)

    @spot.mark
    def typed_list(x) -> list[_WarnBase]:
        return [Base(v=x)]

    @spot.mark
    def base_annotated(x) -> _WarnBase:
        return Child(v=x)  # 基底クラスに復元される (利用者が選んだ型)

    @spot.mark
    def plain(x):
        return {"t": (1, 2), "s": {1}, "n": None, "l": []}

    @spot.mark
    def stream(n) -> Iterator[_WarnBase]:
        for i in range(n):
            yield Base(v=i)

    with _warnings.catch_warnings():
        _warnings.simplefilter("error", bs.UntypedResultWarning)
        assert typed(1) == Base(v=1)
        assert typed_list(1) == [Base(v=1)]
        assert base_annotated(1) == Base(v=1)
        assert plain(1) == {"t": [1, 2], "s": [1], "n": None, "l": []}
        assert list(stream(2)) == [Base(v=0), Base(v=1)]
    spot.shutdown()


@pytest.mark.asyncio
async def test_unannotated_async_and_stream_results_warn(tmp_path):
    from pydantic import BaseModel

    class Out(BaseModel):
        v: int

    spot = _spot(tmp_path)

    @spot.mark
    async def fetch(x):
        return Out(v=x)

    @spot.mark
    def stream(n):
        for i in range(n):
            yield Out(v=i)

    with pytest.warns(bs.UntypedResultWarning, match=r"`-> Out`"):
        assert await fetch(1) == {"v": 1}
    with pytest.warns(bs.UntypedResultWarning, match=r"yielded.*`-> Iterator\[Out\]`") as caught:
        assert list(stream(3)) == [{"v": 0}, {"v": 1}, {"v": 2}]
    assert len([w for w in caught if w.category is bs.UntypedResultWarning]) == 1
    spot.shutdown()


# --- mark 済みの関数をもう一度 mark しても止まらない ---------------------------


def _run_with_deadline(fn, seconds=10):
    """止まる不具合の回帰テスト用。時間内に終わらなければ失敗させる。"""
    import threading

    box: list = []
    thread = threading.Thread(target=lambda: box.append(fn()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "the call did not finish (waiting on itself?)"
    return box[0]


def test_marking_a_marked_function_does_not_hang(tmp_path, inspect_db):
    spot = _spot(tmp_path, "twice")
    calls = []

    @spot.mark
    def double(x: int) -> int:
        calls.append(x)
        return x * 2

    again = spot.mark(double)
    assert _run_with_deadline(lambda: again(2)) == 4
    assert _run_with_deadline(lambda: again(2)) == 4  # キャッシュから
    assert _run_with_deadline(lambda: double(2)) == 4  # 元のラッパーも同じエントリ

    def via_cached_run():
        with spot.cached_run(double) as cached:
            return cached(3)

    assert _run_with_deadline(via_cached_run) == 6
    assert calls == [2, 3]
    assert len(inspect_db(tmp_path / "twice.db")) == 2
    spot.shutdown()


def test_wrapping_a_marked_method_or_partial_does_not_hang(tmp_path):
    import functools

    spot = _spot(tmp_path, "twice_m")
    calls = []

    class Scaler:
        def __init__(self, k: int):
            self.k = k

        @spot.mark
        def run(self, v: int) -> int:
            calls.append((self.k, v))
            return v * self.k

    @spot.mark
    def add(x: int, y: int) -> int:
        calls.append(("add", x, y))
        return x + y

    assert _run_with_deadline(lambda: spot.mark(Scaler(2).run)(5)) == 10
    assert _run_with_deadline(lambda: spot.mark(functools.partial(add, 1))(2)) == 3
    assert _run_with_deadline(lambda: add(1, 2)) == 3
    assert calls == [(2, 5), ("add", 1, 2)]
    spot.shutdown()


def test_marking_a_marked_async_function_does_not_hang(tmp_path):
    import asyncio

    spot = _spot(tmp_path, "twice_a")
    calls = []

    @spot.mark
    async def fetch(x: int) -> int:
        calls.append(x)
        return x + 1

    again = spot.mark(fetch)

    async def main():
        return await asyncio.wait_for(again(1), timeout=10), await asyncio.wait_for(
            again(1), timeout=10
        )

    assert asyncio.run(main()) == (2, 2)
    assert calls == [1]
    spot.shutdown()


# --- ファイルのキー: 「無い」と「分からない」を区別する -------------------------


def test_path_keys_distinguish_missing_from_unknown(tmp_path, monkeypatch):
    import os

    from beautyspot.exceptions import KeyGenerationError

    missing = str(tmp_path / "nope.txt")
    assert bs.KeyGen.from_path_stat(missing) == f"MISSING_{missing}"
    assert bs.KeyGen.from_file_content(missing) == f"MISSING_{missing}"

    def denied(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(os, "stat", denied)
    for keygen in (bs.KeyGen.from_path_stat, bs.KeyGen.from_file_content):
        with pytest.raises(KeyGenerationError, match="could not be inspected"):
            keygen(missing)


# --- 保存に失敗しても、実行済みの結果を失わない --------------------------------


def test_unsavable_result_is_available_on_the_exception(tmp_path):
    import threading

    spot = _spot(tmp_path, "keep")
    lock = threading.Lock()
    calls = []

    @spot.mark
    def make(x):
        calls.append(x)
        return {"x": x, "lock": lock}

    with pytest.raises(bs.SerializationError) as caught:
        make(1)

    assert caught.value.result == {"x": 1, "lock": lock}
    assert caught.value.result["lock"] is lock  # 関数が返したオブジェクトそのもの
    assert any(".result" in note for note in caught.value.__notes__)
    assert calls == [1]
    spot.shutdown()


def test_result_that_cannot_be_restored_is_available_on_the_exception(tmp_path):
    spot = _spot(tmp_path, "keep_r")

    @spot.mark
    def make() -> _NeverRestorable:
        return _NeverRestorable.model_construct(v=-1)

    with pytest.raises(bs.SerializationError) as caught:
        make()
    assert caught.value.result.v == -1
    assert isinstance(caught.value.result, _NeverRestorable)
    spot.shutdown()


def test_result_is_available_when_the_database_write_fails(tmp_path, monkeypatch):
    """例外の種類によらず (beautyspot の例外でなくても)、戻り値を持つこと。"""
    import sqlite3

    spot = _spot(tmp_path, "keep_db")

    def disk_full(**kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(spot.cache, "set", disk_full)

    @spot.mark
    def make(x: int) -> dict:
        return {"answer": x}

    with pytest.raises(sqlite3.OperationalError) as caught:
        make(42)
    assert getattr(caught.value, "result") == {"answer": 42}
    spot.shutdown()


@pytest.mark.asyncio
async def test_async_and_stream_failures_carry_the_result(tmp_path):
    import threading

    spot = _spot(tmp_path, "keep_a")
    lock = threading.Lock()

    @spot.mark
    async def fetch(x):
        return (x, lock)

    @spot.mark
    def stream(n):
        yield "ok"
        yield lock

    with pytest.raises(bs.SerializationError) as caught:
        await fetch(1)
    assert caught.value.result == (1, lock)

    received = []
    with pytest.raises(bs.SerializationError) as caught:
        for item in stream(2):
            received.append(item)
    assert received == ["ok"]
    assert caught.value.result is lock  # 保存できなかった要素
    spot.shutdown()


def test_errors_outside_a_save_have_no_result():
    assert bs.SerializationError("boom").result is None


# --- computed_field を持つ pydantic モデルを読み戻せる -------------------------


class _Line(BaseModel):
    model_config = ConfigDict(extra="forbid")
    price: int
    qty: int

    @computed_field
    @property
    def total(self) -> int:
        return self.price * self.qty


class _Order(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lines: list[_Line]
    by_sku: dict[str, _Line] = {}
    primary: _Line | None = None
    pair: tuple[_Line, int] | None = None

    @computed_field
    @property
    def grand_total(self) -> int:
        return sum(line.total for line in self.lines)


class _AllowExtra(BaseModel):
    model_config = ConfigDict(extra="allow")
    v: int

    @computed_field
    @property
    def double(self) -> int:
        return self.v * 2


class _Tree(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    children: list[_Tree] = []

    @computed_field
    @property
    def size(self) -> int:
        return 1 + sum(child.size for child in self.children)


class _Cat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str

    @computed_field
    @property
    def sound(self) -> str:
        return "meow"


class _Dog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    sound: str = "woof"  # _Cat の計算フィールドと同じ名前の、通常のフィールド


class _Owner(BaseModel):
    pet: _Cat | _Dog


def test_model_with_computed_field_and_forbidden_extras_is_cached(tmp_path, inspect_db):
    """報告された不具合: 保存はできるが読み戻せず、初回で SerializationError になった。"""
    spot = _spot(tmp_path, "computed")
    calls = []

    @spot.mark
    def make(v: int) -> _StrictWithComputed:
        calls.append(v)
        return _StrictWithComputed(v=v)

    first, second = make(2), make(2)
    assert first == second == _StrictWithComputed(v=2)
    assert first.double == 4  # 読み戻したモデルが計算し直す
    assert calls == [2]
    assert len(inspect_db(tmp_path / "computed.db")) == 1
    spot.shutdown()


def test_nested_computed_fields_are_restored(tmp_path):
    spot = _spot(tmp_path, "computed_n")
    order = _Order(
        lines=[_Line(price=2, qty=3), _Line(price=5, qty=1)],
        by_sku={"a": _Line(price=1, qty=1)},
        primary=_Line(price=7, qty=2),
        pair=(_Line(price=1, qty=9), 4),
    )
    tree = _Tree(name="root", children=[_Tree(name="a", children=[_Tree(name="b")])])

    @spot.mark
    def get_order() -> _Order:
        return order

    @spot.mark
    def get_orders() -> list[_Order]:
        return [order, order]

    @spot.mark
    def get_tree() -> _Tree:
        return tree

    assert get_order() == order and get_order() == order
    assert get_order().grand_total == 11
    assert get_orders() == [order, order]
    assert get_tree() == tree and get_tree().size == 3
    spot.shutdown()


def test_computed_field_is_not_absorbed_as_an_extra(tmp_path):
    """extra="allow" では、計算フィールドの値が余分なフィールドとして取り込まれていた。"""
    spot = _spot(tmp_path, "computed_a")

    @spot.mark
    def make() -> _AllowExtra:
        return _AllowExtra(v=3)

    restored = make()
    assert restored == _AllowExtra(v=3)
    assert not restored.model_extra
    spot.shutdown()


def test_stored_data_still_contains_computed_fields(tmp_path):
    """保存形式は変えない: 型ヒントなしで受け取る場合は、計算フィールドも見える。"""
    spot = _spot(tmp_path, "computed_p")

    @spot.mark
    def make():
        return _StrictWithComputed(v=2)

    with pytest.warns(bs.UntypedResultWarning):
        assert make() == {"v": 2, "double": 4}
    spot.shutdown()


def test_union_members_keep_fields_named_like_a_computed_field(tmp_path):
    """別の型の通常のフィールドを、計算フィールドと間違えて消さないこと。"""
    spot = _spot(tmp_path, "computed_u")

    @spot.mark
    def dog() -> _Owner:
        return _Owner(pet=_Dog(name="rex", sound="grr"))

    assert dog() == _Owner(pet=_Dog(name="rex", sound="grr"))
    assert dog().pet.sound == "grr"
    spot.shutdown()
