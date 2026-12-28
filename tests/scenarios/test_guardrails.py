# tests/senarios/test_guardrails.py

import logging
import numpy as np
from beautyspot import Spot
from beautyspot.db import SQLiteTaskDB


def test_large_data_goes_to_blob_storage_by_default(tmp_path, caplog, inspect_db):
    """
    既定 (save_blob 未指定) では、しきい値を超える結果は自動的に blob ストレージへ、
    それ以下の結果は DB へ保存されること (ADR-059)。利用者に判断を求めない。
    """
    from beautyspot.storage import LocalStorage

    project = Spot(
        name="guard_test",
        db=SQLiteTaskDB(tmp_path / "test.db"),
        storage_backend=LocalStorage(tmp_path / "blobs"),
        blob_threshold=1024,
    )

    @project.mark
    def heavy_task():
        return "x" * 2048  # 2KB: しきい値超え

    @project.mark
    def light_task():
        return "x" * 16

    with caplog.at_level(logging.WARNING):
        assert len(heavy_task()) == 2048
        assert len(light_task()) == 16

    assert "Large data detected" not in caplog.text
    rows = {r["func_name"]: r for r in inspect_db(tmp_path / "test.db")}
    assert rows["heavy_task"]["result_type"] == "FILE"
    assert rows["light_task"]["result_type"] == "DIRECT_BLOB"
    assert len(list((tmp_path / "blobs").glob("*.bin"))) == 1
    # blob 経由でも同じ値が読み戻せること
    assert len(heavy_task()) == 2048


def test_large_data_warning_when_blob_is_disabled(tmp_path, caplog):
    """
    save_blob=False を明示した Spot では blob を使わず、しきい値を超えた場合に
    警告ログが出ること。
    """
    project = Spot(
        name="guard_test",
        db=SQLiteTaskDB(tmp_path / "test.db"),
        save_blob=False,
        blob_threshold=1024,
    )

    @project.mark
    def heavy_task():
        return "x" * 2048

    with caplog.at_level(logging.WARNING):
        res = heavy_task()

    assert len(res) == 2048
    assert "Large data detected" in caplog.text


def test_deprecated_blob_warning_threshold_alias(tmp_path):
    import pytest

    with pytest.warns(DeprecationWarning, match="blob_threshold"):
        project = Spot(
            name="guard_alias",
            db=SQLiteTaskDB(tmp_path / "test.db"),
            blob_warning_threshold=2048,
        )
    assert project.cache.storage_policy.threshold == 2048  # type: ignore[attr-defined]
    project.cache.db.shutdown()  # type: ignore[attr-defined]


def test_msgpack_consistency(tmp_path):
    """
    save_blob=False でも Numpy などのカスタム型が
    (Base64経由で) 壊れずに保存・復元できるか検証する。
    -> Base64ではなくNative BLOBになったため、それも含めて検証
    """
    project = Spot(name="consistency_test", db=SQLiteTaskDB(tmp_path / "test.db"))

    # Numpy用のシリアライザ登録
    project.register_type(
        np.ndarray,
        10,
        lambda x: x.tobytes(),
        lambda b: np.frombuffer(b, dtype=np.int64),
    )

    @project.mark(save_blob=False)  # あえて False
    def numpy_task():
        # int64 * 3 (24bytes) なので 1KB 以下
        return np.array([1, 2, 3], dtype=np.int64)

    # 実行 & 保存
    res1 = numpy_task()
    assert isinstance(res1, np.ndarray)

    # キャッシュからの復元 (再実行)
    res2 = numpy_task()
    assert isinstance(res2, np.ndarray)  # 文字列ではなくndarrayで戻るはず
    assert np.array_equal(res1, res2)
