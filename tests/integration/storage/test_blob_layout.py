# tests/integration/storage/test_blob_layout.py
"""結果ファイル (blob) の置き場所は、DB の場所だけから決まる (ADR-067)。

以前は、`bs.Spot` が Spot の名前から、CLI が DB のファイル名から、`gc` が
「同名の .db があるか」から、別々に場所を推測していた。DB だけを `.beautyspot/` の
外に置くと 3 つが食い違い、`beautyspot gc --force` が使用中のファイルを削除した。
"""

from __future__ import annotations

from pathlib import Path

import pytest

import beautyspot as bs
from beautyspot.db import TaskDBBase
from beautyspot.maintenance import MaintenanceService
from beautyspot.storage import blob_dir_owners, default_blob_dir
from cli_runner import CliRunner

runner = CliRunner()


def _fill(spot, n: int = 2) -> None:
    @spot.mark
    def compute(x: int) -> str:
        return "x" * 10

    for i in range(n):
        compute(i)
    spot.shutdown()


def _bins(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.bin"))


@pytest.mark.parametrize(
    ("db", "expected"),
    [
        (".beautyspot/my_app.db", ".beautyspot/blobs/my_app"),
        ("data/app.db", "data/blobs/app"),
        ("data/cache.sqlite", "data/blobs/cache.sqlite"),
        ("data/cache", "data/blobs/cache"),
        ("app.db", "blobs/app"),
    ],
)
def test_blob_dir_is_derived_from_the_database_path(db, expected):
    blob_dir = default_blob_dir(db)
    assert blob_dir == Path(expected)
    assert Path(db) in blob_dir_owners(blob_dir)


def test_databases_in_one_directory_never_share_a_blob_dir():
    names = ["app.db", "app.sqlite", "app.sqlite3", "other.db", "cache"]
    assert len({default_blob_dir(Path("d") / n) for n in names}) == len(names)


def test_the_one_remaining_collision_is_refused(tmp_path, monkeypatch):
    """`app.db` と拡張子のない `app` は置き場所が重なる。推測せずに断ること。"""
    from beautyspot.exceptions import ValidationError

    monkeypatch.chdir(tmp_path)
    first = bs.Spot("a", db=bs.SQLiteTaskDB("app.db"))
    first.shutdown()

    db = bs.SQLiteTaskDB("app")
    try:
        with pytest.raises(ValidationError, match="would both keep their result files"):
            bs.Spot("b", db=db)
        # 置き場所を明示すれば使える
        bs.Spot("b", db=db, storage_backend=bs.LocalStorage("app-blobs")).shutdown()
    finally:
        db.shutdown()

    # 同名の、DB ではないファイルやディレクトリは問題にしない
    (tmp_path / "tool").write_text("not a database")
    (tmp_path / "svc").mkdir()
    assert default_blob_dir("tool.db") == Path("blobs/tool")
    assert default_blob_dir("svc.db") == Path("blobs/svc")

    # CLI は、置き場所を --blob-dir で指定するよう案内する
    result = runner.invoke(["clean", "app.db", "--dry-run"])
    assert result.exit_code == 1
    assert "--blob-dir" in result.output
    result = runner.invoke(["clean", "app.db", "--dry-run", "--blob-dir", "app-blobs"])
    assert result.exit_code == 0, result.output


def test_default_layout_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _fill(bs.Spot("demo", save_blob=True))
    assert len(_bins(tmp_path / ".beautyspot" / "blobs" / "demo")) == 2


def test_blobs_follow_a_database_outside_the_workspace(tmp_path, monkeypatch):
    """報告された不具合: db= だけを外に置くと、gc --force が使用中のファイルを消した。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    _fill(bs.Spot("app", db=bs.SQLiteTaskDB("data/app.db"), save_blob=True))
    _fill(bs.Spot("plain", save_blob=True))  # .beautyspot/ を作る

    blob_dir = tmp_path / "data" / "blobs" / "app"
    assert len(_bins(blob_dir)) == 2
    assert not (tmp_path / ".beautyspot" / "blobs" / "app").exists()

    result = runner.invoke(["gc", "--force"])
    assert result.exit_code == 0, result.output
    assert "No orphan storage directories found" in result.output
    assert len(_bins(blob_dir)) == 2

    # CLI も同じ場所を見る
    with MaintenanceService.from_path("data/app.db") as service:
        assert service.scan_garbage(grace_period=0) == []
        keys = [t["cache_key"] for t in service.list_tasks()]
    result = runner.invoke(["show", "data/app.db", keys[0]])
    assert result.exit_code == 0, result.output
    assert "xxxxxxxxxx" in result.output


def test_spot_name_does_not_decide_the_blob_dir(tmp_path, monkeypatch):
    """Spot の名前と DB のファイル名が違っても、gc が使用中のファイルを消さないこと。"""
    monkeypatch.chdir(tmp_path)
    _fill(bs.Spot("x", db=bs.SQLiteTaskDB(".beautyspot/renamed.db"), save_blob=True))
    _fill(bs.Spot("y", db=bs.SQLiteTaskDB(".beautyspot/cache.sqlite"), save_blob=True))

    blobs = tmp_path / ".beautyspot" / "blobs"
    assert sorted(p.name for p in blobs.iterdir()) == ["cache.sqlite", "renamed"]

    result = runner.invoke(["gc", "--force"])
    assert result.exit_code == 0, result.output
    assert len(_bins(blobs / "renamed")) == 2
    assert len(_bins(blobs / "cache.sqlite")) == 2


def test_gc_still_removes_a_directory_whose_database_is_gone(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _fill(bs.Spot("keep", save_blob=True))
    _fill(bs.Spot("gone", save_blob=True))
    for leftover in (tmp_path / ".beautyspot").glob("gone.db*"):
        leftover.unlink()

    assert MaintenanceService.scan_orphan_projects(Path(".beautyspot")) == [
        Path(".beautyspot/blobs/gone")
    ]
    result = runner.invoke(["gc", "--force"])
    assert result.exit_code == 0, result.output
    assert not (tmp_path / ".beautyspot" / "blobs" / "gone").exists()
    assert len(_bins(tmp_path / ".beautyspot" / "blobs" / "keep")) == 2


def test_database_without_a_file_is_kept_out_of_gc(tmp_path, monkeypatch):
    """ファイルを持たない DB の blob は、gc が持ち主を探す blobs/ の外に置くこと。"""

    class MemoryDB(TaskDBBase):
        def __init__(self):
            self.rows: dict = {}

        def init_schema(self):
            pass

        def get(self, cache_key, *, include_expired=False):
            return self.rows.get(cache_key)

        def save(self, cache_key, **fields):
            self.rows[cache_key] = {"cache_key": cache_key, **fields}

        def get_history(self, limit=1000):
            raise NotImplementedError

        def delete(self, cache_key):
            return self.rows.pop(cache_key, None) is not None

        def delete_expired(self):
            return 0

        def prune(self, older_than, func_name=None):
            return 0

        def get_outdated_tasks(self, older_than, func_name=None):
            return []

        def get_blob_refs(self):
            return None

        def delete_all(self, func_name=None):
            return 0

        def get_keys_start_with(self, prefix):
            return []

    monkeypatch.chdir(tmp_path)
    spot = bs.Spot("mem", db=MemoryDB(), save_blob=True)
    _fill(spot)
    _fill(bs.Spot("plain", save_blob=True))

    unmanaged = tmp_path / ".beautyspot" / "unmanaged" / "mem"
    assert len(_bins(unmanaged)) == 2

    result = runner.invoke(["gc", "--force"])
    assert result.exit_code == 0, result.output
    assert len(_bins(unmanaged)) == 2
