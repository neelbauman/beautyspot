# tests/integration/core/test_resource_lifecycle.py
"""Spot が所有するリソースの後始末と、保存の完了確認に関するテスト。"""

import gc
import logging
import threading
import time

import pytest

import beautyspot as bs


def _writer_threads() -> int:
    return sum(1 for t in threading.enumerate() if "SQLiteWriter" in t.name)


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_shutdown_stops_owned_db_writer_thread(tmp_path, monkeypatch):
    """既定の DB (Spot が生成) は、spot.shutdown() でライタースレッドごと止まること。"""
    monkeypatch.chdir(tmp_path)
    spot = bs.Spot(name="owned")

    @spot.mark
    def f(x):
        return x

    assert f(1) == 1
    writer = spot.cache.db._writer_thread  # type: ignore[attr-defined]
    assert writer.is_alive()

    spot.shutdown()

    assert _wait_for(lambda: not writer.is_alive())


def test_shutdown_does_not_stop_injected_db(tmp_path):
    """注入された DB は呼び出し側の所有物なので、Spot は止めないこと (ADR-050)。"""
    db = bs.SQLiteTaskDB(tmp_path / "shared.db")
    try:
        spot = bs.Spot(
            name="injected", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs")
        )
        spot.shutdown()

        assert db._writer_thread.is_alive()
        # 別の Spot から引き続き使える
        other = bs.Spot(
            name="other", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs2")
        )

        @other.mark
        def g(x):
            return x + 1

        assert g(1) == 2
    finally:
        db.shutdown()


def test_dropped_spots_do_not_leak_writer_threads(tmp_path, monkeypatch):
    """同期利用だけの Spot を破棄しても、ライタースレッドが残り続けないこと。"""
    monkeypatch.chdir(tmp_path)
    baseline = _writer_threads()

    for i in range(5):
        spot = bs.Spot(name=f"leak{i}")

        @spot.mark
        def f(x):
            return x

        f(1)
        del spot, f

    gc.collect()

    assert _wait_for(lambda: _writer_threads() <= baseline, timeout=10.0)


def test_passing_cache_does_not_create_default_workspace(tmp_path, monkeypatch):
    """cache= を渡したとき、使われない既定の DB やディレクトリを作らないこと。"""
    db = bs.SQLiteTaskDB(tmp_path / "custom" / "t.db")
    try:
        base = bs.Spot(
            name="base",
            db=db,
            storage_backend=bs.LocalStorage(tmp_path / "custom" / "blobs"),
        )
        workdir = tmp_path / "cwd"
        workdir.mkdir()
        monkeypatch.chdir(workdir)

        spot = bs.Spot(name="viacache", cache=base.cache)

        assert not (workdir / ".beautyspot").exists()
        # 注入された CacheManager の DB は Spot の所有物ではない
        assert spot._owns_db is False
        spot.shutdown()
        assert db._writer_thread.is_alive()
    finally:
        db.shutdown()


def test_flush_reports_completion(tmp_path):
    spot = bs.Spot(
        name="flush_ok",
        db=bs.SQLiteTaskDB(tmp_path / "t.db"),
        storage_backend=bs.LocalStorage(tmp_path / "blobs"),
        save_sync=False,
    )

    @spot.mark
    def f(x):
        return x

    f(1)
    assert spot.flush(timeout=10.0) is True
    spot.shutdown()
    spot.cache.db.shutdown()  # type: ignore[attr-defined]


def test_flush_timeout_is_reported_not_silent(tmp_path, caplog):
    """保存が flush_timeout 内に終わらなければ、flush() は False を返し、
    with ブロックの終了時に警告がログに残ること。"""
    release = threading.Event()

    class SlowStorage(bs.LocalStorage):
        def save(self, key, data):
            release.wait(timeout=10)
            return super().save(key, data)

    db = bs.SQLiteTaskDB(tmp_path / "t.db")
    spot = bs.Spot(
        name="flush_slow",
        db=db,
        storage_backend=SlowStorage(tmp_path / "blobs"),
        save_sync=False,
        save_blob=True,
        flush_timeout=0.3,
        flush_poll_interval=0.1,
    )

    @spot.mark
    def f(x):
        return x

    try:
        with caplog.at_level(logging.WARNING, logger="beautyspot.core"):
            with spot:
                f(1)
            assert any("did not finish" in r.message for r in caplog.records)

        assert spot.flush(timeout=0.2) is False
    finally:
        release.set()
        assert spot.flush(timeout=10.0) is True
        spot.shutdown()
        db.shutdown()


def test_module_loggers_do_not_swallow_warnings():
    """ライブラリのロガーに NullHandler を付けていないこと。

    付いていると、ロギング未設定のアプリケーションでは保存失敗などの警告が
    どこにも表示されず、「なぜかキャッシュが効かない」原因が見えなくなる。
    """
    for name in ("core", "cache", "cachekey", "db", "storage", "maintenance"):
        module_logger = logging.getLogger(f"beautyspot.{name}")
        assert not any(
            isinstance(h, logging.NullHandler) for h in module_logger.handlers
        ), name


def test_shutdown_accepts_deprecated_wait_alias(tmp_path):
    db = bs.SQLiteTaskDB(tmp_path / "t.db")
    spot = bs.Spot(name="s", db=db, storage_backend=bs.LocalStorage(tmp_path / "b"))
    try:
        with pytest.warns(DeprecationWarning, match="save_sync"):
            spot.shutdown(wait=True)
    finally:
        db.shutdown()
