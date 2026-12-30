# tests/scenarios/test_key_hardening.py
"""キャッシュキーの同一性に関する回帰テスト (ADR-063)。

リポジトリのレビューで、別々の入力が同じキャッシュを共有する経路を再現した。
ここでは、その経路が閉じていることを固定する。

* スクリプトとして実行したモジュールの関数が、すべて ``__main__.関数名`` になる
* 利用者の ``keygen`` 関数の戻り値が ``str()`` でキーに埋め込まれる
* キーの連結に使う区切り文字と、``version`` の真偽判定
"""

import hashlib
import subprocess
import sys
import textwrap
import warnings

import numpy as np
import pytest

import beautyspot as bs
from beautyspot.cachekey import KeyGen
from beautyspot.exceptions import KeyGenerationError, ValidationError


def _make_spot(tmp_path, name="hardening", **kwargs):
    return bs.Spot(
        name=name,
        db=bs.SQLiteTaskDB(tmp_path / f"{name}.db"),
        storage_backend=bs.LocalStorage(tmp_path / f"{name}_blobs"),
        **kwargs,
    )


def _run(tmp_path, *args):
    result = subprocess.run(
        [sys.executable, *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()


_SCRIPT = """
import beautyspot as bs

spot = bs.Spot("shared")

@spot.mark
def ask(prompt: str) -> str:
    print("executed")
    return "{label}: " + prompt

if __name__ == "__main__":
    print(ask("hello"))
    spot.shutdown()
"""


# --- スクリプトとして実行したモジュールの同一性 -----------------------------


def test_scripts_with_the_same_function_name_do_not_share_cache(tmp_path):
    """別々のスクリプトの同名の関数が、互いの結果を返さないこと。"""
    (tmp_path / "a.py").write_text(_SCRIPT.format(label="A"))
    (tmp_path / "b.py").write_text(_SCRIPT.format(label="B"))

    assert _run(tmp_path, "a.py") == ["executed", "A: hello"]
    assert _run(tmp_path, "b.py") == ["executed", "B: hello"]
    # それぞれ、自分の結果はキャッシュから返る
    assert _run(tmp_path, "a.py") == ["A: hello"]
    assert _run(tmp_path, "b.py") == ["B: hello"]


def test_script_and_import_share_one_cache(tmp_path):
    """`python a.py` で作ったキャッシュを、`import a` した側でも使えること。"""
    (tmp_path / "a.py").write_text(_SCRIPT.format(label="A"))

    assert _run(tmp_path, "a.py") == ["executed", "A: hello"]
    imported = _run(tmp_path, "-c", "import a; print(a.ask('hello')); a.spot.shutdown()")
    assert imported == ["A: hello"]
    assert _run(tmp_path, "-m", "a") == ["A: hello"]


def test_module_run_with_dash_m_uses_its_import_name(tmp_path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "job.py").write_text(_SCRIPT.format(label="J"))

    assert _run(tmp_path, "-m", "pkg.job") == ["executed", "J: hello"]
    imported = _run(
        tmp_path,
        "-c",
        "from pkg import job; print(job.ask('hello')); job.spot.shutdown()",
    )
    assert imported == ["J: hello"]


def test_spawned_worker_uses_the_same_identity_as_its_parent(tmp_path):
    """spawn で起動した子プロセス (`__mp_main__`) が、親と同じキャッシュを使うこと。"""
    (tmp_path / "pool.py").write_text(
        textwrap.dedent(
            """
            import multiprocessing as mp
            import beautyspot as bs

            spot = bs.Spot("shared")

            @spot.mark
            def ask(prompt: str) -> str:
                print("executed", flush=True)
                return "P: " + prompt

            def worker(q):
                q.put(ask("hello"))
                spot.shutdown()

            if __name__ == "__main__":
                print(ask("hello"), flush=True)
                ctx = mp.get_context("spawn")
                q = ctx.Queue()
                p = ctx.Process(target=worker, args=(q,))
                p.start()
                print(q.get(timeout=30), flush=True)
                p.join(timeout=30)
                spot.shutdown()
            """
        )
    )

    # 子プロセスでは実行されない ("executed" は親の 1 回だけ)
    assert _run(tmp_path, "pool.py") == ["executed", "P: hello", "P: hello"]


def test_identifier_without_a_file_stays_main(tmp_path, monkeypatch):
    """ノートブックや REPL のようにファイルが無い場合は、`__main__` のままにする。"""
    import types

    from beautyspot.core import _stable_module_name

    fake_main = types.ModuleType("__main__")
    monkeypatch.setitem(sys.modules, "__main__", fake_main)
    assert _stable_module_name("__main__") == "__main__"

    fake_main.__file__ = "<stdin>"  # `python - < script.py`
    assert _stable_module_name("__main__") == "__main__"

    fake_main.__file__ = str(tmp_path / "train.py")
    assert _stable_module_name("__main__") == "train"

    fake_main.__file__ = str(tmp_path / "app" / "__main__.py")
    assert _stable_module_name("__main__") == "app.__main__"

    # 通常のモジュール名は変えない
    assert _stable_module_name("pkg.mod") == "pkg.mod"


# --- keygen 関数の戻り値 -----------------------------------------------------


def test_custom_keygen_returning_an_array_does_not_collide(tmp_path):
    """`str()` の省略表示が一致する配列が、同じキーにならないこと。"""
    spot = _make_spot(tmp_path)
    calls = []

    @spot.mark(keygen=lambda arr: arr)
    def total(arr) -> float:
        calls.append(1)
        return float(arr.sum())

    a = np.zeros(5000)
    b = np.zeros(5000)
    b[2500] = 7.0
    assert str(a) == str(b)  # 前提: 文字列表現では区別できない

    assert total(a) == 0.0
    assert total(b) == 7.0
    assert total(b) == 7.0
    assert len(calls) == 2


def test_custom_keygen_may_return_a_tuple(tmp_path):
    spot = _make_spot(tmp_path)
    calls = []

    @spot.mark(keygen=lambda prompt, client, temperature=0.0: (prompt, temperature))
    def ask(prompt, client, temperature=0.0) -> str:
        calls.append(prompt)
        return prompt.upper()

    assert ask("a", object()) == "A"
    assert ask("a", object()) == "A"  # client は違うが、キーは同じ
    assert ask("a", object(), temperature=1.0) == "A"
    assert len(calls) == 2


def test_custom_keygen_distinguishes_types():
    """`1` と `"1"` と `True` を、`str()` のように同一視しないこと。"""
    keys = {KeyGen.from_custom_value(v) for v in (1, "1", True, 1.0, (1,), [1])}
    assert len(keys) == 6


def test_custom_keygen_returning_an_unkeyable_value_bypasses_the_cache(tmp_path):
    spot = _make_spot(tmp_path)
    calls = []

    @spot.mark(keygen=lambda x: object())
    def f(x):
        calls.append(x)
        return x

    with pytest.warns(bs.CacheBypassWarning, match="keygen"):
        assert f(1) == 1
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", bs.CacheBypassWarning)
        assert f(1) == 1
    assert len(calls) == 2  # キャッシュされない (誤ったヒットも起きない)


def test_custom_keygen_returning_a_string_keeps_its_readable_input_id(
    tmp_path, inspect_db
):
    """文字列を返す keygen は、これまでどおり input_id としてそのまま記録される。"""
    spot = _make_spot(tmp_path)

    @spot.mark(keygen=lambda prompt: prompt)
    def ask(prompt) -> str:
        return prompt.upper()

    ask("hello")
    (row,) = inspect_db(tmp_path / "hardening.db")
    assert row["input_id"] == "hello"


# --- キーの連結 ---------------------------------------------------------------


def _ck(spot, iid, version):
    return spot.cache.make_cache_key("m.f", (iid,), {}, lambda a: a, version)[1]


def test_colon_in_custom_key_does_not_collide_with_version(tmp_path):
    spot = _make_spot(tmp_path)
    assert _ck(spot, "x:1", None) != _ck(spot, "x", "1")
    assert _ck(spot, "x:", None) != _ck(spot, "x", "")
    assert _ck(spot, "a:b", "c") != _ck(spot, "a", "b:c")


@pytest.mark.parametrize("falsy", [0, "", False])
def test_falsy_version_is_still_a_version(tmp_path, falsy):
    spot = _make_spot(tmp_path)
    assert _ck(spot, "x", falsy) != _ck(spot, "x", None)


def test_default_key_format_is_unchanged(tmp_path):
    """既定のキーの作り方を変えていないこと (v3.0.0 のキャッシュを引き継ぐ)。"""
    spot = _make_spot(tmp_path)
    iid = KeyGen._default((1,), {"a": 2})

    _, without_version = spot.cache.make_cache_key("m.f", (1,), {"a": 2}, None, None)
    _, with_version = spot.cache.make_cache_key("m.f", (1,), {"a": 2}, None, "v2")

    assert without_version == hashlib.sha256(f"m.f:{iid}".encode()).hexdigest()
    assert with_version == hashlib.sha256(f"m.f:{iid}:v2".encode()).hexdigest()


def test_ndarray_key_does_not_depend_on_numpy_registration():
    """numpy を型として登録しなくても、配列のキーが内容で決まること。"""
    from beautyspot.cachekey import canonicalize

    arr = np.arange(6, dtype="int32").reshape(2, 3)
    assert canonicalize(arr) == ("__numpy__", (2, 3), "int32", arr.tobytes())
    with pytest.raises(KeyGenerationError, match="dtype=object"):
        canonicalize(np.array([object()], dtype=object))


# --- 設定ミスの早期検出 -------------------------------------------------------


def test_keygen_policy_rejects_unknown_argument_names(tmp_path):
    spot = _make_spot(tmp_path)

    with pytest.raises(ValidationError, match="verbos"):

        @spot.mark(keygen=bs.KeyGen.ignore("verbos"))
        def f(x, verbose=False):
            return x


def test_keygen_policy_accepts_names_passed_through_var_keyword(tmp_path):
    """`**kwargs` を受け取る関数では、どの名前が渡されるかを判定できないので検証しない。"""
    spot = _make_spot(tmp_path)

    @spot.mark(keygen=bs.KeyGen.ignore("verbose"))
    def f(x, **options):
        return x

    assert f(1) == 1


def test_unreadable_file_is_not_given_a_fixed_key(tmp_path):
    """読めないファイルに固定のキーを与えず、キャッシュを迂回すること。"""
    spot = _make_spot(tmp_path)
    directory = tmp_path / "a_directory"
    directory.mkdir()

    with pytest.raises(KeyGenerationError, match="could not be read"):
        KeyGen.from_file_content(str(directory))

    @spot.mark(keygen=bs.KeyGen.file_content("path"))
    def load(path):
        return "loaded"

    with pytest.warns(bs.CacheBypassWarning):
        assert load(str(directory)) == "loaded"
