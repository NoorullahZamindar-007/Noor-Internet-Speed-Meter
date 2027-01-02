import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture(autouse=True)
def _clear_speed_tests(monkeypatch, tmp_path):
    # Tests share the module-global speed_tests store; without this a
    # test asserting on initial/empty state can see records left by an
    # earlier test, depending on order or on running a subset.
    import app.main as main_module

    main_module.speed_tests.clear()
    main_module.cancelled_tests.clear()
    # History is saved on every record change: point it at a temp file
    # so test runs never write into the repo (and never read a real
    # history file left by a previous run).
    monkeypatch.setattr(main_module, "HISTORY_FILE", tmp_path / "speedtest_history.json")
    yield
    main_module.speed_tests.clear()
    main_module.cancelled_tests.clear()


client = TestClient(app)  
 
 
def test_health() -> None: 
    response = client.get("/api/health")  

    assert response.status_code == 200 
    assert response.json() == {"status": "ok", "app": "Noor Internet Speed Meter"} 


def test_lifespan_shutdown_releases_executor_threads(monkeypatch) -> None:
    # The shutdown half of the app lifespan had no coverage: the app is
    # supposed to release the pool's threads on shutdown so reloads and
    # restarts do not leak threads or delay worker exit. Swap in a
    # recording stand-in so the real pool (shared by the other tests)
    # is untouched; entering the TestClient runs startup, leaving it
    # runs shutdown.
    import app.main as main_module

    calls: dict[str, object] = {}

    class _RecordingExecutor:
        def shutdown(self, wait: bool = False, cancel_futures: bool = False) -> None:
            calls.update(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr(main_module, "executor", _RecordingExecutor())
    with TestClient(app):
        pass
    assert calls == {"wait": False, "cancel_futures": True}


def test_start_works_after_lifespan_restart(monkeypatch) -> None:
    # Shutdown kills the executor pool; a second lifespan in the same
    # process used to leave the start endpoint permanently 503ing.
    from concurrent.futures import ThreadPoolExecutor

    import app.main as main_module

    monkeypatch.setattr(main_module, "executor", ThreadPoolExecutor(max_workers=2))
    monkeypatch.setattr(
        "app.main.run_speed_test",
        lambda progress_callback=None: {
            "download_mbps": 50.25,
            "upload_mbps": 12.75,
            "ping_ms": 23.5,
            "server_name": "Example Server",
            "server_location": "City, Country",
        },
    )
    with TestClient(app):
        pass
    with TestClient(app) as restarted:
        response = restarted.post("/api/speedtest/start")
    assert response.status_code == 200
    assert response.json()["status"] == "started"


def test_start_speedtest(monkeypatch) -> None:
    def fake_run_speed_test(progress_callback=None):
        if progress_callback:
            progress_callback(100)
        return {
            "download_mbps": 50.25,  
            "upload_mbps": 12.75,
            "ping_ms": 23.5, 
            "server_name": "Example Server",
            "server_location": "City, Country",
        } 

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)

    response = client.post("/api/speedtest/start")

    assert response.status_code == 200
    data = response.json()
    assert data["test_id"]   
    assert data["status"] == "started"


def test_start_then_status_completes(monkeypatch) -> None:
    import app.main as main_module

    def fake_run_speed_test(progress_callback=None):
        if progress_callback:
            progress_callback(100)
        return {
            "download_mbps": 50.25,
            "upload_mbps": 12.75,
            "ping_ms": 23.5,
            "server_name": "Example Server",
            "server_location": "City, Country",
        }

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    # Run the background job inline so the test finishes before we poll.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    test_id = client.post("/api/speedtest/start").json()["test_id"]

    response = client.get(f"/api/speedtest/status/{test_id}")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "completed"
    assert data["progress"] == 100
    assert data["result"]["download_mbps"] == 50.25
    assert data["result"]["upload_mbps"] == 12.75
    assert data["result"]["ping_ms"] == 23.5


def test_failed_speedtest_is_reported_with_its_error(monkeypatch) -> None:
    import app.main as main_module

    # Every API test used a succeeding fake, so the except branch that
    # lands a failed run with its error had zero coverage.
    def fake_run_speed_test(progress_callback=None):
        raise RuntimeError("boom")

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    # Run the background job inline so the test finishes before we poll.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    test_id = client.post("/api/speedtest/start").json()["test_id"]

    response = client.get(f"/api/speedtest/status/{test_id}")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "failed"
    assert data["error"] == "boom"


def test_hung_speedtest_fails_after_timeout(monkeypatch) -> None:
    import time

    import app.main as main_module

    # Nothing bounded how long run_speed_test could block, so a hung run
    # stayed pending/running forever and permanently consumed an active
    # slot. The job must fail it once the watchdog fires.
    def fake_run_speed_test(progress_callback=None):
        time.sleep(0.5)
        return {"download_mbps": 1.0, "upload_mbps": 1.0, "ping_ms": 1.0}

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    monkeypatch.setattr(main_module, "SPEED_TEST_TIMEOUT_SECONDS", 0.05)
    # Run the background job inline so the test finishes before we poll.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    test_id = client.post("/api/speedtest/start").json()["test_id"]

    response = client.get(f"/api/speedtest/status/{test_id}")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "failed"
    assert data["error"] == "Speed test timed out."


def test_history_endpoint_lists_past_tests_newest_first(monkeypatch) -> None:
    import app.main as main_module

    def fake_run_speed_test(progress_callback=None):
        if progress_callback:
            progress_callback(100)
        return {
            "download_mbps": 50.25,
            "upload_mbps": 12.75,
            "ping_ms": 23.5,
            "server_name": "Example Server",
            "server_location": "City, Country",
        }

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    # Run the background job inline so the tests finish before we list.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    # Empty history lists nothing, and a failed run is listed too —
    # history is the record of what happened, not only successes.
    assert client.get("/api/speedtest/history").json() == []

    first_id = client.post("/api/speedtest/start").json()["test_id"]
    second_id = client.post("/api/speedtest/start").json()["test_id"]

    response = client.get("/api/speedtest/history")
    assert response.status_code == 200
    data = response.json()
    assert [item["test_id"] for item in data] == [second_id, first_id]
    assert all(item["status"] == "completed" for item in data)
    assert data[0]["result"]["download_mbps"] == 50.25


def test_unknown_speedtest_id_returns_404() -> None: 
    response = client.get("/api/speedtest/status/not-a-real-id") 

    assert response.status_code == 404


