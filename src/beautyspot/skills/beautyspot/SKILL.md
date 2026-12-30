---
name: beautyspot
description: Persistent caching and rate limiting for expensive Python function calls (LLM and external API calls) with the `beautyspot` library. Use when writing, changing, debugging or testing code that uses beautyspot (`bs.Spot`, `@spot.mark`, `@spot.consume`, `cached_run`), when the user wants to stop re-running or re-paying for LLM/API calls, resume an interrupted batch, cache streaming responses, or respect an API rate limit, and when a beautyspot `CacheBypassWarning`, `KeyGenerationError` or `SerializationError` appears.
---

# beautyspot

`beautyspot` stores the results of expensive function calls (LLM / external API
calls) on disk, so the same call is never executed, or paid for, twice. It also
paces calls to respect rate limits. One decorator, no configuration.

```python
import beautyspot as bs

spot = bs.Spot("my_app")          # stores under ./.beautyspot/my_app.db (or $BEAUTYSPOT_DIR)

@spot.mark
def ask(prompt: str) -> str:
    return "response to " + prompt   # the paid API call goes here

ask("hello")   # runs
ask("hello")   # served from disk, also after a restart
```

Requires Python 3.12+. Install with `pip install beautyspot` / `uv add beautyspot`
(the only dependency is `msgpack`). Add the `data` extra
(`pip install "beautyspot[data]"`) when functions return pandas DataFrames.

## The model in four sentences

- The cache key is **function identity (`module.qualname`) + `version` + argument values**. The function body is *not* part of the key.
- A value that cannot be identified reliably is never guessed at: the call runs **uncached** and a `CacheBypassWarning` explains why. A wrong cache hit is treated as the worst possible outcome.
- Results are stored as plain data (MessagePack, never pickle) and restored to the type named in the function's **return annotation**.
- The caller receives the same value on the first call and on every later hit.

## Rules to follow when writing or editing code

Apply these every time. Each one prevents a silent, expensive mistake.

1. **Changed what a cached function returns? Bump `version`.**
   Editing the prompt, model, parsing or post-processing does not invalidate
   anything by itself. Change `@spot.mark(version="...")` in the same edit, and
   tell the user that the old results are no longer used. Do not bump it for
   refactors, comments or logging: that throws away paid results.

2. **Every argument is part of the key. Exclude the ones that do not affect the result.**
   Clients, sessions, loggers, locks and progress flags go in
   `keygen=bs.KeyGen.ignore("client", "verbose")`. Never "fix" a
   `CacheBypassWarning` by turning the argument into `str(...)` or `id(...)`.

3. **Everything that affects the result must be an argument or part of `version`.**
   Globals, environment variables, files read inside the function, the current
   date and closure variables are invisible to the key. Pass them in, or the
   cache returns results computed under different conditions.

4. **Annotate the return type.**
   `-> Answer` (a pydantic model or dataclass) gives typed results from the
   cache. Without an annotation the caller gets plain dicts/lists, from the
   very first call, and an `UntypedResultWarning` is shown once per function.
   Fix it by adding the annotation, not by silencing the warning. Avoid
   `-> A | B` for structured types: it cannot be restored and comes back as
   plain data.

5. **`@spot.mark` outside, `@spot.consume` inside.**
   In this order a cache hit costs no rate-limit budget.

6. **Cache only functions whose result is the point.**
   A cache hit skips the function body. Do not mark functions called for their
   side effects (sending mail, writing rows, charging a card).

7. **Raise on failure; do not return error values.**
   Exceptions are never cached, so the call is retried next time. A returned
   `{"error": ...}` or empty string *is* cached, indefinitely.

8. **Create one `Spot` per application at module level**, and reuse it. Do not
   create a `Spot` inside a function or a loop.

## Common tasks

### Typed results (SDK responses, structured output)

Pydantic v2 models, dataclasses, enums, tuples and sets need no registration.

```python
from dataclasses import dataclass
import beautyspot as bs

spot = bs.Spot("typed")

@dataclass
class Answer:
    text: str
    tokens: int

@spot.mark(version="v1")
def ask(prompt: str) -> Answer:
    return Answer(text="re: " + prompt, tokens=3)

assert ask("hi") == ask("hi")
assert isinstance(ask("hi"), Answer)
```

