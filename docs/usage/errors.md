# Errors

All library-raised exceptions inherit from `RecordedError`. They're
re-exported from the top-level `recorded` namespace, so
`except recorded.X:` works without reaching into private modules.

```python
import recorded

try:
    reply = place_order(req, key="order-42")
except recorded.JoinedSiblingFailedError:
    ...
except recorded.JoinTimeoutError:
    ...
```

The wrapped function's own exceptions propagate verbatim. The library
records them and re-raises — it does not wrap user-domain errors.

## The hierarchy

```
RecordedError                         # root for library-raised errors
├── UsageError                        # caller used the API wrong
│   ├── ConfigurationError            # bad decorator config / call shape
│   ├── SyncInLoopError               # .sync() inside a running loop
│   ├── RecorderClosedError           # operation on a shut-down Recorder
│   └── SerializationError            # value couldn't fit in a typed slot
└── IdempotencyError                  # idempotency-keyed call failures
    ├── JoinedSiblingFailedError      # joined a failed sibling row
    ├── JoinTimeoutError              # also inherits stdlib TimeoutError
    └── IdempotencyRaceError          # rare lookup-race; safe to retry
```

Two main subtrees:

- **`UsageError`** — programming or configuration mistakes the caller should
  fix in their code. Catch this when you want any "you used the API wrong"
  error.
- **`IdempotencyError`** — failures specific to idempotent (`key=`) calls.
  Catch this when you want to handle idempotency-specific outcomes uniformly.

`JoinTimeoutError` multi-inherits stdlib `TimeoutError` so
`except TimeoutError:` still catches it.

## When each fires

### `ConfigurationError`

Bad decorator setup, call shape, or operational state. Examples:

