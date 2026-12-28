# tests/scenarios/test_data_results.py
"""配列・表データを結果として保存する (ADR-062、``beautyspot[data]``)。

* NumPy 配列と pandas の DataFrame / Series を、型登録なしでキャッシュできる
* dtype・形状・インデックスを保ったまま、初回もヒット時も同じ値が返る
* pickle なしでは表せない値は、黙って変形せずに保存を拒否する
"""

from __future__ import annotations

import dataclasses
import sys
from typing import Iterator

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

import beautyspot as bs  # noqa: E402
from beautyspot.serializer import MsgpackSerializer  # noqa: E402


@pytest.fixture
def make_spot(tmp_path):
    created = []

    def factory() -> bs.Spot:
        db = bs.SQLiteTaskDB(tmp_path / "data.db")
        spot = bs.Spot(
            name="data", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs")
        )
        created.append((spot, db))
        return spot

    yield factory
    for spot, db in created:
        spot.shutdown()
        db.shutdown()


@pytest.fixture
def spot(make_spot):
    return make_spot()


# --- NumPy -------------------------------------------------------------------


def test_ndarray_result_is_cached_with_dtype_and_shape(spot):
    calls = []

    @spot.mark
    def embed(text: str) -> np.ndarray:
        calls.append(text)
        return np.arange(6, dtype="float32").reshape(2, 3)

    first, second = embed("hello"), embed("hello")

    assert calls == ["hello"]
    for value in (first, second):
        assert type(value) is np.ndarray
        assert value.dtype == np.float32 and value.shape == (2, 3)
    assert np.array_equal(first, second)
    first[0, 0] = 42.0  # 返された配列は書き込める (キャッシュには影響しない)
    assert embed("hello")[0, 0] == 0.0


@pytest.mark.parametrize(
    "array",
    [
        np.asfortranarray(np.arange(6).reshape(2, 3)),
        np.arange(10)[::2],
        np.array(3.5),
        np.array(["a", "bc"]),
        np.array(["2026-01-01"], dtype="datetime64[D]"),
        np.array([(1, 2.0)], dtype=[("a", "i4"), ("b", "f8")]),
        np.empty((0, 3)),
        np.array([1 + 2j]),
    ],
    ids=["fortran", "slice", "0d", "str", "datetime", "struct", "empty", "complex"],
)
def test_ndarray_round_trip_is_exact(array):
    restored = MsgpackSerializer().loads(MsgpackSerializer().dumps(array))

    assert restored.dtype == array.dtype and restored.shape == array.shape
    assert np.array_equal(restored, array)


def test_cached_array_survives_a_new_spot(make_spot):
    def define(spot):
        @spot.mark(version="v1")
        def vec(n: int) -> np.ndarray:
            calls.append(n)
            return np.linspace(0.0, 1.0, n)

        return vec

    calls: list[int] = []
    expected = define(make_spot())(5)
    again = define(make_spot())(5)  # 別プロセスでの再実行に相当

    assert calls == [5]
    assert np.array_equal(expected, again)


def test_numpy_scalars_are_stored_as_python_scalars(spot):
    @spot.mark
    def stats() -> dict:
        return {
            "count": np.int64(3),
            "ok": np.bool_(True),
            "mean": np.float32(0.5),
            "sum": np.float64(1.5),
        }

    for value in (stats(), stats()):
        assert value == {"count": 3, "ok": True, "mean": 0.5, "sum": 1.5}
        assert [type(v) for v in value.values()] == [int, bool, float, float]


@dataclasses.dataclass
class Hit:
    doc: str
    vector: np.ndarray


def test_arrays_inside_typed_results_are_restored(spot):
    @spot.mark
    def search(query: str) -> list[Hit]:
        return [Hit("d1", np.array([1.0, 2.0]))]

    for hits in (search("q"), search("q")):
        assert isinstance(hits[0], Hit)
        assert np.array_equal(hits[0].vector, np.array([1.0, 2.0]))


def test_large_array_goes_to_blob_storage(spot, tmp_path, inspect_db):
    @spot.mark
    def big() -> np.ndarray:
        return np.zeros(300_000)  # 2.4 MB > 既定のしきい値 1 MiB

    assert big().shape == (300_000,)
    assert big().shape == (300_000,)
    assert [row["result_type"] for row in inspect_db(tmp_path / "data.db")] == ["FILE"]


def test_array_stream_is_replayed(spot):
    calls = []

    @spot.mark
    def chunks(n: int) -> Iterator[np.ndarray]:
        calls.append(n)
        for i in range(n):
            yield np.full(2, i)

    first, second = list(chunks(3)), list(chunks(3))

    assert calls == [3]
    assert all(np.array_equal(a, b) for a, b in zip(first, second, strict=True))


def test_object_array_is_refused(spot):
    @spot.mark
    def mixed() -> np.ndarray:
        return np.array([1, "a"], dtype=object)

    with pytest.raises(bs.SerializationError, match="without pickle"):
        mixed()


