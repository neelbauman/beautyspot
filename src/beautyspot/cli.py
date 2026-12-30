# src/beautyspot/cli.py
"""beautyspot のコマンドラインインターフェース。

標準ライブラリだけで実装している (ADR-061)。``pip install beautyspot`` の
直後から、追加の依存なしにすべてのコマンドが動くようにするためである。

* 結果は標準出力へ、エラーは標準エラー出力へ書く。
* 表はプレーンテキストで出力する (``grep`` / ``awk`` で扱える)。
* 色は、出力先が端末のときだけ付ける (``NO_COLOR`` で無効化できる)。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import subprocess
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from beautyspot._fs import WORKSPACE_ENV, default_workspace, describe_workspace
from beautyspot.exceptions import ValidationError
from beautyspot.maintenance import MaintenanceService

_PROG = "beautyspot"
_TAGLINE = "Persistent, pickle-free cache and rate limiter for LLM / API calls"


# =============================================================================
# Output helpers
# =============================================================================


class CliError(Exception):
    """利用者に伝えるべきエラー。``main`` がメッセージを表示して終了コードにする。"""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.message = message
        self.code = code


_STYLES = {
    "bold": "1",
    "dim": "2",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "cyan": "36",
}


def _supports_color(stream: Any) -> bool:
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        if not stream.isatty():
            return False
    except Exception:
        return False
    if os.name == "nt":
        # 古い Windows コンソールはエスケープシーケンスを解釈しない。
        return bool(os.environ.get("WT_SESSION") or os.environ.get("TERM"))
    return True


def _style(text: str, style: str, stream: Any = None) -> str:
    stream = sys.stdout if stream is None else stream
    if not _supports_color(stream):
        return text
    return f"\033[{_STYLES[style]}m{text}\033[0m"


def _out(text: str = "") -> None:
    print(text, file=sys.stdout)


def _ok(text: str) -> None:
    _out(_style(text, "green"))


def _note(text: str) -> None:
    _out(_style(text, "yellow"))


def _hint(text: str) -> None:
    _out(_style(text, "dim"))


def _confirm(message: str) -> bool:
    """``y`` / ``yes`` のときだけ True。入力が無い (EOF) 場合は False。"""
    sys.stdout.write(f"{message} [y/N]: ")
    sys.stdout.flush()
    answer = sys.stdin.readline()
    if not answer.endswith("\n"):
        _out()
    return answer.strip().lower() in ("y", "yes")


def _display_width(text: str) -> int:
    """端末上の表示幅 (全角文字は 2 桁として数える)。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int, right: bool = False) -> str:
    fill = " " * max(0, width - _display_width(text))
    return fill + text if right else text + fill


def _print_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    right: Sequence[str] = (),
    title: Optional[str] = None,
) -> None:
    """プレーンテキストの表を出力する。``right`` は右寄せにする列名。"""
    cells = [[str(c) for c in row] for row in rows]
    widths = [
        max([_display_width(h)] + [_display_width(r[i]) for r in cells])
        for i, h in enumerate(headers)
    ]
    align = [h in right for h in headers]

    def line(values: Sequence[str]) -> str:
        parts = [_pad(v, widths[i], align[i]) for i, v in enumerate(values)]
        return "  ".join(parts).rstrip()

    if title:
        _out(_style(title, "bold"))
    _out(line(list(headers)))
    _out(line(["-" * w for w in widths]))
    for row in cells:
        _out(line(row))


# =============================================================================
# Shared helpers
# =============================================================================