def test_home_exposes_progressbar_and_live_status_for_assistive_tech() -> None:
    response = client.get("/")

    assert response.status_code == 200
    html = response.text
    # The progress track must identify as a progressbar with a valid range so
    # screen readers can report it, not just see a generic div.
    assert 'role="progressbar"' in html
    assert 'aria-valuemin="0"' in html
    assert 'aria-valuemax="100"' in html
    assert 'aria-valuenow="0"' in html
    # Status changes (running/completed/failed) should be announced.
    assert 'id="statusText"' in html
    assert 'aria-live="polite"' in html
    # Past tests are listed on the page, filled in from the history
    # endpoint by the frontend script.
    assert 'id="historyList"' in html
    assert 'id="historyEmpty"' in html
    # The past-tests chart is a canvas (labelled, not read aloud — the
    # list above stays the accessible record).
    assert 'id="historyChart"' in html
    assert 'role="img"' in html
    assert 'id="historyChartLegend"' in html


def test_home_static_assets_serve() -> None:
    # The page links its stylesheet and script from /static: if either
    # file goes missing the page still returns 200 (and the home test
    # above still passes) while rendering unstyled and inert, so assert
    # the assets themselves serve.
    css = client.get("/static/css/styles.css")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert ".progress-bar" in css.text
    js = client.get("/static/js/app.js")
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]
    assert "loadHistory" in js.text


def test_speedtest_history_is_capped(monkeypatch) -> None:
    import app.main as main_module

    def fake_run_speed_test(progress_callback=None):
        if progress_callback:
            progress_callback(100)
        return {
            "download_mbps": 50.25,
            "upload_mbps": 12.75,
            "ping_ms": 23.5,
            "server_name": "Example Server",
            "server_location": "City, Country",
        }

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    monkeypatch.setattr(main_module, "MAX_STORED_TESTS", 3)
    # Run jobs inline so they finish; only finished records are evicted.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    ids = [client.post("/api/speedtest/start").json()["test_id"] for _ in range(5)]
    assert len(main_module.speed_tests) == 3
    # The two oldest records were evicted.
    assert ids[0] not in main_module.speed_tests
    assert ids[1] not in main_module.speed_tests
    assert client.get(f"/api/speedtest/status/{ids[0]}").status_code == 404


def test_start_returns_429_when_active_tests_full(monkeypatch) -> None:
    import app.main as main_module

    monkeypatch.setattr(main_module, "MAX_ACTIVE_TESTS", 2)
    monkeypatch.setattr(main_module, "MAX_STORED_TESTS", 100)
    main_module.speed_tests.clear()
    try:
        main_module.speed_tests["running-1"] = {
            "test_id": "running-1", "status": "running", "progress": 50,
            "result": None, "error": None,
        }
        main_module.speed_tests["pending-1"] = {
            "test_id": "pending-1", "status": "pending", "progress": 0,
            "result": None, "error": None,
        }
        response = client.post("/api/speedtest/start")
        assert response.status_code == 429
    finally:
        main_module.speed_tests.clear()


def test_429_response_includes_retry_after(monkeypatch) -> None:
    import app.main as main_module

    monkeypatch.setattr(main_module, "MAX_ACTIVE_TESTS", 2)
    monkeypatch.setattr(main_module, "MAX_STORED_TESTS", 100)
    main_module.speed_tests.clear()
    try:
        main_module.speed_tests["running-1"] = {
            "test_id": "running-1", "status": "running", "progress": 50,
            "result": None, "error": None,
        }
        main_module.speed_tests["pending-1"] = {
            "test_id": "pending-1", "status": "pending", "progress": 0,
            "result": None, "error": None,
        }
        response = client.post("/api/speedtest/start")
        assert response.status_code == 429
        # The client should be told when it may retry (RFC 7231 §7.1.3).
        assert response.headers["retry-after"] == "30"
    finally:
        main_module.speed_tests.clear()


def test_history_eviction_preserves_active_tests(monkeypatch) -> None:
    import app.main as main_module

    monkeypatch.setattr(main_module, "MAX_STORED_TESTS", 3)
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: None)
    main_module.speed_tests.clear()
    try:
        main_module.speed_tests["old-completed"] = {
            "test_id": "old-completed", "status": "completed", "progress": 100,
            "result": None, "error": None,
        }
        main_module.speed_tests["active-running"] = {
            "test_id": "active-running", "status": "running", "progress": 50,
            "result": None, "error": None,
        }
        client.post("/api/speedtest/start")
        client.post("/api/speedtest/start")
        assert len(main_module.speed_tests) == 3
        # The finished record was evicted, but the in-flight test's record
        # survives so its background job can keep updating it.
        assert "old-completed" not in main_module.speed_tests
        assert "active-running" in main_module.speed_tests
        assert client.get("/api/speedtest/status/active-running").status_code == 200
    finally:
        main_module.speed_tests.clear()


def test_eviction_stops_when_every_record_is_active(monkeypatch) -> None:
    import app.main as main_module

    # Evicting a pending/running test would break its background job's
    # next update, so _evict_old_tests must stop instead of dropping
    # an in-flight test when nothing evictable is left — even though
    # the store is already over the cap.
    monkeypatch.setattr(main_module, "MAX_STORED_TESTS", 2)
    main_module.speed_tests.clear()
    try:
        for index in range(3):
            main_module.speed_tests[f"active-{index}"] = {
                "test_id": f"active-{index}", "status": "running", "progress": 10,
                "result": None, "error": None,
            }
        with main_module.speed_tests_lock:
            main_module._evict_old_tests()
        assert len(main_module.speed_tests) == 3
        for index in range(3):
            assert f"active-{index}" in main_module.speed_tests
    finally:
        main_module.speed_tests.clear()


def test_update_for_cancelled_test_is_ignored() -> None:
    import app.main as main_module

    # The background thread cannot be stopped, so a cancelled job's
    # late progress update must not resurrect its record as "running"
    # (and eventually "completed") after the user cancelled it.
    main_module.speed_tests.clear()
    main_module.cancelled_tests.clear()
    try:
        main_module.speed_tests["cancelled-1"] = {
            "test_id": "cancelled-1", "status": "cancelled", "progress": 50,
            "result": None, "error": "Cancelled by user.",
        }
        main_module.cancelled_tests.add("cancelled-1")
        main_module._update_test("cancelled-1", status="running", progress=75)
        record = main_module.speed_tests["cancelled-1"]
        assert record["status"] == "cancelled"
        assert record["progress"] == 50
    finally:
        main_module.speed_tests.clear()
        main_module.cancelled_tests.clear()


