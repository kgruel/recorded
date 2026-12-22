"""A keyed call that failed is not run again unless the caller asks.

"Failed" often means "outcome unknown": the reply was lost, the process
died, or the call outlived the reaper threshold and is still running. These
tests count real executions (one line per run in a shared log file), because
an exception alone doesn't show whether the side effect happened twice.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import _leader_kinds
import pytest
from conftest import _spawn_leader_subprocess, _terminate_leader, _wait_for_leader

from recorded import JobHandle, Recorder, _storage, recorder
from recorded import _recorder as _recorder_mod
from recorded._errors import JoinedSiblingFailedError

KEY = "order-1"
SURFACES = ("sync", "async", "submit")

_CALL_FROM_ANOTHER_PROCESS = """
import json, sys, recorded, test_keyed_failure_not_rerun as t
recorded.configure(path=sys.argv[1])
t.call(sys.argv[2], json.loads(sys.argv[3]))
"""


def call(surface, req, **kwargs):
    if surface == "sync":
        return _leader_kinds.order(req, key=KEY, **kwargs)
    if surface == "async":
        return asyncio.run(_leader_kinds.order_async(req, key=KEY, **kwargs))
    return _leader_kinds.order.submit(req, key=KEY, **kwargs).wait_sync(timeout=10.0).response


def outcome(fn, *args, **kwargs):
    """The result or the exception, so tests can assert the count first."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        return exc


def executions(req) -> int:
    if not os.path.exists(req["log"]):
        return 0
    with open(req["log"]) as f:
        return len(f.readlines())


def wait_until(predicate, timeout_s=10.0):
    deadline = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached in time"
        time.sleep(0.01)


@pytest.fixture
def req(tmp_path):
    return {"log": str(tmp_path / "executions.log")}


@pytest.fixture(params=SURFACES)
def surface(request):
    """The call surface, with a leader running only when it needs one."""
    request.getfixturevalue("leader_recorder" if request.param == "submit" else "default_recorder")
    _leader_kinds._ensure_registered()
    return request.param


# --- lost reply ------------------------------------------------------------


def test_lost_reply_is_not_rerun(surface, req):
    outcome(call, surface, req)
    second = outcome(call, surface, req)

    assert executions(req) == 1
    assert isinstance(second, JoinedSiblingFailedError)
    assert second.sibling_error == {"type": "TimeoutError", "message": "reply lost"}


def test_retry_failed_true_reruns_exactly_once(surface, req):
    outcome(call, surface, req)

    assert call(surface, req, retry_failed=True) == {"execution": 2}
    # The retry completed, so both forms now join it.
    assert call(surface, req) == {"execution": 2}
    assert call(surface, req, retry_failed=True) == {"execution": 2}
    assert executions(req) == 2


# --- reaped: crashed, or slow and still running ----------------------------


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("fate", ["crashed", "still_running"])
def test_reaped_call_is_not_rerun(surface, fate, db_path, tmp_path, req):
    """The first call runs in another process: the leader for `.submit()`,
    a plain caller otherwise. It is killed, or left running, before its row
    ages past the reaper threshold and a new Recorder sweeps it."""
    _leader_kinds._ensure_registered()
    gate = tmp_path / "gate"
    req["gate"] = str(gate)
    first = Recorder(path=db_path)
    _recorder_mod._set_default_for_testing(first)
    processes = []
    try:
        if surface == "submit":
            processes.append(_spawn_leader_subprocess(db_path))
            _wait_for_leader(first)
            _leader_kinds.order.submit(req, key=KEY)
        else:
            args = [_CALL_FROM_ANOTHER_PROCESS, db_path, surface, json.dumps(req)]
            env = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.abspath(__file__))}
            processes.append(subprocess.Popen([sys.executable, "-c", *args], env=env))
        wait_until(lambda: executions(req) == 1)
        if fate == "crashed":
            processes[0].kill()
            processes[0].wait()

        ten_minutes_ago = datetime.now(timezone.utc) - timedelta(minutes=10)
        first.connection().execute(
            "UPDATE jobs SET started_at=? WHERE key=? AND status='running'",
            (_storage.format_iso(ten_minutes_ago), KEY),
        )
        rec = Recorder(path=db_path)  # default 5-minute threshold; sweeps on first touch
        rec.connection()
        _recorder_mod._set_default_for_testing(rec)
        if surface == "submit" and fate == "crashed":
            processes.append(_spawn_leader_subprocess(db_path))
            wait_until(lambda: "leader started" in processes[-1].stdout.readline())

        second = outcome(call, surface, req)

        assert executions(req) == 1
        assert isinstance(second, JoinedSiblingFailedError)
        assert "outcome is unknown" in str(second)

        if fate == "still_running":
            # The first call now finishes. Its late write is dropped, and the
            # key still isn't free to run again.
            gate.touch()
            if surface != "submit":
                assert processes[0].wait(timeout=10.0) == 0
            assert isinstance(outcome(call, surface, req), JoinedSiblingFailedError)
            assert executions(req) == 1
    finally:
        gate.touch()
        for proc in processes:
            _terminate_leader(proc)
        _recorder_mod._set_default_for_testing(None)


