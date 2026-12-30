# tests/integration/cli/test_cli.py

import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest
from cli_runner import CliRunner


runner = CliRunner()


@pytest.fixture
def temp_db(tmp_path: Path) -> Path:
    """Create a temporary SQLite database with test data."""
    db_path = tmp_path / "test.db"
    conn = sqlite3.connect(db_path)

    # Create schema
    conn.execute("""
        CREATE TABLE tasks (
            cache_key TEXT PRIMARY KEY,
            func_name TEXT,
            func_identifier TEXT,
            input_id TEXT,
            result_type TEXT,
            result_value TEXT,
            result_data BLOB,
            content_type TEXT,
            version TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Insert test data
    conn.execute("""
        INSERT INTO tasks (cache_key, func_name, input_id, result_type, version, updated_at)
        VALUES ('key1', 'my_function', 'input1', 'DIRECT_BLOB', '1.0.0', datetime('now'))
    """)
    conn.execute("""
        INSERT INTO tasks (cache_key, func_name, input_id, result_type, version, updated_at)
        VALUES ('key2', 'other_function', 'input2', 'FILE', '1.0.0', datetime('now', '-60 days'))
    """)
    conn.commit()
    conn.close()

    return db_path


@pytest.fixture
def temp_db_with_blobs(tmp_path: Path) -> tuple[Path, Path]:
    """Create a temporary database with blob files."""
    db_path = tmp_path / "test.db"
    blob_dir = tmp_path / "blobs"
    blob_dir.mkdir()

    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE tasks (
            cache_key TEXT PRIMARY KEY,
            func_name TEXT,
            func_identifier TEXT,
            input_id TEXT,
            result_type TEXT,
            result_value TEXT,
            result_data BLOB,
            content_type TEXT,
            version TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Create blob file and reference it
    blob_file = blob_dir / "referenced.bin"
    blob_file.write_bytes(b"test data")

    conn.execute(
        """
        INSERT INTO tasks (cache_key, func_name, input_id, result_type, result_value, updated_at)
        VALUES ('key1', 'my_function', 'input1', 'FILE', ?, datetime('now'))
    """,
        (str(blob_file),),
    )
    conn.commit()
    conn.close()

    # Create orphaned blob file (not referenced in DB)
    orphaned_file = blob_dir / "orphaned.bin"
    orphaned_file.write_bytes(b"orphaned data")
    
    # Artificially age the files to bypass the 60s grace period for garbage collection
    import time
    import os
    past_time = time.time() - 100
    os.utime(blob_file, (past_time, past_time))
    os.utime(orphaned_file, (past_time, past_time))

    return db_path, blob_dir


@pytest.fixture
def beautyspot_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create .beautyspot directory and change to tmp_path."""
    beautyspot = tmp_path / ".beautyspot"
    beautyspot.mkdir()

    # Create test database
    db_path = beautyspot / "test.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE tasks (
            cache_key TEXT PRIMARY KEY,
            func_name TEXT,
            func_identifier TEXT,
            input_id TEXT,
            result_type TEXT,
            result_value TEXT,
            result_data BLOB,
            content_type TEXT,
            version TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        INSERT INTO tasks (cache_key, func_name, input_id, result_type, version)
        VALUES ('key1', 'test_func', 'input1', 'DIRECT_BLOB', '1.0.0')
    """)
    conn.commit()
    conn.close()

    # Change working directory
    monkeypatch.chdir(tmp_path)

    return beautyspot


# =============================================================================
# Test: version
# =============================================================================


def test_version():
    """Test version command."""
    result = runner.invoke(["version"])

    assert result.exit_code == 0
    assert "beautyspot" in result.output


# =============================================================================
# Test: list
# =============================================================================


def test_list_databases(beautyspot_dir: Path):
    """Test listing databases when no db argument is provided."""
    result = runner.invoke(["list"])

    assert result.exit_code == 0
    assert "test.db" in result.output
    assert "Available Databases" in result.output


def test_list_databases_no_beautyspot_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Test list command when .beautyspot directory doesn't exist."""
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(["list"])

    assert result.exit_code == 0
    assert "No .beautyspot/ directory found" in result.output


def test_list_tasks(temp_db: Path):
    """Test listing tasks in a database."""
    result = runner.invoke(["list", str(temp_db)])

    assert result.exit_code == 0
    assert "my_function" in result.output
    assert "other_function" in result.output


def test_list_tasks_with_filter(temp_db: Path):
    """Test listing tasks with function filter."""
    result = runner.invoke(["list", str(temp_db), "--func", "my_function"])

    assert result.exit_code == 0
    assert "my_function" in result.output
    assert "other_function" not in result.output


def test_list_tasks_with_limit(temp_db: Path):
    """Test listing tasks with limit."""
    result = runner.invoke(["list", str(temp_db), "--limit", "1"])

    assert result.exit_code == 0
    assert "1 records" in result.output


def test_list_db_not_found():
    """Test list command with non-existent database."""
    result = runner.invoke(["list", "/nonexistent/path.db"])

    assert result.exit_code == 1
    assert "Database not found" in result.output


# =============================================================================
# Test: show
# =============================================================================


def test_show_task(temp_db: Path):
    """Test showing task details."""
    result = runner.invoke(["show", str(temp_db), "key1"])

    assert result.exit_code == 0
    assert "key1" in result.output
    assert "Task Details" in result.output


def test_show_task_not_found(temp_db: Path):
    """Test show command with non-existent cache key."""
    result = runner.invoke(["show", str(temp_db), "nonexistent_key"])

    assert result.exit_code == 1
    assert "Cache key not found" in result.output


# =============================================================================
# Test: stats
# =============================================================================


def test_stats(temp_db: Path):
    """Test stats command."""
    result = runner.invoke(["stats", str(temp_db)])

    assert result.exit_code == 0
    assert "Overview" in result.output
    assert "Total Tasks" in result.output


def test_stats_empty_db(tmp_path: Path):
    """Test stats command with empty database."""
    db_path = tmp_path / "empty.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE tasks (
            cache_key TEXT PRIMARY KEY,
            func_name TEXT,
            func_identifier TEXT,
            input_id TEXT,
            result_type TEXT,
            result_value TEXT,
            result_data BLOB,
            content_type TEXT,
            version TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.close()

    result = runner.invoke(["stats", str(db_path)])

    assert result.exit_code == 0
    assert "No tasks recorded" in result.output


# =============================================================================
# Test: clear
# =============================================================================


def test_clear_all_with_force(temp_db: Path):
    """Test clearing all tasks with --force flag."""
    result = runner.invoke(["clear", str(temp_db), "--force"])

    assert result.exit_code == 0
    assert "Deleted" in result.output

    # Verify database is empty
    conn = sqlite3.connect(temp_db)
    count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    conn.close()
    assert count == 0


def test_clear_specific_function(temp_db: Path):
    """Test clearing tasks for a specific function."""
    result = runner.invoke(["clear", str(temp_db), "--func", "my_function", "--force"]
    )

    assert result.exit_code == 0
    assert "Deleted" in result.output

    # Verify only specified function was deleted
    conn = sqlite3.connect(temp_db)
    rows = conn.execute("SELECT func_name FROM tasks").fetchall()
    conn.close()

    func_names = [row[0] for row in rows]
    assert "my_function" not in func_names
    assert "other_function" in func_names


def test_clear_aborted(temp_db: Path):
    """Test clear command when user aborts."""
    result = runner.invoke(["clear", str(temp_db)], input="n\n")

    assert result.exit_code == 0
    assert "Aborted" in result.output


# =============================================================================
# Test: clean
# =============================================================================


def test_clean_dry_run(temp_db_with_blobs: tuple[Path, Path]):
    """Test clean command with --dry-run flag."""
    db_path, blob_dir = temp_db_with_blobs

    result = runner.invoke(["clean", str(db_path), "--blob-dir", str(blob_dir), "--dry-run"]
    )

    assert result.exit_code == 0
    assert "Dry run" in result.output
    assert "orphaned.bin" in result.output

    # Verify file was not deleted
    assert (blob_dir / "orphaned.bin").exists()


def test_clean_force(temp_db_with_blobs: tuple[Path, Path]):
    """Test clean command with --force flag."""
    db_path, blob_dir = temp_db_with_blobs

    result = runner.invoke(["clean", str(db_path), "--blob-dir", str(blob_dir), "--force"]
    )

    assert result.exit_code == 0
    assert "Deleted" in result.output

    # Verify orphaned file was deleted
    assert not (blob_dir / "orphaned.bin").exists()
    # Verify referenced file still exists
    assert (blob_dir / "referenced.bin").exists()


def test_clean_no_orphans(temp_db: Path, tmp_path: Path):
    """Test clean command when there are no orphaned files."""
    blob_dir = tmp_path / "blobs"
    blob_dir.mkdir()

    result = runner.invoke(["clean", str(temp_db), "--blob-dir", str(blob_dir)])

    assert result.exit_code == 0
    assert "No orphaned files found" in result.output


# =============================================================================
# Test: prune
# =============================================================================


def test_prune_dry_run(temp_db: Path):
    """Test prune command with --dry-run flag."""
    result = runner.invoke(["prune", str(temp_db), "--days", "30", "--dry-run"])

    assert result.exit_code == 0
    assert "Dry run" in result.output
    # The 60-day old task should be listed
    assert "other_function" in result.output


def test_prune_force(temp_db: Path):
    """Test prune command with --force flag."""
    result = runner.invoke(["prune", str(temp_db), "--days", "30", "--force", "--no-clean-blobs"]
    )

    assert result.exit_code == 0
    assert "Deleted" in result.output

    # Verify old task was deleted
    conn = sqlite3.connect(temp_db)
    rows = conn.execute("SELECT func_name FROM tasks").fetchall()
    conn.close()

    func_names = [row[0] for row in rows]
    assert "other_function" not in func_names  # 60 days old, should be deleted
    assert "my_function" in func_names  # recent, should remain


def test_prune_specific_function(temp_db: Path):
    """Test prune command for a specific function."""
    result = runner.invoke([
            "prune",
            str(temp_db),
            "--days",
            "30",
            "--func",
            "other_function",
            "--force",
            "--no-clean-blobs",
        ],
    )

    assert result.exit_code == 0
    assert "Deleted" in result.output


def test_prune_no_old_tasks(temp_db: Path):
    """Test prune command when there are no old tasks."""
    result = runner.invoke([
            "prune",
            str(temp_db),
            "--days",
            "365",  # Nothing older than 365 days
        ],
    )

    assert result.exit_code == 0
    assert "No tasks older than" in result.output


def test_prune_invalid_days(temp_db: Path):
    """Test prune command with invalid days value."""
    result = runner.invoke(["prune", str(temp_db), "--days", "0"])

    assert result.exit_code == 1
    assert "--days must be at least 1" in result.output


# =============================================================================
# Test: ui
# =============================================================================


def test_ui_db_not_found():
    """Test ui command with non-existent database."""
    result = runner.invoke(["ui", "/nonexistent/path.db"])

    assert result.exit_code == 1
    assert "Database not found" in result.output


@patch("beautyspot.cli.subprocess.run")
@patch("beautyspot.cli._is_port_in_use", return_value=False)
def test_ui_success(mock_port_check: MagicMock, mock_run: MagicMock, temp_db: Path):
    """Test ui command successful launch."""
    mock_run.return_value = None

    result = runner.invoke(["ui", str(temp_db)])

    assert result.exit_code == 0
    assert "Starting beautyspot Dashboard" in result.output
    mock_run.assert_called_once()


@patch("beautyspot.cli._is_port_in_use", side_effect=[True, False])
@patch("beautyspot.cli.subprocess.run")
def test_ui_port_in_use_auto_switch(
    mock_run: MagicMock, mock_port_check: MagicMock, temp_db: Path
):
    """Test ui command auto-switches port when default is in use."""
    result = runner.invoke(["ui", str(temp_db)])

    assert result.exit_code == 0
    assert "Port 8501 is in use" in result.output
    assert "8502" in result.output


@patch("beautyspot.cli._is_port_in_use", return_value=True)
def test_ui_port_in_use_no_auto(mock_port_check: MagicMock, temp_db: Path):
    """Test ui command fails when port is in use and auto-port is disabled."""
    result = runner.invoke(["ui", str(temp_db), "--no-auto-port"])

    assert result.exit_code == 1
    assert "already in use" in result.output


# =============================================================================
# Test: Helper Functions
# =============================================================================


def test_format_size():
    """Test _format_size helper function."""
    from beautyspot.cli import _format_size

    assert _format_size(500) == "500.0 B"
    assert _format_size(1024) == "1.0 KB"
    assert _format_size(1024 * 1024) == "1.0 MB"
    assert _format_size(1024 * 1024 * 1024) == "1.0 GB"


def test_format_timestamp():
    """Test _format_timestamp helper function."""
    from beautyspot.cli import _format_timestamp

    # Test with a known timestamp
    timestamp = datetime(2025, 1, 15, 10, 30).timestamp()
    result = _format_timestamp(timestamp)

    assert "2025-01-15" in result
    assert "10:30" in result

    # tests/integration/cli/test_cli.py


# ... (既存のテストコード)

# =============================================================================
# Test: gc (Garbage Collection for Zombie Projects)
# =============================================================================


@pytest.fixture
def workspace_with_zombies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Create a workspace with:
    1. Active project (DB + Blobs) -> Should be KEPT
    2. Zombie project (Blobs only, no DB) -> Should be DELETED
    """
    beautyspot = tmp_path / ".beautyspot"
    beautyspot.mkdir()
    blobs_root = beautyspot / "blobs"
    blobs_root.mkdir()

    # 1. Active Project
    active_db = beautyspot / "active.db"
    active_db.touch()
    active_blobs = blobs_root / "active"
    active_blobs.mkdir()
    (active_blobs / "data.bin").write_bytes(b"important data")

    # 2. Zombie Project
    zombie_blobs = blobs_root / "zombie"
    zombie_blobs.mkdir()
    (zombie_blobs / "ghost.bin").write_bytes(b"scary data")

    # Change working directory to tmp_path so CLI looks at .beautyspot
    monkeypatch.chdir(tmp_path)

    return beautyspot


def test_gc_dry_run(workspace_with_zombies: Path):
    """Test gc command with dry-run."""
    result = runner.invoke(["gc", "--dry-run"])

    assert result.exit_code == 0
    assert "Dry run" in result.output
    assert "zombie" in result.output

    # Verify nothing was deleted
    blobs_root = workspace_with_zombies / "blobs"
    assert (blobs_root / "zombie").exists()
    assert (blobs_root / "active").exists()


def test_gc_force(workspace_with_zombies: Path):
    """Test gc command execution."""
    result = runner.invoke(["gc", "--force"])

    assert result.exit_code == 0
    assert "Cleaned up 1 orphan projects" in result.output

    blobs_root = workspace_with_zombies / "blobs"

    # Zombie should be gone
    assert not (blobs_root / "zombie").exists()

    # Active should remain
    assert (blobs_root / "active").exists()
    assert (blobs_root / "active" / "data.bin").exists()


def test_gc_no_orphans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Test gc when everything is clean."""
    beautyspot = tmp_path / ".beautyspot"
    beautyspot.mkdir()
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(["gc"])

    assert result.exit_code == 0
    assert "No orphan storage directories found" in result.output


# =============================================================================
# Test: Prune vs Clean Interaction
# =============================================================================


def test_prune_without_clean(temp_db_with_blobs: tuple[Path, Path]):
    """
    Test pruning tasks BUT keeping the files (--no-clean-blobs).
    This clarifies the distinction: Prune deletes DB rows, Clean deletes files.
    """
    db_path, blob_dir = temp_db_with_blobs

    # Manually update the timestamp of the task to be old
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE tasks SET updated_at = datetime('now', '-100 days') WHERE cache_key = 'key1'"
    )
    conn.commit()
    conn.close()

    # Run Prune with --no-clean-blobs
    result = runner.invoke(["prune", str(db_path), "--days", "30", "--no-clean-blobs", "--force"]
    )

    assert result.exit_code == 0

    # 1. Task record should be gone
    conn = sqlite3.connect(db_path)
    count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    conn.close()
    assert count == 0

    # 2. Blob file should STILL exist (because we skipped clean)
    assert (blob_dir / "referenced.bin").exists()

    # 3. Now run Clean
    result_clean = runner.invoke(["clean", str(db_path), "--blob-dir", str(blob_dir), "--force"]
    )
    assert result_clean.exit_code == 0

    # 4. Blob file should NOW be gone
    assert not (blob_dir / "referenced.bin").exists()


