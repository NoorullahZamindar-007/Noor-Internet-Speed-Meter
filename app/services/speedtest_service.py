from __future__ import annotations

from collections.abc import Callable
from typing import Any

import speedtest


def _mbps(bits_per_second: float | None) -> float:
    # Mbps = megabits per second; speedtest-cli returns bits per second.
    # A failed measurement can come back as None (or a non-numeric value);
    # that used to fail the whole test with a TypeError instead of
    # reporting a 0 Mbps measurement alongside the other results.
    # OverflowError too: float(10**400) raises it, not ValueError.
    # A bool is an int subclass, not a measurement (the schema rejects
    # bool metrics for the same reason): float(True) is 1.0.
    if isinstance(bits_per_second, bool):
        return 0.0
    try:
        value = float(bits_per_second) if bits_per_second is not None else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if value != value or value in (float("inf"), float("-inf")):
        return 0.0
    # A negative bitrate is not a measurement; clamp it instead of
    # reporting a nonsensical negative Mbps to the API and frontend.
    return round(max(value, 0.0) / 1_000_000, 2)


def _server_text(value: Any) -> str:
    # Server-list entries are not guaranteed to carry strings: a numeric
    # name or country used to crash str.join with TypeError below and
    # fail a test whose measurements had all succeeded. A bool is not
    # a name either: str(True) displayed a server literally called
    # "True" instead of falling back to the name/Unknown. Containers,
    # bytes, and non-finite floats carry no name either: str()ing them
    # displayed "['Test ISP']", "{'name': 'Kabul'}", "b'Kabul'", or
    # "nan" as the server instead of falling back the same way. An
    # absurdly large number is not a name either: str() of an int
    # with more than 4300 digits raises ValueError (Python's
    # int-to-string limit), which discarded a test whose
    # measurements had all succeeded, and str(1e308) displayed
    # "1e+308" as the server. Bound the magnitude before str().
    if isinstance(value, str):
        # Bound the length too: a server-list entry carrying a
        # megabyte-long "name" was stored verbatim in the history
        # file (pushing it past the load-time size cap, so the next
        # restart dropped the whole history) and rendered whole in
        # the result card. No real sponsor/city/country is anywhere
        # near 200 characters.
        return value.strip()[:200].strip()
    if isinstance(value, bool):
        return ""
    if isinstance(value, int) or (
        isinstance(value, float) and value == value and value not in (float("inf"), float("-inf"))
    ):
        return str(value) if value and abs(value) < 10**18 else ""
    return ""


def run_speed_test(progress_callback: Callable[[int], None] | None = None) -> dict[str, Any]:
    def progress(value: int) -> None:
        # Progress is a notification, not part of the measurement: a
        # callback that raises (the API's recorder failing to persist
        # an update, say) used to be caught by the wrapper below and
        # discard a test whose download/upload had already succeeded.
        if progress_callback:
            try:
                progress_callback(value)
            except Exception:
                pass

    try:
        st = speedtest.Speedtest()
        progress(10)
        best_server = st.get_best_server()

        progress(40)
        download_mbps = _mbps(st.download())

        progress(75)
        upload_mbps = _mbps(st.upload())
        # get_best_server() can return None and results.ping can be None
        # when no server answers; both used to crash here with a bare
        # TypeError inside the generic wrapper instead of a usable result.
        # Ping falls back to 0.0 (not None) because the API schema and the
        # frontend both expect a number here. A non-dict server value
        # would likewise crash on .get below, so it falls back too.
        best_server = best_server if isinstance(best_server, dict) else {}
        # st.results itself can be None (an interrupted run): the
        # best-server and ping guards above did not cover it, so a
        # successful measurement was thrown away on a bare
        # AttributeError instead of falling back to 0 ms ping.
        ping = st.results.ping if st.results is not None else None
        try:
            # A bool ping is not a measurement: float(True) fabricated
            # a 1.0 ms ping (the schema rejects bool metrics too).
            ping_ms = (
                round(float(ping), 2)
                if ping is not None and not isinstance(ping, bool)
                else 0.0
            )
        except (TypeError, ValueError, OverflowError):
            ping_ms = 0.0
        # NaN survives float()/round() above, a negative ping is not a
        # measurement, and +inf survives too: unlike download/upload,
        # ping was never checked for infinity, so an infinite ping
        # reached the API (and the frontend's toFixed) as an invalid
        # value instead of falling back to 0.0 like the other metrics.
        if ping_ms != ping_ms or ping_ms in (float("inf"), float("-inf")) or ping_ms < 0:
            ping_ms = 0.0

        server_name = _server_text(best_server.get("sponsor")) or _server_text(best_server.get("name")) or "Unknown"
        # When no sponsor is reported, server_name already is the server's
        # name; repeating it in the location ("Kabul (Kabul, AF)") is
        # redundant, so drop any location part that duplicates it. The
        # parts can also duplicate each other (a server whose name and
        # country are both "Kabul" rendered "Kabul, Kabul"), so keep
        # each distinct part once, in order.
        location_parts: list[str] = []
        for part in [_server_text(best_server.get("name")), _server_text(best_server.get("country"))]:
            if part and part != server_name and part not in location_parts:
                location_parts.append(part)
        server_location = ", ".join(location_parts)

        return {
            "download_mbps": download_mbps,
            "upload_mbps": upload_mbps,
            "ping_ms": ping_ms,
            "server_name": server_name,
            "server_location": server_location or "Unknown",
        }
    except Exception as exc:
        # Some library failures carry no message at all (a bare
        # ConnectionError/TimeoutError): interpolating it produced
        # "Speed test failed: ", which is non-blank, so the
        # frontend's fallback message never fired and the user got a
        # dangling colon with no reason. Name the exception type
        # instead so the error always says something.
        # Bound it like the schema bounds the stored error: a library
        # failure carrying a whole HTML error page was stored verbatim
        # in the history file and served whole on every poll.
        detail = str(exc).strip()[:500].strip() or type(exc).__name__
        raise RuntimeError(f"Speed test failed: {detail}") from exc