def test_save_history_tolerates_unwritable_location(monkeypatch, tmp_path) -> None:
    import app.main as main_module

    # History is saved on every record change, so a save that raises
    # would 500 the request that triggered it: an unwritable history
    # location must be skipped silently, like the corrupt-file fallback
    # on load. Here the history file's parent path is a file, so the
    # temp-file write raises OSError.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a folder")
    monkeypatch.setattr(main_module, "HISTORY_FILE", blocker / "speedtest_history.json")
    main_module.speed_tests["some-test"] = {
        "test_id": "some-test", "status": "completed", "progress": 100,
        "result": None, "error": None,
    }
    try:
        main_module._save_history()
    finally:
        main_module.speed_tests.clear()
    assert not (blocker / "speedtest_history.json").exists()


def test_cancel_pending_speedtest_returns_cancelled(monkeypatch) -> None:
    import app.main as main_module

    # The job never runs (executor mocked to a no-op): cancelling a
    # pending test must still land it as cancelled, not leave it pending.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: None)

    test_id = client.post("/api/speedtest/start").json()["test_id"]

    response = client.post(f"/api/speedtest/cancel/{test_id}")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "cancelled"
    assert data["error"] == "Cancelled by user."
    assert client.get(f"/api/speedtest/status/{test_id}").json()["status"] == "cancelled"


def test_cancel_unknown_speedtest_returns_404() -> None:
    response = client.post("/api/speedtest/cancel/not-a-real-id")

    assert response.status_code == 404


def test_cancel_completed_speedtest_returns_409(monkeypatch) -> None:
    import app.main as main_module

    def fake_run_speed_test(progress_callback=None):
        if progress_callback:
            progress_callback(100)
        return {
            "download_mbps": 50.25,
            "upload_mbps": 12.75,
            "ping_ms": 23.5,
            "server_name": "Example Server",
            "server_location": "City, Country",
        }

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    # Run the background job inline so the test finishes before we cancel.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    test_id = client.post("/api/speedtest/start").json()["test_id"]
    assert client.get(f"/api/speedtest/status/{test_id}").json()["status"] == "completed"

    response = client.post(f"/api/speedtest/cancel/{test_id}")

    assert response.status_code == 409
    assert "already completed" in response.json()["detail"]


def test_cancelled_test_is_not_overwritten_by_late_job_update(monkeypatch) -> None:
    import app.main as main_module

    # The background thread cannot be stopped, so a job that starts
    # after the cancel (or was already running) must not resurrect the
    # record as "running" and then "completed".
    def fake_run_speed_test(progress_callback=None):
        if progress_callback:
            progress_callback(100)
        return {
            "download_mbps": 50.25,
            "upload_mbps": 12.75,
            "ping_ms": 23.5,
            "server_name": "Example Server",
            "server_location": "City, Country",
        }

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: None)

    test_id = client.post("/api/speedtest/start").json()["test_id"]
    assert client.post(f"/api/speedtest/cancel/{test_id}").status_code == 200

    # The queued job finally runs — after the cancel.
    main_module._run_speed_test_job(test_id)

    data = client.get(f"/api/speedtest/status/{test_id}").json()
    assert data["status"] == "cancelled"
    assert data["error"] == "Cancelled by user."
    assert data["result"] is None


def test_evicted_cancelled_test_is_pruned_from_cancelled_set(monkeypatch) -> None:
    import app.main as main_module

    # A cancelled id used to stay in cancelled_tests forever after its
    # record was evicted: one leaked set entry per cancelled test for
    # the life of the server.
    monkeypatch.setattr(main_module, "MAX_STORED_TESTS", 1)
    main_module.speed_tests.clear()
    main_module.cancelled_tests.clear()
    try:
        main_module.speed_tests["cancelled-1"] = {
            "test_id": "cancelled-1", "status": "cancelled", "progress": 50,
            "result": None, "error": "Cancelled by user.",
        }
        main_module.cancelled_tests.add("cancelled-1")
        main_module.speed_tests["completed-1"] = {
            "test_id": "completed-1", "status": "completed", "progress": 100,
            "result": None, "error": None,
        }
        with main_module.speed_tests_lock:
            main_module._evict_old_tests()
        assert "cancelled-1" not in main_module.speed_tests
        assert "cancelled-1" not in main_module.cancelled_tests
        assert "completed-1" in main_module.speed_tests
    finally:
        main_module.speed_tests.clear()
        main_module.cancelled_tests.clear()


def test_update_for_evicted_test_is_ignored_not_an_error() -> None:
    import app.main as main_module

    # A cancelled record can be evicted while its background thread is
    # still running; its next progress update must be a no-op, not a
    # KeyError escaping the worker thread.
    main_module._update_test("no-such-test", status="completed", progress=100)
    assert "no-such-test" not in main_module.speed_tests


def test_timed_out_test_ignores_late_progress_from_orphan_thread(monkeypatch) -> None:
    import time

    import app.main as main_module

    # After a timeout the orphan thread keeps running: its progress
    # callbacks used to creep the failed record's progress up to 100
    # even though the test had already failed.
    def fake_run_speed_test(progress_callback=None):
        time.sleep(0.3)
        if progress_callback:
            progress_callback(100)
        return {"download_mbps": 1.0, "upload_mbps": 1.0, "ping_ms": 1.0}

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    monkeypatch.setattr(main_module, "SPEED_TEST_TIMEOUT_SECONDS", 0.05)
    # Run the background job inline so the test finishes before we poll.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    test_id = client.post("/api/speedtest/start").json()["test_id"]

    data = client.get(f"/api/speedtest/status/{test_id}").json()
    assert data["status"] == "failed"
    assert data["error"] == "Speed test timed out."
    assert data["progress"] == 10

    # Let the orphan thread finish and report its late progress.
    time.sleep(0.5)
    data = client.get(f"/api/speedtest/status/{test_id}").json()
    assert data["status"] == "failed"
    assert data["progress"] == 10
    assert data["result"] is None


def test_queued_job_for_evicted_record_does_not_run(monkeypatch) -> None:
    import app.main as main_module

    # A job queued behind the executor whose record was evicted (only a
    # cancelled record can be evicted while pending) must not run a
    # full speed test whose result has nowhere to go.
    called = []
    monkeypatch.setattr(
        "app.main.run_speed_test",
        lambda progress_callback=None: called.append(True) or {"download_mbps": 1.0},
    )
    main_module._run_speed_test_job("no-such-test")
    assert called == []