# =============================================================================
# Robustness: foreign databases, pandas-free operation, dashboard binding
# =============================================================================


@pytest.fixture
def real_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """bs.Spot の既定レイアウトで実データを作り、孤立 blob を 1 つ含むワークスペース。"""
    import os
    import time

    import beautyspot as bs

    monkeypatch.chdir(tmp_path)
    spot = bs.Spot(name="demo", save_blob=True)

    @spot.mark
    def compute(x):
        return "x" * 10

    compute(1)
    compute(2)

    db_path = tmp_path / ".beautyspot" / "demo.db"
    blob_dir = tmp_path / ".beautyspot" / "blobs" / "demo"
    with sqlite3.connect(db_path) as conn:
        cache_key, location = conn.execute(
            "SELECT cache_key, result_value FROM tasks LIMIT 1"
        ).fetchone()
    spot.cache.db.delete(cache_key)  # DB 行だけ消して blob を孤立させる
    old = time.time() - 3600
    os.utime(blob_dir / location, (old, old))
    spot.shutdown()
    return tmp_path


@pytest.fixture
def without_pandas(monkeypatch: pytest.MonkeyPatch):
    """`pip install beautyspot` (extras なし) の環境を模擬する。"""
    import sys

    monkeypatch.setitem(sys.modules, "pandas", None)


