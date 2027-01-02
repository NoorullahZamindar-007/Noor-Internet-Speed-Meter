from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.requests import Request

from app.schemas import SpeedTestResult, SpeedTestStartResponse, SpeedTestStatus
from app.services.speedtest_service import run_speed_test

APP_NAME = "Noor Internet Speed Meter"
BASE_DIR = Path(__file__).resolve().parent
# Completed results survive a restart: without this, a restart wiped the
# in-memory store and the frontend's poll for a finished test 404d with
# the misleading "server may have restarted" message. Gitignored: it is
# local runtime state, not source.
HISTORY_FILE = BASE_DIR / "speedtest_history.json"
# At most MAX_STORED_TESTS small records are ever kept, so a history
# file beyond a few MiB is not one this app wrote (a hand-edit gone
# wrong, another file copied over it). Loading read it unbounded, so
# an oversized file was pulled whole into memory at startup before
# the record cap could apply. Oversized falls back to an empty
# history like a corrupt file; the next save rewrites it.
MAX_HISTORY_FILE_BYTES = 5 * 1024 * 1024

executor = ThreadPoolExecutor(max_workers=2)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global executor
    # Shutdown below kills the pool for good: without recreating it,
    # an in-process lifespan restart (embedded ASGI, reload) left
    # every later start failing with "cannot schedule new futures
    # after shutdown", surfaced as a permanent 503.
    if getattr(executor, "_shutdown", False):
        executor = ThreadPoolExecutor(max_workers=2)
    _load_history()
    yield
    # Release the pool's threads on shutdown so reloads/restarts do not
    # leak threads or delay worker exit.
    executor.shutdown(wait=False, cancel_futures=True)