def get_service(db_path: str, blob_dir: Optional[str] = None) -> MaintenanceService:
    """
    Initialize MaintenanceService from CLI arguments.
    """
    path = Path(db_path)
    if not path.exists():
        raise CliError(f"Database not found: {db_path}")

    # 無関係な SQLite ファイルを開くと、スキーマ初期化で tasks テーブルの作成や
    # WAL 化が行われてしまう。読み取り専用で確認してから開く。
    from beautyspot.db import SQLiteTaskDB

    if not SQLiteTaskDB.is_task_db(path):
        raise CliError(f"Not a beautyspot database (no 'tasks' table): {db_path}")

    try:
        return MaintenanceService.from_path(path, blob_dir)
    except ValidationError as e:
        # 結果ファイルの置き場所を決められない (同じ場所を使う別の DB がある) など
        raise CliError(str(e)) from e


def _is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("localhost", port)) == 0


def _find_available_port(start_port: int, max_attempts: int = 10) -> int:
    for i in range(max_attempts):
        port = start_port + i
        if not _is_port_in_use(port):
            return port
    raise RuntimeError(
        f"No available port found in range {start_port}-{start_port + max_attempts - 1}"
    )


def _format_size(size_bytes: int | float) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} TB"


def _format_timestamp(timestamp: float) -> str:
    dt = datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%d %H:%M")


def _format_datetime(value: Any) -> str:
    """DB に記録された日時 (UTC) を、ローカル時刻の秒単位で表示する。"""
    if value is None:
        return "-"
    text = str(value)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _get_task_count(db_path: Path) -> int:
    """
    Get task count using SQLiteTaskDB.count_tasks (no writer thread started).
    """
    from beautyspot.db import SQLiteTaskDB

    return SQLiteTaskDB.count_tasks(db_path)


def _workspace_databases(workspace: Path) -> list[Path]:
    return sorted(
        list(workspace.glob("**/*.db")) + list(workspace.glob("**/*.sqlite"))
    )


def _shorten(text: str, limit: int) -> str:
    return text[:limit] + "..." if len(text) > limit else text


def _clean_orphan_blobs(service: MaintenanceService) -> None:
    """タスク削除後に、どのタスクからも参照されなくなった blob を削除する。"""
    _out()
    _hint("Running blob cleanup...")
    orphans = service.scan_garbage()
    if orphans:
        _, deleted_orphans = service.clean_garbage(orphans)
        _ok(f"✓ Deleted {deleted_orphans} orphaned blob files.")
    else:
        _ok("✓ No orphaned blob files found.")


# =============================================================================
# list
# =============================================================================


def _workspace() -> Path:
    """既定の保存先 (カレントディレクトリの .beautyspot、または BEAUTYSPOT_DIR)。"""
    try:
        return default_workspace()
    except ValidationError as e:
        raise CliError(str(e)) from e


def _list_databases() -> int:
    beautyspot_dir = _workspace()
    where = describe_workspace(beautyspot_dir)

    if not beautyspot_dir.exists():
        if os.environ.get(WORKSPACE_ENV, "").strip():
            _note(f"No directory found at {where}.")
        else:
            _note("No .beautyspot/ directory found in current path.")
        _hint(
            "Hint: Run your cached functions first, or specify a database path:\n"
            "  beautyspot list ./path/to/tasks.db"
        )
        return 0

    db_files = _workspace_databases(beautyspot_dir)
    if not db_files:
        _note(f"No SQLite databases found in {where}")
        _hint("Hint: Run your cached functions first to create a database.")
        return 0

    rows = []
    for db_path in db_files:
        stat = db_path.stat()
        task_count = _get_task_count(db_path)
        rows.append(
            (
                str(db_path),
                _format_size(stat.st_size),
                _format_timestamp(stat.st_mtime),
                str(task_count) if task_count >= 0 else "-",
            )
        )

    _print_table(
        ["Database", "Size", "Modified", "Tasks"],
        rows,
        right=("Size", "Tasks"),
        title="Available Databases",
    )
    _out()
    _hint("Hint: beautyspot list <database> to view tasks")
    return 0