def test_read_only_commands_refuse_foreign_sqlite_files(tmp_path: Path):
    """無関係な SQLite ファイルを指定しても、そのファイルを変更しないこと。"""
    foreign_dir = tmp_path / "foreign"
    foreign_dir.mkdir()
    foreign = foreign_dir / "app.db"
    with sqlite3.connect(foreign) as conn:
        conn.execute("CREATE TABLE users (id INTEGER)")
    before = foreign.read_bytes()

    for args in (["show", str(foreign), "abc"], ["list", str(foreign)], ["stats", str(foreign)]):
        result = runner.invoke(args)
        assert result.exit_code == 1
        assert "Not a beautyspot database" in result.output

    assert foreign.read_bytes() == before
    with sqlite3.connect(foreign) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"users"}
    assert not (foreign_dir / ".gitignore").exists()


def test_list_and_stats_work_without_pandas(real_workspace: Path, without_pandas):
    result = runner.invoke(["list", ".beautyspot/demo.db"])
    assert result.exit_code == 0, result.output
    assert "compute" in result.output

    result = runner.invoke(["stats", ".beautyspot/demo.db"])
    assert result.exit_code == 0, result.output
    assert "Total Tasks" in result.output


def test_gc_cleans_orphan_blobs_without_pandas(real_workspace: Path, without_pandas):
    """pandas が無い環境でも、gc が孤立 blob の掃除を黙ってスキップしないこと。"""
    blob_dir = real_workspace / ".beautyspot" / "blobs" / "demo"
    assert len(list(blob_dir.glob("*.bin"))) == 2

    result = runner.invoke(["gc", "--force"])

    assert result.exit_code == 0, result.output
    assert len(list(blob_dir.glob("*.bin"))) == 1


