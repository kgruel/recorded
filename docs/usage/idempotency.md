# Idempotency keys

Pass `key=` at the call site to make a call idempotent. If a job with the
same `(kind, key)` is already pending, running, or completed, the second
call **joins** the existing row rather than re-running the function. If it
**failed**, the second call raises instead of running it again, unless you
pass [`retry_failed=True`](#retry_failed-semantics).

This is the feature you reach for when calling APIs that charge per request,
make external state changes, or shouldn't double-fire on retries.

> Architecture context: [`docs/HOW.md` — the partial-unique-index trick](../HOW.md#idempotency--the-partial-unique-index-trick)

## The basic shape

```python
@recorder(kind="orders.place")
def place_order(req: OrderRequest) -> OrderReply:
    return broker.place(req)

# First call runs the function and records the result
reply = place_order(req, key="order-42")

# Subsequent calls with the same key rehydrate the recorded response
# from storage without re-charging the broker — even from a different
# process. For typed-instance returns, declare `response=Model` so
# joiners see the typed object rather than a dict (see below).
reply = place_order(req, key="order-42")
```

`key=` is reserved at every call surface (`fn(...)`, `fn.sync(...)`,
`fn.async_run(...)`, `fn.submit(...)`) — it's stripped before the wrapped
function runs.

## How it works

Every `@recorder` table has a partial unique index:

```sql
CREATE UNIQUE INDEX uq_jobs_kind_key_active ON jobs(kind, key)
  WHERE key IS NOT NULL AND status IN ('pending', 'running', 'completed');
```

The index allows multiple `failed` rows for the same `(kind, key)` (history
preserved) but at most **one** active row at a time.

A keyed call follows this flow:

1. **Pre-INSERT lookup**: is there an active row for `(kind, key)`?
   - `completed` → return its response immediately.
   - `pending`/`running` → fall through to wait.
   - `failed` → raise `JoinedSiblingFailedError`.
   - `failed` + `retry_failed=True` → proceed to INSERT.
2. **`INSERT`**: if it succeeds, we own this `(kind, key)` slot. The same
   statement refuses if a failed row appeared since step 1 (unless
   `retry_failed=True`).
3. **If `INSERT` is refused**: another caller took the key. Look up its row
   and wait on it via the wait primitive, or raise if it already failed.

In-process joins resolve via a `concurrent.futures.Future` registered under
the recorder's notify lock — no polling. Cross-process joins fall back to a
short polling loop (200 ms cadence) with the same wait helper.

## Joiner response shape

All joiners — same-process or cross-process — read the response from
storage. The leader returns its own live return value (wrap-transparent);
joiners always go through SQLite + JSON rehydration.

For typed-instance returns under `key=`, declare `response=Model` on the
decorator. Without it, the response column round-trips as a dict and that
is what the joiner receives. See [`docs/usage/typed-slots.md`](typed-slots.md)
for the slot mechanics.

## `key=` requires explicit `kind=`

```python
@recorder                        # auto-derived kind
def place_order(req): ...

place_order(req, key="order-42")
# raises ConfigurationError: "place_order uses an auto-derived kind...
#  Idempotency keys require an explicit kind to remain stable across renames."
```

The reasoning: the auto-derived kind is `f"{fn.__module__}.{fn.__qualname__}"`.
If you rename or move the function, the kind changes — and an `(old_kind,
key)` row no longer collides with a `(new_kind, key)` insert. That defeats
the whole point of idempotency. The library refuses-to-compile rather than
let you accidentally lose deduplication on a refactor.

Fix:

```python
@recorder(kind="orders.place")   # explicit, survives rename
def place_order(req): ...
```

## `retry_failed=` semantics

When a prior call with the same `(kind, key)` failed, the function is not
run again unless you ask:

```python
# default: raises JoinedSiblingFailedError with the prior error
place_order(req, key="order-42")

# run it again on purpose, as a fresh row; the failed row is kept
place_order(req, key="order-42", retry_failed=True)
```

The same exception is raised regardless of whether the failure happened in
this process or a different one.

**`failed` doesn't mean nothing happened.** All of these are recorded as
`failed`, and in each the broker may have the order:

- the reply was lost (`TimeoutError`, dropped connection);
- the process died, and the [reaper](workers.md#the-reaper) swept the row;
- the call ran longer than `reaper_threshold_s` (default 5 minutes) and was
  swept while still running. If it finishes later, the caller that made it
  gets its value, but the row stays `failed`;
- the function returned, but its response couldn't be serialized.

So check with the other side first (did order-42 arrive?), then pass
`retry_failed=True`. If the function is safe to repeat (a read, a pure
computation, or an API that takes its own idempotency key), pass it on
every call and failures retry without ceremony.

`retry_failed` does **not** affect joining a currently-pending or
currently-running row — those always join, and if the joined call fails, its
joiners raise. A completed row is never re-run either. The flag only matters
when the key's latest call `failed`.

With `.submit()`, a failed key returns a handle over the failed row and
**enqueues nothing**; the error surfaces from `handle.wait()`. If you submit
without waiting, check the row's status or pass `retry_failed=True`.

## `JoinedSiblingFailedError`

```python
try:
    reply = place_order(req, key="order-42")
except recorded.JoinedSiblingFailedError as e:
    print(e.kind)             # "orders.place"
    print(e.key)              # "order-42"
    print(e.sibling_job_id)   # full job id of the failed row
    print(e.sibling_error)    # raw dict from error_json
```

A row swept by the reaper has `sibling_error["type"] == "orphaned"`, and
the message says its outcome is unknown.

`sibling_error` is always the raw decoded `error_json` dict, regardless of
whether `error=Model` was registered for the kind. This is so callers
programmatically branching on the error see the same shape across decorators.

To reach the rehydrated typed error model, fetch the sibling row through the
read API:

```python
try:
    place_order(req, key="order-42")
except recorded.JoinedSiblingFailedError as e:
    sibling = recorded.get(e.sibling_job_id)
    typed_error = sibling.error  # rehydrated to error= model if registered
```

## Wrap-transparency on the failure path

Keyed-call surfaces follow the **wrap-transparency invariant**: they always
either return the response or raise. They never return a `Job` representing
a failed sibling.

This applies uniformly:

- bare `place_order(req, key="...")` — returns response or raises.
- `place_order.submit(req, key="...")` returning a `JobHandle`, then
  `handle.wait()` — returns `Job` (success) or raises.
- any of these against a key whose prior call failed — raises, unless
  `retry_failed=True`.

To inspect prior failed rows, use the read API. `last()` doesn't filter by
`key`, so use `list()`:

```python
list(recorded.query(
    kind="orders.place", key="order-42", status="failed", limit=10,
))
```

## `JoinTimeoutError`

Idempotency joins block on the wait primitive. If the leader doesn't finish
within `join_timeout_s` (default 30 s), the joiner raises `JoinTimeoutError`:

```python
try:
    reply = place_order(req, key="order-42")
except recorded.JoinTimeoutError as e:
    print(e.timeout_s)         # 30.0
    print(e.sibling_job_id)    # the leader's job id
```

`JoinTimeoutError` multi-inherits stdlib `TimeoutError`, so
`except TimeoutError:` catches it too. The leader's row is left untouched —
your timeout is local; the leader can still complete and unblock other
joiners.

Override per-recorder via `recorded.configure(join_timeout_s=...)`. There's
no per-call timeout for bare-call joins — use `.submit()` if you need
per-call timeout control (`JobHandle.wait(timeout=...)`).

## `IdempotencyRaceError`

Practically rare. Reachable only if:

1. We pre-checked: no active row.
2. We tried to `INSERT`: `IntegrityError` (someone else got there first).
3. We re-checked for the holder: it's gone. Either its row was deleted, or
   it failed and this call passed `retry_failed=True`. (Without that, a
   failed holder raises `JoinedSiblingFailedError`.)

The library raises `IdempotencyRaceError` and tells the caller to retry. In
practice, you'll see this only under sustained contention with very short-
lived failures.

## Multi-process safety

SQLite WAL handles concurrent writers across processes — the partial unique
index enforces "at most one active row per `(kind, key)`" at the storage
layer. Two processes simultaneously calling `place_order(req, key="K")`:

- One INSERT wins, that process runs the function.
- The other INSERT raises `IntegrityError`; that process joins via the wait
  primitive (cross-process polling fallback, 200 ms cadence).

Both callers receive the same response.

## Observing the live row

While a leader is running, the active row sits at status `pending` (briefly,
for `.submit()` calls) or `running`. You can watch it from another process:

```bash
python -m recorded last 5 --kind 'orders.*' --status running
```

Once terminal, the row's status flips to `completed` or `failed` and any
in-process subscribers resolve immediately via the notify primitive.