def test_completed_history_survives_restart(monkeypatch) -> None:
    import app.main as main_module

    def fake_run_speed_test(progress_callback=None):
        if progress_callback:
            progress_callback(100)
        return {
            "download_mbps": 50.25,
            "upload_mbps": 12.75,
            "ping_ms": 23.5,
            "server_name": "Example Server",
            "server_location": "City, Country",
        }

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    # Run the background job inline so the test finishes before we poll.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    test_id = client.post("/api/speedtest/start").json()["test_id"]
    assert client.get(f"/api/speedtest/status/{test_id}").json()["status"] == "completed"

    # Simulate a restart: drop the in-memory records and load from disk.
    main_module.speed_tests.clear()
    main_module._load_history()

    response = client.get(f"/api/speedtest/status/{test_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "completed"
    assert data["result"]["download_mbps"] == 50.25


def test_running_test_is_failed_after_restart() -> None:
    import app.main as main_module

    # A test that was still running when the server stopped has no thread
    # behind it any more: it must come back failed with a clear message,
    # not stay "running" forever and hold an active slot.
    main_module.speed_tests["running-1"] = {
        "test_id": "running-1", "status": "running", "progress": 50,
        "result": None, "error": None,
    }
    main_module._save_history()
    main_module.speed_tests.clear()
    main_module._load_history()

    data = client.get("/api/speedtest/status/running-1").json()
    assert data["status"] == "failed"
    assert data["error"] == "Server restarted while this test was running."
    assert data["progress"] == 50
    # The record is terminal now, so it must carry a finish time:
    # finished_at used to stay None, contradicting the schema's
    # "when it reached a terminal state" contract.
    assert data["finished_at"]


def test_load_history_persists_restart_repairs(monkeypatch) -> None:
    import json

    import app.main as main_module

    # The restart repair used to live only in memory: the file still
    # said "running", so every later restart re-stamped finished_at
    # with its own time and the finish time kept drifting.
    main_module.speed_tests["running-1"] = {
        "test_id": "running-1", "status": "running", "progress": 50,
        "result": None, "error": None,
        "started_at": "2026-12-15T00:00:00+00:00", "finished_at": None,
    }
    main_module._save_history()
    stamps = iter(["2026-12-15T01:00:00+00:00", "2026-12-15T02:00:00+00:00"])
    monkeypatch.setattr(main_module, "_now_iso", lambda: next(stamps))

    main_module.speed_tests.clear()
    main_module._load_history()
    on_disk = json.loads(main_module.HISTORY_FILE.read_text(encoding="utf-8"))
    assert on_disk[0]["status"] == "failed"
    assert on_disk[0]["finished_at"] == "2026-12-15T01:00:00+00:00"

    main_module.speed_tests.clear()
    main_module._load_history()
    assert main_module.speed_tests["running-1"]["finished_at"] == "2026-12-15T01:00:00+00:00"


def test_load_history_without_file_creates_none() -> None:
    import app.main as main_module

    assert not main_module.HISTORY_FILE.exists()
    main_module._load_history()
    assert not main_module.HISTORY_FILE.exists()


def test_terminal_history_record_without_finish_time_gets_one() -> None:
    import app.main as main_module

    # A hand-edited history file can carry a finished record with no
    # finished_at: only the restart-failed path used to stamp one, so
    # a completed/failed/cancelled record loaded as-is and the API
    # returned a finished test with no finish time, contradicting the
    # schema's "when it reached a terminal state" contract.
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "done-1", "status": "completed", "progress": 100,'
        ' "result": null, "error": null,'
        ' "started_at": "2026-12-09T00:00:00+00:00"},'
        ' {"test_id": "fail-1", "status": "failed", "progress": 10,'
        ' "result": null, "error": "boom", "finished_at": null},'
        ' {"test_id": "cx-1", "status": "cancelled", "progress": 50,'
        ' "result": null, "error": "Cancelled by user."}]',
        encoding="utf-8",
    )
    main_module._load_history()

    for test_id in ("done-1", "fail-1", "cx-1"):
        data = client.get(f"/api/speedtest/status/{test_id}").json()
        assert data["status"] in ("completed", "failed", "cancelled")
        assert data["finished_at"]


def test_load_history_sanitises_oversized_and_blank_errors() -> None:
    import json

    import app.main as main_module

    # The schema bounds the error text only on the way out, so a
    # hand-edited history file's huge error was stored and re-saved
    # verbatim on every save — a few such records pushed the file
    # past its load-time size cap and the next restart dropped the
    # whole history. Loading must normalise it like the API does;
    # a blank error is no error text at all.
    main_module.HISTORY_FILE.write_text(
        json.dumps(
            [
                {
                    "test_id": "big-1", "status": "failed", "progress": 10,
                    "result": None, "error": "  " + "E" * 100_000 + "  ",
                    "finished_at": "2026-12-09T00:00:00+00:00",
                },
                {
                    "test_id": "blank-1", "status": "failed", "progress": 10,
                    "result": None, "error": "   ",
                    "finished_at": "2026-12-09T00:00:00+00:00",
                },
            ]
        ),
        encoding="utf-8",
    )
    main_module._load_history()

    assert main_module.speed_tests["big-1"]["error"] == "E" * 500
    assert main_module.speed_tests["blank-1"]["error"] is None
    # The load-time re-save must carry the bounded text, not the
    # original megabyte, or the file stays bloated.
    on_disk = json.loads(main_module.HISTORY_FILE.read_text(encoding="utf-8"))
    assert max(len(record["error"] or "") for record in on_disk) == 500


def test_completed_record_loads_with_full_progress() -> None:
    import app.main as main_module

    # Only a hand-edited history file can carry a completed record
    # below 100% (every live path sets 100 on completion); loading
    # it used to report a finished test at 50%.
    main_module.speed_tests["done-1"] = {
        "test_id": "done-1", "status": "completed", "progress": 50,
        "result": None, "error": None,
    }
    main_module._save_history()
    main_module.speed_tests.clear()
    main_module._load_history()

    data = client.get("/api/speedtest/status/done-1").json()
    assert data["status"] == "completed"
    assert data["progress"] == 100


def test_corrupt_or_wrong_shaped_history_loads_empty() -> None:
    import app.main as main_module

    main_module.HISTORY_FILE.write_text("{not json", encoding="utf-8")
    main_module._load_history()
    assert main_module.speed_tests == {}

    main_module.HISTORY_FILE.write_text('{"not": "a list"}', encoding="utf-8")
    main_module._load_history()
    assert main_module.speed_tests == {}

    # Entries that are not objects, or lack a usable id/status, are
    # skipped instead of crashing the load or landing as bad records.
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "ok-1", "status": "completed", "progress": 100, "result": null, "error": null},'
        ' "junk", {"test_id": 42, "status": "completed"}]',
        encoding="utf-8",
    )
    main_module._load_history()
    assert list(main_module.speed_tests) == ["ok-1"]


