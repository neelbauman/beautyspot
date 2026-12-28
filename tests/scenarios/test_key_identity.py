# tests/scenarios/test_key_identity.py
"""キャッシュの同一性に関する回帰テスト (ADR-055 / ADR-056)。

beautyspot は「誤った結果を返さない」ことを最優先とする。
ここでは、過去に別々の入力が同じキャッシュを共有してしまった事例と、
同じ入力なのにキャッシュが効かなかった事例を固定する。
"""

import functools
import io
import threading
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import beautyspot as bs
from beautyspot.cachekey import KeyGen, canonicalize


def _make_spot(tmp_path, name="identity", **kwargs):
    return bs.Spot(
        name=name,
        db=bs.SQLiteTaskDB(tmp_path / f"{name}.db"),
        storage_backend=bs.LocalStorage(tmp_path / f"{name}_blobs"),
        **kwargs,
    )


def _key(*args, **kwargs):
    return KeyGen._default(args, kwargs)


# モジュールレベルの関数 (安定した同一性を持つ)
def normalize(v):
    return v


def standardize(v):
    return v * 2


class Scaler:
    def __init__(self, k):
        self.k = k

    def run(self, v):
        return v * self.k


# --- 関数の同一性 -----------------------------------------------------------


def test_distinct_lambdas_do_not_share_cache(tmp_path):
    """同じスコープの異なる lambda が、互いのキャッシュを返さないこと。"""
    spot = _make_spot(tmp_path)
    inc = spot.mark(lambda x: x + 1)
    scale = spot.mark(lambda x: x * 100)

    assert inc(5) == 6
    assert scale(5) == 500


def test_identical_lambdas_share_cache(tmp_path):
    """本体が同じ lambda は同じ同一性を持ち、キャッシュを共有すること。"""
    spot = _make_spot(tmp_path)
    calls = []

    def build():
        return spot.mark(lambda x: calls.append(x) or x + 1)

    assert build()(1) == 2
    assert build()(1) == 2
    assert calls == [1]


def test_closure_factory_warns_about_shared_identity(tmp_path):
    """同じ関数定義を異なるクロージャ値で mark したら警告されること。"""
    spot = _make_spot(tmp_path)

    def make(scale):
        @spot.mark
        def scaled(x):
            return x * scale

        return scaled

    make(2)
    with pytest.warns(bs.AmbiguousFunctionIdentityWarning, match="scale"):
        make(3)


def test_closure_over_objects_does_not_warn(tmp_path):
    """クライアント等のオブジェクトを捕捉するだけの再定義では警告しないこと。"""
    spot = _make_spot(tmp_path)

    def make(client):
        @spot.mark
        def ask(prompt):
            return client["name"] + prompt

        return ask

    make({"name": "a"})
    with warnings.catch_warnings():
        warnings.simplefilter("error", bs.AmbiguousFunctionIdentityWarning)
        make({"name": "b"})


# --- 引数として渡された callable -------------------------------------------


def test_module_level_functions_as_arguments_are_distinguished(tmp_path):
    """関数を引数に渡したとき、関数が違えば結果も区別されること。"""
    spot = _make_spot(tmp_path)

    @spot.mark
    def apply(data, fn):
        return fn(data)

    assert apply(3, normalize) == 3
    assert apply(3, standardize) == 6


def test_partial_arguments_are_distinguished():
    assert _key(functools.partial(normalize, 1)) != _key(functools.partial(normalize, 2))
    assert _key(functools.partial(normalize, 1)) == _key(functools.partial(normalize, 1))


def test_bound_methods_depend_on_their_instance():
    assert _key(Scaler(2).run) != _key(Scaler(3).run)
    assert _key(Scaler(2).run) == _key(Scaler(2).run)


# --- 識別できない値はキャッシュしない (fail closed) -------------------------


@pytest.mark.parametrize(
    "value",
    [
        lambda v: v,
        io.BytesIO(b"a"),
        threading.Lock(),
        np.array([object()], dtype=object),
        (x for x in range(3)),
    ],
    ids=["lambda", "BytesIO", "lock", "object-array", "generator"],
)
def test_unidentifiable_values_raise_key_generation_error(value):
    with pytest.raises(bs.KeyGenerationError):
        _key(value)


def test_unkeyable_call_bypasses_cache_and_warns(tmp_path):
    """キーを作れない呼び出しは、警告を出して毎回関数を実行すること。"""
    spot = _make_spot(tmp_path)
    calls = []

    @spot.mark
    def read(stream):
        calls.append(1)
        return stream.getvalue()

    with pytest.warns(bs.CacheBypassWarning, match="BytesIO"):
        assert read(io.BytesIO(b"a")) == b"a"
    with pytest.warns(bs.CacheBypassWarning):
        # 内容が違うストリームに、前回の結果が返ってはならない
        assert read(io.BytesIO(b"b")) == b"b"
    assert len(calls) == 2


def test_strict_keys_raises_instead_of_bypassing(tmp_path):
    spot = _make_spot(tmp_path, strict_keys=True)

    @spot.mark
    def read(stream):
        return stream.getvalue()

    with pytest.raises(bs.KeyGenerationError):
        read(io.BytesIO(b"a"))


@pytest.mark.asyncio
async def test_unkeyable_async_call_bypasses_cache(tmp_path):
    spot = _make_spot(tmp_path)

    @spot.mark
    async def read(stream):
        return stream.getvalue()

    with pytest.warns(bs.CacheBypassWarning):
        assert await read(io.BytesIO(b"a")) == b"a"
    spot.shutdown()


