# tests/test_workspace.py

import os

import pytest

from pathlib import Path
from beautyspot import Spot
from beautyspot.db import SQLiteTaskDB
from beautyspot.storage import LocalStorage


def test_workspace_creation(tmp_path):
    """Test that .beautyspot directory and .gitignore are created."""
    # Change CWD to tmp_path to test relative path creation
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        project_name = "test_ws"
        # Init project without explicit db/storage paths
        # This should trigger default workspace creation
        with Spot(name=project_name):
            pass

        ws_dir = Path(".beautyspot")

        # 1. Directory exists
        assert ws_dir.exists()
        assert ws_dir.is_dir()

        # 2. .gitignore exists and contains '*'
        gitignore = ws_dir / ".gitignore"
        assert gitignore.exists()
        assert gitignore.read_text().strip() == "*"

        # 3. DB is created inside workspace
        db_file = ws_dir / f"{project_name}.db"
        assert db_file.exists()

        # 4. Storage dir is created inside workspace
        blob_dir = ws_dir / "blobs"
        assert blob_dir.exists()

    finally:
        os.chdir(cwd)


def test_custom_paths_ignore_workspace(tmp_path):
    """Test that explicit paths do NOT use the workspace dir."""
    custom_db = tmp_path / "custom.db"
    custom_blobs = tmp_path / "custom_blobs"

    # Explicitly providing paths should bypass default workspace locations
    with Spot(
        name="custom",
        db=SQLiteTaskDB(custom_db),
        storage_backend=LocalStorage(custom_blobs),
    ):
        pass

    # Files should be at custom locations
    assert custom_db.exists()
    assert custom_blobs.exists()

    # Workspace might still be created (as setup runs in init), but it shouldn't contain our files
    assert Path(".beautyspot").exists()
    assert not (Path(".beautyspot") / "custom.db").exists()


# --- 新しく作るディレクトリとファイルの権限 -------------------------------------


def _mode(path) -> int:
    import stat

    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def permissive_umask():
    """多くの環境の既定 (022) で検証する。"""
    import os

    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX permissions")
def test_new_cache_files_are_private_to_the_owner(tmp_path, monkeypatch, permissive_umask):
    """プロンプトや応答が入るファイルを、他のユーザーが読めないこと。"""
    import beautyspot as bs

    monkeypatch.chdir(tmp_path)
    spot = bs.Spot("private", save_blob=True)

    @spot.mark
    def compute(x: int) -> str:
        return "secret" * 10

    compute(1)

    ws = tmp_path / ".beautyspot"
    blob_dir = ws / "blobs" / "private"
    assert _mode(ws) == 0o700
    assert _mode(ws / "blobs") == 0o700  # 途中の階層も
    assert _mode(blob_dir) == 0o700
    for db_file in ws.glob("private.db*"):  # 本体と WAL / SHM
        assert _mode(db_file) == 0o600, db_file.name
    assert _mode(ws / "private.db") == 0o600
    for blob in blob_dir.glob("*.bin"):
        assert _mode(blob) == 0o600
    spot.shutdown()


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX permissions")
def test_existing_directories_and_files_keep_their_permissions(tmp_path, permissive_umask):
    """利用者が用意したディレクトリやファイルの権限は、変えないこと。"""
    import os

    import beautyspot as bs

    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o775)
    existing_db = shared / "cache.db"
    existing_db.touch()
    os.chmod(existing_db, 0o664)

    db = bs.SQLiteTaskDB(existing_db)
    spot = bs.Spot("shared", db=db, save_blob=True)

    @spot.mark
    def compute(x: int) -> str:
        return "x" * 10

    compute(1)
    spot.shutdown()
    db.shutdown()

    assert _mode(shared) == 0o775
    assert _mode(existing_db) == 0o664
    assert not (shared / ".gitignore").exists()
    # 新しく作った分は、所有者だけ
    assert _mode(shared / "blobs") == 0o700
    assert _mode(shared / "blobs" / "cache") == 0o700
