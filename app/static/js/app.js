const startButton = document.getElementById("startButton");
const cancelButton = document.getElementById("cancelButton");
const progressWrap = document.getElementById("progressWrap");
const progressBar = document.getElementById("progressBar");
const statusText = document.getElementById("statusText");
const timeText = document.getElementById("timeText");
const errorBox = document.getElementById("errorBox");
const downloadResult = document.getElementById("downloadResult");
const uploadResult = document.getElementById("uploadResult");
const pingResult = document.getElementById("pingResult");
const serverResult = document.getElementById("serverResult");
const historyList = document.getElementById("historyList");
const historyEmpty = document.getElementById("historyEmpty");
const historyChart = document.getElementById("historyChart");
const historyChartLegend = document.getElementById("historyChartLegend");

let pollTimer = null;
let elapsedTimer = null;
let startedAt = null;
// The test currently being polled, so the Cancel button knows which
// test to cancel; cleared by finish() alongside the timers.
let currentTestId = null;
// Guards against overlapping polls: setInterval does not wait for the
// previous fetch, so without these a slow connection lets responses
// resolve out of order (rewinding the progress bar) and lets a poll
// already in flight overwrite the timeout/finish message when it lands.
let pollInFlight = false;
let pollingActive = false;
// Consecutive non-OK status responses (404 fails fast above, so this is
// 500s and friends): a deterministic server error used to be swallowed
// on every 1 s tick, leaving the user staring at a frozen "running" bar
// for the full 10-minute poll deadline. Fail after a few in a row so
// the existing .catch shows a clear message instead.
let consecutivePollErrors = 0;
const MAX_CONSECUTIVE_POLL_ERRORS = 5;
// Consecutive network-level fetch failures (connection refused, dropped
// Wi-Fi): unlike HTTP 500s these never counted toward the error limit
// above, so a dead server left the user staring at a frozen "running"
// bar for the full 10-minute poll deadline — even though a server
// restart also wipes the in-memory record, so the test can never
// recover. The limit is deliberately much larger than 5: a brief
// Wi-Fi blip must not kill a healthy 2-minute test.
let consecutiveFetchFailures = 0;
const MAX_CONSECUTIVE_FETCH_FAILURES = 30;
// Every API endpoint returns immediately (the test itself runs
// server-side), but a fetch with no timeout can hang forever on a
// half-open connection: a hung status poll kept pollInFlight true
// for good, so every interval tick returned early and even the
// 10-minute deadline branch never fired, and a hung start request
// left Start disabled with Cancel never enabled — only a reload
// recovered. Give each fetch a generous budget instead; an aborted
// poll then counts as one fetch failure the next tick retries,
// like any other network failure. Guarded for browsers without
// AbortSignal.timeout, which keep the old unbounded fetch.
const FETCH_TIMEOUT_MS = 15000;