def test_history_load_keeps_only_the_newest_records(monkeypatch) -> None:
    import app.main as main_module

    monkeypatch.setattr(main_module, "MAX_STORED_TESTS", 3)
    for i in range(5):
        main_module.speed_tests[f"test-{i}"] = {
            "test_id": f"test-{i}", "status": "completed", "progress": 100,
            "result": None, "error": None,
        }
    main_module._save_history()
    main_module.speed_tests.clear()
    main_module._load_history()

    assert list(main_module.speed_tests) == ["test-2", "test-3", "test-4"]


def test_history_load_cap_counts_usable_records_not_raw_entries(monkeypatch) -> None:
    import app.main as main_module

    # The cap used to slice the last MAX_STORED_TESTS raw entries before
    # filtering, so junk at the end of a hand-edited file crowded out
    # older valid records even though only three usable records existed.
    monkeypatch.setattr(main_module, "MAX_STORED_TESTS", 3)
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "test-0", "status": "completed", "progress": 100,'
        '  "result": null, "error": null},'
        ' {"test_id": "test-1", "status": "completed", "progress": 100,'
        '  "result": null, "error": null},'
        ' {"test_id": "test-2", "status": "completed", "progress": 100,'
        '  "result": null, "error": null},'
        ' "junk", {"test_id": 42, "status": "completed"}]',
        encoding="utf-8",
    )
    main_module._load_history()
    assert list(main_module.speed_tests) == ["test-0", "test-1", "test-2"]

    # A duplicated id keeps the newest record at the newest position:
    # it used to carry the newest data but sit at its first position,
    # so the history order (and eviction order) disagreed with the data.
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "dup-1", "status": "failed", "progress": 10,'
        '  "result": null, "error": "old"},'
        ' {"test_id": "other-1", "status": "completed", "progress": 100,'
        '  "result": null, "error": null},'
        ' {"test_id": "dup-1", "status": "failed", "progress": 20,'
        '  "result": null, "error": "new"}]',
        encoding="utf-8",
    )
    main_module._load_history()
    assert list(main_module.speed_tests) == ["other-1", "dup-1"]
    assert main_module.speed_tests["dup-1"]["error"] == "new"


def test_start_returns_503_when_executor_shut_down(monkeypatch) -> None:
    import app.main as main_module

    # The pool-shutdown branch of start_speedtest had zero coverage: the
    # record must be dropped, not left "pending" forever holding an
    # active slot and a history slot.
    def _boom(fn, *a, **k):
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(main_module.executor, "submit", _boom)

    response = client.post("/api/speedtest/start")

    assert response.status_code == 503
    assert "shutting down" in response.json()["detail"]
    assert main_module.speed_tests == {}


def test_cancel_failed_speedtest_returns_409(monkeypatch) -> None:
    import app.main as main_module

    def fake_run_speed_test(progress_callback=None):
        raise RuntimeError("boom")

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    # Run the background job inline so the test finishes before we cancel.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    test_id = client.post("/api/speedtest/start").json()["test_id"]
    assert client.get(f"/api/speedtest/status/{test_id}").json()["status"] == "failed"

    response = client.post(f"/api/speedtest/cancel/{test_id}")

    assert response.status_code == 409
    assert "already failed" in response.json()["detail"]


def test_history_load_drops_unusable_result_and_clamps_progress() -> None:
    import app.main as main_module

    # A hand-edited history file can hold a result whose fields are not
    # numbers and a progress outside 0-100: both passed the old load
    # checks, and the bad result then 500d the status endpoint on
    # response-model validation. The bad result must be dropped (the
    # frontend already handles a completed test with no result) and the
    # progress clamped, so one bad record cannot break its endpoint.
    # A bool progress is not an int for this purpose, and numeric
    # strings in a good result still coerce, as through the API.
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "bad-1", "status": "completed", "progress": 500,'
        ' "result": {"download_mbps": "abc", "upload_mbps": 1.0, "ping_ms": 1.0,'
        ' "server_name": "s", "server_location": "l"}, "error": null},'
        ' {"test_id": "bool-1", "status": "completed", "progress": true,'
        ' "result": null, "error": null},'
        ' {"test_id": "ok-1", "status": "completed", "progress": 100,'
        ' "result": {"download_mbps": "50.25", "upload_mbps": 12.75, "ping_ms": 23.5,'
        ' "server_name": "Example Server", "server_location": "City, Country"}, "error": null}]',
        encoding="utf-8",
    )
    main_module._load_history()

    bad = client.get("/api/speedtest/status/bad-1")
    assert bad.status_code == 200
    assert bad.json()["status"] == "completed"
    assert bad.json()["progress"] == 100
    assert bad.json()["result"] is None

    assert client.get("/api/speedtest/status/bool-1").json()["progress"] == 0

    ok = client.get("/api/speedtest/status/ok-1")
    assert ok.status_code == 200
    assert ok.json()["result"]["download_mbps"] == 50.25


def test_history_load_drops_negative_metric_result() -> None:
    import app.main as main_module

    # A hand-edited history file can carry a negative metric, which
    # used to load fine and display as "-5.00 Mbps" — the schema had
    # no sign check, so the record passed validation even though the
    # service itself never produces a negative speed or ping. The
    # result must be dropped like any other unusable one.
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "neg-1", "status": "completed", "progress": 100,'
        ' "result": {"download_mbps": -5.0, "upload_mbps": 10.0, "ping_ms": -1.0,'
        ' "server_name": "s", "server_location": "l"}, "error": null}]',
        encoding="utf-8",
    )
    main_module._load_history()

    bad = client.get("/api/speedtest/status/neg-1")
    assert bad.status_code == 200
    assert bad.json()["status"] == "completed"
    assert bad.json()["result"] is None


def test_history_load_drops_non_finite_result() -> None:
    import app.main as main_module

    # NaN and Infinity are not valid JSON: the status endpoint would
    # serialize them as bare NaN/Infinity tokens, which the browser's
    # response.json() rejects,
    # so a completed test with a poisoned result looked like a
    # transient poll failure instead of showing its record. The result
    # must be dropped like any other unusable one (the frontend already
    # handles a completed test with no result). json.loads accepts
    # NaN/Infinity literals, so a hand-edited history file can carry
    # them even though the app itself never writes them.
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "nan-1", "status": "completed", "progress": 100,'
        ' "result": {"download_mbps": NaN, "upload_mbps": 1.0, "ping_ms": 1.0,'
        ' "server_name": "s", "server_location": "l"}, "error": null},'
        ' {"test_id": "inf-1", "status": "completed", "progress": 100,'
        ' "result": {"download_mbps": 1.0, "upload_mbps": Infinity, "ping_ms": 1.0,'
        ' "server_name": "s", "server_location": "l"}, "error": null}]',
        encoding="utf-8",
    )
    main_module._load_history()

    for test_id in ("nan-1", "inf-1"):
        response = client.get(f"/api/speedtest/status/{test_id}")
        assert response.status_code == 200
        assert response.json()["status"] == "completed"
        assert response.json()["result"] is None