# --- races -----------------------------------------------------------------


def test_sibling_failing_between_check_and_insert_is_not_rerun(surface, req, monkeypatch):
    """The pre-check sees nothing, then a sibling runs and fails before our
    INSERT. The active-row index can't stop that INSERT: failed rows aren't
    in it."""
    rec = _recorder_mod.get_default()
    real_lookup = rec._lookup_latest_failed
    sibling_id = _storage.new_id()

    def lookup_then_sibling_fails(kind, key):
        found = real_lookup(kind, key)
        if rec.get(sibling_id) is None:
            now = _storage.now_iso()
            rec._insert_running(sibling_id, kind, key, now, now, None)
            rec._mark_failed(sibling_id, now, '{"type":"TimeoutError","message":"reply lost"}')
        return found

    monkeypatch.setattr(rec, "_lookup_latest_failed", lookup_then_sibling_fails)
    result = outcome(call, surface, req)

    assert executions(req) == 0
    assert isinstance(result, JoinedSiblingFailedError)
    assert result.sibling_job_id == sibling_id


def test_concurrent_callers_of_a_failing_call_run_it_once(default_recorder):
    calls = []
    results = []
    barrier = threading.Barrier(8)

    @recorder(kind="t.order.concurrent")
    def place(x):
        calls.append(x)
        raise TimeoutError("reply lost")

    def caller(i):
        barrier.wait()
        results.append(outcome(place, i, key=KEY))

    threads = [threading.Thread(target=caller, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(calls) == 1
    assert sorted(type(r).__name__ for r in results) == (
        ["JoinedSiblingFailedError"] * 7 + ["TimeoutError"]
    )


# --- success that couldn't be recorded -------------------------------------


def test_success_with_unserializable_response_is_not_rerun(default_recorder):
    """The caller got its value, but the row is `failed`: nothing raised, so
    nothing warned the caller that the key was free to run again."""
    calls = []

    @recorder(kind="t.order.unserializable")
    def place(x):
        calls.append(x)
        return object()

    place(1, key=KEY)
    second = outcome(place, 1, key=KEY)

    assert len(calls) == 1
    assert isinstance(second, JoinedSiblingFailedError)


# --- the message -----------------------------------------------------------


def test_message_names_the_failure_and_the_way_to_rerun(default_recorder, req):
    outcome(call, "sync", req)
    message = str(outcome(call, "sync", req))

    assert "TimeoutError: reply lost" in message
    assert "retry_failed=True" in message


def test_message_for_an_unkeyed_job_does_not_offer_retry_failed(default_recorder):
    rec = default_recorder
    job_id = _storage.new_id()
    rec._insert_pending(job_id, "t.order.unkeyed", None, _storage.now_iso(), None)
    rec._mark_failed(job_id, _storage.now_iso(), '{"type":"ValueError","message":"boom"}')

    with pytest.raises(JoinedSiblingFailedError, match="ValueError: boom") as excinfo:
        JobHandle(job_id, rec, "t.order.unkeyed").wait_sync(timeout=1.0)
    assert "retry_failed" not in str(excinfo.value)