function fetchWithTimeout(url, options = {}) {
  if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
    return fetch(url, { ...options, signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
  }
  return fetch(url, options);
}

// Seconds until a Retry-After hint allows a retry, or null. The
// header has two legal forms (RFC 9110 §10.2.3): delay-seconds
// ("30") and an HTTP-date ("Tue, 29 Dec 2026 07:10:00 GMT") — a
// proxy or another server in front of this app may send the date
// form, which parseInt read as NaN, so the user got no hint at all
// and retried blindly into the same 429. A date in the past (or an
// unparseable value) is no hint.
function retryAfterSeconds(value) {
  if (typeof value !== "string" || !value.trim()) return null;
  const trimmed = value.trim();
  if (/^\d+$/.test(trimmed)) {
    const seconds = Number.parseInt(trimmed, 10);
    // A several-hundred-digit value overflows parseInt to Infinity,
    // which rendered as "try again in about Infinity seconds" — that
    // is no hint at all, like the unparseable case below.
    return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
  }
  const retryAt = Date.parse(trimmed);
  if (Number.isNaN(retryAt)) return null;
  const seconds = Math.ceil((retryAt - Date.now()) / 1000);
  return seconds > 0 ? seconds : null;
}

function setProgress(progress) {
  // Keep the visual bar and the ARIA value in sync so assistive technology
  // can report progress; clamp to guard against out-of-range values, and
  // fall back to 0 for a missing/non-numeric value — without this,
  // Math.round(undefined) is NaN and the bar's width becomes "NaN%".
  // metricValue, not bare Number(): Number(true) fabricated 1% and
  // Number([50]) 50% from values that are not percentages at all.
  const value = metricValue(progress);
  const clamped = value === null ? 0 : Math.min(100, Math.round(value));
  progressBar.style.width = `${clamped}%`;
  progressWrap.setAttribute("aria-valuenow", String(clamped));
}

// One usable result metric, or null: metrics are physical quantities,
// so a negative value is not a measurement, and a bool is not one
// either (Number(true) fabricated 1.00 Mbps, the same trap the API
// schema rejects server-side). A missing or non-numeric value (e.g.
// a malformed status payload) is unusable too — it used to throw on
// .toFixed in fmtMetric, aborting the poll with a generic error even
// though the test had completed. Only a number or a non-blank numeric
// string counts: bare Number() also fabricated measurements from
// containers and whitespace (Number([]) and Number(" ") are 0,
// Number([5]) is 5), so those rendered as a real 0.00/5.00 Mbps.
function metricValue(value) {
  if (typeof value === "string") {
    if (!value.trim()) return null;
  } else if (typeof value !== "number") {
    return null;
  }
  const num = Number(value);
  return Number.isFinite(num) && num >= 0 ? num : null;
}

function fmtMetric(value) {
  const num = metricValue(value);
  return num === null ? "--" : num.toFixed(2);
}

// One usable display string, or the fallback: the metrics above
// already reject containers and bools, but the text fields did not —
// a malformed payload's server_name {} rendered "[object Object]",
// [] rendered blank, ["ISP"] rendered as a real name, true rendered
// "true", and a whitespace-only error showed an empty error box
// (truthy, so `|| fallback` never fired). Only a non-blank string
// counts, trimmed like the API schema trims it server-side.
function displayText(value, fallback) {
  return typeof value === "string" && value.trim() ? value.trim() : fallback;
}

function resetResults() {
  downloadResult.textContent = "--";
  uploadResult.textContent = "--";
  pingResult.textContent = "--";
  serverResult.textContent = "--";
  errorBox.hidden = true;
  errorBox.textContent = "";
  timeText.textContent = "A full test usually takes 60-120 seconds.";
  setProgress(0);
}

function finish(completed = false) {
  pollingActive = false;
  startButton.disabled = false;
  cancelButton.disabled = true;
  currentTestId = null;
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  if (elapsedTimer) {
    clearInterval(elapsedTimer);
    elapsedTimer = null;
  }
  // The elapsed timer is gone but its last "Elapsed time: N seconds"
  // line is not: without this it sat under "Speed test completed."
  // forever. A finished run reports its duration; any other ending
  // restores the default hint.
  if (startedAt !== null) {
    const seconds = Math.floor((Date.now() - startedAt) / 1000);
    timeText.textContent = completed
      ? `Completed in ${seconds} seconds.`
      : "A full test usually takes 60-120 seconds.";
    startedAt = null;
  }
  // A completed run belongs in the past-tests list below the results:
  // refresh it so the list shows the run that just finished without
  // needing a page reload.
  if (completed) {
    loadHistory();
  }
}

// Format a record's timestamp for the past-tests list: an ISO string
// from the API, shown in the browser's local time. A missing or
// unparseable value (an older record, a hand-edited history file)
// yields no time instead of "Invalid Date".
function formatHistoryTime(value) {
  // Only an ISO string is a timestamp: new Date(true) is 1970 and
  // new Date([2026]) is 1 Jan 2026, so a malformed payload's
  // non-string finished_at fabricated a run time instead of none.
  if (typeof value !== "string" || !value.trim()) return "";
  const date = new Date(value.trim());
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString();
}

// The tests behind the chart, so a window resize can redraw it at the
// new width without another fetch (see the resize listener below).
let lastHistoryTests = null;

function renderHistoryChart(tests) {
  // A simple bar chart of past speeds, drawn on a canvas with no
  // dependencies: one pair of bars (download, upload) per completed
  // test, oldest to newest, so a trend across runs is visible at a
  // glance instead of only in the list below. The list stays the
  // accessible record — the canvas is labelled, not read aloud.
  if (!historyChart || !historyChartLegend) return;
  const context = historyChart.getContext("2d");
  if (!context) return;
  const completed = tests
    .filter((test) => test && test.status === "completed" && test.result)
    .slice(0, 10)
    .reverse();
  if (completed.length === 0) {
    historyChart.hidden = true;
    historyChartLegend.hidden = true;
    return;
  }
  historyChart.hidden = false;
  historyChartLegend.hidden = false;
  // The bitmap is 640x180 but CSS stretches it to the panel width, so
  // bars drawn at 640px upscale and look soft on wide or high-DPI
  // screens. Size the bitmap to the displayed size times the device
  // pixel ratio and draw in CSS pixels instead. Resizing the bitmap
  // clears it, so no separate clearRect is needed. The aspect ratio
  // is kept (180/640), so CSS height:auto still fits.
  const dpr = window.devicePixelRatio || 1;
  const width = historyChart.clientWidth || historyChart.width;
  const height = Math.round((width * historyChart.height) / historyChart.width);
  historyChart.width = Math.max(1, Math.round(width * dpr));
  historyChart.height = Math.max(1, Math.round(height * dpr));
  context.scale(dpr, dpr);
  // Same metric guard as the list: an infinite value made maxValue
  // infinite and every bar height NaN, and a negative one drew a
  // bar below the baseline. Unusable values chart as 0.
  const values = completed.flatMap((test) => [
    metricValue(test.result.download_mbps) ?? 0,
    metricValue(test.result.upload_mbps) ?? 0,
  ]);
  // Guard the scale against a non-numeric or all-zero set: without the
  // Math.max(1, ...) floor a 0 Mbps run would divide by zero and draw
  // nothing (or NaN heights).
  const maxValue = Math.max(1, ...values);
  const plotHeight = height - 8;
  const groupWidth = width / completed.length;
  const barWidth = Math.max(4, groupWidth / 4);
  completed.forEach((test, index) => {
    const groupX = index * groupWidth;
    const downloadHeight = ((metricValue(test.result.download_mbps) ?? 0) / maxValue) * plotHeight;
    const uploadHeight = ((metricValue(test.result.upload_mbps) ?? 0) / maxValue) * plotHeight;
    context.fillStyle = "#0f8b8d";
    context.fillRect(groupX + groupWidth / 2 - barWidth - 2, height - downloadHeight, barWidth, downloadHeight);
    context.fillStyle = "#5aa469";
    context.fillRect(groupX + groupWidth / 2 + 2, height - uploadHeight, barWidth, uploadHeight);
  });
  // Baseline so a flat (all-zero) chart still reads as a chart, not a blank canvas.
  context.fillStyle = "#dfe5ef";
  context.fillRect(0, height - 1, width, 1);
}

function renderHistory(tests) {
  // Only completed tests with a result are worth listing; a failed or
  // cancelled run has no metrics to show. The endpoint already returns
  // newest first, so the first entries are the most recent runs.
  const completed = tests.filter(
    (test) => test && test.status === "completed" && test.result,
  );
  historyList.replaceChildren();
  lastHistoryTests = tests;
  renderHistoryChart(tests);
  if (completed.length === 0) {
    historyEmpty.hidden = false;
    return;
  }
  historyEmpty.hidden = true;
  for (const test of completed.slice(0, 10)) {
    const item = document.createElement("li");
    const result = test.result;
    // Build the line with textContent, not innerHTML: the server name
    // comes from speedtest server data, so it must never be parsed as
    // markup.
    const serverName = displayText(result.server_name, "Unknown");
    const serverLocation = displayText(result.server_location, "Unknown");
    // Not `finished_at || started_at`: a blank or non-string
    // finished_at (" ", true) is truthy, so it blocked the fallback
    // and the record showed no time even though started_at was
    // usable. Try each in turn; formatHistoryTime already rejects
    // values that are not usable timestamps.
    const when =
      formatHistoryTime(test.finished_at) || formatHistoryTime(test.started_at);
    item.textContent =
      `${fmtMetric(result.download_mbps)} Mbps down · ` +
      `${fmtMetric(result.upload_mbps)} Mbps up · ` +
      `${fmtMetric(result.ping_ms)} ms ping — ` +
      `${serverName} (${serverLocation})` +
      (when ? ` · ${when}` : "");
    historyList.appendChild(item);
  }
}

// Only the newest history load may render: loads overlap when the
// page-load fetch is still in flight while a test completes and
// finish() loads again, and the slower (older) response resolving
// last used to overwrite the fresh list with its stale one — the
// run that just finished vanished from the past-tests list until
// the next reload.
let historyLoadToken = 0;

async function loadHistory() {
  // Past results live behind /api/speedtest/history, but the page
  // never showed them: a completed test vanished from the page as
  // soon as a new one started. A failed load leaves the previous
  // list (or the empty note) in place instead of wiping it.
  const token = ++historyLoadToken;
  let response;
  try {
    response = await fetchWithTimeout("/api/speedtest/history");
  } catch (_) {
    return;
  }
  if (!response.ok) return;
  let tests;
  try {
    tests = await response.json();
  } catch (_) {
    return;
  }
  if (!Array.isArray(tests) || token !== historyLoadToken) return;
  renderHistory(tests);
}

function startElapsedTimer() {
  startedAt = Date.now();
  elapsedTimer = setInterval(() => {
    const seconds = Math.floor((Date.now() - startedAt) / 1000);
    timeText.textContent = `Elapsed time: ${seconds} seconds. This can take about 1-2 minutes.`;
  }, 1000);
}

async function pollStatus(testId) {
  // Returns true when the test reached a terminal state (the poll
  // called finish() itself), false while it is still active: the
  // poll-deadline check uses this for one last status read before
  // declaring a timeout (see the start-button handler).
  if (pollInFlight || !pollingActive) return false;
  pollInFlight = true;
  try {
  // Count one transient poll failure; give up after several in a row so
  // a deterministic server error still fails fast with a clear message.
  function noteTransientPollError() {
    consecutivePollErrors += 1;
    if (consecutivePollErrors >= MAX_CONSECUTIVE_POLL_ERRORS) {
      throw new Error("The server keeps reporting an error for this test. Please try again.");
    }
  }
  let response;
  try {
    response = await fetchWithTimeout(`/api/speedtest/status/${testId}`);
  } catch (_) {
    // A stale poll (see below) must not count toward the new test's
    // failure limit or throw into its interval handler.
    if (testId !== currentTestId) return false;
    // A momentary network blip (a dropped Wi-Fi second, a 502/503)
    // must not kill the whole test: the server keeps running, so
    // just let the next 1 s tick retry. But a server that is gone
    // for good (restart, network down) fails fast after ~30 s
    // instead of hanging until the 10-minute poll deadline.
    // Say the server is unreachable here, not that it "keeps
    // reporting an error": the fetch itself failed, so the server
    // reported nothing — the old wording sent users looking for a
    // server-side problem when their connection was the issue.
    consecutiveFetchFailures += 1;
    if (consecutiveFetchFailures >= MAX_CONSECUTIVE_FETCH_FAILURES) {
      throw new Error("Could not reach the server. Check your connection and try again.");
    }
    return false;
  }
  // Any response at all means the server is reachable again.
  consecutiveFetchFailures = 0;
  // This poll may have been in flight while the user cancelled this
  // test and already started another: pollingActive is true again
  // (for the new test), so it alone cannot tell a stale response
  // apart. Applying it would show the old test's result and call
  // finish(), killing the new test's polling while it still runs.
  if (!pollingActive || testId !== currentTestId) return false;
  if (response.status === 404) {
    // The record is gone (a server restart wipes the in-memory
    // store, or it was evicted past the history cap): retrying
    // cannot help, so stop with a specific message.
    throw new Error("That speed test is no longer available — the server may have restarted. Please start a new test.");
  }
  if (!response.ok) {
    // A single failure may be transient (the server is mid-restart, a
    // proxy hiccup), so keep retrying; several in a row mean the error
    // is deterministic and the next ticks cannot help either.
    noteTransientPollError();
    return false;
  }
  // The error counter is reset only once the body below parses into
  // a usable status: resetting it here, on any HTTP-OK response,
  // meant a deterministic malformed-body/unusable-shape response
  // reset the count to 0 and then incremented it to 1 on every tick,
  // so it never reached MAX_CONSECUTIVE_POLL_ERRORS and the user
  // stared at a frozen "running" bar until the 10-minute deadline.
  let data;
  try {
    data = await response.json();
  } catch (_) {
    // A malformed body (a proxy error page, a truncated response) used
    // to throw out of here and kill the whole poll via the interval's
    // .catch, even though the test was still running fine server-side.
    // Treat it like any other transient poll failure instead.
    if (testId !== currentTestId) return false;
    noteTransientPollError();
    return false;
  }
  // Parsing the body awaited too: re-check staleness before applying
  // anything (or throwing) on behalf of a test that is no longer the
  // one being polled.
  if (!pollingActive || testId !== currentTestId) return false;
  if (!data || typeof data !== "object" || !["pending", "running", "completed", "failed", "cancelled"].includes(data.status)) {
    // A well-formed body with an unusable shape (a JSON string from a
    // proxy, or a status this client does not know): same treatment —
    // one bad tick must not end a healthy test.
    noteTransientPollError();
    return false;
  }
  consecutivePollErrors = 0;
  setProgress(data.progress);
  statusText.textContent = `Status: ${data.status}`;

  if (data.status === "completed") {
    // A completed record must carry a result; without this guard a
    // null result throws on .toFixed below, finish() never runs, and
    // the poll timer keeps crashing on the same status until timeout.
    if (!data.result) {
      errorBox.textContent = "Speed test completed but returned no result. Please try again.";
      errorBox.hidden = false;
      statusText.textContent = "Speed test failed.";
      finish();
    } else {
      downloadResult.textContent = fmtMetric(data.result.download_mbps);
      uploadResult.textContent = fmtMetric(data.result.upload_mbps);
      pingResult.textContent = fmtMetric(data.result.ping_ms);
      // The metrics above already guard missing values, but the server
      // fields did not: a completed payload without them rendered as
      // "undefined (undefined)". Fall back to "Unknown" like the API does.
      const serverName = displayText(data.result.server_name, "Unknown");
      const serverLocation = displayText(data.result.server_location, "Unknown");
      serverResult.textContent = `${serverName} (${serverLocation})`;
      statusText.textContent = "Speed test completed.";
      finish(true);
    }
  }

  if (data.status === "failed") {
    errorBox.textContent = displayText(data.error, "Speed test failed.");
    errorBox.hidden = false;
    statusText.textContent = "Speed test failed.";
    finish();
  }

  if (data.status === "cancelled") {
    // The user cancelled from another tab, or the cancel request
    // landed after this poll started: stop polling with the same
    // message the cancel button shows, not an error.
    statusText.textContent = "Speed test cancelled.";
    finish();
  }
  return ["completed", "failed", "cancelled"].includes(data.status);
  } finally {
    pollInFlight = false;
  }
}

cancelButton.addEventListener("click", async () => {
  if (!currentTestId) return;
  const testId = currentTestId;
  try {
    const response = await fetchWithTimeout(`/api/speedtest/cancel/${testId}`, { method: "POST" });
    if (!response.ok) {
      // Already finished, failed, or gone: the poll resolves the real
      // state on its next tick, so there is nothing to show here.
      return;
    }
    // A slow cancel response can land after the poll already saw the
    // cancellation, finish() re-enabled Start, and the user began a
    // new test: finishing again here would kill that new test's
    // polling. Only the test this click cancelled may be finished.
    if (currentTestId !== testId) return;
    statusText.textContent = "Speed test cancelled.";
    finish();
  } catch (_) {
    // The cancel request itself failed (network down): leave the poll
    // running — the test finishes on its own and the poll reports it.
  }
});

startButton.addEventListener("click", async () => {
  resetResults();
  startButton.disabled = true;
  statusText.textContent = "Starting speed test...";
  startElapsedTimer();

  try {
    const response = await fetchWithTimeout("/api/speedtest/start", { method: "POST" });
    if (!response.ok) {
      // Surface the server's reason (e.g. the 429 "too many active tests"
      // message) instead of a generic failure notice.
      let message = "Could not start speed test.";
      try {
        const errBody = await response.json();
        // displayText, not a truthiness check: a whitespace-only
        // detail is truthy, so it replaced the generic message with
        // a blank error box (the same trap the error field had).
        message = displayText(errBody && errBody.detail, message);
      } catch (_) {
        // Non-JSON error body: keep the generic message.
      }
      // The server may send a Retry-After hint (RFC 9110 §10.2.3, in
      // either its delay-seconds or HTTP-date form): tell the user
      // when it is worth trying again instead of retrying blindly.
      const retrySeconds = retryAfterSeconds(response.headers.get("retry-after"));
      if (retrySeconds !== null) {
        message += ` Please try again in about ${retrySeconds} seconds.`;
      }
      throw new Error(message);
    }

    const data = await response.json();
    // A 200 with a malformed body (a proxy error page parsed as JSON,
    // or a payload without a test id) used to send the poll to
    // /api/speedtest/status/undefined, which 404s with the misleading
    // "server may have restarted" message. Fail here instead. A
    // whitespace-only or padded id is the same trap (the browser
    // strips the trailing spaces, so the poll asks for a different
    // id), and so are "/", "?", "#", and "\\", which a URL parser
    // reads as path/query/fragment separators, truncating the id
    // before it reaches the server — the history loader already
    // skips such ids server-side for exactly this reason. A
    // dot-segment id ("." or "..") is normalised away by the URL
    // parser entirely, and a "%" id is percent-decoded by the
    // server before lookup ("a%2Fb" is looked up as "a/b"), so
    // neither can ever match the stored id either. A tab/newline/
    // carriage-return inside the id is stripped by the URL parser
    // before the request is sent ("a\tb" polls /status/ab), and a
    // lone surrogate is encoded as U+FFFD, so those cannot match
    // either — the history loader skips such ids server-side too.
    if (
      !data ||
      typeof data.test_id !== "string" ||
      !data.test_id.trim() ||
      data.test_id !== data.test_id.trim() ||
      data.test_id === "." ||
      data.test_id === ".." ||
      /[/?#\\%\t\n\r\ud800-\udfff]/.test(data.test_id)
    ) {
      throw new Error("Could not start speed test.");
    }
    statusText.textContent = "Speed test running...";
    currentTestId = data.test_id;
    cancelButton.disabled = false;
    // Guard against a wedged worker or a stale test id: stop polling after
    // ten minutes instead of hitting the status endpoint forever.
    const POLL_TIMEOUT_MS = 10 * 60 * 1000;
    const pollDeadline = Date.now() + POLL_TIMEOUT_MS;
    pollingActive = true;
    consecutivePollErrors = 0;
    consecutiveFetchFailures = 0;
    pollTimer = setInterval(() => {
      if (Date.now() > pollDeadline) {
        // The 1 s interval is throttled while the tab is in the
        // background, so the deadline can pass while the server-side
        // test already finished: check the real state once before
        // declaring a timeout, instead of reporting a failure for a
        // test that completed. A poll already in flight settles the
        // test on its own, so wait for the next tick then.
        if (pollInFlight) return;
        pollStatus(data.test_id).then((settled) => {
          // This final poll can still be in flight while the user
          // cancels this test and starts another: pollingActive is
          // true again (for the new test), so it alone cannot tell
          // this stale deadline apart — without the id check, the
          // timeout below finished the new test while it still ran.
          if (!pollingActive || currentTestId !== data.test_id) return;
          if (!settled) {
            errorBox.textContent = "The speed test is taking too long. Please try again.";
            errorBox.hidden = false;
            statusText.textContent = "Speed test timed out.";
            finish();
          }
        }).catch((error) => {
          if (!pollingActive || currentTestId !== data.test_id) return;
          errorBox.textContent = error.message;
          errorBox.hidden = false;
          finish();
        });
        return;
      }
      pollStatus(data.test_id).catch((error) => {
        // Same stale-response guard: a rejection landing after a
        // cancel-and-restart must not finish the newer test.
        if (!pollingActive || currentTestId !== data.test_id) return;
        errorBox.textContent = error.message;
        errorBox.hidden = false;
        finish();
      });
    }, 1000);
    await pollStatus(data.test_id);
  } catch (error) {
    // A start request that hits the fetch timeout rejects with a
    // raw TimeoutError ("signal timed out"): say what it means for
    // the user instead of showing the browser's wording.
    errorBox.textContent =
      error && error.name === "TimeoutError"
        ? "Could not reach the server. Check your connection and try again."
        : error.message;
    errorBox.hidden = false;
    statusText.textContent = "Unable to start speed test.";
    // The elapsed timer started before the POST; without this the stale
    // "Elapsed time: N seconds..." line stays under the error message.
    timeText.textContent = "A full test usually takes 60-120 seconds.";
    finish();
  }
});

// Show past tests as soon as the page loads, so results from earlier
// runs are visible without starting a new test.
loadHistory();

// The chart bitmap is sized to the panel width when it is drawn, but
// CSS then stretches it to the panel width: resizing the window left
// the bars stretched from the old bitmap and soft. Redraw at the new
// width instead; debounced so a drag does not redraw on every pixel,
// and skipped while there is nothing to draw.
let historyChartResizeTimer = null;
window.addEventListener("resize", () => {
  if (historyChartResizeTimer) clearTimeout(historyChartResizeTimer);
  historyChartResizeTimer = setTimeout(() => {
    if (lastHistoryTests) renderHistoryChart(lastHistoryTests);
  }, 150);
});