def test_result_schema_rejects_infinite_metrics() -> None:
    # Infinity satisfies the schema's ge=0 check, so without an explicit
    # finite guard it passed validation and reached the API as a bare
    # Infinity token (invalid JSON for the browser). The history-load
    # path above used to re-check finiteness by hand; the schema is the
    # API contract, so it must reject it for every metric itself.
    from pydantic import ValidationError

    from app.schemas import SpeedTestResult

    base = {
        "download_mbps": 50.0,
        "upload_mbps": 10.0,
        "ping_ms": 20.0,
        "server_name": "s",
        "server_location": "l",
    }
    assert SpeedTestResult(**base).download_mbps == 50.0
    for field in ("download_mbps", "upload_mbps", "ping_ms"):
        with pytest.raises(ValidationError):
            SpeedTestResult(**{**base, field: float("inf")})


def test_started_test_carries_start_timestamp(monkeypatch) -> None:
    import app.main as main_module

    # The job never runs (executor mocked to a no-op): the record must
    # still carry when it started, and no finish time yet.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: None)

    test_id = client.post("/api/speedtest/start").json()["test_id"]

    data = client.get(f"/api/speedtest/status/{test_id}").json()
    assert data["started_at"]
    assert data["finished_at"] is None


def test_completed_test_carries_finish_timestamp(monkeypatch) -> None:
    import app.main as main_module

    def fake_run_speed_test(progress_callback=None):
        if progress_callback:
            progress_callback(100)
        return {
            "download_mbps": 50.25,
            "upload_mbps": 12.75,
            "ping_ms": 23.5,
            "server_name": "Example Server",
            "server_location": "City, Country",
        }

    monkeypatch.setattr("app.main.run_speed_test", fake_run_speed_test)
    # Run the background job inline so the test finishes before we poll.
    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: fn(*a, **k))

    test_id = client.post("/api/speedtest/start").json()["test_id"]

    data = client.get(f"/api/speedtest/status/{test_id}").json()
    assert data["status"] == "completed"
    assert data["started_at"]
    # The finish time is stamped when the record turns completed, so
    # it must not be earlier than the start.
    assert data["finished_at"] and data["finished_at"] >= data["started_at"]


def test_cancelled_test_carries_finish_timestamp(monkeypatch) -> None:
    import app.main as main_module

    monkeypatch.setattr(main_module.executor, "submit", lambda fn, *a, **k: None)

    test_id = client.post("/api/speedtest/start").json()["test_id"]
    assert client.post(f"/api/speedtest/cancel/{test_id}").status_code == 200

    data = client.get(f"/api/speedtest/status/{test_id}").json()
    assert data["status"] == "cancelled"
    assert data["started_at"]
    assert data["finished_at"] and data["finished_at"] >= data["started_at"]


def test_history_load_keeps_valid_timestamps_and_drops_bad_ones() -> None:
    import app.main as main_module

    # A hand-edited history file can carry a non-string timestamp; the
    # API schema expects a string, so anything else would 500 the
    # status endpoint for that record. Valid strings load as-is.
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "ts-ok", "status": "completed", "progress": 100,'
        ' "result": null, "error": null,'
        ' "started_at": "2026-11-22T02:00:00+00:00",'
        ' "finished_at": "2026-11-22T02:01:30+00:00"},'
        ' {"test_id": "ts-bad", "status": "completed", "progress": 100,'
        ' "result": null, "error": null,'
        ' "started_at": 12345, "finished_at": ["not", "a", "string"]}]',
        encoding="utf-8",
    )
    main_module._load_history()

    ok = client.get("/api/speedtest/status/ts-ok").json()
    assert ok["started_at"] == "2026-11-22T02:00:00+00:00"
    assert ok["finished_at"] == "2026-11-22T02:01:30+00:00"

    bad = client.get("/api/speedtest/status/ts-bad").json()
    assert bad["started_at"] is None
    # The bad finished_at value is dropped, but a finished record still
    # needs a finish time: it is stamped on load (see
    # test_terminal_history_record_without_finish_time_gets_one) rather
    # than kept as the bad value or left missing.
    assert bad["finished_at"]


def test_status_schema_rejects_progress_outside_0_to_100() -> None:
    import pytest

    from app.schemas import SpeedTestStatus
    from pydantic import ValidationError

    # Progress is a percentage: the producers clamp it and history
    # loading clamps it too, but the schema is the API's contract —
    # an out-of-range value must fail validation here instead of
    # reaching a client as "150%".
    with pytest.raises(ValidationError):
        SpeedTestStatus(test_id="x", status="running", progress=150)
    with pytest.raises(ValidationError):
        SpeedTestStatus(test_id="x", status="running", progress=-1)
    assert SpeedTestStatus(test_id="x", status="running", progress=100).progress == 100
    assert SpeedTestStatus(test_id="x", status="pending", progress=0).progress == 0


def test_history_load_skips_unreachable_test_ids() -> None:
    # An empty, whitespace-only, or slash-containing id loaded and
    # listed in history but could never be fetched through
    # /status/{test_id} (always 404): a browser strips the trailing
    # spaces from the poll URL, so it asks for /status/ instead.
    # The same goes for a padded id (the trailing space is stripped,
    # so the lookup asks for a different id) and for "?", "#", and
    # "\\", which a URL parser treats as the query, fragment, and
    # path separator rather than part of the id. A dot-segment id
    # ("." or "..") is normalised away by the URL parser entirely,
    # and a "%" id is percent-decoded by the server before lookup
    # ("a%2Fb" is looked up as "a/b"), so neither can match either.
    import app.main as main_module

    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "a/b", "status": "completed", "progress": 100},'
        ' {"test_id": "", "status": "completed", "progress": 100},'
        ' {"test_id": "   ", "status": "completed", "progress": 100},'
        ' {"test_id": " pad ", "status": "completed", "progress": 100},'
        ' {"test_id": "a?b", "status": "completed", "progress": 100},'
        ' {"test_id": "a#b", "status": "completed", "progress": 100},'
        ' {"test_id": "a\\\\b", "status": "completed", "progress": 100},'
        ' {"test_id": ".", "status": "completed", "progress": 100},'
        ' {"test_id": "..", "status": "completed", "progress": 100},'
        ' {"test_id": "a%2Fb", "status": "completed", "progress": 100},'
        ' {"test_id": "%2e%2e", "status": "completed", "progress": 100},'
        ' {"test_id": "ok-1", "status": "completed", "progress": 100}]',
        encoding="utf-8",
    )
    main_module._load_history()

    assert list(main_module.speed_tests) == ["ok-1"]
    assert client.get("/api/speedtest/status/ok-1").status_code == 200


