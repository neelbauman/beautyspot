# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

`beautyspot` is a Python OSS library: a persistent, pickle-free cache plus rate limiter for expensive function calls, focused on LLM / external API calls. Priorities, in order: correctness (never a wrong cache hit) > safety > visibility > ease of use > speed. Published on PyPI as `beautyspot`.

- **Python**: >=3.12 | **Package manager**: `uv` | **Build**: `hatchling` + `hatch-vcs`
- **Public entry point**: `bs.Spot(...)` — a thin subclass of `core.Spot` whose `__init__` wires all components via DI (ADR-068)

## Development Commands

```bash
# Always use uv, never bare python3
make install        # uv sync --all-groups
make test           # pytest + pyright typing tests
make test-unit      # pytest only
make test-typing    # pyright tests/typing
make lint           # ruff check .
make lint-fix       # ruff check . --fix
make format         # ruff format .
make audit          # radon cyclomatic complexity + maintainability
make build          # clean → test → uv build
make docs-serve     # MkDocs local preview
```

Single test: `uv run pytest tests/unit/test_foo.py::test_bar -x -q`

## Architecture

```
bs.Spot() [__init__.py]      ← Thin subclass of core.Spot (DI wiring, the ONLY public entry point)
    │
    ▼
core.Spot [core.py]          ← Main caching engine
    ├── cache           CacheManager        (CRUD + Thundering Herd protection)
    ├── db              TaskDBBase          (metadata + cache lookup; default: SQLiteTaskDB)
    ├── serializer      SerializerProtocol  (default: MsgpackSerializer)
    ├── restore         Restorer            (return-annotation driven type restoration)
    ├── storage_backend BlobStorageBase     (default: LocalStorage; also S3Storage)
    ├── storage_policy  StoragePolicyProtocol
    ├── limiter         LimiterProtocol     (default: Gcra)
    ├── lifecycle_policy LifecyclePolicy
    └── executor        ThreadPoolExecutor  (background IO)
```

### Key Design Principles