app = FastAPI(title=APP_NAME, lifespan=_lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


speed_tests: dict[str, dict[str, Any]] = {}
speed_tests_lock = Lock()
# Tests the user cancelled: the background job may still be running (its
# thread cannot be stopped), so its later _update_test() calls must be
# ignored instead of overwriting the cancelled record with "running" or
# "completed". The id is dropped again when the record is evicted (see
# _evict_old_tests): without that, every cancelled test left its id in
# this set forever, a slow leak on a long-running server.
cancelled_tests: set[str] = set()
# The in-memory history is never persisted, so cap it to avoid unbounded
# memory growth on a long-running server.
MAX_STORED_TESTS = 100
# The executor has max_workers=2; this bounds how many tests may be queued or
# running at once so rapid-fire start requests cannot pile up indefinitely.
# Kept at 4 (2 running + 2 queued): with 8 active tests the last one could
# wait behind ~3 sequential batches of 60-120 s tests plus its own run,
# reaching the frontend's 10-minute poll deadline even though nothing
# failed. At 4 the worst case is about 6 minutes including the run.
MAX_ACTIVE_TESTS = 4
# Seconds a rejected client should wait before retrying; sent as the
# Retry-After header on 429 responses (RFC 7231 §7.1.3).
RETRY_AFTER_SECONDS = 30
ACTIVE_STATUSES = {"pending", "running"}
# A record in one of these states is finished for good: no later update
# may change it (see _update_test).
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
# A speed test normally takes 60-120 s and the frontend stops polling
# after 10 minutes, but nothing bounded the server-side run: a hung test
# stayed pending/running forever, and active records are never evicted,
# so it permanently consumed one of the MAX_ACTIVE_TESTS slots. 300 s
# sits inside the frontend's 10-minute poll deadline.
SPEED_TEST_TIMEOUT_SECONDS = 300


def _save_history() -> None:
    """Persist the in-memory records so a restart does not wipe history.

    Caller must hold speed_tests_lock. Best-effort and atomic (temp file
    + os.replace): a read-only folder or a crash mid-save must never break
    the request that triggered the save, and must never leave a
    half-written file behind. Records are JSON-plain (str/int/dict/None),
    so they serialize as-is.
    """
    payload = json.dumps(list(speed_tests.values()), indent=2)
    tmp = HISTORY_FILE.with_name(f".{HISTORY_FILE.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, HISTORY_FILE)
    except OSError:
        pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _now_iso() -> str:
    """Current UTC time as an ISO 8601 string for record timestamps."""
    return datetime.now(timezone.utc).isoformat()


def _sanitize_timestamp(value: Any) -> str | None:
    """Keep a history-file timestamp only if it is a string.

    A hand-edited history file can carry a number, a list, or any
    other JSON value here; the API schema expects a string, so
    anything else would 500 the status endpoint for that record.
    The format itself is not validated — a bad string still parses
    as a string and the frontend skips dates it cannot parse. A
    blank string is no timestamp at all, though: kept as-is it also
    blocked the load-time stamp that gives every finished record a
    finished_at, leaving a completed record with finished_at=" ".
    A padded timestamp (" 2026-... ") is kept trimmed for the same
    reason: the browser's Date parser rejects the padded form as an
    Invalid Date, so the past-tests list silently dropped its time.
    An absurdly long string is not a timestamp either (an ISO 8601
    value is a few dozen characters): kept as-is, a megabyte-long
    "timestamp" was served whole in every status/history response
    and re-saved on every save, pushing the history file past its
    load-time size cap so the next restart dropped the whole
    history — the same trap the error/server-text bounds close.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    return value if len(value) <= 64 else None


def _sanitize_progress(value: Any) -> int:
    """Clamp a history-file progress value to a 0-100 percentage.

    The history file is hand-editable: a value outside the range, a
    float, or a bool (a bool is an int subclass) used to load as-is and
    reach the API even though progress is a percentage. An integral
    float (50.0, as another JSON writer may emit) is still a real
    percentage, though: it used to fall to 0, so a failed record that
    stopped halfway reloaded at 0%. Keep it; a non-integral float,
    NaN, and infinity are not percentages and still become 0.
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, float):
        if not value.is_integer():
            return 0
        value = int(value)
    if not isinstance(value, int):
        return 0
    return max(0, min(100, value))


def _sanitize_error(value: Any) -> str | None:
    """Normalise a history-file error the way the API schema does.

    The schema trims, bounds, and surrogate-replaces the error only
    on the way out, so a hand-edited history file's megabyte-long
    (or blank, or lone-surrogate) error was stored and re-saved
    verbatim on every save: a few such records pushed the history
    file past its load-time size cap, and the next restart then
    dropped the whole history. Apply the same normalisation at
    load, like the result/progress/timestamp sanitizers above, so
    what is stored is what the API would have served anyway.
    """
    if not isinstance(value, str):
        return None
    return re.sub(r"[\ud800-\udfff]", "�", value).strip()[:500].strip() or None


def _sanitize_result(value: Any) -> dict[str, Any] | None:
    """Return a history-file result only if it fits the API schema.

    A result dict with a non-numeric field passed the old "is it a
    dict" check, loaded fine, and then 500d the status endpoint when
    the response model rejected it. Validate it like the API does and
    drop it when it does not fit, so one bad record cannot break its
    own endpoint.
    """
    if not isinstance(value, dict):
        return None
    try:
        # The schema also rejects negative and non-finite metrics:
        # json.loads accepts NaN/Infinity literals, so a hand-edited
        # history file can carry them, and they are not valid JSON for
        # the browser's response.json() either.
        return SpeedTestResult(**value).model_dump()
    except ValidationError:
        return None


def _load_history() -> None:
    """Restore persisted records at startup; in-flight tests cannot resume.

    A record that was pending/running when the server stopped has no
    thread behind it any more, so it is marked failed with a clear message
    instead of staying active forever (active records are never evicted
    and count toward MAX_ACTIVE_TESTS). A missing, corrupt, or
    wrong-shaped file falls back to an empty history.
    """
    try:
        # Read one byte past the cap so an oversized file is detected
        # without reading it whole (a stat-then-read check would race
        # a file still being written or replaced).
        with HISTORY_FILE.open("rb") as history_stream:
            payload = history_stream.read(MAX_HISTORY_FILE_BYTES + 1)
        raw = (
            None
            if len(payload) > MAX_HISTORY_FILE_BYTES
            # utf-8-sig, not utf-8: the history file is hand-editable,
            # and Windows editors (Notepad, PowerShell Out-File) save
            # UTF-8 with a byte-order mark. Plain utf-8 keeps the BOM
            # as a leading U+FEFF, json.loads rejects it, and the
            # whole history silently fell back to empty after a
            # hand-edit. utf-8-sig strips a BOM when present and
            # decodes plain UTF-8 unchanged.
            else json.loads(payload.decode("utf-8-sig"))
        )
    except (OSError, ValueError, RecursionError):
        # RecursionError too: a hand-edited file nested thousands of
        # levels deep ("[[[[...]]]]") blows the JSON decoder's stack
        # instead of raising ValueError, and used to crash startup
        # rather than fall back to an empty history like other
        # corrupt files.
        raw = None
    if not isinstance(raw, list):
        # "Falls back to an empty history" must also hold on an
        # in-process lifespan restart, where the store still holds the
        # previous run's records: returning early left them in place,
        # so a deleted/corrupt history file resurrected its records
        # (and the next _save_history() rewrote them to disk). The
        # cancelled markers belong to those records, so they go too.
        with speed_tests_lock:
            speed_tests.clear()
            cancelled_tests.clear()
        return
    with speed_tests_lock:
        speed_tests.clear()
        # Collect newest-first until the cap is full of usable records:
        # slicing the last MAX_STORED_TESTS raw entries first meant junk
        # or duplicate entries at the end of a hand-edited file crowded
        # out older valid records even though the cap was never reached,
        # and a duplicated id kept its first (oldest) position in the
        # history order while carrying the newest record's data.
        loaded: dict[str, dict[str, Any]] = {}
        for item in reversed(raw):
            if len(loaded) >= MAX_STORED_TESTS:
                break
            if not isinstance(item, dict):
                continue
            test_id = item.get("test_id")
            status = item.get("status")
            # An empty, whitespace-only, or slash-containing id loads
            # but can never be reached through /status/{test_id} (a
            # browser strips the trailing spaces from the poll URL, so
            # it asks for /status/ and 404s); skip it like other
            # unusable hand-edited records instead of listing a
            # history entry that always 404s. A padded id (" pad ")
            # is the same trap — the trailing space is stripped, so
            # the lookup asks for a different id — and so are "?",
            # "#", and "\\", which a URL parser reads as the query,
            # fragment, and path separator, truncating the id before
            # it ever reaches the server. A dot-segment id ("." or
            # "..") is normalised away by the URL parser entirely
            # (the poll asks for /status/ or /api/speedtest/), and a
            # "%" id is percent-decoded by the server before lookup
            # ("a%2Fb" is looked up as "a/b", "%2e%2e" is even
            # normalised as ".."), so neither can ever match the
            # stored id either. A tab/newline/carriage-return inside
            # the id is stripped by the URL parser before the request
            # is even sent ("a\tb" polls /status/ab), and a lone
            # surrogate is encoded as U+FFFD, so those ids can never
            # match either. An absurdly long id (real ids are UUIDs)
            # is the timestamp trap above: served whole in every
            # history response and re-saved until the file passes
            # its load-time size cap and the next restart drops the
            # whole history.
            if (
                not isinstance(test_id, str)
                or not test_id.strip()
                or test_id != test_id.strip()
                or len(test_id) > 200
                or test_id in {".", ".."}
                or any(char in test_id for char in "/?#\\%\t\n\r")
                or re.search(r"[\ud800-\udfff]", test_id)
                or status not in {
                    "pending",
                    "running",
                    "completed",
                    "failed",
                    "cancelled",
                }
            ):
                continue
            if test_id in loaded:
                # A newer record with this id was already collected.
                continue
            record: dict[str, Any] = {
                "test_id": test_id,
                "status": status,
                # A hand-edited history file can carry a progress outside
                # 0-100 (or a bool/non-integral float, which is not a
                # percentage): it used to load as-is and reach the API,
                # even though progress is a percentage. Clamp it;
                # anything unusable becomes 0.
                "progress": _sanitize_progress(item.get("progress")),
                # Same class of problem for the result: a dict with a
                # non-numeric field passed the old "is it a dict" check,
                # loaded fine, and then 500d the status endpoint when
                # the response model rejected it. Validate it like the
                # API does and drop it when it does not fit, so one
                # bad record cannot break its own endpoint — the
                # frontend already handles a completed test with no
                # result. Numeric strings still coerce, as they do
                # through the API.
                "result": _sanitize_result(item.get("result")),
                "error": _sanitize_error(item.get("error")),
                "started_at": _sanitize_timestamp(item.get("started_at")),
                "finished_at": _sanitize_timestamp(item.get("finished_at")),
            }
            if status in ACTIVE_STATUSES:
                record["status"] = "failed"
                record["error"] = "Server restarted while this test was running."
            if record["status"] in TERMINAL_STATUSES and record.get("finished_at") is None:
                # A finished record with no finish time contradicts the
                # schema's contract (finished_at is when it reached a
                # terminal state): a hand-edited history file can carry
                # a completed/failed/cancelled record with finished_at
                # missing, and only the restart-failed path above used
                # to stamp one. Stamp it here so every finished record
                # loaded from disk carries one — the stamp-once logic
                # in _update_test can never repair a finished record.
                record["finished_at"] = _now_iso()
            if status == "completed":
                # Only the history-file path can produce a completed
                # record below 100% (every live path sets 100 on
                # completion); normalise it so the status endpoint
                # never reports a finished test at 50%. Only a real
                # numeric progress counts: a bool or other unusable
                # value still sanitises to 0, as the load test pins.
                raw_progress = item.get("progress")
                if isinstance(raw_progress, (int, float)) and not isinstance(raw_progress, bool):
                    record["progress"] = 100
            loaded[test_id] = record
        # Restore oldest-to-newest order for the history endpoint and
        # for eviction, which both rely on insertion order.
        for test_id, record in reversed(loaded.items()):
            speed_tests[test_id] = record
        # Rebuild the cancelled markers from what actually loaded: a
        # stale marker for a record that is no longer in the file
        # leaked for the life of the process, while a loaded cancelled
        # record needs its marker so a still-queued job does not start
        # a test the user already cancelled (see _run_speed_test_job).
        cancelled_tests.clear()
        cancelled_tests.update(
            test_id
            for test_id, record in speed_tests.items()
            if record["status"] == "cancelled"
        )
        # Persist the load-time repairs (restart-failed status, the
        # finished_at stamp, normalised progress): without this the
        # file still said "running", so the next restart re-ran the
        # repair and moved finished_at to that restart's time.
        _save_history()


def _update_test(test_id: str, **changes: Any) -> None:
    with speed_tests_lock:
        # A cancelled test stays cancelled: the background job's thread
        # cannot be stopped, so without this its next progress update
        # would resurrect the record as "running" (and eventually
        # "completed") after the user cancelled it.
        if test_id in cancelled_tests:
            return
        # The record may have been evicted after the job's last check
        # (a cancelled record is inactive, so it is evictable while its
        # thread is still running): ignore the update instead of
        # raising KeyError out of the background thread.
        test = speed_tests.get(test_id)
        if test is None:
            return
        # A finished record must stay finished: after a timeout the
        # orphan thread keeps running and its progress callbacks used
        # to creep a failed record's progress up (to 100) even though
        # the test had already failed — the stored record then
        # disagreed with what the frontend had shown. The same guard
        # covers a completed record's late callbacks and doubles the
        # cancelled-tests check above.
        if test["status"] in TERMINAL_STATUSES:
            return
        # A record that reaches a terminal state is finished for good:
        # stamp when it finished so the history can say when a past
        # test ran. Only stamp once — a second terminal update (from
        # a late callback that slipped past the guard above) must not
        # move the finish time.
        if changes.get("status") in TERMINAL_STATUSES and test.get("finished_at") is None:
            changes["finished_at"] = _now_iso()
        test.update(changes)
        _save_history()


def _evict_old_tests() -> None:
    """Drop the oldest stored records, never evicting an active test.

    Caller must hold speed_tests_lock. Evicting a pending/running test
    would make the background job's _update_test() raise KeyError on its
    next progress update, so active tests are skipped; if everything left
    is active, eviction stops instead of breaking an in-flight test.
    """
    while len(speed_tests) > MAX_STORED_TESTS:
        for test_id, test in speed_tests.items():
            if test["status"] not in ACTIVE_STATUSES:
                del speed_tests[test_id]
                # The record is gone, so its cancelled marker must go
                # too: _update_test() uses this set to ignore a
                # cancelled job's late updates, and once the record is
                # evicted there is nothing left to protect — keeping
                # the id would leak one entry per cancelled test for
                # the life of the server.
                cancelled_tests.discard(test_id)
                break
        else:
            break


def _run_speed_test_job(test_id: str) -> None:
    # Cancelled while still queued behind the executor's two workers:
    # do not start a speed test nobody is waiting for. The same goes
    # for a record that was evicted while queued (only a cancelled
    # record can be evicted while its job is still pending): without
    # this, pruning the cancelled marker on eviction would let the job
    # run a full test whose result has nowhere to go.
    with speed_tests_lock:
        if test_id in cancelled_tests or test_id not in speed_tests:
            return
    try:
        _update_test(test_id, status="running", progress=10)
        # Run the test on its own single-worker pool so a hung run can be
        # abandoned: future.result(timeout=...) only returns control to us,
        # it does not stop the thread, so the pool is shut down without
        # waiting and the orphan thread finishes on its own.
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(
                run_speed_test,
                progress_callback=lambda progress: _update_test(test_id, progress=progress),
            )
            try:
                result = future.result(timeout=SPEED_TEST_TIMEOUT_SECONDS)
            except TimeoutError:
                _update_test(test_id, status="failed", error="Speed test timed out.")
                return
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        _update_test(
            test_id,
            status="completed",
            progress=100,
            result=result,
            error=None,
        )
    except Exception as exc:
        _update_test(test_id, status="failed", error=str(exc))


@app.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"app_name": APP_NAME},
    )


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "app": APP_NAME}