def _list_tasks(service: MaintenanceService, limit: int, func: Optional[str]) -> int:
    records = service.list_tasks(limit=limit, func=func)

    if not records:
        if func:
            _note(f"No tasks found for function: {func}")
        else:
            _note("No tasks recorded yet.")
        return 0

    rows = []
    for row in records:
        expires_at: Any = row.get("expires_at")
        func_identifier = row.get("func_identifier")
        func_display = (
            func_identifier
            if isinstance(func_identifier, str) and func_identifier
            else str(row.get("func_name"))
        )
        rows.append(
            (
                func_display,
                str(row.get("cache_key"))[:8],
                _shorten(str(row.get("input_id")), 20),
                str(row.get("version") or "-"),
                str(row.get("result_type")),
                str(row.get("content_type") or "-"),
                _format_datetime(row.get("updated_at")),
                _format_datetime(expires_at),
            )
        )

    _print_table(
        [
            "Function",
            "Cache Key",
            "Input ID",
            "Version",
            "Type",
            "Content",
            "Updated",
            "Expires",
        ],
        rows,
        title=f"beautyspot Tasks ({len(records)} records)",
    )
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    if args.db is None:
        return _list_databases()
    with get_service(args.db) as service:
        return _list_tasks(service, args.limit, args.func)


# =============================================================================
# show
# =============================================================================


def _show_task(service: MaintenanceService, cache_key: str) -> int:
    # Prefix-based key resolution
    resolved = service.resolve_key_prefix(cache_key)

    if resolved is None:
        raise CliError(f"Cache key not found: {cache_key}")

    if isinstance(resolved, list):
        lines = [f"Ambiguous key prefix '{cache_key}'. Candidates:"]
        lines += [f"  - {cand}" for cand in resolved[:10]]
        if len(resolved) > 10:
            lines.append(f"  ... and {len(resolved) - 10} more")
        raise CliError("\n".join(lines))

    real_key = resolved

    result = service.get_task_detail(real_key, include_expired=True)
    if result is None:
        raise CliError(f"Failed to retrieve details for: {real_key}")

    expires_at = result.get("expires_at")

    _out(_style("Task Details", "bold"))
    _out(f"  Cache Key:     {real_key}")
    _out(f"  Result Type:   {result.get('result_type')}")
    _out(f"  Result Value:  {result.get('result_value') or '-'}")
    _out(f"  Has Blob Data: {'Yes' if result.get('result_data') else 'No'}")
    _out(f"  Expires At:    {expires_at if expires_at else '-'}")

    data = result.get("decoded_data")

    if data is not None:
        _out()
        try:
            if isinstance(data, (dict, list)):
                preview = json.dumps(data, indent=2, ensure_ascii=False, default=str)
                _out(_style("Data Preview (JSON)", "bold"))
            elif isinstance(data, str):
                preview = _shorten(data, 1000)
                _out(_style("Data Preview (String)", "bold"))
            else:
                preview = str(data)[:1000]
                _out(_style(f"Data Preview ({type(data).__name__})", "bold"))
            _out(preview)
        except Exception as e:
            _note(f"Error displaying data: {e}")

    elif result.get("result_data") is not None or (
        result.get("result_type") == "FILE" and result.get("result_value")
    ):
        _out()
        _note(
            "Could not decode blob data "
            "(Serialization format mismatch or missing file)."
        )
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    with get_service(args.db) as service:
        return _show_task(service, args.cache_key)


# =============================================================================
# stats
# =============================================================================


def _cmd_stats(args: argparse.Namespace) -> int:
    with get_service(args.db) as service:
        stats = service.get_stats(top_n=10)

    if not stats["total"]:
        _note("No tasks recorded yet.")
        return 0

    _out(_style("Overview", "bold"))
    _out(f"  Total Tasks:      {stats['total']:,}")
    _out(f"  Unique Functions: {stats['unique_functions']}")

    sections = (
        ("Result Types", "Type", stats["result_types"]),
        ("Content Types", "Type", stats["content_types"]),
        ("Top Functions", "Function", stats["top_functions"]),
    )
    for title, column, counts in sections:
        if not counts:
            continue
        _out()
        _print_table(
            [column, "Count"],
            [(str(name), str(count)) for name, count in counts.items()],
            right=("Count",),
            title=title,
        )
    return 0


