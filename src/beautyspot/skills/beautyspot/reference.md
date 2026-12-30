# beautyspot reference

Details behind [SKILL.md](SKILL.md). Read the section you need.

## Contents

- [`bs.Spot(...)` options](#bsspot-options)
- [`@spot.mark(...)` options](#spotmark-options)
- [How the key is built](#how-the-key-is-built)
- [Arguments that cannot be keyed](#arguments-that-cannot-be-keyed)
- [What can be stored and how it is restored](#what-can-be-stored-and-how-it-is-restored)
- [Storing other types](#storing-other-types)
- [Streaming details](#streaming-details)
- [Concurrency and processes](#concurrency-and-processes)
- [Lifecycle and cleanup](#lifecycle-and-cleanup)
- [Errors and warnings](#errors-and-warnings)
- [Deprecated names](#deprecated-names)
- [What beautyspot does not do](#what-beautyspot-does-not-do)

## `bs.Spot(...)` options

Always create a `Spot` through `bs.Spot(...)`. `bs.Spot` is a class, so it also
works in type hints (`def run(spot: bs.Spot)`) and `isinstance(spot, bs.Spot)`.
`bs.SpotType` is an older name for the same purpose and still works.

| Option | Default | Meaning |
|---|---|---|
| `name` (required) | | Storage is `./.beautyspot/<name>.db`, resolved from the working directory when the `Spot` is created. Large results go next to the database, in `<db dir>/blobs/<db name>/` (`./.beautyspot/blobs/<name>/` by default); passing `db=bs.SQLiteTaskDB(path)` moves both. The environment variable `BEAUTYSPOT_DIR` replaces `./.beautyspot` for every `Spot` and for the CLI, so the cache does not depend on the directory the program is started from |
| `tokens_per_minute` | `10000` | Budget shared by every `@spot.consume` on this `Spot` |
| `burst` | `1` | How much of the budget (same unit as `cost`) may be spent at once after idling. `1`: only the first call is immediate, the rest are evenly spaced. Keep `tokens_per_minute + burst` within the provider's per-minute limit |
| `save_sync` | `True` | `True`: save before returning, raise on failure. `False`: save in the background |
| `strict_keys` | `False` | `True`: raise `KeyGenerationError` instead of bypassing with a warning. Good for CI |
| `herd_timeout` | `None` | Seconds a call waits for an identical call that is already running. `None`: wait until it finishes. When exceeded, the waiting call raises `TimeoutError`; the running call continues |
| `on_save_error` | `None` | `callback(exc, context)` for failed saves. `context` has `func_name`, `cache_key`, `input_id`, `version`, `result_type`, `result_size` |
| `lifecycle_policy` | keep forever | Retention rules by function-name pattern |
| `gc_probability` | `0.0` | Chance, per new entry, of a background cleanup of expired entries |
| `save_blob` | `None` | `None`: results above `blob_threshold` go to files, the rest into SQLite. `True` / `False` force one |
| `blob_threshold` | `1048576` | Size in bytes for the rule above |
| `db`, `storage_backend`, `serializer`, `limiter`, `storage_policy` | built-in | Replace a component. Rarely needed |

Storage elsewhere:

```python
import beautyspot as bs

def make_spot(root):
    db = bs.SQLiteTaskDB(root / "cache.db")
    spot = bs.Spot("my_app", db=db, storage_backend=bs.LocalStorage(root / "blobs"))
    return spot, db    # a db you pass in is not closed by spot.shutdown(): call db.shutdown()
```

`with spot:` waits for pending background saves and leaves the `Spot` usable.
`spot.flush(timeout=None) -> bool` does the same and reports whether everything
was saved in time. `spot.shutdown()` waits and releases threads.

## `@spot.mark(...)` options

`@spot.mark` and `@spot.mark(...)` both work. Unknown keyword arguments raise `TypeError`.

| Option | Meaning |
|---|---|
| `version` | String included in the key. Change it when the result would change |
| `keygen` | `bs.KeyGen.ignore(...)`, `bs.KeyGen.map(...)`, `bs.KeyGen.file_content(...)`, `bs.KeyGen.path_stat(...)`, or a function `(*args, **kwargs) -> str` |
| `retention` | `"7d"`, `"12h"`, `"30m"`, seconds as `int`, a `timedelta`, or `None` (keep forever) |
| `save_sync` | Per-function override of the `Spot` setting |
| `save_blob` | Per-function override of the `Spot` setting |
| `hooks` | Sequence of `beautyspot.hooks.HookBase` objects (`pre_execute`, `on_cache_hit`, `on_cache_miss`) |
| `serializer` | Per-function serializer with `dumps` / `loads` |
| `content_type` | Display hint for the dashboard |

Works on `def`, `async def`, generator functions and async generator functions.
`spot.cached_run(func, **same_options)` returns a wrapped copy for functions you
cannot decorate; with several functions it yields a tuple of wrappers.

## How the key is built

`sha256(module.qualname [+ version] + arguments)`.

- Arguments are bound to the function signature first, and defaults are applied:
  `f(3)`, `f(x=3)` and `f(3, flag=False)` (when `flag=False` is the default) are
  the same call. **Changing a default value changes the key.**
- `dict` key order and `set` order do not matter.
- Renaming or moving the function changes its identity: old entries are no longer found.
- A file run as a script is identified by its import name, not `__main__`:
  `python train.py` gives `train.func`, `python -m pkg.train` gives `pkg.train.func`,
  so two scripts with a same-named function do not share entries and `import train`
  reuses what `python train.py` cached. Notebooks and the REPL have no file and stay
  `__main__.func`: give each notebook its own `Spot` name (or a `version`).
- Each `lambda` is identified by a digest of its bytecode. Named functions are not.
- Marking the same nested function several times with different captured values
  emits `AmbiguousFunctionIdentityWarning`: captured variables are not part of
  the key. Pass them as arguments or put them in `version`.

Keyable without configuration: `None`, `bool`, `int`, `float`, `str`, `bytes`;
`list`, `tuple`, `dict`, `set`, `frozenset`, `deque`; dataclasses, pydantic
models, `NamedTuple`, `Enum`, plain instances made of keyable attributes;
`pathlib.Path` (as a path string, not file content), `datetime` / `date` /
`time` / `timedelta`, `Decimal`, `Fraction`, `UUID`, `complex`, `range`,
`re.Pattern`; module-level functions, builtins, bound methods,
`functools.partial`, classes; NumPy arrays (not `dtype=object`) and pandas
DataFrame / Series / Index.

File arguments:

```python
import beautyspot as bs

spot = bs.Spot("files")

@spot.mark(keygen=bs.KeyGen.map(
    config_path=bs.KeyGen.FILE_CONTENT,   # re-run when the file's content changes
    data_path=bs.KeyGen.PATH_STAT,        # re-run when size or mtime changes (fast)
    verbose=bs.KeyGen.IGNORE,
))
def run(config_path: str, data_path: str, verbose: bool = False) -> str:
    return "done"
```

Prompt-driven versions, so that editing the prompt invalidates automatically:

```python
import hashlib
import beautyspot as bs

spot = bs.Spot("prompts")
PROMPT = "Summarize: {text}"

@spot.mark(version=hashlib.sha256(PROMPT.encode()).hexdigest()[:12])
def summarize(text: str) -> str:
    return PROMPT.format(text=text)
```

## Arguments that cannot be keyed

Locks, open files and sockets, generators, lambdas, API clients, DB connections
and C-implemented objects with hidden state cannot be identified. The call runs
uncached with a `CacheBypassWarning` (logged at WARNING once per function).
The result is still correct.

Choose by what the argument means:

| The argument... | Do this |
|---|---|
| does not affect the result (client, logger, callback for progress) | `keygen=bs.KeyGen.ignore("name")` |
| affects the result through a few fields | Pass those fields as arguments instead of the object |
| is an instance of your own class | Define `__beautyspot_key__(self)` on the class, returning what identifies it (`return self.dsn`) |
| is a third-party type with a clear identity | Register a canonicalizer (below) |
| needs a fully custom key | `keygen=lambda *a, **k: ...` returning a string or a tuple of plain values (you are then responsible for including everything that matters) |

```python
import threading
from beautyspot.cachekey import canonicalize

class Connection:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self._lock = threading.Lock()

@canonicalize.register(Connection)
def _(conn: Connection):
    return ("Connection", conn.dsn)    # same DSN means same input
```

Bound values are arguments too: for `cached_run(obj.method)` the instance is
keyed as `self`, and `partial(f, 1)(2)` is keyed like `f(1, 2)`. A class
without `__beautyspot_key__` is keyed by all of its attributes, so an instance
whose attributes change on every call (counters, internal caches) misses every
time without a warning; declare its identity. `__beautyspot_key__` is ignored
on subclasses of `dict`, `list`, `tuple` (including `NamedTuple`) and `Enum`.

Do not silence the warning with `warnings.filterwarnings`, and do not convert
the argument with `str()`, `repr()` or `id()`: the first hides a cache that
does nothing, the others produce wrong hits or keys that never match.

## What can be stored and how it is restored

| Returned | Stored as | Restored when annotated as |
|---|---|---|
| `None`, `bool`, `int`, `float`, `str`, `bytes`, `list`, `dict` | itself | (no annotation needed) |
| `tuple`, `set`, `frozenset` | list | `tuple[...]`, `set[T]`, `frozenset[T]` |
| pydantic v2 model | dict of fields | the model class |
| dataclass | dict of fields | the dataclass |
| `Enum` | its value | the enum class |
| `NamedTuple` | list | the class |
| `numpy.ndarray` | `.npy` bytes (no pickle) | (no annotation needed) |
| `pandas.DataFrame`, `pandas.Series` | Arrow IPC bytes (needs `pyarrow`) | (no annotation needed) |
| NumPy scalar (`np.int64`, `np.float32`, ...) | Python scalar | (comes back as `int` / `float` / `bool`) |

Annotations may nest: `list[Answer]`, `dict[str, Answer]`, `tuple[int, Answer]`,
`Answer | None`, `Iterator[Chunk]`.

- The value handed to the caller has always been through the stored form, on
  the first call too. Without an annotation a tuple comes back as a list and a
  model as a dict, from the first call on.
- No class name is stored. Moving or renaming a class does not break old entries.
- If stored data no longer fits the annotated type (a required field was
  added), the entry counts as a miss and the function runs again. Bump
  `version` when the meaning of a field changes.
- A union of two or more structured types (`A | B`) cannot be restored: plain
  data is returned and a WARNING is logged once.
- Private attributes and non-field attributes are not stored.
- Arrays and frames keep dtype, shape, index, time zones and categories.
  `pip install "beautyspot[data]"` provides numpy, pandas and pyarrow; arrays
  alone only need numpy. Values that cannot be stored faithfully raise
  `SerializationError` instead of being altered: `dtype=object` arrays,
  ndarray subclasses such as `MaskedArray` (use `np.asarray(...)`), frames
  with mixed-type columns or duplicate column names. `DataFrame.attrs` is not
  stored.

## Storing other types

Prefer converting to a dataclass or pydantic model. When that is not possible,
register an encoder / decoder pair on the `Spot`:

```python
import beautyspot as bs

spot = bs.Spot("custom_types")

class Report:
    def __init__(self, summary: dict):
        self.summary = summary

spot.register_type(
    Report,
    code=10,                                    # 0-119, unique per Spot, never reuse for another type
    encoder=lambda r: {"summary": r.summary},   # return plain data or bytes
    decoder=lambda d: Report(d["summary"]),
)

@spot.mark
def build() -> Report:
    return Report({"ok": 1})

assert build().summary == build().summary == {"ok": 1}
```

Codes 120-127 are reserved for the built-in array / frame formats and are
rejected with `ValueError`. A registered type takes precedence over the
built-in handling, so existing registrations for `np.ndarray` or
`pd.DataFrame` keep working. Register before reading the cache. Do not
introduce a pickle-based serializer unless the user asks for it and
understands that reading the cache can then execute code.

## Streaming details

- A miss passes items through as they arrive and stores the whole stream as
  one entry when the generator finishes normally. A hit replays the items
  without delays between them.
- Not saved: a stream that raises, is closed early (`break`, `.close()`,
  `aclose()`), or whose task is cancelled.
- Items are held in memory until the end. Do not mark endless streams.
- `Iterator[T]` / `Generator[T, None, None]` / `AsyncIterator[T]` restore each
  item as `T`.
- Concurrent identical streams each run (no de-duplication for streams).
- Hooks: `on_cache_miss` fires after normal completion, `on_cache_hit` before
  replay; `context.result` is the list of items.
- `send()` / `throw()` into the generator are not supported.

## Several rate limits at once

`@spot.consume(cost=..., limiter=...)` charges the given limiter instead of the
`Spot`'s own. Stack one `consume` per limit:

```py
requests = bs.Gcra(60)        # requests per minute
tokens = bs.Gcra(100_000)     # tokens per minute

@spot.mark                                            # outermost
@spot.consume(cost=1, limiter=requests)
@spot.consume(cost=estimate_tokens, limiter=tokens)
def ask(prompt: str) -> str: ...
```

- The call waits once, until every limit admits it.
- Share one limiter object between all functions (and `Spot`s) that use the
  same API key; a limiter created per function limits only that function.
- Stack the `consume` decorators directly on each other. They are merged into
  one reservation; with another decorator in between they wait one after the
  other, which can let a queue of small calls through at once.
- `bs.Gcra(per_minute, burst=n)` accepts the same `burst` as `bs.Spot`.

## Concurrency and processes

- Threads and asyncio tasks in one process: identical concurrent calls run
  once; the others wait for that result and each receives its own copy of it.
  There is no time limit on the wait unless `herd_timeout` is set.
- Several processes (multiple workers, parallel jobs): safe to share the same
  SQLite file, but identical calls may run once per process, and each process
  has its own rate limiter.
- No distributed locking. Do not build on beautyspot as a shared cache service.

## Lifecycle and cleanup

- Default retention is indefinite. Expired entries are ignored on read and
  physically removed by `beautyspot gc` or by `gc_probability`.
- CLI (all take the database path, except `gc` which scans `./.beautyspot/`):
  `list`, `show`, `stats`, `clear [--func NAME]`, `prune --days N`,
  `clean`, `gc [--dry-run]`, `ui` (needs `beautyspot[dashboard]`, no
  authentication, binds to localhost).
- `--func` accepts the short name or `module.qualname`.
- The CLI needs no extra packages. Output is plain text (aligned columns)
  on stdout; errors go to stderr. Exit codes: 0 success, 1 error, 2 usage
  error.
- Destructive commands prompt for confirmation; `--force` skips it. Do not use
  `--force` without the user's consent.

## Errors and warnings

| Name | Meaning | Usual fix |
|---|---|---|
| `bs.CacheBypassWarning` | Call ran uncached: an argument could not be keyed | See "Arguments that cannot be keyed" |
| `bs.KeyGenerationError` | Same, with `strict_keys=True` | Same |
| `bs.AmbiguousFunctionIdentityWarning` | One nested function marked several times with different captured values | Pass the values as arguments or include them in `version` |
| `bs.SerializationError` | Return value (or stream item) is not storable | Return plain data / a model, or `register_type` |
| `TypeError` from the wrapped call | Arguments do not match the function's signature | Fix the call; this is the function's own error |
| `TimeoutError` mentioning `herd_timeout` | An identical call was still running after `herd_timeout` seconds | Raise the limit, or leave it unset to wait. The running call is not stopped |
| `ValueError` from `consume` | `cost` exceeds `tokens_per_minute` | Lower the cost or raise the limit |
| A stored entry is unreadable (missing blob, damaged data) | Treated as a miss; the function runs again and the entry is rewritten | Nothing to do. `beautyspot clean` removes leftover files |

## Deprecated names

Use the new names in new code; replace old ones when touching a file.

| Old | New |
|---|---|
| `input_key_fn=` | `keygen=` |
| `tpm=` | `tokens_per_minute=` |
| `default_wait=`, `wait=` | `save_sync=` |
| `eviction_rate=` | `gc_probability=` |
| `on_background_error=` | `on_save_error=` |
| `blob_warning_threshold=` | `blob_threshold=` |
| `drain_timeout=`, `drain_poll_interval=` | `flush_timeout=`, `flush_poll_interval=` |

## What beautyspot does not do

- Detect changes to function bodies (use `version`).
- Distributed caching or cross-process de-duplication.
- Retries, scheduling, workflows or job queues: wrap the call yourself if needed.
- Encryption: entries are stored in plain form. Protect the directory or bucket.
