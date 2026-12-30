"""`bs.Spot` がクラスであること (ADR-068)。"""

import inspect
import threading
import warnings

import pytest

import beautyspot as bs
from beautyspot.core import Spot as CoreSpot


def _spot(tmp_path, name="cls", **options):
    return bs.Spot(
        name,
        db=bs.SQLiteTaskDB(tmp_path / f"{name}.db"),
        storage_backend=bs.LocalStorage(tmp_path / f"{name}-blobs"),
        **options,
    )


def test_spot_is_a_class_usable_with_isinstance(tmp_path):
    spot = _spot(tmp_path)

    assert inspect.isclass(bs.Spot)
    assert isinstance(spot, bs.Spot)
    assert type(spot) is bs.Spot
    # 以前からの名前も、そのまま使える
    assert isinstance(spot, bs.SpotType)
    assert issubclass(bs.Spot, bs.SpotType)
    assert bs.SpotType is CoreSpot

    spot.shutdown()


def test_spot_still_caches_and_works_as_a_context_manager(tmp_path):
    calls = []

    with _spot(tmp_path) as spot:
        assert isinstance(spot, bs.Spot)

        @spot.mark
        def work(x: int) -> int:
            calls.append(x)
            return x * 2

        assert work(2) == 4
        assert work(2) == 4

    assert calls == [2]
    spot.shutdown()


def test_signature_is_unchanged_for_callers():
    """呼び出し方は関数だった頃と同じであること (name が先頭、self は見えない)。"""
    params = list(inspect.signature(bs.Spot).parameters)

    assert params[0] == "name"
    assert "self" not in params
    assert {"db", "storage_backend", "save_sync", "herd_timeout"} <= set(params)


def test_spot_can_be_subclassed_to_preset_options(tmp_path):
    class TeamSpot(bs.Spot):
        def __init__(self, name: str):
            super().__init__(
                name,
                db=bs.SQLiteTaskDB(tmp_path / f"{name}.db"),
                storage_backend=bs.LocalStorage(tmp_path / f"{name}-blobs"),
                strict_keys=True,
            )

    spot = TeamSpot("team")

    @spot.mark
    def work(x: int) -> int:
        return x + 1

    assert isinstance(spot, bs.Spot)
    assert work(1) == 2
    with pytest.raises(bs.KeyGenerationError):
        work(object())  # strict_keys=True が効いている

    spot.shutdown()


def test_deprecation_warning_points_at_the_caller(tmp_path):
    """非推奨の引数の警告が、beautyspot の中ではなく呼び出した行を指すこと。"""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        spot = _spot(tmp_path, tpm=100)

    deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(deprecations) == 1
    assert "tokens_per_minute" in str(deprecations[0].message)
    assert deprecations[0].filename == __file__

    spot.shutdown()


def test_failed_construction_closes_the_database_it_created(tmp_path, monkeypatch):
    """引数の検証で失敗したとき、内部で作った DB のスレッドを残さないこと。"""
    monkeypatch.chdir(tmp_path)
    before = set(threading.enumerate())

    with pytest.raises(ValueError, match="herd_timeout"):
        bs.Spot("broken", herd_timeout=0)

    leaked = [t for t in set(threading.enumerate()) - before if t.is_alive()]
    for t in leaked:
        t.join(2)
    assert [t.name for t in leaked if t.is_alive()] == []


def test_failed_construction_leaves_a_passed_in_database_open(tmp_path):
    """渡された DB は呼び出し側のものなので、失敗しても閉じないこと。"""
    db = bs.SQLiteTaskDB(tmp_path / "mine.db")

    with pytest.raises(ValueError, match="herd_timeout"):
        bs.Spot("broken", db=db, herd_timeout=0)

    spot = bs.Spot("ok", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs"))

    @spot.mark
    def work(x: int) -> int:
        return x * 3

    assert work(2) == 6
    spot.shutdown()
    db.shutdown()
