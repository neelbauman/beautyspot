"""環境変数 BEAUTYSPOT_DIR による、既定の保存先の上書き。"""

import os
import stat
import warnings

import pytest

import beautyspot as bs
from cli_runner import CliRunner

runner = CliRunner()

_calls: dict[str, int] = {}


def _counted(spot, name):
    _calls[name] = 0

    @spot.mark
    def work(x: int) -> int:
        _calls[name] += 1
        return x * 2

    return work


def test_spot_stores_under_beautyspot_dir(tmp_path, monkeypatch):
    home = tmp_path / "cache-home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("BEAUTYSPOT_DIR", str(home))

    spot = bs.Spot("app", blob_threshold=10)
    work = _counted(spot, "under_dir")

    @spot.mark
    def big() -> str:
        return "x" * 1000  # blob に保存される大きさ

    assert work(3) == 6
    assert big() == "x" * 1000
    spot.shutdown()

    assert (home / "app.db").is_file()
    assert any((home / "blobs" / "app").iterdir())
    assert not (cwd / ".beautyspot").exists()  # カレントディレクトリには何も作らない


def test_same_cache_is_used_from_any_directory(tmp_path, monkeypatch):
    """どのディレクトリから実行しても、同じキャッシュに当たること。"""
    home = tmp_path / "cache-home"
    monkeypatch.setenv("BEAUTYSPOT_DIR", str(home))

    for directory in ("a", "b"):
        (tmp_path / directory).mkdir()
        monkeypatch.chdir(tmp_path / directory)
        spot = bs.Spot("app")
        if directory == "a":
            work = _counted(spot, "any_dir")
        else:
            work = spot.mark(work.__wrapped__)
        assert work(21) == 42
        spot.shutdown()

    assert _calls["any_dir"] == 1


def test_without_the_variable_the_current_directory_is_used(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for value in (None, "", "   "):
        if value is None:
            monkeypatch.delenv("BEAUTYSPOT_DIR", raising=False)
        else:
            monkeypatch.setenv("BEAUTYSPOT_DIR", value)
        spot = bs.Spot(f"app{len(str(value))}")
        spot.shutdown()

    assert sorted(p.name for p in (tmp_path / ".beautyspot").glob("*.db")) == [
        "app0.db",
        "app3.db",
        "app4.db",
    ]


def test_explicit_db_wins_over_the_variable(tmp_path, monkeypatch):
    home = tmp_path / "cache-home"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BEAUTYSPOT_DIR", str(home))

    spot = bs.Spot("app", db=bs.SQLiteTaskDB(tmp_path / "elsewhere" / "mine.db"))
    spot.shutdown()

    assert (tmp_path / "elsewhere" / "mine.db").is_file()
    assert not home.exists()


def test_tilde_is_expanded(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BEAUTYSPOT_DIR", "~/caches/bs")

    spot = bs.Spot("app")
    spot.shutdown()

    assert (tmp_path / "home" / "caches" / "bs" / "app.db").is_file()
    assert not (tmp_path / "~").exists()


def test_sqlite_task_db_without_a_path_follows_the_variable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BEAUTYSPOT_DIR", str(tmp_path / "cache-home"))

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        db = bs.SQLiteTaskDB()
    db.shutdown()

    assert db.db_path == (tmp_path / "cache-home" / "default.db").resolve()


@pytest.mark.skipif(os.name != "posix", reason="POSIX の権限")
def test_new_directory_is_private_and_ignored_by_git(tmp_path, monkeypatch):
    home = tmp_path / "cache-home"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BEAUTYSPOT_DIR", str(home))

    bs.Spot("app").shutdown()

    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert stat.S_IMODE((home / "app.db").stat().st_mode) == 0o600
    assert (home / ".gitignore").read_text().strip() == "*"


def test_existing_directory_gets_no_gitignore(tmp_path, monkeypatch):
    """利用者がすでに持っているディレクトリを指した場合、.gitignore を置かないこと。"""
    home = tmp_path / "shared-data"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BEAUTYSPOT_DIR", str(home))

    bs.Spot("app").shutdown()

    assert (home / "app.db").is_file()
    assert not (home / ".gitignore").exists()


def test_variable_pointing_at_a_file_is_reported(tmp_path, monkeypatch):
    not_a_dir = tmp_path / "oops.txt"
    not_a_dir.write_text("not a directory")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BEAUTYSPOT_DIR", str(not_a_dir))

    with pytest.raises(bs.ValidationError, match="BEAUTYSPOT_DIR must name a directory"):
        bs.Spot("app")
    assert not_a_dir.read_text() == "not a directory"

    result = runner.invoke(["list"])
    assert result.exit_code != 0
    assert "BEAUTYSPOT_DIR must name a directory" in result.output
    assert "Traceback" not in result.output


# --- CLI ---------------------------------------------------------------------


def test_cli_list_and_gc_follow_the_variable(tmp_path, monkeypatch):
    home = tmp_path / "cache-home"
    monkeypatch.setenv("BEAUTYSPOT_DIR", str(home))
    monkeypatch.chdir(tmp_path)

    spot = bs.Spot("app")
    work = _counted(spot, "cli")
    work(1)
    spot.shutdown()

    # 取り残された結果ファイルのディレクトリ (対応する DB が無い)
    orphan = home / "blobs" / "gone"
    orphan.mkdir(parents=True)
    (orphan / "x.bin").write_bytes(b"x")

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # CLI を別のディレクトリから実行する

    listed = runner.invoke(["list"])
    assert listed.exit_code == 0
    assert "app.db" in listed.output

    cleaned = runner.invoke(["gc", "--force"])
    assert cleaned.exit_code == 0
    assert not orphan.exists()
    assert (home / "app.db").is_file()
    assert not (elsewhere / ".beautyspot").exists()


def test_cli_names_the_variable_when_nothing_is_there(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BEAUTYSPOT_DIR", str(tmp_path / "missing"))

    for command in (["list"], ["gc", "--force"]):
        result = runner.invoke(command)
        assert result.exit_code == 0
        assert "BEAUTYSPOT_DIR" in result.output
        assert str(tmp_path / "missing") in result.output