def test_list_filter_reports_no_match(temp_db: Path):
    result = runner.invoke(["list", str(temp_db), "--func", "no_such_function"])
    assert result.exit_code == 0
    assert "No tasks found for function" in result.output


@patch("beautyspot.cli.subprocess.run")
@patch("beautyspot.cli._is_port_in_use", return_value=False)
def test_ui_binds_to_localhost_by_default(
    mock_port_check: MagicMock, mock_run: MagicMock, temp_db: Path
):
    """認証のないダッシュボードを、既定でネットワークに公開しないこと。"""
    result = runner.invoke(["ui", str(temp_db)])
    assert result.exit_code == 0

    cmd = mock_run.call_args.args[0]
    assert cmd[cmd.index("--server.address") + 1] == "localhost"


@patch("beautyspot.cli.subprocess.run")
@patch("beautyspot.cli._is_port_in_use", return_value=False)
def test_ui_host_can_be_overridden(
    mock_port_check: MagicMock, mock_run: MagicMock, temp_db: Path
):
    result = runner.invoke(["ui", str(temp_db), "--host", "0.0.0.0"])
    assert result.exit_code == 0

    cmd = mock_run.call_args.args[0]
    assert cmd[cmd.index("--server.address") + 1] == "0.0.0.0"


# =============================================================================
# 標準ライブラリだけで動く CLI (ADR-061)
# =============================================================================