- **DI Everywhere**: All components are protocols/interfaces. `bs.Spot.__init__` (in `__init__.py`) is the **only** place that wires defaults; `bs.Spot` adds no behaviour beyond that wiring (methods belong on `core.Spot`, which must not import concrete implementations — ADR-026/068). Never instantiate `core.Spot` directly. `bs.SpotType` is the older name for the type (`core.Spot`); document `bs.Spot` for annotations and `isinstance`.
- **Non-blocking Persistence**: `save_sync=True` (default) saves on calling thread. `save_sync=False` submits to `ThreadPoolExecutor`, flushed on `with spot:` exit. Background failures log at ERROR, never raise.
- **Cache Key Stability**: Function `module.qualname` + `version=` string define cache identity (function bodies are NOT hashed; lambdas get a bytecode digest; a module run as a script is named by its import name / file stem instead of `__main__`, ADR-063). `kwargs` order is irrelevant (sorted before hashing). Use `keygen=KeyGen.ignore("verbose")` to exclude args.
- **Fail-closed Keys**: Never fall back to `str()`/`repr()` for cache keys (this includes the return value of a user `keygen` function: non-strings are canonicalized, ADR-063). Values that cannot be identified raise `KeyGenerationError`; the call bypasses the cache with `CacheBypassWarning` (or raises when `strict_keys=True`). A wrong cache hit is the worst possible failure — see `docs/design_decisions.md` (ADR-055/056).
- **Bound Values are Arguments**: `core._unbind` splits bound methods, `functools.partial` and callable instances into the underlying function plus pre-bound values, which are keyed like ordinary arguments (`cached_run(obj.method)` ≡ decorating the method; `partial(f, 1)(2)` ≡ `f(1, 2)`). Never drop `self` from the key by default. A class declares its identity with `__beautyspot_key__()`; without it all attributes are walked (ADR-066).
- **Signature-bound Keys**: The default key binds arguments to the function signature and applies defaults (`f(3)` ≡ `f(x=3)`). Bind failures raise `ArgumentBindingError` internally and the function is called directly so Python's own `TypeError` surfaces (ADR-059).
- **Data-only Results, Annotation-driven Restore**: Results are stored as plain MessagePack data (pydantic v2 / dataclass / Enum / set are encoded without registration; **no class path is ever stored**). `restore.Restorer` rebuilds the type named by the function's return annotation; ambiguous unions are not restored. A restore failure on a hit is treated as a cache miss.
- **First Call ≡ Cache Hit**: The value returned on a miss is `restorer(loads(dumps(result)))`, so callers see the same value with or without a cache entry. Callers that waited on a concurrent identical call (Thundering Herd) rebuild their own copy from the saved bytes (`_HerdShared`); never hand the executor's object to waiters when the bytes are available. Keep this invariant when touching `_execute_sync` / `_execute_async` / the stream engines.
- **Waiters Have No Default Limit**: A call waiting on a concurrent identical call waits until the running call finishes (`herd_timeout=None`, a warning every `HERD_WARN_INTERVAL`); only an explicit `herd_timeout` makes the waiter raise `TimeoutError`. Do not reintroduce a default limit: it fails the waiter while the executor is still healthy.
- **Stacked Limits Reserve Together**: `@spot.consume(limiter=...)` decorators stacked directly on each other are merged into one wrapper (`_ConsumeChain`) and reserved at the same instant (`limiter.reserve_together`): the start time is the latest any limiter allows and every limiter advances from it. Never make stacked limiters wait one after the other — calls queued behind an expensive one are then released together and the outer limit is broken.
- **Streaming**: Generator / async-generator functions are marked as streams (`_execute_stream_sync` / `_execute_stream_async`): pass items through, save only on normal completion, replay on hit, never save partial streams, no Thundering-Herd de-duplication (ADR-060).
- **One Rule for Blob Location**: The default blob directory is derived from the database path only (`storage.default_blob_dir`: `<db dir>/blobs/<db name>/`), never from the Spot name. The factory, `MaintenanceService.from_path` and `gc` (`blob_dir_has_owner`) must all go through it; do not add a second place that guesses the location (ADR-067).
- **One Rule for the Default Directory**: The default workspace is `./.beautyspot`, resolved from the working directory when the `Spot` is created, or the directory named by the `BEAUTYSPOT_DIR` environment variable. The factory, `SQLiteTaskDB()` and the CLI all get it from `_fs.default_workspace()`; never write `Path(".beautyspot")` elsewhere. Explicit `db=` / `storage_backend=` always win.
- **Private by Default**: Directories and files that beautyspot creates are owner-only (0700 / 0600, `_fs.py`); existing directories and files are never chmod-ed and never get a `.gitignore`. Create cache directories through `_fs.ensure_cache_dir`, not a bare `mkdir`.
- **Ease over Customization**: Defaults must work with zero configuration (indefinite retention, size-based blob routing). DI stays available but is documented as advanced; do not add required configuration.
- **Minimal Dependencies**: The only required dependency is `msgpack` (ADR-061). Everything else is an extra (`data`, `s3`, `dashboard`) and must be imported lazily. numpy / pandas / pyarrow are referenced only when such a value is stored or restored (`_data.py`, ADR-062; ext codes 120-127 are reserved).
- **Context Manager**: `with spot:` waits for pending background saves but does NOT shut down the executor — the instance is reusable.

## Testing

### Layer Selection

| Scenario | Directory |
|---|---|
| Pure logic, no I/O | `tests/unit/` |
| Spot options, DB/storage operations | `tests/integration/` |
| User workflows, security, edge cases | `tests/scenarios/` |
| Deprecated param backward compat | `tests/migration/` |
| Type inference correctness (pyright) | `tests/typing/` |

### Key Fixture

`inspect_db(db_path)` in `tests/conftest.py` — queries SQLite directly, returns `list[dict]` of all rows. Use it to assert DB state after cache operations.

### Integration Test Pattern

```python
import beautyspot as bs

def test_cache(tmp_path):
    spot = bs.Spot(
        name="test",
        db=bs.SQLiteTaskDB(tmp_path / "t.db"),
        storage_backend=bs.LocalStorage(tmp_path / "blobs"),
    )
    @spot.mark()
    def fn(x): return x * 2

    assert fn(3) == 6   # cache miss → execute
    assert fn(3) == 6   # cache hit
```