# =============================================================================
# clear / clean / prune
# =============================================================================


def _cmd_clear(args: argparse.Namespace) -> int:
    if args.func:
        message = f"Clear all cached tasks for function {args.func}?"
    else:
        message = "Clear ALL cached tasks?"

    if not args.force and not _confirm(message):
        _note("Aborted.")
        return 0

    with get_service(args.db) as service:
        deleted = service.clear(args.func)
        _ok(f"✓ Deleted {deleted} tasks.")

        if args.clean_blobs:
            _clean_orphan_blobs(service)
    return 0


def _cmd_clean(args: argparse.Namespace) -> int:
    with get_service(args.db, args.blob_dir) as service:
        orphans = service.scan_garbage()

        if not orphans:
            _ok("✓ No orphaned files found.")
            return 0

        _out(_style(f"Orphaned Files ({len(orphans)} files)", "bold"))
        for orphan in orphans[:20]:
            _out(f"  {Path(orphan).name}")
        if len(orphans) > 20:
            _out(f"  ... and {len(orphans) - 20} more files")

        if args.dry_run:
            _out()
            _note(f"Dry run: Found {len(orphans)} orphaned files.")
            return 0

        if not args.force and not _confirm(f"Delete {len(orphans)} orphaned files?"):
            _note("Aborted.")
            return 0

        _, deleted_orphans = service.clean_garbage(orphans=orphans)
        _ok(f"✓ Deleted {deleted_orphans} orphaned blob files.")
    return 0


def _cmd_prune(args: argparse.Namespace) -> int:
    if args.days < 1:
        raise CliError("--days must be at least 1")

    with get_service(args.db) as service:
        tasks_to_delete = service.get_prunable_tasks(args.days, args.func)

        if not tasks_to_delete:
            target = f" for function '{args.func}'" if args.func else ""
            _ok(f"✓ No tasks older than {args.days} days{target}.")
            return 0

        rows = [
            (str(func_name), _shorten(str(cache_key), 20), _format_datetime(updated_at))
            for cache_key, func_name, updated_at in tasks_to_delete[:15]
        ]
        _print_table(
            ["Function", "Cache Key", "Updated"],
            rows,
            title=f"Tasks to Prune ({len(tasks_to_delete)} tasks)",
        )
        if len(tasks_to_delete) > 15:
            _hint(f"... and {len(tasks_to_delete) - 15} more tasks")

        if args.dry_run:
            _out()
            _note(f"Dry run: Would delete {len(tasks_to_delete)} tasks")
            return 0

        if not args.force and not _confirm(f"Delete {len(tasks_to_delete)} tasks?"):
            _note("Aborted.")
            return 0

        deleted = service.prune(args.days, args.func)
        _ok(f"✓ Deleted {deleted} tasks.")

        if args.clean_blobs:
            _clean_orphan_blobs(service)
    return 0


# =============================================================================
# gc
# =============================================================================


def _gc_expired_tasks(db_files: list[Path], dry_run: bool) -> None:
    _out(
        _style(f"Checking {len(db_files)} databases for expired tasks...", "bold")
    )
    if dry_run:
        _note("Dry run: Would scan and remove expired tasks.")
        return

    total_expired = 0
    for db_path in db_files:
        try:
            with get_service(str(db_path)) as service:
                count = service.delete_expired_tasks()
            if count > 0:
                _ok(f"  ✓ {db_path.stem}: Removed {count} expired tasks")
                total_expired += count
        except Exception as e:
            _out(_style(f"  x {db_path.stem}: Error ({e})", "red"))

    if total_expired == 0:
        _hint("  No expired tasks found.")