def test_errors_go_to_stderr_and_set_the_exit_code(temp_db: Path):
    result = runner.invoke(["show", str(temp_db), "nonexistent_key"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.startswith("Error: Cache key not found")


def test_results_go_to_stdout_only(temp_db: Path):
    result = runner.invoke(["list", str(temp_db)])

    assert result.exit_code == 0
    assert result.stderr == ""
    assert "my_function" in result.stdout


def test_output_is_plain_text_when_not_a_terminal(temp_db: Path):
    for args in (["list", str(temp_db)], ["stats", str(temp_db)], ["show", str(temp_db), "x"]):
        assert "\033[" not in runner.invoke(args).output


def test_table_columns_are_aligned(temp_db: Path):
    lines = runner.invoke(["list", str(temp_db)]).stdout.splitlines()
    header, rule, *rows = lines[1:]

    assert header.split()[:2] == ["Function", "Cache"]
    assert set(rule) == {"-", " "}
    version_column = header.index("Version")
    assert [row[version_column:].split()[0] for row in rows] == ["1.0.0", "1.0.0"]


def test_wide_characters_do_not_break_alignment(capsys):
    from beautyspot.cli import _print_table

    _print_table(["Function", "Count"], [("要約", "1"), ("ask", "22")], right=("Count",))
    header, _rule, wide, narrow = capsys.readouterr().out.splitlines()

    # 全角 2 文字は 4 桁ぶん。右寄せの列の終端が揃う。
    assert wide == "要約          1"
    assert narrow == "ask          22"
    assert len(header) == len(narrow)


def test_timestamps_are_shown_in_local_time_to_the_second(temp_db: Path):
    import re

    stdout = runner.invoke(["list", str(temp_db), "--limit", "1"]).stdout

    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\s|$)", stdout)
    assert "+00:00" not in stdout


def test_no_command_prints_help():
    result = runner.invoke([])

    assert result.exit_code == 0
    assert "usage: beautyspot" in result.stdout
    for command in ("list", "show", "stats", "clear", "clean", "gc", "prune", "ui", "skill"):
        assert command in result.stdout


def test_version_flag():
    result = runner.invoke(["--version"])

    assert result.exit_code == 0
    assert result.stdout.startswith("beautyspot ")


def test_unknown_option_is_a_usage_error(temp_db: Path):
    result = runner.invoke(["list", str(temp_db), "--no-such-option"])

    assert result.exit_code == 2
    assert "usage:" in result.stderr


def test_prune_requires_days(temp_db: Path):
    result = runner.invoke(["prune", str(temp_db)])

    assert result.exit_code == 2
    assert "--days" in result.stderr


def test_confirmation_without_input_aborts(temp_db: Path):
    """入力が無い (EOF) 場合は、削除せずに中止する。"""
    result = runner.invoke(["clear", str(temp_db)], input="")

    assert result.exit_code == 0
    assert "Aborted" in result.output
    conn = sqlite3.connect(temp_db)
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2
    conn.close()


def test_confirmation_accepts_yes(temp_db: Path):
    result = runner.invoke(["clear", str(temp_db), "--no-clean-blobs"], input="y\n")

    assert result.exit_code == 0
    assert "Deleted 2 tasks" in result.output


def test_ui_without_streamlit_explains_how_to_install(temp_db: Path):
    with patch("beautyspot.cli.importlib.util.find_spec", return_value=None):
        result = runner.invoke(["ui", str(temp_db)])

    assert result.exit_code == 1
    assert "beautyspot[dashboard]" in result.stderr


def test_cli_runs_without_third_party_cli_libraries(real_workspace: Path):
    """typer / rich が無い環境 (pip install beautyspot の直後) でも動く。"""
    import subprocess
    import sys

    code = (
        "import sys\n"
        "for name in ('typer', 'rich', 'click', 'pandas', 'numpy', 'pyarrow'):\n"
        "    sys.modules[name] = None\n"
        "from beautyspot.cli import main\n"
        "sys.exit(main(sys.argv[1:]))\n"
    )
    for args in (["list"], ["list", ".beautyspot/demo.db"], ["stats", ".beautyspot/demo.db"]):
        done = subprocess.run(
            [sys.executable, "-c", code, *args], capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
        assert "demo" in done.stdout or "compute" in done.stdout


def test_gc_removes_blobs_when_every_task_has_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """全件が期限切れの DB でも、gc が結果ファイルを残さないこと。

    期限切れのタスクを削除した後の件数で「空の DB」と判定すると、blob の掃除が
    スキップされ、ファイルがいつまでも残っていた。
    """
    import os
    import time

    import beautyspot as bs

    monkeypatch.chdir(tmp_path)
    spot = bs.Spot(name="expired", save_blob=True)

    @spot.mark(retention="1h")
    def compute(x):
        return "x" * 10

    compute(1)
    compute(2)
    spot.shutdown()

    db_path = tmp_path / ".beautyspot" / "expired.db"
    blob_dir = tmp_path / ".beautyspot" / "blobs" / "expired"
    blobs = list(blob_dir.glob("*.bin"))
    assert len(blobs) == 2
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE tasks SET expires_at = '2000-01-01 00:00:00'")
    old = time.time() - 3600
    for blob in blobs:
        os.utime(blob, (old, old))

    result = runner.invoke(["gc", "--force"])

    assert result.exit_code == 0, result.output
    assert "Removed 2 expired tasks" in result.output
    assert list(blob_dir.glob("*.bin")) == []