def test_history_load_keeps_integral_float_progress() -> None:
    # Another JSON writer may emit progress as 50.0: that is still a
    # real percentage, but it used to sanitise to 0, so a failed record
    # that stopped halfway reloaded at 0%. A non-integral float is not
    # a percentage and still becomes 0.
    import app.main as main_module

    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "float-1", "status": "failed", "progress": 50.0},'
        ' {"test_id": "float-2", "status": "failed", "progress": 50.5},'
        ' {"test_id": "float-3", "status": "cancelled", "progress": 150.0}]',
        encoding="utf-8",
    )
    main_module._load_history()

    assert client.get("/api/speedtest/status/float-1").json()["progress"] == 50
    assert client.get("/api/speedtest/status/float-2").json()["progress"] == 0
    assert client.get("/api/speedtest/status/float-3").json()["progress"] == 100


def test_history_load_drops_blank_timestamps_and_stamps_finished_at() -> None:
    # A blank-string timestamp is no timestamp: kept as-is it blocked
    # the load-time stamp, leaving a completed record with
    # finished_at=" " instead of a real finish time.
    import app.main as main_module

    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "blank-ts", "status": "completed", "progress": 100,'
        ' "started_at": "  ", "finished_at": ""}]',
        encoding="utf-8",
    )
    main_module._load_history()

    data = client.get("/api/speedtest/status/blank-ts").json()
    assert data["started_at"] is None
    assert data["finished_at"] and data["finished_at"].strip()


def test_load_history_corrupt_file_clears_stale_store() -> None:
    import app.main as main_module

    # On an in-process lifespan restart the store still holds the
    # previous run's records: a history file deleted or corrupted
    # between runs used to leave them in place (the early return never
    # cleared anything), so the "empty history" fallback only held on
    # a fresh process and the next save rewrote the deleted records.
    main_module.speed_tests["stale-1"] = {
        "test_id": "stale-1", "status": "cancelled", "progress": 10,
        "result": None, "error": "Cancelled by user.",
    }
    main_module.cancelled_tests.add("stale-1")
    main_module.HISTORY_FILE.write_text("{not json", encoding="utf-8")
    main_module._load_history()

    assert main_module.speed_tests == {}
    assert main_module.cancelled_tests == set()
    assert client.get("/api/speedtest/status/stale-1").status_code == 404


def test_load_history_rebuilds_cancelled_markers() -> None:
    import app.main as main_module

    # The cancelled set must mirror the records that actually loaded:
    # a marker for an id no longer in the file leaked forever, and a
    # loaded cancelled record needs its marker so a still-queued job
    # does not start a test the user already cancelled.
    main_module.cancelled_tests.add("gone-1")
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "cancelled-1", "status": "cancelled", "progress": 10},'
        ' {"test_id": "done-1", "status": "completed", "progress": 100}]',
        encoding="utf-8",
    )
    main_module._load_history()

    assert main_module.cancelled_tests == {"cancelled-1"}


def test_result_schema_rejects_bool_metrics_and_progress() -> None:
    from pydantic import ValidationError

    from app.schemas import SpeedTestResult, SpeedTestStatus

    # A bool is an int subclass: "download_mbps": true in a hand-edited
    # history file coerced to a fabricated 1.0 Mbps instead of dropping
    # the result like a negative or infinite metric. Progress had the
    # same trap at schema level (true -> 1%).
    base = {
        "download_mbps": 50.0,
        "upload_mbps": 10.0,
        "ping_ms": 20.0,
        "server_name": "s",
        "server_location": "l",
    }
    assert SpeedTestResult(**base).download_mbps == 50.0
    for field in ("download_mbps", "upload_mbps", "ping_ms"):
        with pytest.raises(ValidationError):
            SpeedTestResult(**{**base, field: True})
    with pytest.raises(ValidationError):
        SpeedTestStatus(test_id="x", status="running", progress=True)


def test_history_load_drops_bool_metric_result() -> None:
    import app.main as main_module

    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "bool-metric", "status": "completed", "progress": 100,'
        ' "result": {"download_mbps": true, "upload_mbps": 1.0, "ping_ms": 1.0,'
        ' "server_name": "s", "server_location": "l"}, "error": null}]',
        encoding="utf-8",
    )
    main_module._load_history()

    response = client.get("/api/speedtest/status/bool-metric")
    assert response.status_code == 200
    assert response.json()["result"] is None


def test_result_schema_normalises_blank_server_text() -> None:
    from app.schemas import SpeedTestResult

    # A blank server name/location from a hand-edited history file is
    # truthy, so the frontend's `|| "Unknown"` fallback never fired and
    # the result rendered as "   (   )". The schema trims padded text
    # and falls back to "Unknown" for a blank value, like the service.
    result = SpeedTestResult(
        download_mbps=50.0,
        upload_mbps=10.0,
        ping_ms=20.0,
        server_name="   ",
        server_location="  Kabul, AF  ",
    )
    assert result.server_name == "Unknown"
    assert result.server_location == "Kabul, AF"


def test_status_schema_normalises_blank_error() -> None:
    from app.schemas import SpeedTestStatus

    # A blank error from a hand-edited history file is truthy, so the
    # frontend's `data.error || "Speed test failed."` fallback never
    # fired and a failed test showed an empty error box. The schema
    # trims padded text and reports a blank value as no error, like
    # the server fields in SpeedTestResult.
    blank = SpeedTestStatus(test_id="x", status="failed", progress=0, error="   ")
    assert blank.error is None
    padded = SpeedTestStatus(test_id="x", status="failed", progress=0, error="  boom  ")
    assert padded.error == "boom"
    assert SpeedTestStatus(test_id="x", status="completed", progress=100).error is None


def test_history_load_trims_padded_timestamps() -> None:
    # A padded timestamp in a hand-edited history file loaded as-is,
    # but the browser's Date parser rejects " 2026-... " as an Invalid
    # Date, so the past-tests list silently dropped the run's time.
    # Trim it on load like the blank-string case above.
    import app.main as main_module

    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "padded-ts", "status": "completed", "progress": 100,'
        ' "started_at": " 2026-11-22T02:00:00+00:00 ",'
        ' "finished_at": "  2026-11-22T02:01:30+00:00  "}]',
        encoding="utf-8",
    )
    main_module._load_history()

    data = client.get("/api/speedtest/status/padded-ts").json()
    assert data["started_at"] == "2026-11-22T02:00:00+00:00"
    assert data["finished_at"] == "2026-11-22T02:01:30+00:00"