- `key=` passed at a call site whose decorator has an auto-derived `kind`.
  Idempotency requires explicit `kind=`. See
  [idempotency](idempotency.md#key-requires-explicit-kind).
- A `request=`/`response=`/`data=`/`error=` model is neither a dataclass
  nor a Pydantic v2 model.
- `request=Model` declared but the call passes multiple positional /
  keyword arguments. The library can't tell which arg is the model
  instance — declare a single explicit request parameter.
- `kind="_recorded.*"` — reserved prefix; user code can't decorate with it.
- `where_data` key contains `.` or `$` (nested-path attempt). Use
  `recorded.connection()` for richer queries.
- **`.submit()` called with no leader process running.** Start
  `python -m recorded run --path <jobs.db> --import <module>` as a
  sibling process, or call the function bare (without `.submit()`).
  Probe with `recorder.is_leader_running()` for health checks.

Always raised at decoration time or call time, never on the recording
path.

### `SyncInLoopError`

`.sync()` invoked from inside a running event loop. Calling `asyncio.run`
under an already-running loop would deadlock or silently misbehave. Same
exception fires for `JobHandle.wait_sync()` from inside a loop.

Fix: use `await fn(...)` from the async context, or move the call to a
synchronous entry point.

### `RecorderClosedError`

An operation was attempted on a `Recorder` whose `shutdown()` has run.
Most relevant to test fixtures and explicit-instance code paths — the
configured default doesn't normally see this because `atexit` runs at
the end.

### `SerializationError`

A value couldn't be moved through a typed slot. The contract is
mechanical: pre-call request serialization/validation **can** raise
to the caller; post-success response/data persistence failures are
recorded on the row and do **not** raise.

| `slot`     | When it occurs                                       | Caller can catch?           | Where to inspect                                              |
|------------|------------------------------------------------------|-----------------------------|---------------------------------------------------------------|
| `request`  | Pre-call validation against `request=Model`          | Yes — at the call site      | The exception itself                                          |
| `response` | Post-success serialization of the return value       | No                          | Job row (`status=failed`); logged via the `recorded` logger   |
| `data`     | Post-success projection / `data_json` write          | No                          | Job row (`status=failed`); logged via the `recorded` logger   |
| `request`  | Deserialization on read (`recorded.last/get/query`)  | Yes — at the read call site | The exception itself                                          |
| `response` | Deserialization on read                              | Yes — at the read call site | The exception itself                                          |
| `data`     | Deserialization on read                              | Yes — at the read call site | The exception itself                                          |

The rule behind the table: post-success serialization failures don't
propagate to the caller because wrap-transparency requires the
recorded variant of the function not to raise an exception class the
bare function couldn't have produced. The library marks the row
failed and logs the failure so you can find it after the fact, but
the wrapped function's natural return value still reaches the caller.

The `error` slot has no row in the table because errors are written
through a `{type, message}` fallback when the typed `error=Model`
adapter rejects the payload — that fallback is the documented behavior,
not a slot rejection. Read-side rehydration of `error_json` falls back
to a raw dict if the stored shape can't validate, so it doesn't raise
either.

#### Pre-call request validation

```python
try:
    reply = place_order({"customer_id": 7})  # missing required field
except recorded.SerializationError as e:
    print(e.slot)    # "request"
    print(e.model)   # OrderReq
    print(e.value)   # the offending dict
```

#### Read-API deserialization

```python
try:
    job = recorded.get(job_id)
except recorded.SerializationError as e:
    # The stored shape no longer matches the current registered model
    # for this kind — typically a schema change against existing rows.
    print(e.slot)    # "data" / "response" / "request"
    print(e.model)   # the registered class
    print(e.value)   # the raw stored dict that wouldn't validate
```

`SerializationError` carries `slot`, `model`, and `value` attributes
for diagnosis. `slot` names the audit role that rejected the value;
`model` is the registered class; `value` is what was passed in
(call-site path) or what was stored (read-API path). `try/except
SerializationError` around a call site won't fire for `slot="response"`
or `slot="data"` post-success failures — those land on the row, not
on the caller.

### `JoinedSiblingFailedError`

An idempotency-keyed call joined a sibling row that terminated as failed.

Fires from:

- Bare-call `key=` paths when an earlier call with the key failed, or the
  in-flight call being joined fails. The function is not run again.
- `JobHandle.wait()` / `wait_sync()` when the awaited row terminated as
  failed.
- `.submit(key=...)` where the key's latest call failed: nothing is
  enqueued, and the returned handle's `.wait()` raises.

The failed call may still have taken effect, and a reaped one
(`sibling_error["type"] == "orphaned"`) may still be running. To run the
function again on purpose, pass `retry_failed=True`. See
[idempotency](idempotency.md#retry_failed-semantics).

Carries `kind`, `key`, `sibling_job_id`, `sibling_error`:

```python
try:
    place_order(req, key="order-42")
except recorded.JoinedSiblingFailedError as e:
    print(e.kind)             # "orders.place"
    print(e.key)              # "order-42"
    print(e.sibling_job_id)   # job id of the failed row
    print(e.sibling_error)    # raw dict from error_json
```

`sibling_error` is always the raw decoded dict, not the rehydrated typed
model — same shape regardless of whether `error=Model` was registered.

### `JoinTimeoutError`

Idempotency join (or `JobHandle.wait()`) didn't reach terminal status
within the timeout. Default 30 s, override via
`recorded.configure(join_timeout_s=...)` or per-call `wait(timeout=...)`.

Carries `kind`, `key`, `sibling_job_id`, `timeout_s`. Multi-inherits
stdlib `TimeoutError`, so `except TimeoutError:` catches it.

The leader's row is left untouched — your timeout is local; the leader
can still complete and unblock other joiners.

### `IdempotencyRaceError`

Rare. The `(kind, key)` row was active when we pre-checked, our `INSERT`
raised `IntegrityError`, but by the time we re-looked-up the active row
it was gone (its row was deleted, or it failed and this call passed
`retry_failed=True`).

The library raises `IdempotencyRaceError` and tells the caller to retry.
In practice you'll see this only under sustained contention with very
short-lived failures. Carries `kind` and `key`.

## What to catch where

**For any idempotency outcome of a single call:**

```python
try:
    reply = place_order(req, key=k)
except recorded.IdempotencyError:
    # Failed sibling, timeout, race. Calling again with the same key is
    # safe: it re-runs the function only with retry_failed=True.
    log_and_check()
```

**For "I made a mistake configuring the API":**

```python
try:
    place_order(req, key=k)
except recorded.UsageError:
    # ConfigurationError / SyncInLoopError / RecorderClosedError /
    # SerializationError
    fix_my_code()
```

**For a failed sibling specifically:**

```python
try:
    reply = place_order(req, key=k)
except recorded.JoinedSiblingFailedError as e:
    notify_team(e.sibling_error)
```

**For network-style timeout handling:**

```python
try:
    job = await handle.wait(timeout=10.0)
except TimeoutError:    # catches JoinTimeoutError
    fall_back()
```

**Library-wide catch-all (rare):**

```python
try:
    ...
except recorded.RecordedError:
    # Anything the library raised. Doesn't catch user-domain exceptions
    # from the wrapped function — those propagate verbatim.
```

## Wrapped-function exceptions

The wrapped function's own exceptions are **recorded and re-raised
verbatim**. They are not wrapped in `RecordedError`. If your function
raises `httpx.HTTPStatusError`, the call site sees `httpx.HTTPStatusError`,
unchanged.

This is part of the wrap-transparency invariant: removing `@recorder` from
the function does not change the exception types your callers handle.

> Architecture context: [`docs/WHY.md` — wrap-transparency](../WHY.md#wrap-transparency)