@app.post("/api/speedtest/start", response_model=SpeedTestStartResponse)
def start_speedtest() -> dict[str, str]:
    with speed_tests_lock:
        active = sum(
            1 for test in speed_tests.values() if test["status"] in ACTIVE_STATUSES
        )
        if active >= MAX_ACTIVE_TESTS:
            raise HTTPException(
                status_code=429,
                detail="Too many active speed tests. Wait for one to finish and retry.",
                # Tell the client when it may retry instead of leaving it
                # to poll the endpoint blindly (RFC 7231 §7.1.3).
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            )
        test_id = str(uuid4())
        speed_tests[test_id] = {
            "test_id": test_id,
            "status": "pending",
            "progress": 0,
            "result": None,
            "error": None,
            "started_at": _now_iso(),
            "finished_at": None,
        }
        # Dicts preserve insertion order: drop the oldest records first,
        # but never evict an active test (see _evict_old_tests).
        _evict_old_tests()
        _save_history()

    try:
        executor.submit(_run_speed_test_job, test_id)
    except RuntimeError:
        # Pool shut down (e.g. during reload/restart): drop the record
        # instead of leaving it "pending" forever — pending counts toward
        # MAX_ACTIVE_TESTS and is never evicted, so it would permanently
        # consume one active slot and one history slot.
        with speed_tests_lock:
            speed_tests.pop(test_id, None)
            _save_history()
        raise HTTPException(
            status_code=503,
            detail="Speed test service is shutting down. Please try again.",
        )
    return {"test_id": test_id, "status": "started"}