def test_keygen_ignore_restores_caching_for_unkeyable_argument(tmp_path):
    """警告が案内する対処 (KeyGen.ignore) で、実際にキャッシュが効くこと。"""
    spot = _make_spot(tmp_path)
    calls = []

    @spot.mark(keygen=bs.KeyGen.ignore("lock"))
    def work(x, lock):
        calls.append(x)
        return x * 2

    with warnings.catch_warnings():
        warnings.simplefilter("error", bs.CacheBypassWarning)
        assert work(1, threading.Lock()) == 2
        assert work(1, threading.Lock()) == 2
    assert calls == [1]


def test_keygen_policy_reports_the_offending_argument_name(tmp_path):
    policy_fn = bs.KeyGen.ignore("verbose").bind(lambda x, stream, verbose=False: None)
    with pytest.raises(bs.KeyGenerationError, match="stream"):
        policy_fn(1, io.BytesIO(b"a"))


# --- 同じ入力は同じキーになる ------------------------------------------------


def test_path_key_is_stable_after_the_path_is_used():
    """Path は str()/hash() の結果を内部にキャッシュするが、キーは変わらないこと。"""
    p = Path("data/input.csv")
    before = _key(p)
    str(p), hash(p), p.parent, p.name
    assert _key(p) == before
    assert _key(Path("data/input.csv")) == before
    assert _key(Path("data/other.csv")) != before


def test_pandas_objects_are_keyed_by_content():
    df = pd.DataFrame({"a": [1, 2, 3]})
    assert _key(df) == _key(pd.DataFrame({"a": [1, 2, 3]}))
    assert _key(df) != _key(pd.DataFrame({"a": [1, 2, 4]}))
    assert _key(df) != _key(pd.DataFrame({"b": [1, 2, 3]}))
    assert _key(df) != _key(pd.DataFrame({"a": [1.0, 2.0, 3.0]}))

    s = pd.Series([1, 2, 3], name="x")
    assert _key(s) == _key(pd.Series([1, 2, 3], name="x"))
    assert _key(s) != _key(pd.Series([1, 2, 4], name="x"))


def test_dataframe_argument_hits_cache(tmp_path):
    spot = _make_spot(tmp_path)
    calls = []

    @spot.mark
    def total(df):
        calls.append(1)
        return int(df["a"].sum())

    assert total(pd.DataFrame({"a": [1, 2]})) == 3
    assert total(pd.DataFrame({"a": [1, 2]})) == 3
    assert total(pd.DataFrame({"a": [1, 5]})) == 6
    assert len(calls) == 2


def test_values_do_not_collide_with_their_string_form():
    """値と、その文字列表現が同じキーにならないこと。"""
    dt = datetime(2024, 1, 1)
    assert _key(dt) != _key(str(dt))
    assert _key(Path("a/b")) != _key("a/b")


def test_integers_beyond_64bit_are_exact():
    assert _key(2**70) != _key(2**70 + 1)
    assert _key(2**70) == _key(2**70)


def test_classes_with_descriptors_are_keyable():
    """メソッドやプロパティを持つ普通のクラスを引数に渡せること。"""

    class Model:
        hidden: int = 3

        @classmethod
        def build(cls):
            return cls()

        @property
        def size(self):
            return self.hidden

    assert canonicalize(Model)[:3] == ("__class__", Model.__module__, Model.__qualname__)
    assert _key(int) != _key(float)
    assert _key(np.float32) != _key(np.float64)


# --- オプションの検証 --------------------------------------------------------


def test_unknown_mark_option_raises_type_error(tmp_path):
    """綴りを間違えたオプションが黙って無視されないこと。"""
    spot = _make_spot(tmp_path)
    with pytest.raises(TypeError, match="verison"):
        spot.mark(verison="v2")  # type: ignore[call-overload]
    with pytest.raises(TypeError):
        with spot.cached_run(normalize, retension="1d"):
            pass


def test_deprecated_wait_alias_maps_to_save_sync(tmp_path, inspect_db):
    spot = _make_spot(tmp_path, name="waitalias")
    with pytest.warns(DeprecationWarning, match="save_sync"):

        @spot.mark(wait=True)  # type: ignore[call-overload]
        def f(x):
            return x

    assert f(1) == 1
    # save_sync=True なので、戻った時点で保存済み
    assert len(inspect_db(tmp_path / "waitalias.db")) == 1


def test_deprecated_default_wait_alias(tmp_path):
    with pytest.warns(DeprecationWarning, match="save_sync"):
        spot = _make_spot(tmp_path, default_wait=False)
    assert spot._save_sync is False
    spot.shutdown()


def test_bypass_is_logged_once_per_function(tmp_path, caplog):
    """ループ内で繰り返し迂回されても、WARNING ログが呼び出しの数だけ出ないこと。"""
    import logging

    spot = _make_spot(tmp_path)

    @spot.mark
    def read(stream):
        return stream.getvalue()

    with caplog.at_level(logging.DEBUG, logger="beautyspot.core"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", bs.CacheBypassWarning)
            for _ in range(5):
                read(io.BytesIO(b"a"))

    bypass_records = [r for r in caplog.records if "bypassed" in r.message]
    assert [r.levelno for r in bypass_records].count(logging.WARNING) == 1
    assert len(bypass_records) == 5