def _databases_with_tasks(db_files: list[Path]) -> set[Path]:
    """タスクを 1 件以上持つ DB の集合を返す (件数の取得は pandas に依存しない)。"""
    result: set[Path] = set()
    for db_path in db_files:
        try:
            if _get_task_count(db_path) > 0:
                result.add(db_path)
        except Exception:
            continue
    return result


def _gc_orphan_blobs(
    db_files: list[Path], dry_run: bool, had_tasks: set[Path]
) -> None:
    _out(_style("Cleaning orphan blobs per project...", "bold"))

    total_orphan_blobs = 0
    for db_path in db_files:
        try:
            # もともとタスクが無い DB はスキップする (空の DB に対して
            # scan_garbage を走らせると、全 blob が孤立と誤判定される)。
            # 判定には、期限切れのタスクを削除する**前**の件数を使う。削除後の
            # 件数で判定すると、全件が期限切れだった DB が「空の DB」に見え、
            # その blob がいつまでも残る。
            if db_path not in had_tasks:
                continue
            with get_service(str(db_path)) as service:

                if dry_run:
                    orphan_blobs = service.scan_garbage()
                    if orphan_blobs:
                        _note(
                            f"  {db_path.stem}: {len(orphan_blobs)} orphan blobs "
                            "(dry run)"
                        )
                        total_orphan_blobs += len(orphan_blobs)
                else:
                    _, deleted_blobs = service.clean_garbage()
                    if deleted_blobs > 0:
                        _ok(
                            f"  ✓ {db_path.stem}: Removed {deleted_blobs} orphan blobs"
                        )
                        total_orphan_blobs += deleted_blobs
        except Exception as e:
            _out(_style(f"  x {db_path.stem}: Error ({e})", "red"))

    if total_orphan_blobs == 0:
        _hint("  No orphan blobs found.")


def _cmd_gc(args: argparse.Namespace) -> int:
    workspace = _workspace()
    if not workspace.exists():
        if os.environ.get(WORKSPACE_ENV, "").strip():
            _note(f"No directory found at {describe_workspace(workspace)}.")
        else:
            _note("No .beautyspot directory found.")
        return 0

    # --- 1. 期限切れタスクと、プロジェクトごとの孤立 blob ---
    if args.expired:
        db_files = _workspace_databases(workspace)
        if db_files:
            had_tasks = _databases_with_tasks(db_files)
            _gc_expired_tasks(db_files, args.dry_run)
            _out()
            _gc_orphan_blobs(db_files, args.dry_run, had_tasks)

    _out()

    # --- 2. 対応する DB が無い保存ディレクトリ ---
    orphans = MaintenanceService.scan_orphan_projects(workspace)

    if not orphans:
        _ok("✓ No orphan storage directories found.")
        return 0

    _out(_style(f"Found {len(orphans)} orphan storage directories", "bold"))
    for path in orphans:
        _out(f"  - {path}")
    _out()

    if args.dry_run:
        _note("Dry run: No changes made to zombie projects.")
        return 0

    if not args.force and not _confirm(f"Delete these {len(orphans)} directories?"):
        _note("Aborted.")
        return 0

    deleted_count = 0
    for path in orphans:
        try:
            MaintenanceService.delete_project_storage(path)
            deleted_count += 1
        except Exception as e:
            _out(_style(f"  x {path}: Error ({e})", "red"))

    _ok(f"✓ Cleaned up {deleted_count} orphan projects.")
    return 0


# =============================================================================
# ui / version
# =============================================================================


