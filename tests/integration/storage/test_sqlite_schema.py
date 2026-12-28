# tests/integration/storage/test_sqlite_schema.py
"""SQLiteTaskDB のスキーマ・ワークスペース初期化・pandas 非依存の照会に関するテスト。"""

import sqlite3

import pytest

import beautyspot as bs


@pytest.fixture
def db(tmp_path):
    database = bs.SQLiteTaskDB(tmp_path / "ws" / "tasks.db")
    yield database
    database.shutdown()


def _index_names(db_path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        return {row[1] for row in conn.execute("PRAGMA index_list(tasks)")}


def test_fresh_database_has_indexes(db):
    """新規作成した DB にインデックスが作成されていること。

    以前はマイグレーション (カラム追加) の分岐内でのみ作成していたため、
    新規 DB にはインデックスが 1 つも無く、期限切れ削除や prune が全件走査だった。
    """
    names = _index_names(db.db_path)
    assert {"idx_func_identifier", "idx_expires_at", "idx_updated_at"} <= names


def test_legacy_database_gains_indexes_on_open(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE tasks (cache_key TEXT PRIMARY KEY, func_name TEXT, "
            "input_id TEXT, result_type TEXT, result_value TEXT, "
            "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
    legacy = bs.SQLiteTaskDB(path)
    try:
        assert {"idx_func_identifier", "idx_expires_at", "idx_updated_at"} <= (
            _index_names(path)
        )
    finally:
        legacy.shutdown()


def test_table_without_updated_at_still_opens(tmp_path):
    """updated_at の無い古いテーブルでも、インデックス作成で失敗しないこと。"""
    path = tmp_path / "ancient.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE tasks (cache_key TEXT PRIMARY KEY, func_name TEXT, "
            "input_id TEXT, result_type TEXT, result_value TEXT)"
        )
    ancient = bs.SQLiteTaskDB(path)
    try:
        assert "idx_expires_at" in _index_names(path)
    finally:
        ancient.shutdown()


def test_gitignore_is_written_only_into_directories_we_create(tmp_path):
    """既存ディレクトリには .gitignore を書かないこと。

    `*` だけの .gitignore を利用者のデータ置き場に書くと、そこにある無関係な
    ファイルまで Git の管理対象から外れてしまう。
    """
    existing = tmp_path / "data"
    existing.mkdir()
    (existing / "important.csv").write_text("x")

    db1 = bs.SQLiteTaskDB(existing / "cache.db")
    db2 = bs.SQLiteTaskDB(tmp_path / "fresh" / "cache.db")
    try:
        assert not (existing / ".gitignore").exists()
        assert (tmp_path / "fresh" / ".gitignore").read_text().strip() == "*"
    finally:
        db1.shutdown()
        db2.shutdown()


def test_local_storage_gitignore_follows_the_same_rule(tmp_path):
    existing = tmp_path / "artifacts"
    existing.mkdir()

    bs.LocalStorage(existing)
    bs.LocalStorage(tmp_path / "new_blobs")

    assert not (existing / ".gitignore").exists()
    assert (tmp_path / "new_blobs" / ".gitignore").exists()


def test_is_task_db_does_not_modify_foreign_files(tmp_path):
    foreign = tmp_path / "app.db"
    with sqlite3.connect(foreign) as conn:
        conn.execute("CREATE TABLE users (id INTEGER)")
    before = foreign.read_bytes()
    not_sqlite = tmp_path / "notes.txt"
    not_sqlite.write_text("hello")

    assert bs.SQLiteTaskDB.is_task_db(foreign) is False
    assert bs.SQLiteTaskDB.is_task_db(not_sqlite) is False
    assert bs.SQLiteTaskDB.is_task_db(tmp_path / "missing.db") is False
    assert foreign.read_bytes() == before
    assert not (tmp_path / "app.db-wal").exists()


def test_is_task_db_recognises_own_database(db):
    assert bs.SQLiteTaskDB.is_task_db(db.db_path) is True


def _save(db, key, func, *, content_type=None, data=b"abc"):
    db.save(key, func.rsplit(".", 1)[-1], func, "input", None, "DIRECT_BLOB",
            content_type, result_data=data)


def test_task_summaries_exclude_blob_payload(db):
    _save(db, "k1", "pkg.mod.alpha", data=b"x" * 1000)
    _save(db, "k2", "pkg.mod.beta", content_type="text/plain")

    rows = db.get_task_summaries()

    assert {r["cache_key"] for r in rows} == {"k1", "k2"}
    assert all("result_data" not in r for r in rows)
    assert next(r for r in rows if r["cache_key"] == "k1")["result_size"] == 1000


def test_task_summaries_filter_is_applied_before_limit(db):
    for i in range(5):
        _save(db, f"a{i}", "pkg.mod.alpha")
    _save(db, "b0", "pkg.mod.beta_100%")

    assert len(db.get_task_summaries(limit=2, func="alpha")) == 2
    # LIKE のワイルドカードは文字として扱われること
    assert [r["cache_key"] for r in db.get_task_summaries(func="100%")] == ["b0"]
    assert db.get_task_summaries(func="%") == db.get_task_summaries(func="100%")


def test_stats_are_aggregated_over_all_rows(db):
    for i in range(3):
        _save(db, f"a{i}", "pkg.mod.alpha", content_type="text/plain")
    _save(db, "b0", "pkg.mod.beta")

    stats = db.get_stats()

    assert stats["total"] == 4
    assert stats["unique_functions"] == 2
    assert stats["result_types"] == {"DIRECT_BLOB": 4}
    assert stats["content_types"] == {"text/plain": 3, "-": 1}
    assert list(stats["top_functions"].items())[0] == ("pkg.mod.alpha", 3)


def test_stats_on_empty_database(db):
    assert db.get_stats()["total"] == 0
    assert db.get_task_summaries() == []
