# tests/scenarios/test_bound_identity.py
"""束縛されている値 (self / partial の引数) の扱いに関する回帰テスト (ADR-066)。

``client_a.fetch`` と ``client_b.fetch`` は同じ関数だが、結果は ``self`` に依存する。
以前は ``spot.cached_run(obj.method)`` が ``self`` をキーに含めず、別の
インスタンスの結果を返していた。ここでは次のことを固定する。

* 束縛された値は、通常の引数と同じようにキーに入る
* ``@spot.mark`` をメソッド定義に付けた場合と、``cached_run(obj.method)`` が同じ規則で動く
* クラスは ``__beautyspot_key__()`` で「何がインスタンスを識別するか」を宣言できる
"""

from __future__ import annotations

import dataclasses
import functools
import re
import threading
import warnings
from typing import Iterator

import pytest

import beautyspot as bs
from beautyspot.cachekey import canonicalize
from beautyspot.exceptions import KeyGenerationError


@pytest.fixture
def spot(tmp_path):
    db = bs.SQLiteTaskDB(tmp_path / "bound.db")
    s = bs.Spot(name="bound", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs"))
    yield s
    s.shutdown()
    db.shutdown()


# 呼び出し回数は、インスタンスの外で数える。インスタンスの属性として持つと、
# 呼び出しのたびに `self` の内容 (= キー) が変わってしまうため。
_calls: dict[str, int] = {}


def _count(label: str) -> None:
    _calls[label] = _calls.get(label, 0) + 1


@pytest.fixture(autouse=True)
def _reset_calls():
    _calls.clear()


class Client:
    """中身が見えるオブジェクト (属性の内容で識別できる)。"""

    def __init__(self, base_url: str):
        self.base_url = base_url

    def fetch(self, q: str) -> str:
        _count(self.base_url)
        return f"{self.base_url}:{q}"


@dataclasses.dataclass
class Answer:
    text: str


class Bot:
    def __init__(self, name: str):
        self.name = name

    def ask(self, q: str) -> Answer:
        return Answer(text=f"{self.name}:{q}")


class Service:
    """クライアント (識別できない値) を保持する、典型的なサービスクラス。"""

    def __init__(self, model: str):
        self.model = model
        self.client = threading.Lock()
        self.calls = 0

    def ask(self, q: str) -> str:
        self.calls += 1
        return f"{self.model}:{q}"


class DeclaredService(Service):
    """何がインスタンスを識別するかを宣言したサービスクラス。"""

    def __beautyspot_key__(self):
        return (self.model,)


def add(x: int, y: int) -> int:
    return x + y


# --- 束縛メソッド -------------------------------------------------------------


def test_bound_methods_of_different_instances_do_not_share_cache(spot):
    """レビューで再現した誤ったヒット: 別のインスタンスの結果が返らないこと。"""
    prod, staging = Client("https://prod"), Client("https://staging")

    with spot.cached_run(prod.fetch) as fetch_prod:
        assert fetch_prod("q") == "https://prod:q"
    with spot.cached_run(staging.fetch) as fetch_staging:
        assert fetch_staging("q") == "https://staging:q"


def test_bound_methods_of_equal_instances_share_cache(spot):
    first, second = Client("https://prod"), Client("https://prod")

    assert spot.mark(first.fetch)("q") == "https://prod:q"
    assert spot.mark(second.fetch)("q") == "https://prod:q"
    assert _calls == {"https://prod": 1}


def test_decorated_method_and_cached_run_use_the_same_key(spot, inspect_db, tmp_path):
    """メソッド定義に付けた場合と、束縛メソッドを包んだ場合が、同じエントリを使うこと。"""

    class Scaler:
        executed = 0

        def __init__(self, k: int):
            self.k = k

        def run(self, v: int) -> int:
            type(self).executed += 1
            return v * self.k

    decorated = spot.mark(Scaler.run)  # `@spot.mark def run(self, v)` と同じ
    assert decorated(Scaler(2), 5) == 10
    assert spot.mark(Scaler(2).run)(5) == 10
    with spot.cached_run(Scaler(2).run) as wrapped:
        assert wrapped(v=5) == 10

    assert Scaler.executed == 1
    assert len(inspect_db(tmp_path / "bound.db")) == 1


def test_unidentifiable_instance_bypasses_and_explains_how_to_declare_identity(spot):
    service = Service("m1")
    wrapped = spot.mark(service.ask)

    with pytest.warns(bs.CacheBypassWarning) as caught:
        assert wrapped("q") == "m1:q"

    message = str(caught[0].message)
    assert "Argument 'self'" in message
    assert "__beautyspot_key__" in message
    # `ignore` は、結果がインスタンスに依存しない場合の手段として案内する
    assert "does not depend on the instance" in message
    assert "KeyGen.ignore('self')" in message


def test_ignoring_self_keeps_the_previous_key(spot):
    """`ignore("self")` を指定した束縛メソッドのキーが、従来と同じであること。"""
    service = Service("m1")
    with spot.cached_run(service.ask, keygen=bs.KeyGen.ignore("self")) as ask:
        assert ask("q") == "m1:q"
        assert ask("q") == "m1:q"
    assert service.calls == 1

    # 従来のキー: 束縛後のシグネチャ (self を含まない) から作ったもの
    legacy_iid = bs.KeyGen.hash_items([canonicalize("q")])
    iid, _ = spot.cache.make_cache_key(
        spot._get_func_identifier(service.ask),
        ("q",),
        {},
        spot._resolve_key_fn(service.ask, bs.KeyGen.ignore("self")),
        None,
    )
    assert iid == legacy_iid


def test_classmethod_is_keyed_by_its_class(spot):
    class Base:
        label = "base"

        @classmethod
        def describe(cls, x: int) -> str:
            return f"{cls.label}:{x}"

    class Child(Base):
        label = "child"

    assert spot.mark(Base.describe)(1) == "base:1"
    assert spot.mark(Child.describe)(1) == "child:1"


def test_builtin_bound_method_depends_on_its_object(spot):
    """C 実装の束縛メソッドも、対象のオブジェクトで区別されること。"""
    find_a = spot.mark(re.compile("a+").findall)
    find_b = spot.mark(re.compile("b+").findall)

    assert find_a("aabbb") == ["aa"]
    assert find_b("aabbb") == ["bbb"]
    assert spot.mark("x-y".split)("-") == ["x", "y"]
    assert spot.mark("p-q".split)("-") == ["p", "q"]


def test_module_level_builtin_is_unaffected(spot):
    with spot.cached_run(max) as cached_max:
        assert cached_max(1, 3, 2) == 3
        assert cached_max(1, 3, 2) == 3


# --- 同一性の宣言 -------------------------------------------------------------


def test_declared_key_makes_a_service_object_cacheable(spot):
    a, b, other = DeclaredService("m1"), DeclaredService("m1"), DeclaredService("m2")

    with warnings.catch_warnings():
        warnings.simplefilter("error", bs.CacheBypassWarning)
        assert spot.mark(a.ask)("q") == "m1:q"
        assert spot.mark(b.ask)("q") == "m1:q"  # 同じ宣言 → キャッシュから
        assert spot.mark(other.ask)("q") == "m2:q"  # 別の宣言 → 実行される

    assert (a.calls, b.calls, other.calls) == (1, 0, 1)


def test_declared_key_ignores_incidental_state(spot):
    """呼び出しのたびに変わる属性があっても、宣言した値だけでヒットすること。"""

    class Counting:
        def __init__(self, model):
            self.model = model
            self.calls = 0

        def __beautyspot_key__(self):
            return self.model

        @spot.mark
        def ask(self, q: str) -> str:
            self.calls += 1
            return q.upper()

    c = Counting("m1")
    assert [c.ask("a"), c.ask("a"), c.ask("a")] == ["A", "A", "A"]
    assert c.calls == 1


def test_declared_key_applies_to_ordinary_arguments_too(spot):
    @dataclasses.dataclass
    class Document:
        doc_id: str
        body: str
        fetched_at: float = 0.0

        def __beautyspot_key__(self):
            return self.doc_id

    calls = []

    @spot.mark
    def summarize(doc) -> str:
        calls.append(doc.doc_id)
        return doc.body[:3]

    assert summarize(Document("d1", "hello", fetched_at=1.0)) == "hel"
    assert summarize(Document("d1", "hello", fetched_at=2.0)) == "hel"
    assert summarize(Document("d2", "hello")) == "hel"
    assert calls == ["d1", "d2"]


def test_declared_keys_of_different_classes_do_not_collide():
    class A:
        def __beautyspot_key__(self):
            return "same"

    class B:
        def __beautyspot_key__(self):
            return "same"

    assert canonicalize(A()) != canonicalize(B())
    assert canonicalize(A()) == canonicalize(A())


def test_declared_key_must_itself_be_identifiable():
    class Bad:
        def __beautyspot_key__(self):
            return threading.Lock()

    class Raising:
        def __beautyspot_key__(self):
            raise RuntimeError("boom")

    with pytest.raises(KeyGenerationError, match="_thread.lock"):
        canonicalize(Bad())
    with pytest.raises(KeyGenerationError, match="__beautyspot_key__\\(\\) raised"):
        canonicalize(Raising())


# --- functools.partial / callable インスタンス ---------------------------------


def test_partial_is_keyed_like_the_underlying_call(spot, inspect_db, tmp_path):
    """`partial(f, 1)(2)` が `f(1, 2)` と同じエントリを使うこと。"""
    cached_add = spot.mark(add)
    assert cached_add(1, 2) == 3
    assert spot.mark(functools.partial(add, 1))(2) == 3
    assert spot.mark(functools.partial(add, y=2))(1) == 3
    assert len(inspect_db(tmp_path / "bound.db")) == 1

    assert spot.mark(functools.partial(add, 10))(2) == 12  # 束縛した値が違えば別


def test_different_partials_do_not_share_cache(spot):
    def other(x: int, y: int) -> int:
        return x * y

    assert spot.mark(functools.partial(add, 2))(3) == 5
    assert spot.mark(functools.partial(other, 2))(3) == 6


def test_partial_of_a_bound_method(spot):
    prod, staging = Client("https://prod"), Client("https://staging")
    assert spot.mark(functools.partial(prod.fetch, "q"))() == "https://prod:q"
    assert spot.mark(functools.partial(staging.fetch, "q"))() == "https://staging:q"
    assert spot.mark(prod.fetch)("q") == "https://prod:q"
    assert _calls == {"https://prod": 1, "https://staging": 1}


def test_callable_instance_is_keyed_by_its_state(spot):
    class Multiplier:
        executed = 0

        def __init__(self, k: int):
            self.k = k

        def __call__(self, v: int) -> int:
            type(self).executed += 1
            return v * self.k

    assert spot.mark(Multiplier(2))(5) == 10
    assert spot.mark(Multiplier(3))(5) == 15
    assert spot.mark(Multiplier(2))(5) == 10
    assert Multiplier.executed == 2


def test_class_based_decorator_still_acts_as_the_wrapped_function(spot, inspect_db, tmp_path):
    """`update_wrapper` を使うクラス製のデコレータは、包んだ関数として扱うこと。"""

    class retry:
        def __init__(self, f):
            functools.update_wrapper(self, f)
            self.f = f

        def __call__(self, *args, **kwargs):
            return self.f(*args, **kwargs)

    @retry
    def ask(q: str, n: int = 1) -> Answer:
        return Answer(text=q * n)

    assert spot._get_func_identifier(ask).endswith(".ask")
    wrapped = spot.mark(ask)
    assert wrapped("ab") == Answer(text="ab")  # 包んだ関数のアノテーションで復元
    assert wrapped(q="ab") == Answer(text="ab")  # 包んだ関数のシグネチャで束縛
    assert len(inspect_db(tmp_path / "bound.db")) == 1


def test_wrong_arguments_still_raise_the_functions_own_type_error(spot):
    wrapped = spot.mark(functools.partial(add, 1))
    with pytest.raises(TypeError, match="add\\(\\)"):
        wrapped(2, 3)


def test_return_annotation_of_the_underlying_function_is_used(spot):
    wrapped = spot.mark(functools.partial(Bot("b").ask, "hi"))
    assert wrapped() == Answer(text="b:hi")
    assert isinstance(wrapped(), Answer)


@pytest.mark.asyncio
async def test_async_bound_method_and_partial(spot):
    class AsyncClient:
        def __init__(self, name: str):
            self.name = name

        async def fetch(self, q: str) -> str:
            _count(self.name)
            return f"{self.name}:{q}"

    a, b = AsyncClient("a"), AsyncClient("b")
    assert await spot.mark(a.fetch)("q") == "a:q"
    assert await spot.mark(b.fetch)("q") == "b:q"
    assert await spot.mark(functools.partial(a.fetch, "q"))() == "a:q"
    assert _calls == {"a": 1, "b": 1}


def test_bound_generator_method_streams_and_replays(spot):
    class Streamer:
        def __init__(self, prefix: str):
            self.prefix = prefix

        def stream(self, n: int) -> Iterator[str]:
            _count(self.prefix)
            for i in range(n):
                yield f"{self.prefix}{i}"

    a, b = Streamer("a"), Streamer("b")
    assert list(spot.mark(a.stream)(2)) == ["a0", "a1"]
    assert list(spot.mark(b.stream)(2)) == ["b0", "b1"]
    assert list(spot.mark(a.stream)(2)) == ["a0", "a1"]
    assert _calls == {"a": 1, "b": 1}


def test_custom_keygen_function_receives_only_the_call_arguments(spot):
    """利用者のキー関数には、束縛された値を渡さない (これまでどおり)。"""
    received = []

    def keygen(q):
        received.append(q)
        return q

    service = Service("m1")
    with spot.cached_run(service.ask, keygen=keygen) as ask:
        assert ask("q") == "m1:q"
    assert received == ["q"]