def _cmd_ui(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        raise CliError(f"Database not found: {args.db}")

    if importlib.util.find_spec("streamlit") is None:
        raise CliError(
            "The dashboard needs extra packages.\n"
            '  pip install "beautyspot[dashboard]"'
        )

    actual_port = args.port
    if _is_port_in_use(args.port):
        if not args.auto_port:
            raise CliError(f"Port {args.port} is already in use.")
        try:
            actual_port = _find_available_port(args.port + 1)
        except RuntimeError as e:
            raise CliError(str(e)) from e
        _note(f"Port {args.port} is in use. Using port {actual_port} instead.")

    _out(_style("Starting beautyspot Dashboard", "bold"))
    _out(f"  Database: {args.db}")
    _out(f"  URL:      http://{args.host}:{actual_port}")
    _hint("Press Ctrl+C to stop")

    dashboard_path = Path(__file__).parent / "dashboard.py"

    try:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "streamlit",
                "run",
                str(dashboard_path),
                "--server.port",
                str(actual_port),
                # Streamlit の既定は全インターフェースでの待ち受け。認証のない
                # ダッシュボードをネットワークに公開しないよう、明示的に束縛する。
                "--server.address",
                args.host,
                "--server.headless",
                "true",
                "--",
                "--db",
                str(db_path.absolute()),
            ],
            check=True,
        )
    except KeyboardInterrupt:
        _out()
        _note("Dashboard stopped.")
    except subprocess.CalledProcessError as e:
        raise CliError(f"Failed to start dashboard: {e}") from e
    return 0


def _version() -> str:
    try:
        from beautyspot import __version__
    except ImportError:
        return "unknown"
    return str(__version__)


def _cmd_version(args: argparse.Namespace) -> int:
    _out(f"{_PROG} {_version()}")
    return 0


# =============================================================================
# Coding-agent skill
# =============================================================================

_SKILL_NAME = "beautyspot"


def _skill_source() -> Path:
    """パッケージに同梱されているスキルのディレクトリ。"""
    return Path(__file__).resolve().parent / "skills" / _SKILL_NAME


def _skill_files(source: Path) -> list[Path]:
    return sorted(p for p in source.rglob("*") if p.is_file())


def _strip_frontmatter(text: str) -> str:
    """先頭の YAML フロントマター (``---`` で囲まれた部分) を取り除く。"""
    if not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    if end == -1:
        return text
    return text[end + 4 :].lstrip("\n")


def _require_skill_source() -> Path:
    source = _skill_source()
    if not (source / "SKILL.md").is_file():
        raise CliError(f"Bundled skill not found at {source}")
    return source


def _cmd_skill_install(args: argparse.Namespace) -> int:
    if args.user and args.target is not None:
        raise CliError("Use either --user or --target, not both.", code=2)

    source = _require_skill_source()

    if args.user:
        skills_dir = Path.home() / ".claude" / "skills"
    elif args.target is not None:
        skills_dir = Path(args.target).expanduser()
    else:
        skills_dir = Path(".claude") / "skills"
    dest = skills_dir / _SKILL_NAME

    files = _skill_files(source)
    changed: list[Path] = []
    for src_file in files:
        dst_file = dest / src_file.relative_to(source)
        if dst_file.exists() and dst_file.read_bytes() != src_file.read_bytes():
            changed.append(dst_file)

    if changed and not args.force:
        lines = [f"The skill at {dest} differs from the bundled version:"]
        lines += [f"  - {path}" for path in changed]
        lines.append("Re-run with --force to overwrite these files.")
        raise CliError("\n".join(lines))

    written = 0
    for src_file in files:
        dst_file = dest / src_file.relative_to(source)
        if dst_file.exists() and dst_file.read_bytes() == src_file.read_bytes():
            continue
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        dst_file.write_bytes(src_file.read_bytes())
        written += 1

    if written:
        _ok(f"✓ Installed the beautyspot skill to {dest}")
    else:
        _ok(f"✓ The skill at {dest} is already up to date.")
    return 0


