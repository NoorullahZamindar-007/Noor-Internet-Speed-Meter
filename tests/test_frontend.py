"""Behavioural tests for app/static/js/app.js, run under Node.

The script is loaded in a vm with stubbed DOM/fetch so the async
races around cancelling and restarting a test can be driven
deterministically. Skipped when Node is not available; the Python
suite must not depend on it.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parent.parent / "app" / "static" / "js" / "app.js"

HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const flush = async () => { await new Promise((r) => setImmediate(r)); };

function makeElement() {
  return {
    disabled: false, hidden: false, textContent: "", style: {},
    width: 640, height: 180, clientWidth: 640, _click: null,
    setAttribute() {},
    addEventListener(event, fn) { if (event === "click") this._click = fn; },
    replaceChildren() {}, appendChild() {},
    getContext() { return null; },
  };
}

function loadApp() {
  const elements = {};
  const pending = {};
  const startIds = ["test-A", "test-B"];
  const fetchStub = (url) => {
    if (url === "/api/speedtest/history") {
      return Promise.resolve({ ok: true, json: async () => [] });
    }
    if (url === "/api/speedtest/start") {
      const id = startIds.shift();
      return Promise.resolve({
        ok: true, headers: { get: () => null },
        json: async () => ({ test_id: id }),
      });
    }
    let resolve;
    const promise = new Promise((r) => { resolve = r; });
    pending[url] = { promise, resolve };
    return promise;
  };
  vm.runInNewContext(code, {
    document: {
      getElementById: (id) => (elements[id] ??= makeElement()),
      createElement: () => makeElement(),
    },
    window: { addEventListener() {}, devicePixelRatio: 1 },
    fetch: fetchStub,
    setInterval: () => 1,
    clearInterval: () => {},
    setTimeout, clearTimeout, console,
  });
  return { elements, pending };
}

const completed = {
  ok: true, status: 200,
  json: async () => ({
    status: "completed", progress: 100,
    result: { download_mbps: 50, upload_mbps: 10, ping_ms: 12,
              server_name: "ISP", server_location: "Kabul" },
  }),
};

// Poll for A still in flight when the cancel lands; the user starts
// B; then A's poll resolves "completed" and must not finish B.
async function stalePoll() {
  const { elements, pending } = loadApp();
  await flush();
  const startA = elements.startButton._click();
  await flush(); await flush();
  const cancelA = elements.cancelButton._click();
  await flush();
  pending["/api/speedtest/cancel/test-A"].resolve({ ok: true, status: 200 });
  await flush(); await flush();
  await cancelA.catch(() => {});
  if (elements.startButton.disabled) throw new Error("1: start not re-enabled");
  const startB = elements.startButton._click();
  await flush(); await flush();
  if (!elements.startButton.disabled) throw new Error("1: B not running");
  pending["/api/speedtest/status/test-A"].resolve(completed);
  await flush(); await flush();
  await startA.catch(() => {});
  if (!elements.startButton.disabled) throw new Error("1: stale poll finished B");
  if (elements.statusText.textContent === "Speed test completed.") {
    throw new Error("1: stale poll overwrote B's status");
  }
  startB.catch(() => {});
}

// Cancel response for A is slow; the poll reports the cancellation
// first, the user starts B, then the cancel response lands and must
// not finish B (which then completes normally).
async function staleCancel() {
  const { elements, pending } = loadApp();
  await flush();
  const startA = elements.startButton._click();
  await flush(); await flush();
  const cancelA = elements.cancelButton._click();
  await flush();
  pending["/api/speedtest/status/test-A"].resolve({
    ok: true, status: 200,
    json: async () => ({ status: "cancelled", progress: 10 }),
  });
  await flush(); await flush();
  await startA.catch(() => {});
  if (elements.startButton.disabled) throw new Error("2: start not re-enabled");
  const startB = elements.startButton._click();
  await flush(); await flush();
  if (!pending["/api/speedtest/status/test-B"]) {
    throw new Error("2: poll B not started");
  }
  pending["/api/speedtest/cancel/test-A"].resolve({ ok: true, status: 200 });
  await flush(); await flush();
  await cancelA.catch(() => {});
  if (!elements.startButton.disabled) throw new Error("2: stale cancel finished B");
  if (elements.statusText.textContent === "Speed test cancelled.") {
    throw new Error("2: stale cancel overwrote B's status");
  }
  pending["/api/speedtest/status/test-B"].resolve(completed);
  await flush(); await flush();
  await startB.catch(() => {});
  if (elements.statusText.textContent !== "Speed test completed.") {
    throw new Error("2: B did not complete: " + elements.statusText.textContent);
  }
}

(async () => { await stalePoll(); await staleCancel(); })()
  .catch((err) => { console.error(err.message); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_stale_poll_and_cancel_responses_do_not_finish_a_newer_test(tmp_path):
    # Cancelling test A and immediately starting test B left two slow
    # responses for A (its in-flight poll, its cancel request) that
    # could land after B started: both called finish(), which killed
    # B's polling and re-enabled Start while B still ran server-side.
    # pollingActive alone could not tell them apart, because B had
    # set it true again.
    harness = tmp_path / "stale_response_harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


BAD_METRICS_HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const flush = async () => { await new Promise((r) => setImmediate(r)); };

const items = [];
const rects = [];
function makeElement(id) {
  return {
    disabled: false, hidden: false, textContent: "", style: {},
    width: 640, height: 180, clientWidth: 640,
    setAttribute() {},
    addEventListener() {},
    replaceChildren() { items.length = 0; },
    appendChild(child) { items.push(child.textContent); },
    getContext() {
      return {
        fillStyle: "",
        scale() {},
        fillRect(x, y, w, h) { rects.push({ x, y, w, h }); },
      };
    },
  };
}

const elements = {};
vm.runInNewContext(code, {
  document: {
    getElementById: (id) => (elements[id] ??= makeElement(id)),
    createElement: () => makeElement("li"),
  },
  window: { addEventListener() {}, devicePixelRatio: 1 },
  fetch: (url) => {
    if (url === "/api/speedtest/history") {
      return Promise.resolve({
        ok: true,
        json: async () => [
          { status: "completed", finished_at: "2026-12-21T00:00:00+00:00",
            result: { download_mbps: -5, upload_mbps: true, ping_ms: Infinity,
                      server_name: "ISP", server_location: "Kabul" } },
          { status: "completed", finished_at: "2026-12-21T12:00:00+00:00",
            result: { download_mbps: [], upload_mbps: [5], ping_ms: " ",
                      server_name: "ISP", server_location: "Kabul" } },
          { status: "completed", finished_at: "2026-12-20T00:00:00+00:00",
            result: { download_mbps: 50, upload_mbps: 10, ping_ms: 12,
                      server_name: "ISP", server_location: "Kabul" } },
        ],
      });
    }
    return Promise.reject(new Error("unexpected fetch " + url));
  },
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout, clearTimeout, console,
});

(async () => {
  await flush(); await flush();
  if (items.length !== 3) throw new Error("expected 3 history items, got " + items.length);
  if (!items[0].startsWith("-- Mbps down · -- Mbps up · -- ms ping")) {
    throw new Error("bad metrics not blanked: " + items[0]);
  }
  // Containers and a whitespace string are not measurements either:
  // Number([]) and Number(" ") fabricated 0.00, Number([5]) 5.00.
  if (!items[1].startsWith("-- Mbps down · -- Mbps up · -- ms ping")) {
    throw new Error("container metrics not blanked: " + items[1]);
  }
  if (!items[2].startsWith("50.00 Mbps down · 10.00 Mbps up · 12.00 ms ping")) {
    throw new Error("good metrics changed: " + items[2]);
  }
  for (const rect of rects) {
    if (!Number.isFinite(rect.h) || rect.h < 0 || !Number.isFinite(rect.y)) {
      throw new Error("chart drew a non-finite/negative bar: " + JSON.stringify(rect));
    }
  }
  if (!rects.some((rect) => rect.h > 0)) throw new Error("chart drew no real bars");
})().catch((err) => { console.error(err.message); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_negative_bool_and_infinite_metrics_are_not_displayed_or_charted(tmp_path):
    # Metrics are physical quantities: a malformed payload's -5 Mbps
    # rendered as "-5.00", a bool fabricated 1.00 (Number(true)), and
    # an infinite value made the chart's scale infinite so every bar
    # height was NaN. Unusable metrics now show "--" and chart as 0,
    # matching the API schema's server-side rejection.
    harness = tmp_path / "bad_metrics_harness.js"
    harness.write_text(BAD_METRICS_HARNESS, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


DEADLINE_HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const flush = async () => { await new Promise((r) => setImmediate(r)); };

function makeElement() {
  return {
    disabled: false, hidden: false, textContent: "", style: {},
    width: 640, height: 180, clientWidth: 640, _click: null,
    setAttribute() {},
    addEventListener(event, fn) { if (event === "click") this._click = fn; },
    replaceChildren() {}, appendChild() {},
    getContext() { return null; },
  };
}

const elements = {};
const pending = {};
const intervals = [];
const startIds = ["test-A", "test-B"];
let fakeNow = 0;
class FakeDate extends Date { static now() { return fakeNow; } }
const fetchStub = (url) => {
  if (url === "/api/speedtest/history") {
    return Promise.resolve({ ok: true, json: async () => [] });
  }
  if (url === "/api/speedtest/start") {
    const id = startIds.shift();
    return Promise.resolve({
      ok: true, headers: { get: () => null },
      json: async () => ({ test_id: id }),
    });
  }
  let resolve;
  const promise = new Promise((r) => { resolve = r; });
  (pending[url] ??= []).push(resolve);
  return promise;
};
vm.runInNewContext(code, {
  document: {
    getElementById: (id) => (elements[id] ??= makeElement()),
    createElement: () => makeElement(),
  },
  window: { addEventListener() {}, devicePixelRatio: 1 },
  fetch: fetchStub,
  Date: FakeDate,
  setInterval: (fn) => { intervals.push(fn); return intervals.length; },
  clearInterval: () => {},
  setTimeout, clearTimeout, console,
});

const running = {
  ok: true, status: 200,
  json: async () => ({ status: "running", progress: 40 }),
};

(async () => {
  await flush();
  const startA = elements.startButton._click();
  await flush(); await flush();
  pending["/api/speedtest/status/test-A"][0](running);
  await flush(); await flush();
  await startA.catch(() => {});
  // Past the 10-minute poll deadline: the interval tick (the second
  // interval; the first is the elapsed timer) starts one final poll
  // for A, which stays in flight.
  fakeNow = 10 * 60 * 1000 + 1;
  intervals[1]();
  await flush();
  if (!pending["/api/speedtest/status/test-A"][1]) {
    throw new Error("deadline poll for A not started");
  }
  // The user cancels A and immediately starts B while that final
  // poll is still in flight.
  const cancelA = elements.cancelButton._click();
  await flush();
  pending["/api/speedtest/cancel/test-A"][0]({ ok: true, status: 200 });
  await flush(); await flush();
  await cancelA.catch(() => {});
  const startB = elements.startButton._click();
  await flush(); await flush();
  await startB.catch(() => {});
  if (!elements.startButton.disabled) throw new Error("B not running");
  // A's deadline poll now resolves "still running": it must not
  // declare a timeout and finish B.
  pending["/api/speedtest/status/test-A"][1](running);
  await flush(); await flush();
  if (!elements.startButton.disabled) {
    throw new Error("stale deadline poll finished B");
  }
  if (elements.statusText.textContent === "Speed test timed out.") {
    throw new Error("stale deadline poll overwrote B's status");
  }
  if (elements.errorBox.textContent.includes("taking too long")) {
    throw new Error("stale deadline poll showed its timeout error");
  }
})().catch((err) => { console.error(err.message); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_stale_deadline_poll_does_not_finish_a_newer_test(tmp_path):
    # The poll-deadline branch does one final status read before
    # declaring a timeout. That read can still be in flight while
    # the user cancels the test and starts another: pollingActive
    # is true again for the new test, so the deadline handler's
    # pollingActive-only check let the stale timeout call finish()
    # and kill the newer test's polling.
    harness = tmp_path / "deadline_harness.js"
    harness.write_text(DEADLINE_HARNESS, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


HISTORY_RACE_HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const flush = async () => { await new Promise((r) => setImmediate(r)); };

const items = [];
function makeElement() {
  return {
    disabled: false, hidden: false, textContent: "", style: {},
    width: 640, height: 180, clientWidth: 640, _click: null,
    setAttribute() {},
    addEventListener(event, fn) { if (event === "click") this._click = fn; },
    replaceChildren() { items.length = 0; },
    appendChild(child) { items.push(child.textContent); },
    getContext() { return null; },
  };
}

const elements = {};
const historyResolvers = [];
let statusResolve = null;
const fetchStub = (url) => {
  if (url === "/api/speedtest/history") {
    return new Promise((resolve) => { historyResolvers.push(resolve); });
  }
  if (url === "/api/speedtest/start") {
    return Promise.resolve({
      ok: true, headers: { get: () => null },
      json: async () => ({ test_id: "test-A" }),
    });
  }
  return new Promise((resolve) => { statusResolve = resolve; });
};
vm.runInNewContext(code, {
  document: {
    getElementById: (id) => (elements[id] ??= makeElement()),
    createElement: () => makeElement(),
  },
  window: { addEventListener() {}, devicePixelRatio: 1 },
  fetch: fetchStub,
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout, clearTimeout, console,
});

const record = {
  status: "completed", finished_at: "2026-12-24T00:00:00+00:00",
  result: { download_mbps: 50, upload_mbps: 10, ping_ms: 12,
            server_name: "ISP", server_location: "Kabul" },
};
const historyResponse = (tests) => ({ ok: true, json: async () => tests });

(async () => {
  await flush();
  if (historyResolvers.length !== 1) {
    throw new Error("page-load history fetch not started");
  }
  // Complete a test while the page-load history fetch is still in
  // flight: finish() starts a second, newer history load.
  const start = elements.startButton._click();
  await flush(); await flush();
  statusResolve({
    ok: true, status: 200,
    json: async () => ({ status: "completed", progress: 100, result: record.result }),
  });
  await flush(); await flush();
  await start.catch(() => {});
  if (historyResolvers.length !== 2) {
    throw new Error("completion history fetch not started");
  }
  // The newer load resolves first and shows the finished run.
  historyResolvers[1](historyResponse([record]));
  await flush(); await flush();
  if (items.length !== 1) {
    throw new Error("finished run not listed: " + items.length);
  }
  // The stale page-load response (from before the run) resolves
  // last: it must not overwrite the fresh list.
  historyResolvers[0](historyResponse([]));
  await flush(); await flush();
  if (items.length !== 1) {
    throw new Error("stale history load overwrote the fresh list");
  }
  if (!elements.historyEmpty.hidden) {
    throw new Error("stale history load showed the empty note");
  }
})().catch((err) => { console.error(err.message); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_stale_history_load_does_not_overwrite_a_newer_one(tmp_path):
    # History loads overlap when the page-load fetch is still in
    # flight while a test completes and finish() loads again: the
    # slower, older response resolving last rendered its stale list
    # over the fresh one, so the run that just finished vanished
    # from the past-tests list until the next page reload.
    harness = tmp_path / "history_race_harness.js"
    harness.write_text(HISTORY_RACE_HARNESS, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


TIMEOUT_HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const flush = async () => { await new Promise((r) => setImmediate(r)); };

function makeElement() {
  return {
    disabled: false, hidden: false, textContent: "", style: {},
    width: 640, height: 180, clientWidth: 640, _click: null,
    setAttribute() {},
    addEventListener(event, fn) { if (event === "click") this._click = fn; },
    replaceChildren() {}, appendChild() {},
    getContext() { return null; },
  };
}

// A controllable stand-in for AbortSignal.timeout: each call records
// its budget and returns a signal the scenario can fire by hand, so
// the test does not wait out the real timeout.
function loadApp(hangUrl) {
  const elements = {};
  const intervals = [];
  const timeouts = [];
  const signals = [];
  const pending = {};
  const fetchStub = (url, options) => {
    if (url === hangUrl || url.startsWith("/api/speedtest/status/")) {
      return new Promise((resolve, reject) => {
        (pending[url] ??= []).push(resolve);
        if (options && options.signal) {
          options.signal.addEventListener("abort", () => {
            const err = new Error("signal timed out");
            err.name = "TimeoutError";
            reject(err);
          });
        }
      });
    }
    if (url === "/api/speedtest/history") {
      return Promise.resolve({ ok: true, json: async () => [] });
    }
    if (url === "/api/speedtest/start") {
      return Promise.resolve({
        ok: true, headers: { get: () => null },
        json: async () => ({ test_id: "test-A" }),
      });
    }
    return Promise.reject(new Error("unexpected fetch " + url));
  };
  vm.runInNewContext(code, {
    document: {
      getElementById: (id) => (elements[id] ??= makeElement()),
      createElement: () => makeElement(),
    },
    window: { addEventListener() {}, devicePixelRatio: 1 },
    fetch: fetchStub,
    AbortSignal: {
      timeout(ms) {
        timeouts.push(ms);
        const listeners = [];
        const signal = {
          aborted: false,
          addEventListener(event, fn) { if (event === "abort") listeners.push(fn); },
        };
        signals.push(() => {
          signal.aborted = true;
          listeners.forEach((fn) => fn());
        });
        return signal;
      },
    },
    setInterval: (fn) => { intervals.push(fn); return intervals.length; },
    clearInterval: () => {},
    setTimeout, clearTimeout, console,
  });
  return { elements, intervals, timeouts, signals, pending };
}

const completed = {
  ok: true, status: 200,
  json: async () => ({
    status: "completed", progress: 100,
    result: { download_mbps: 50, upload_mbps: 10, ping_ms: 12,
              server_name: "ISP", server_location: "Kabul" },
  }),
};

// A status poll that hangs (half-open connection) must time out and
// free the poll loop: without a timeout pollInFlight stayed true
// forever, every interval tick returned early, and even the
// 10-minute deadline branch never fired.
async function hungPoll() {
  const { elements, intervals, timeouts, signals, pending } =
    loadApp(null);
  await flush();
  const start = elements.startButton._click();
  await flush(); await flush();
  if (!pending["/api/speedtest/status/test-A"]) {
    throw new Error("1: first poll not started");
  }
  // History, start, and the poll each carry a timeout budget.
  if (signals.length < 3) {
    throw new Error("1: fetches carry no timeout signal");
  }
  for (const ms of timeouts) {
    if (!(ms > 0 && ms <= 30000)) {
      throw new Error("1: unreasonable fetch timeout " + ms);
    }
  }
  signals[signals.length - 1]();
  await flush(); await flush();
  await start.catch(() => {});
  // The next interval tick (the second interval; the first is the
  // elapsed timer) must be able to poll again.
  intervals[1]();
  await flush();
  if (!pending["/api/speedtest/status/test-A"][1]) {
    throw new Error("1: poll loop still wedged after the timeout");
  }
  pending["/api/speedtest/status/test-A"][1](completed);
  await flush(); await flush();
  if (elements.statusText.textContent !== "Speed test completed.") {
    throw new Error("1: test did not complete: " + elements.statusText.textContent);
  }
  if (elements.startButton.disabled) throw new Error("1: start not re-enabled");
}

// A start request that hangs must time out too: Start stayed
// disabled and Cancel never enabled, so only a reload recovered.
// The raw TimeoutError message must not reach the user either.
async function hungStart() {
  const { elements, signals } = loadApp("/api/speedtest/start");
  await flush();
  const start = elements.startButton._click();
  await flush(); await flush();
  if (signals.length < 2) {
    throw new Error("2: start fetch carries no timeout signal");
  }
  signals[signals.length - 1]();
  await flush(); await flush();
  await start.catch(() => {});
  if (elements.startButton.disabled) {
    throw new Error("2: start still disabled after the timeout");
  }
  if (!elements.errorBox.textContent.includes("Could not reach the server")) {
    throw new Error("2: unfriendly timeout error: " + elements.errorBox.textContent);
  }
}

(async () => { await hungPoll(); await hungStart(); })()
  .catch((err) => { console.error(err.message); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_hung_poll_and_start_fetches_time_out_instead_of_wedging_the_page(tmp_path):
    # No fetch carried a timeout, so a request that hung on a
    # half-open connection never settled: a hung status poll kept
    # pollInFlight true forever (every interval tick, including the
    # 10-minute deadline branch, returned early), and a hung start
    # request left Start disabled with Cancel never enabled. Every
    # API endpoint returns immediately — the test itself runs
    # server-side — so each fetch now carries a timeout budget, and
    # an aborted poll counts as one fetch failure the next tick
    # retries, like any other network failure.
    harness = tmp_path / "timeout_harness.js"
    harness.write_text(TIMEOUT_HARNESS, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


BAD_TEXT_HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const flush = async () => { await new Promise((r) => setImmediate(r)); };

const items = [];
function makeElement() {
  return {
    disabled: false, hidden: false, textContent: "", style: {},
    width: 640, height: 180, clientWidth: 640, _click: null,
    setAttribute() {},
    addEventListener(event, fn) { if (event === "click") this._click = fn; },
    replaceChildren() { items.length = 0; },
    appendChild(child) { items.push(child.textContent); },
    getContext() { return null; },
  };
}

const elements = {};
vm.runInNewContext(code, {
  document: {
    getElementById: (id) => (elements[id] ??= makeElement()),
    createElement: () => makeElement(),
  },
  window: { addEventListener() {}, devicePixelRatio: 1 },
  fetch: (url) => {
    if (url === "/api/speedtest/history") {
      return Promise.resolve({
        ok: true,
        json: async () => [
          { status: "completed", finished_at: true,
            result: { download_mbps: 50, upload_mbps: 10, ping_ms: 12,
                      server_name: {}, server_location: [] } },
          { status: "completed", finished_at: [2026],
            result: { download_mbps: 50, upload_mbps: 10, ping_ms: 12,
                      server_name: ["ISP"], server_location: "   " } },
          { status: "completed", finished_at: "2026-12-21T00:00:00+00:00",
            result: { download_mbps: 50, upload_mbps: 10, ping_ms: 12,
                      server_name: " ISP ", server_location: "Kabul" } },
          { status: "completed", finished_at: "   ",
            started_at: "2026-12-21T00:00:00+00:00",
            result: { download_mbps: 50, upload_mbps: 10, ping_ms: 12,
                      server_name: "ISP", server_location: "Kabul" } },
        ],
      });
    }
    if (url === "/api/speedtest/start") {
      return Promise.resolve({
        ok: true, headers: { get: () => null },
        json: async () => ({ test_id: "test-A" }),
      });
    }
    if (url === "/api/speedtest/status/test-A") {
      return Promise.resolve({
        ok: true, status: 200,
        json: async () => ({ status: "failed", progress: 40, error: {} }),
      });
    }
    return Promise.reject(new Error("unexpected fetch " + url));
  },
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout, clearTimeout, console,
});

(async () => {
  await flush(); await flush();
  if (items.length !== 4) throw new Error("expected 4 history items, got " + items.length);
  // {} / [] server fields and a bool timestamp: no "[object Object]",
  // no blank server, no fabricated 1970 run time.
  if (!items[0].endsWith("Unknown (Unknown)")) {
    throw new Error("container server text not blanked: " + items[0]);
  }
  // ["ISP"] is not a name and "   " is not a location; [2026] is not
  // a timestamp (new Date([2026]) fabricated 1 Jan 2026).
  if (!items[1].endsWith("Unknown (Unknown)") || items[1].includes("ISP")) {
    throw new Error("array server text not blanked: " + items[1]);
  }
  if (!items[2].includes("ISP (Kabul)")) {
    throw new Error("good server text changed: " + items[2]);
  }
  // A blank finished_at is truthy, so `finished_at || started_at`
  // never fell back and the record showed no time at all even
  // though started_at was usable.
  if (!items[3].includes("2026")) {
    throw new Error("blank finished_at blocked started_at fallback: " + items[3]);
  }
  // A non-string error showed "[object Object]" in the error box.
  const start = elements.startButton._click();
  await flush(); await flush(); await flush();
  await start.catch(() => {});
  if (elements.errorBox.textContent !== "Speed test failed.") {
    throw new Error("container error not blanked: " + elements.errorBox.textContent);
  }
})().catch((err) => { console.error(err.message); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_non_string_server_error_and_timestamp_text_is_not_displayed(tmp_path):
    # The metrics already rejected containers/bools, but the text
    # fields did not: a malformed payload's server_name {} rendered
    # "[object Object]", [] rendered blank, ["ISP"] rendered as a
    # real name, a whitespace-only location passed the truthy `||`
    # fallback, error {} showed "[object Object]", and a non-string
    # finished_at fabricated a run time (new Date(true) is 1970,
    # new Date([2026]) is 1 Jan 2026). Only non-blank strings count
    # now, trimmed like the API schema trims them server-side.
    harness = tmp_path / "bad_text_harness.js"
    harness.write_text(BAD_TEXT_HARNESS, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


BAD_START_HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const flush = async () => { await new Promise((r) => setImmediate(r)); };

function makeElement() {
  return {
    disabled: false, hidden: false, textContent: "", style: {},
    width: 640, height: 180, clientWidth: 640, _click: null,
    setAttribute() {},
    addEventListener(event, fn) { if (event === "click") this._click = fn; },
    replaceChildren() {}, appendChild() {},
    getContext() { return null; },
  };
}

const elements = {};
const fetched = [];
// First start: a non-OK response whose detail is whitespace-only.
// Then 200s carrying ids that can never be polled as-is.
const startResponses = [
  { ok: false, status: 429, headers: { get: () => null },
    json: async () => ({ detail: "   " }) },
  ...["   ", " test-A ", "a/b", "a?b", "a#b", "a\\b", ".", "..", "a%2Fb", "%2e%2e",
      "a\tb", "a\nb", "a\rb", "a\ud800b"].map((id) => ({
    ok: true, headers: { get: () => null },
    json: async () => ({ test_id: id }),
  })),
];
vm.runInNewContext(code, {
  document: {
    getElementById: (id) => (elements[id] ??= makeElement()),
    createElement: () => makeElement(),
  },
  window: { addEventListener() {}, devicePixelRatio: 1 },
  fetch: (url) => {
    fetched.push(url);
    if (url === "/api/speedtest/history") {
      return Promise.resolve({ ok: true, json: async () => [] });
    }
    if (url === "/api/speedtest/start") {
      return Promise.resolve(startResponses.shift());
    }
    return Promise.reject(new Error("unexpected fetch " + url));
  },
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout, clearTimeout, console,
});

(async () => {
  await flush();
  for (let attempt = 0; attempt < 15; attempt += 1) {
    await elements.startButton._click();
    await flush();
    // Every bad start response fails here with the generic message
    // and re-enables Start, instead of a blank error box (whitespace
    // detail) or polling a truncated id that 404s as "server may
    // have restarted".
    if (elements.errorBox.textContent !== "Could not start speed test.") {
      throw new Error(
        "attempt " + attempt + ": bad start not rejected cleanly: " +
        JSON.stringify(elements.errorBox.textContent));
    }
    if (elements.startButton.disabled) {
      throw new Error("attempt " + attempt + ": start left disabled");
    }
    if (!elements.cancelButton.disabled) {
      throw new Error("attempt " + attempt + ": cancel left enabled");
    }
  }
  const polls = fetched.filter((url) => url.includes("/status/"));
  if (polls.length !== 0) {
    throw new Error("polled an unusable test id: " + polls.join(", "));
  }
})().catch((err) => { console.error(err.message); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_unusable_start_response_is_rejected_instead_of_polled(tmp_path):
    # The start handler checked only that test_id was a non-empty
    # string: a whitespace-only or padded id, or one containing
    # "/", "?", "#", or "\\", was polled as-is, but the browser/URL
    # parser strips or truncates it, so the poll 404d with the
    # misleading "server may have restarted" message (the history
    # loader already skips such ids server-side). A dot-segment id
    # ("." or "..") is normalised away by the URL parser entirely
    # and a "%" id is percent-decoded by the server before lookup,
    # so those could never match the stored id either. A tab/newline/
    # carriage-return inside the id is stripped by the URL parser
    # before sending ("a\tb" polls /status/ab) and a lone surrogate
    # is encoded as U+FFFD, so those could not match either. A
    # whitespace-only error detail likewise replaced the generic
    # start message with a blank error box, being truthy.
    harness = tmp_path / "bad_start_harness.js"
    harness.write_text(BAD_START_HARNESS, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


RETRY_AFTER_HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const flush = async () => { await new Promise((r) => setImmediate(r)); };

function makeElement() {
  return {
    disabled: false, hidden: false, textContent: "", style: {},
    width: 640, height: 180, clientWidth: 640, _click: null,
    setAttribute() {},
    addEventListener(event, fn) { if (event === "click") this._click = fn; },
    replaceChildren() {}, appendChild() {},
    getContext() { return null; },
  };
}

const elements = {};
// Retry-After has two legal forms: delay-seconds and an HTTP-date.
// A proxy in front of the app may send the date form, which the old
// parseInt read as NaN, so no retry hint was shown at all.
const retryValues = [
  new Date(Date.now() + 90_000).toUTCString(),
  "45",
  new Date(Date.now() - 60_000).toUTCString(),
  "soon",
  // Several hundred digits overflow parseInt to Infinity, which used
  // to render as "try again in about Infinity seconds".
  "9".repeat(400),
];
vm.runInNewContext(code, {
  document: {
    getElementById: (id) => (elements[id] ??= makeElement()),
    createElement: () => makeElement(),
  },
  window: { addEventListener() {}, devicePixelRatio: 1 },
  fetch: (url) => {
    if (url === "/api/speedtest/history") {
      return Promise.resolve({ ok: true, json: async () => [] });
    }
    if (url === "/api/speedtest/start") {
      const retryAfter = retryValues.shift();
      return Promise.resolve({
        ok: false, status: 429,
        headers: { get: () => retryAfter },
        json: async () => ({ detail: "Too many active speed tests." }),
      });
    }
    return Promise.reject(new Error("unexpected fetch " + url));
  },
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout, clearTimeout, console,
});

(async () => {
  await flush();
  const expectations = [
    /Please try again in about (89|90) seconds\./,
    /Please try again in about 45 seconds\./,
    null, // a past date is no hint
    null, // an unparseable value is no hint
    null, // an overflowing delay-seconds value is no hint either
  ];
  for (let attempt = 0; attempt < expectations.length; attempt += 1) {
    await elements.startButton._click();
    await flush();
    const message = elements.errorBox.textContent;
    const expected = expectations[attempt];
    if (expected && !expected.test(message)) {
      throw new Error("attempt " + attempt + ": no retry hint in " + JSON.stringify(message));
    }
    if (!expected && message.includes("try again in about")) {
      throw new Error("attempt " + attempt + ": bogus retry hint in " + JSON.stringify(message));
    }
    if (elements.startButton.disabled) {
      throw new Error("attempt " + attempt + ": start left disabled");
    }
  }
})().catch((err) => { console.error(err.message); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_retry_after_http_date_form_shows_a_retry_hint(tmp_path):
    # The start handler read Retry-After with parseInt, which only
    # understands the delay-seconds form: an HTTP-date Retry-After
    # (the header's other legal form, which a proxy in front of the
    # app may send) parsed as NaN, so the user got no hint and
    # retried blindly into the same 429. A past or unparseable value
    # must still show no hint.
    harness = tmp_path / "retry_after_harness.js"
    harness.write_text(RETRY_AFTER_HARNESS, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


MALFORMED_POLL_HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const flush = async () => { await new Promise((r) => setImmediate(r)); };

function makeElement() {
  return {
    disabled: false, hidden: false, textContent: "", style: {},
    width: 640, height: 180, clientWidth: 640, _click: null,
    setAttribute() {},
    addEventListener(event, fn) { if (event === "click") this._click = fn; },
    replaceChildren() {}, appendChild() {},
    getContext() { return null; },
  };
}

const elements = {};
const intervals = [];
// Every status poll returns HTTP 200 with an unusable body,
// alternating a malformed-JSON body and a well-formed body with an
// unknown status: both count as transient poll errors.
let pollCount = 0;
vm.runInNewContext(code, {
  document: {
    getElementById: (id) => (elements[id] ??= makeElement()),
    createElement: () => makeElement(),
  },
  window: { addEventListener() {}, devicePixelRatio: 1 },
  fetch: (url) => {
    if (url === "/api/speedtest/history") {
      return Promise.resolve({ ok: true, json: async () => [] });
    }
    if (url === "/api/speedtest/start") {
      return Promise.resolve({
        ok: true, headers: { get: () => null },
        json: async () => ({ test_id: "test-A" }),
      });
    }
    pollCount += 1;
    if (pollCount % 2 === 1) {
      return Promise.resolve({
        ok: true, status: 200,
        json: async () => { throw new Error("not json"); },
      });
    }
    return Promise.resolve({
      ok: true, status: 200,
      json: async () => ({ status: "mystery", progress: 10 }),
    });
  },
  setInterval: (fn) => { intervals.push(fn); return intervals.length; },
  clearInterval: () => {},
  setTimeout, clearTimeout, console,
});

(async () => {
  await flush();
  // The click runs the first poll itself; intervals[1] is the poll
  // timer (intervals[0] is the elapsed timer).
  const start = elements.startButton._click();
  await flush(); await flush();
  // Polls 2-4 (four bad bodies in a row): still running, one bad
  // tick must not end a healthy test.
  for (let tick = 0; tick < 3; tick += 1) {
    intervals[1]();
    await flush(); await flush();
  }
  if (pollCount !== 4) throw new Error("expected 4 polls, got " + pollCount);
  if (!elements.startButton.disabled) {
    throw new Error("gave up before the consecutive-error limit");
  }
  // The fifth consecutive unusable body must fail fast with a clear
  // message instead of polling on to the 10-minute deadline.
  intervals[1]();
  await flush(); await flush();
  await start.catch(() => {});
  if (elements.startButton.disabled) {
    throw new Error("still polling after 5 unusable status bodies");
  }
  if (!elements.errorBox.textContent.includes("keeps reporting an error")) {
    throw new Error("no clear error shown: " + elements.errorBox.textContent);
  }
})().catch((err) => { console.error(err.message); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_repeated_malformed_status_bodies_fail_fast(tmp_path):
    # The consecutive-poll-error counter was reset on any HTTP-OK
    # response, before the body was parsed: a deterministic
    # malformed-JSON or unknown-status body reset the count to 0
    # and then incremented it to 1 on every 1 s tick, so it never
    # reached the limit of 5 and the user stared at a frozen
    # "running" bar for the full 10-minute poll deadline (the
    # HTTP-error path, which never reset, failed fast as intended).
    harness = tmp_path / "malformed_poll_harness.js"
    harness.write_text(MALFORMED_POLL_HARNESS, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