@app.post("/api/speedtest/cancel/{test_id}", response_model=SpeedTestStatus)
def cancel_speedtest(test_id: str) -> dict[str, Any]:
    # A test takes 60-120 s and the frontend polls for up to 10 minutes;
    # until now there was no way to stop one short of its timeout. The
    # background thread cannot be killed, so cancelling marks the record
    # and the job's later updates are ignored (see _update_test); a
    # queued job never starts (see _run_speed_test_job). A finished test
    # cannot be cancelled: 409, not a silent no-op, so the client knows
    # the result it already has stands.
    with speed_tests_lock:
        test = speed_tests.get(test_id)
        if test is None:
            raise HTTPException(status_code=404, detail="Speed test not found")
        if test["status"] not in ACTIVE_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"Speed test is already {test['status']} and cannot be cancelled.",
            )
        cancelled_tests.add(test_id)
        test.update(
            status="cancelled",
            progress=test["progress"],
            error="Cancelled by user.",
            finished_at=_now_iso(),
        )
        _save_history()
        return dict(test)


@app.get("/api/speedtest/status/{test_id}", response_model=SpeedTestStatus)
def speedtest_status(test_id: str) -> dict[str, Any]:
    with speed_tests_lock:
        test = speed_tests.get(test_id)
        if test is None:
            raise HTTPException(status_code=404, detail="Speed test not found")
        return dict(test)


@app.get("/api/speedtest/history", response_model=list[SpeedTestStatus])
def speedtest_history() -> list[dict[str, Any]]:
    # History is persisted to disk, but until now the only read path was
    # polling one status URL at a time: past results were unreachable
    # without opening the history file. Newest first, under the same
    # lock as the other endpoints; copies, so callers cannot mutate
    # the store.
    with speed_tests_lock:
        return [dict(test) for test in reversed(list(speed_tests.values()))]