def _cmd_skill_show(args: argparse.Namespace) -> int:
    source = _require_skill_source()

    parts = [
        _strip_frontmatter((source / "SKILL.md").read_text(encoding="utf-8")).rstrip()
    ]
    if not args.brief:
        for extra in _skill_files(source):
            if extra.name == "SKILL.md" or extra.suffix != ".md":
                continue
            parts.append(extra.read_text(encoding="utf-8").rstrip())
    # Markdown をそのまま出力する (`beautyspot skill show >> AGENTS.md` 用)。
    _out("\n\n".join(parts))
    return 0


def _cmd_skill_path(args: argparse.Namespace) -> int:
    _out(str(_skill_source()))
    return 0


# =============================================================================
# Argument parser
# =============================================================================


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_PROG,
        description=f"{_PROG} - {_TAGLINE}",
    )
    parser.add_argument(
        "--version", action="version", version=f"{_PROG} {_version()}"
    )
    parser.set_defaults(handler=None, parser=parser)
    commands = parser.add_subparsers(title="commands", metavar="<command>")

    def add(
        name: str, handler: Callable[[argparse.Namespace], int], summary: str, **kwargs: Any
    ) -> argparse.ArgumentParser:
        sub = commands.add_parser(
            name,
            help=summary,
            description=kwargs.pop("description", summary),
            formatter_class=argparse.RawDescriptionHelpFormatter,
            **kwargs,
        )
        sub.set_defaults(handler=handler, parser=sub)
        return sub

    def db_argument(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("db", metavar="DB", help="Path to SQLite database file")

    def force_option(sub: argparse.ArgumentParser, text: str) -> None:
        sub.add_argument("--force", "-y", action="store_true", help=text)

    def dry_run_option(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--dry-run",
            "-n",
            action="store_true",
            help="Show what would be deleted without actually deleting",
        )

    # --- list ---
    sub = add("list", _cmd_list, "List cached tasks or available databases")
    sub.add_argument(
        "db",
        metavar="DB",
        nargs="?",
        help=(
            "Path to SQLite database file (omit to list databases in .beautyspot/, "
            "or in $BEAUTYSPOT_DIR when it is set)"
        ),
    )
    sub.add_argument(
        "--limit", "-n", type=int, default=20, help="Number of records to show"
    )
    sub.add_argument("--func", "-f", help="Filter by function name")

    # --- show ---
    sub = add("show", _cmd_show, "Show details of a specific cached task")
    db_argument(sub)
    sub.add_argument(
        "cache_key", metavar="CACHE_KEY", help="Cache key (full or prefix) to inspect"
    )

    # --- stats ---
    sub = add("stats", _cmd_stats, "Show cache statistics")
    db_argument(sub)

    # --- clear ---
    sub = add("clear", _cmd_clear, "Clear cached tasks")
    db_argument(sub)
    sub.add_argument("--func", "-f", help="Clear only specific function")
    force_option(sub, "Skip confirmation")
    sub.add_argument(
        "--clean-blobs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Also remove orphaned blob files after clearing",
    )

    # --- clean ---
    sub = add(
        "clean",
        _cmd_clean,
        "Clean orphaned blob files",
        description=(
            "Removes files in the storage directory that are NOT referenced by any\n"
            "task in the database. Use this to clean up leftover files after manual\n"
            "DB operations or errors."
        ),
    )
    db_argument(sub)
    sub.add_argument(
        "--blob-dir",
        "-b",
        help="Path to blob directory (auto-detected if not specified)",
    )
    dry_run_option(sub)
    force_option(sub, "Skip confirmation")

    # --- gc ---
    sub = add(
        "gc",
        _cmd_gc,
        "Clean up expired tasks and orphan storage in .beautyspot/",
        description=(
            "Performs two types of cleanup in ./.beautyspot (or in $BEAUTYSPOT_DIR\n"
            "when it is set):\n"
            "  1. Expired tasks: removes tasks whose expiry has passed, and blob\n"
            "     files that no task refers to any more.\n"
            "  2. Orphan storage: removes blob directories that have no\n"
            "     corresponding .db file."
        ),
    )
    dry_run_option(sub)
    force_option(sub, "Skip confirmation")
    sub.add_argument(
        "--expired",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Remove expired tasks from databases",
    )

    # --- prune ---
    sub = add(
        "prune",
        _cmd_prune,
        "Delete cached tasks older than N days",
        description=(
            "Deletes task records older than the specified number of days.\n"
            "By default, blob files that are no longer referenced are removed too."
        ),
    )
    db_argument(sub)
    sub.add_argument(
        "--days", "-d", type=int, required=True, help="Delete tasks older than N days"
    )
    sub.add_argument("--func", "-f", help="Prune only specific function")
    dry_run_option(sub)
    force_option(sub, "Skip confirmation")
    sub.add_argument(
        "--clean-blobs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Also remove orphaned blob files after pruning",
    )

    # --- ui ---
    sub = add(
        "ui",
        _cmd_ui,
        'Launch the interactive dashboard (needs "beautyspot[dashboard]")',
    )
    db_argument(sub)
    sub.add_argument("--port", "-p", type=int, default=8501, help="Server port")
    sub.add_argument(
        "--host",
        default="localhost",
        help="Address to bind. The dashboard has no authentication and can view "
        "and delete cached data; expose it beyond localhost only on trusted networks.",
    )
    sub.add_argument(
        "--auto-port",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Use the next free port when the requested one is in use",
    )

    # --- skill ---
    skill = add("skill", _print_help, "Coding-agent skill bundled with beautyspot")
    skill_commands = skill.add_subparsers(title="commands", metavar="<command>")

    def add_skill(
        name: str,
        handler: Callable[[argparse.Namespace], int],
        summary: str,
        description: Optional[str] = None,
    ) -> argparse.ArgumentParser:
        sub = skill_commands.add_parser(
            name,
            help=summary,
            description=description or summary,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        sub.set_defaults(handler=handler, parser=sub)
        return sub

    sub = add_skill(
        "install",
        _cmd_skill_install,
        "Install the skill so that coding agents know how to use beautyspot",
        description=(
            "Copies the bundled skill to <skills dir>/beautyspot/. By default the\n"
            "skills directory is ./.claude/skills (shared with the team when\n"
            "committed). Existing files are never overwritten without --force."
        ),
    )
    sub.add_argument(
        "--user",
        action="store_true",
        help="Install for the current user (~/.claude/skills) instead of this project",
    )
    sub.add_argument(
        "--target",
        "-t",
        help="Skills directory to install into (default: ./.claude/skills)",
    )
    force_option(sub, "Overwrite files that differ from the bundled skill")

    sub = add_skill(
        "show",
        _cmd_skill_show,
        "Print the skill as a single Markdown document",
        description=(
            "For agents that read plain instruction files (e.g. AGENTS.md):\n"
            "  beautyspot skill show >> AGENTS.md"
        ),
    )
    sub.add_argument(
        "--brief",
        action="store_true",
        help="Print only the main instructions, without the reference",
    )

    add_skill("path", _cmd_skill_path, "Print the directory of the bundled skill")

    # --- version ---
    add("version", _cmd_version, "Show version information")

    return parser


def _print_help(args: argparse.Namespace) -> int:
    args.parser.print_help()
    return 0


def _harden_streams() -> None:
    """端末の文字コードで表せない文字があっても、出力で落ちないようにする。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except Exception:
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point for the CLI. Returns the process exit code."""
    _harden_streams()
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:  # --help / --version / 引数の誤り
        code = e.code
        return code if isinstance(code, int) else (0 if code is None else 2)

    handler = args.handler or _print_help
    try:
        return handler(args)
    except CliError as e:
        print(
            f"{_style('Error:', 'red', sys.stderr)} {e.message}", file=sys.stderr
        )
        return e.code
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        # `beautyspot list ... | head` のように、読み手が先に閉じた場合。
        # 終了時の flush で再び例外にならないよう、出力先を捨てる。
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