def test_history_load_replaces_lone_surrogates_instead_of_500ing() -> None:
    # json.loads accepts a lone surrogate ("\ud800" with no matching
    # low half), so a hand-edited history file can carry one in the
    # server name or error text. It is not encodable as UTF-8, so the
    # status and history endpoints used to 500 when encoding the
    # response — one bad record broke the whole history list. The
    # schema replaces it with U+FFFD instead.
    import app.main as main_module

    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "surrogate", "status": "completed", "progress": 100,'
        ' "result": {"download_mbps": 50, "upload_mbps": 10, "ping_ms": 20,'
        ' "server_name": "ISP \\ud800?", "server_location": "Kabul"},'
        ' "error": "bad \\udfff"}]',
        encoding="utf-8",
    )
    main_module._load_history()

    response = client.get("/api/speedtest/status/surrogate")
    assert response.status_code == 200
    data = response.json()
    assert data["result"]["server_name"] == "ISP �?"
    assert data["error"] == "bad �"
    assert client.get("/api/speedtest/history").status_code == 200


def test_load_history_deeply_nested_file_loads_empty() -> None:
    # A hand-edited history file nested thousands of levels deep
    # ("[[[[...]]]]") makes json.loads raise RecursionError, not
    # ValueError: it used to crash startup instead of falling back
    # to an empty history like other corrupt files.
    import app.main as main_module

    main_module.speed_tests["stale"] = {
        "test_id": "stale",
        "status": "completed",
        "progress": 100,
        "result": None,
        "error": None,
        "started_at": None,
        "finished_at": None,
    }
    main_module.HISTORY_FILE.write_text(
        "[" * 5000 + "]" * 5000, encoding="utf-8"
    )
    main_module._load_history()

    assert main_module.speed_tests == {}
    assert client.get("/api/speedtest/history").json() == []


def test_load_history_oversized_file_loads_empty(monkeypatch) -> None:
    # At most 100 small records are ever kept, but loading read the
    # history file unbounded: an oversized file (a hand-edit gone
    # wrong, another file copied over it) was pulled whole into
    # memory at startup before the record cap could apply. Oversized
    # now falls back to an empty history like a corrupt file, stale
    # in-memory records included.
    import app.main as main_module

    monkeypatch.setattr(main_module, "MAX_HISTORY_FILE_BYTES", 64)
    main_module.speed_tests["stale"] = {
        "test_id": "stale",
        "status": "completed",
        "progress": 100,
        "result": None,
        "error": None,
        "started_at": None,
        "finished_at": None,
    }
    # A valid record, padded past the cap with trailing whitespace
    # json.loads would otherwise accept.
    main_module.HISTORY_FILE.write_text(
        '[{"test_id": "kept", "status": "completed", "progress": 100}]'
        + " " * 64,
        encoding="utf-8",
    )
    main_module._load_history()

    assert main_module.speed_tests == {}
    assert client.get("/api/speedtest/history").json() == []


def test_load_history_accepts_utf8_bom() -> None:
    # The history file is hand-editable, and Windows editors save
    # UTF-8 with a byte-order mark: plain utf-8 decoding kept the BOM
    # as a leading U+FEFF, json.loads rejected it, and the whole
    # history silently fell back to empty after a hand-edit.
    import app.main as main_module

    main_module.HISTORY_FILE.write_bytes(
        b"\xef\xbb\xbf"
        b'[{"test_id": "bom-kept", "status": "completed", "progress": 100}]'
    )
    main_module._load_history()

    assert list(main_module.speed_tests) == ["bom-kept"]
    assert client.get("/api/speedtest/status/bom-kept").status_code == 200


def test_schema_bounds_absurdly_long_server_and_error_text() -> None:
    from app.schemas import SpeedTestResult, SpeedTestStatus

    # A hand-edited history file can carry a megabyte-long server
    # name or error text: it loaded fine and was served whole in
    # every status/history response (and re-saved, pushing the
    # history file past its load-time size cap so the next restart
    # dropped the whole history). Bound both like the service does.
    result = SpeedTestResult(
        download_mbps=50.0,
        upload_mbps=10.0,
        ping_ms=20.0,
        server_name="S" * 5000,
        server_location="L" * 5000,
    )
    assert result.server_name == "S" * 200
    assert result.server_location == "L" * 200

    status = SpeedTestStatus(
        test_id="x", status="failed", progress=0, error="E" * 5000
    )
    assert status.error == "E" * 500


def test_history_load_skips_tab_newline_surrogate_and_overlong_ids() -> None:
    # The unreachable-id guard covered "/", "?", "#", "\\", "%", and
    # dot-segments, but not the characters the URL parser removes or
    # rewrites before sending: a tab/newline/carriage-return inside
    # the id is stripped ("a\tb" polls /status/ab) and a lone
    # surrogate is encoded as U+FFFD, so those records listed in
    # history but could never be fetched. An absurdly long id (real
    # ids are UUIDs) was likewise kept, served whole in every
    # history response, and re-saved until the history file passed
    # its load-time size cap and the next restart dropped everything.
    import json

    import app.main as main_module

    records = [
        {"test_id": "a\tb", "status": "completed", "progress": 100},
        {"test_id": "a\nb", "status": "completed", "progress": 100},
        {"test_id": "a\rb", "status": "completed", "progress": 100},
        {"test_id": "a\ud800b", "status": "completed", "progress": 100},
        {"test_id": "x" * 5000, "status": "completed", "progress": 100},
        {"test_id": "ok-2", "status": "completed", "progress": 100},
    ]
    main_module.HISTORY_FILE.write_text(json.dumps(records), encoding="utf-8")
    main_module._load_history()

    assert list(main_module.speed_tests) == ["ok-2"]


def test_history_load_drops_absurdly_long_timestamps() -> None:
    # A megabyte-long "timestamp" is not a timestamp: it loaded as-is,
    # was served whole in every status/history response, and was
    # re-saved on every save, pushing the history file past its
    # load-time size cap so the next restart dropped the whole
    # history (the trap the server/error text bounds already close).
    # Drop it like a blank one; a finished record still gets its
    # load-time finished_at stamp.
    import json

    import app.main as main_module

    records = [
        {
            "test_id": "long-ts",
            "status": "completed",
            "progress": 100,
            "started_at": "x" * 100_000,
            "finished_at": "y" * 100_000,
        }
    ]
    main_module.HISTORY_FILE.write_text(json.dumps(records), encoding="utf-8")
    main_module._load_history()

    record = client.get("/api/speedtest/status/long-ts").json()
    assert record["started_at"] is None
    assert record["finished_at"]
    assert len(record["finished_at"]) <= 64