## Common Tasks

### Adding a new `@mark` option

1. Add parameter to `Spot.mark()` in `core.py`
2. Thread through `_execute_sync` and `_execute_async`
3. Update `_resolve_settings` if it needs a Spot-level default
4. Update `Spot.cached_run()` if applicable
5. Update factory in `__init__.py` if it needs a constructor-level default
6. Tests: `tests/unit/` for logic, `tests/integration/core/` for end-to-end

### Adding a new storage backend

1. Subclass `BlobStorageBase` in `storage.py` (implement `save`, `load`, `delete`, `list_keys`)
2. Update `create_storage()` factory for auto-detection by URI scheme
3. Guard optional imports (see `S3Storage` / `boto3` pattern)
4. Tests: `tests/integration/storage/`

### Adding a new CLI command

The CLI is standard library only (`argparse`, ADR-061). Do not add third-party imports to `cli.py`.

1. Write `_cmd_<name>(args) -> int` in `cli.py` (return the exit code; raise `CliError` for user-facing errors)
2. Register it in `_build_parser()` with `add("name", _cmd_<name>, "summary")`
3. Use `get_service(db_path)` to get a `MaintenanceService`
4. Print results with `_out` / `_print_table` (stdout); errors go to stderr via `CliError`
5. Tests: `tests/integration/cli/` (use `CliRunner` from `tests/cli_runner.py`)

### Updating the bundled agent skill

The user-facing skill lives in `src/beautyspot/skills/beautyspot/` (shipped in the wheel, installed by `beautyspot skill install`, exposed as a Claude Code plugin via `.claude-plugin/`). It is separate from the development skills under `.claude/skills/`.

1. Any change to public behaviour, options or deprecations must be reflected in `SKILL.md` / `reference.md`
2. Runnable examples use ```` ```python ```` fences (executed by `tests/scenarios/test_agent_skill.py`); illustrative fragments use ```` ```py ````
3. Keep `SKILL.md` under 500 lines; put detail in `reference.md`
4. `claude plugin validate .` checks the manifests

### Documentation

README python blocks are executed by `tests/scenarios/test_readme_examples.py`. User docs are in `docs/` (MkDocs); when behaviour changes, update README, the relevant guide, `docs/design_decisions.md` and `CHANGELOG.md` together.

## Deprecations

| Old | New | Status |
|---|---|---|
| `input_key_fn` | `keygen` | DeprecationWarning at decoration time |
| `@task` | `@mark` | Removed (no alias exists) |
| `Project` | `Spot` | Removed (no alias exists) |
| `run()` | `@mark` / `cached_run()` | Removed in v2.0 |
| `eviction_rate` | `gc_probability` | DeprecationWarning via `_resolve_renamed` |
| `tpm` | `tokens_per_minute` | DeprecationWarning via `_resolve_renamed` |
| `drain_timeout` | `flush_timeout` | DeprecationWarning via `_resolve_renamed` |
| `drain_poll_interval` | `flush_poll_interval` | DeprecationWarning via `_resolve_renamed` |
| `on_background_error` | `on_save_error` | DeprecationWarning via `_resolve_renamed` |
| `default_wait` (factory) | `save_sync` | DeprecationWarning via `_resolve_renamed` |
| `mark(wait=)` / `shutdown(wait=)` | `save_sync` | DeprecationWarning |
| `blob_warning_threshold` (factory) | `blob_threshold` | DeprecationWarning via `_resolve_renamed` |

## Specification-Driven Development

This project uses Doorstop for traceability (REQ → SPEC → IMPL → TST). Documents are in `specification/`. See `.claude/DEV_LIFECYCLE.md` for the full 7-phase workflow.

## Communication

Respond in Japanese. When proposing architectural changes, present alternatives with tradeoffs and suggest creating an ADR in `docs/adr/`.

## Additional Context

- `docs/design_decisions.md` — User-facing summary of key design decisions and their tradeoffs (keep in sync with ADRs in `specification/adrs/`)
- `.claude/REVIEW.md` — Known design concerns (DC-1 through DC-10)
- `AGENTS.md` — Agent behavior guidelines and coding rules