NumPy arrays and pandas DataFrames / Series can be returned as they are
(dtype, shape and index are kept; DataFrames need `pyarrow`, see the `data`
extra). Arbitrary classes are not storable by default: prefer returning a
dataclass / pydantic model; otherwise see
[reference.md](reference.md#storing-other-types).

### Arguments that must not be part of the key

```python
import threading
import beautyspot as bs

spot = bs.Spot("ignore")

@spot.mark(keygen=bs.KeyGen.ignore("client"))
def ask(prompt: str, client) -> str:
    return prompt.upper()

ask("a", threading.Lock())    # any unkeyable object stands in for a client here
ask("a", threading.Lock())    # hit
```

For methods, `self` is an argument too, whether the method is decorated or a
bound method is wrapped with `cached_run(obj.method)`. Prefer module-level
functions. If a method must be marked and the instance holds a client or
changes between calls, define `__beautyspot_key__` on the class and return
only what affects the result:

```python
import threading
import beautyspot as bs

spot = bs.Spot("methods")

class Summarizer:
    def __init__(self, model: str):
        self.model = model
        self.client = threading.Lock()   # stands in for an unkeyable SDK client

    def __beautyspot_key__(self):
        return self.model                # what identifies this instance

    @spot.mark
    def summarize(self, text: str) -> str:
        return f"{self.model}:{text}"

assert Summarizer("m1").summarize("a") == "m1:a"
assert Summarizer("m2").summarize("a") == "m2:a"   # different model, not a hit
```

Use `keygen=bs.KeyGen.ignore("self")` only when the result does not depend on
the instance at all (wrapping a method of a third-party client you cannot
edit). Ignoring `self` on a class with a `model` or `base_url` attribute
returns one instance's result for another.

### Streaming

Mark the generator function. Items are passed through as they arrive and the
stream is saved only if it is consumed to the end. A stream that raises, is
abandoned (`break`) or is cancelled is not saved.

```python
from typing import Iterator
import beautyspot as bs

spot = bs.Spot("stream")

@spot.mark
def stream(prompt: str) -> Iterator[str]:
    for token in ["Hel", "lo"]:      # iterate over the SDK stream here
        yield token

assert "".join(stream("x")) == "Hello"   # live
assert "".join(stream("x")) == "Hello"   # replayed
```

`async def` generators work the same way (`-> AsyncIterator[T]`). Yield strings
or your own small model rather than raw SDK event unions.

### Rate limiting

```python
import beautyspot as bs

spot = bs.Spot("limited", tokens_per_minute=600)

@spot.mark                 # outside
@spot.consume(cost=1)      # inside: only real executions consume budget
def call_api(q: str) -> str:
    return q
```

`cost` may be a function of the call's arguments (for example an estimated
token count). The limiter is per process: with N worker processes, give each
`limit / N`. A single `cost` larger than `tokens_per_minute` raises `ValueError`.

To keep two limits at once (requests per minute and tokens per minute), stack
`consume` with one limiter each: `@spot.consume(cost=1, limiter=bs.Gcra(60))`
over `@spot.consume(cost=estimate, limiter=bs.Gcra(100_000))`. Create each
`bs.Gcra` once at module level, not inside the decorator call of every
function, when functions share an API key (see `reference.md`).

### Not blocking on the save (web handlers, chat UIs)

```python
import beautyspot as bs

spot = bs.Spot("background", save_sync=False)

@spot.mark
def summarize(text: str) -> str:
    return text[:10]

with spot:                 # leaving the block waits for pending saves
    summarize("long text")
```

Default is `save_sync=True`: the save completes, or raises, before the result
is returned. With `save_sync=False` a failed save is logged at ERROR and
reported to `on_save_error`; call `spot.shutdown()` on application exit.

### Expiry

Results are kept indefinitely by default. Add `retention` only where freshness
matters: `@spot.mark(retention="1h")` (`"7d"`, `"30m"`, seconds, or a `timedelta`).

### Functions you cannot decorate

```python
import beautyspot as bs

spot = bs.Spot("third_party")

with spot.cached_run(max, version="v1") as cached_max:
    assert cached_max(1, 5) == 5
```

`cached_run` takes the same options as `mark`.

### Several samples of the same prompt

Caching pins the first response. For N different samples add an argument that
distinguishes them, such as `sample: int = 0`.

## Tests

Never let tests read or write the real cache. Give each test its own storage,
and turn bypass warnings into errors so an uncached call cannot go unnoticed.

```python
import beautyspot as bs

def make_test_spot(tmp_path) -> tuple[bs.Spot, bs.SQLiteTaskDB]:
    db = bs.SQLiteTaskDB(tmp_path / "test.db")
    spot = bs.Spot("test", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs"),
                   strict_keys=True)
    return spot, db      # after the test: spot.shutdown(); db.shutdown()
```

A `db` you pass in is yours to shut down. To test a module that creates its
`Spot` at import time, `monkeypatch.chdir(tmp_path)` before importing it: the
default path is resolved from the working directory when the `Spot` is created.

## When something looks wrong

| Symptom | Cause and fix |
|---|---|
| `CacheBypassWarning` | An argument cannot be keyed. The message names it. Exclude it with `KeyGen.ignore(...)` if it does not affect the result; otherwise see [reference.md](reference.md#arguments-that-cannot-be-keyed). |
| Old result returned after a code change | `version` was not bumped (rule 1). |
| Function runs every time, no warning | An argument differs on every call (timestamp, request id, random seed). Exclude it or stop passing it. |
| `SerializationError` | The return value is not plain data. Return a dataclass / pydantic model, or register the type. The function has already run: its return value is on the exception as `e.result`. |
| Result is a dict instead of a model, `UntypedResultWarning` | Missing, unresolvable or ambiguous return annotation (rule 4). A class defined inside a function cannot be resolved under `from __future__ import annotations`; define it at module level. |
| Stream is never cached | It is not consumed to the end, or it raises. |

More detail, all options and the full list of supported types:
[reference.md](reference.md).

## Inspecting and invalidating the cache

```bash
beautyspot list  .beautyspot/my_app.db              # recent entries
beautyspot stats .beautyspot/my_app.db              # per-function counts and sizes
beautyspot show  .beautyspot/my_app.db <key-prefix> # one entry
beautyspot clear .beautyspot/my_app.db --func ask   # drop one function's entries
```

`clear`, `prune` and `gc` delete paid-for results. Ask the user before running
them, and prefer bumping `version` (old entries stay available if the change
is reverted). Never commit `.beautyspot/`: entries are stored unencrypted and
may contain prompts, responses and personal data. Reading a cache never runs
code, but entries are not tamper-proof: whoever can write to the cache location
decides what the cached functions return, so share it only with people trusted
to do that.