def test_array_subclass_is_refused_rather_than_stripped(spot):
    @spot.mark
    def masked():
        return np.ma.masked_array([1, 2], mask=[0, 1])

    with pytest.raises(bs.SerializationError, match="MaskedArray"):
        masked()


def test_registered_type_takes_precedence_over_builtin_format():
    serializer = MsgpackSerializer()
    serializer.register(
        np.ndarray, 10, lambda a: a.tolist(), lambda data: np.asarray(data) * 10
    )

    restored = serializer.loads(serializer.dumps(np.array([1, 2])))

    assert restored.tolist() == [10, 20]


# --- pandas ------------------------------------------------------------------

FRAMES = {
    "basic": lambda: pd.DataFrame(
        {"a": [1, 2, 3], "b": [1.5, None, 3.0], "c": ["x", "y", None]}
    ),
    "int_columns": lambda: pd.DataFrame([[1, 2], [3, 4]]),
    "named_index": lambda: pd.DataFrame(
        {"a": [1, 2]}, index=pd.Index(["r1", "r2"], name="row")
    ),
    "multi_index": lambda: pd.DataFrame(
        {"a": [1, 2, 3, 4]},
        index=pd.MultiIndex.from_product([["x", "y"], [1, 2]], names=["k", "n"]),
    ),
    "timezone": lambda: pd.DataFrame(
        {"t": pd.date_range("2026-01-01", periods=3, tz="Asia/Tokyo")}
    ),
    "categorical": lambda: pd.DataFrame(
        {"c": pd.Categorical(["a", "b", "a"], categories=["b", "a"], ordered=True)}
    ),
    "nullable": lambda: pd.DataFrame(
        {
            "i": pd.array([1, None, 3], dtype="Int64"),
            "s": pd.array(["a", None, "c"], dtype="string"),
        }
    ),
    "empty": lambda: pd.DataFrame({"a": pd.Series([], dtype="float64")}),
}


@pytest.mark.parametrize("name", sorted(FRAMES))
def test_dataframe_result_is_cached_faithfully(spot, name):
    calls = []

    @spot.mark
    def load(which: str) -> pd.DataFrame:
        calls.append(which)
        return FRAMES[which]()

    first, second = load(name), load(name)

    assert calls == [name]
    pd.testing.assert_frame_equal(first, FRAMES[name]())
    pd.testing.assert_frame_equal(second, FRAMES[name]())


@pytest.mark.parametrize("series_name", [None, "score", 0])
def test_series_result_keeps_its_name_and_index(spot, series_name):
    @spot.mark
    def scores(name) -> pd.Series:
        return pd.Series([0.1, 0.9], index=["a", "b"], name=name)

    expected = pd.Series([0.1, 0.9], index=["a", "b"], name=series_name)
    pd.testing.assert_series_equal(scores(series_name), expected)
    pd.testing.assert_series_equal(scores(series_name), expected)


def test_mixed_type_column_is_refused(spot):
    @spot.mark
    def mixed() -> pd.DataFrame:
        return pd.DataFrame({"o": [1, "a"]})

    with pytest.raises(bs.SerializationError, match="without pickle"):
        mixed()


def test_dataframe_without_pyarrow_explains_how_to_install(spot, monkeypatch):
    monkeypatch.setitem(sys.modules, "pyarrow", None)

    @spot.mark
    def load() -> pd.DataFrame:
        return pd.DataFrame({"a": [1]})

    with pytest.raises(bs.SerializationError, match=r"beautyspot\[data\]"):
        load()


# --- 形式そのもの --------------------------------------------------------------


def test_reading_an_array_without_numpy_fails_as_a_serialization_error(monkeypatch):
    data = MsgpackSerializer().dumps(np.arange(3))
    monkeypatch.setitem(sys.modules, "numpy", None)

    with pytest.raises(bs.SerializationError, match=r"beautyspot\[data\]"):
        MsgpackSerializer().loads(data)


def test_reserved_ext_codes_cannot_be_registered():
    serializer = MsgpackSerializer()

    for code in (120, 127):
        with pytest.raises(ValueError, match="reserved"):
            serializer.register(complex, code, str, complex)
    serializer.register(complex, 119, str, complex)  # 予約範囲の直前までは使える


def test_unknown_reserved_code_is_not_silently_accepted():
    import msgpack

    data = msgpack.packb(msgpack.ExtType(127, b"future format"))

    with pytest.raises(bs.SerializationError, match="newer version"):
        MsgpackSerializer().loads(data)


def test_no_class_path_is_stored_for_data_results():
    """保存データに含まれるのは形式の識別子だけで、クラスの場所は含まれない。"""
    blob = MsgpackSerializer().dumps(
        {"a": np.arange(3), "f": pd.DataFrame({"x": [1]})}
    )

    assert b"numpy.ndarray" not in blob
    assert b"DataFrame" not in blob
    assert b"pandas.core" not in blob
