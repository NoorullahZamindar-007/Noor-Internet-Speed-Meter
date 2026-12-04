# Noor Internet Speed Meter

Noor Internet Speed Meter is a FastAPI web app for checking internet download speed, upload speed, ping, and the selected test server, replacing the earlier Tkinter desktop interface.

## Features
 
- FastAPI backend with a simple web interface
- Background speed tests so requests do not block
- Cancel a running speed test from the page
- Live progress polling from the browser
- Download, upload, ping, and server result cards
- Past test results listed on the page, newest first
- Bar chart of download/upload speeds across past tests
- Basic API tests that do not run a real speed test

## Project Structure

```text
app/
  main.py
  schemas.py
  services/
    speedtest_service.py
  templates/
    index.html
  static/
    css/styles.css
    js/app.js
tests/
  test_api.py
  test_speedtest_service.py
main.py
requirements.txt
requirements-dev.txt  # test-only dependencies (pytest, httpx)
README.md
.gitignore
```

## Installation

```bash
pip install -r requirements.txt
```

## Run The App

```bash
uvicorn app.main:app
```

Or:

```bash
python main.py
```

By default `python main.py` runs without auto-reload; set `NOOR_SPEEDMETER_RELOAD=1` (also accepts `true` or `yes`) to enable it while developing. Host and port default to `127.0.0.1:8000` and can be changed with `NOOR_SPEEDMETER_HOST` and `NOOR_SPEEDMETER_PORT`; a non-numeric or out-of-range port falls back to `8000`, and an unresolvable host falls back to `127.0.0.1`, instead of crashing startup.

Open:

```text
http://127.0.0.1:8000
```

## API Endpoints

| Method | Endpoint | Description |
| --- | --- | --- |
| GET | `/` | Main web page |
| GET | `/api/health` | Health check |
| POST | `/api/speedtest/start` | Start a background speed test |
| POST | `/api/speedtest/cancel/{test_id}` | Cancel a pending or running speed test |
| GET | `/api/speedtest/status/{test_id}` | Read speed test status |
| GET | `/api/speedtest/history` | List past speed tests, newest first |

## How It Works

The app creates a speed test job with a UUID, stores its status in memory, and runs the blocking `speedtest-cli` work in a thread. The browser polls the status endpoint once per second until the job completes or fails. Results are also persisted to `app/speedtest_history.json` (capped at 100 tests), so completed results survive a server restart; a test that was still running when the server stopped is marked failed on the next start.

At most 4 tests may be active at once; starting another returns `429` with a `Retry-After: 30` header. A test that runs longer than 5 minutes is marked failed so it cannot wedge an active slot forever.

Progress values are updated at these points:

- 0 when created
- 10 when selecting a server
- 40 when testing download speed
- 75 when testing upload speed
- 100 when completed

## Testing

```bash
pip install -r requirements-dev.txt
pytest
```

The tests mock the speed test function, so they do not use your network connection.

## Troubleshooting

- If `speedtest-cli` fails, check your internet connection and try again.
- If the app does not start, reinstall dependencies with `pip install -r requirements.txt`.
- If port `8000` is busy, run `uvicorn app.main:app --port 8001` (or `NOOR_SPEEDMETER_PORT=8001 python main.py`).
