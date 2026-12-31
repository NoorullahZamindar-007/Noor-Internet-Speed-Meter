"""Unit tests for the speedtest service with a stubbed speedtest library."""

import sys
import types

import pytest


def _install_fake_speedtest(best_server, ping, download=50_000_000, upload=10_000_000, raise_on=None, progress_callback=None, results_missing=False, error_message=None):
    """Install a fake ``speedtest`` module, then import the service fresh.

    raise_on names a step ("download", "upload", "best_server") whose
    fake raises, to exercise the failure path.
    """
    fake = types.ModuleType("speedtest")

    class FakeResults:
        pass

    results = FakeResults()
    results.ping = ping

    class FakeSpeedtest:
        def __init__(self):
            # results_missing models an interrupted run whose
            # Speedtest object has no results object at all.
            self.results = None if results_missing else results

        def get_best_server(self):
            if raise_on == "best_server":
                raise ConnectionError("no server reachable")
            return best_server

        def download(self):
            if raise_on == "download":
                raise ConnectionError(
                    "network down" if error_message is None else error_message
                )
            return download

        def upload(self):
            if raise_on == "upload":
                raise ConnectionError("network down")
            return upload

    fake.Speedtest = FakeSpeedtest
    # Restore both modules afterwards: leaving the fake installed would
    # silently make any later test file import the stub instead of the
    # real speedtest library, depending on test-file ordering.
    real_speedtest = sys.modules.get("speedtest")
    real_service = sys.modules.get("app.services.speedtest_service")
    sys.modules["speedtest"] = fake
    sys.modules.pop("app.services.speedtest_service", None)
    try:
        from app.services.speedtest_service import run_speed_test

        return run_speed_test(progress_callback)
    finally:
        if real_speedtest is None:
            sys.modules.pop("speedtest", None)
        else:
            sys.modules["speedtest"] = real_speedtest
        if real_service is None:
            sys.modules.pop("app.services.speedtest_service", None)
        else:
            sys.modules["app.services.speedtest_service"] = real_service


def test_missing_server_and_ping_fall_back_to_unknown_and_zero():
    result = _install_fake_speedtest(best_server=None, ping=None)

    assert result["server_name"] == "Unknown"
    assert result["server_location"] == "Unknown"
    assert result["ping_ms"] == 0.0
    assert result["download_mbps"] == 50.0
    assert result["upload_mbps"] == 10.0


def test_missing_results_object_falls_back_to_zero_ping():
    # st.results itself can be None after an interrupted run: the
    # measurement used to be thrown away on a bare AttributeError
    # even though download/upload had already succeeded.
    result = _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "AF"},
        ping=12.0,
        results_missing=True,
    )

    assert result["ping_ms"] == 0.0
    assert result["download_mbps"] == 50.0
    assert result["upload_mbps"] == 10.0


def test_missing_or_bad_speeds_fall_back_to_zero():
    result = _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "AF"},
        ping="not-a-number",
        download=None,
        upload=float("inf"),
    )

    assert result["download_mbps"] == 0.0
    assert result["upload_mbps"] == 0.0
    assert result["ping_ms"] == 0.0
    assert result["server_name"] == "Test ISP"


def test_non_numeric_speed_values_fall_back_to_zero():
    # float() raises ValueError on a string like "fast" and TypeError
    # on a non-numeric object: both used to escape _mbps and fail a
    # test whose other measurements had all succeeded.
    result = _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "AF"},
        ping=12.0,
        download="not-a-number",
        upload={"not": "a number"},
    )

    assert result["download_mbps"] == 0.0
    assert result["upload_mbps"] == 0.0
    assert result["ping_ms"] == 12.0


def test_negative_and_non_finite_measurements_clamp_to_zero():
    # Negative bitrates/ping are not measurements, and NaN survives
    # float()/round() — all three used to reach the API as-is.
    result = _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "AF"},
        ping=float("nan"),
        download=-10_000_000,
        upload=-5_000_000,
    )

    assert result["download_mbps"] == 0.0
    assert result["upload_mbps"] == 0.0
    assert result["ping_ms"] == 0.0

    result = _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "AF"},
        ping=-12.5,
    )

    assert result["ping_ms"] == 0.0
    assert result["download_mbps"] == 50.0


def test_infinite_ping_clamps_to_zero():
    # Download/upload already clamped non-finite values, but ping only
    # handled NaN/negative: an infinite ping used to reach the API as-is.
    result = _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "AF"},
        ping=float("inf"),
    )

    assert result["ping_ms"] == 0.0
    assert result["download_mbps"] == 50.0


def test_location_does_not_repeat_server_name_when_sponsor_missing():
    # Without a sponsor, server_name falls back to the server's name, so
    # the old location ("Kabul, AF") repeated it in the frontend's
    # "Kabul (Kabul, AF)" rendering; only the country remains.
    result = _install_fake_speedtest(
        best_server={"name": "Kabul", "country": "AF"},
        ping=12.0,
    )

    assert result["server_name"] == "Kabul"
    assert result["server_location"] == "AF"


def test_location_does_not_repeat_a_part_that_matches_the_country():
    # The dedup against server_name did not cover the parts repeating
    # each other: a server whose name and country are both "Kabul"
    # (with a distinct sponsor) rendered location "Kabul, Kabul".
    result = _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "Kabul"},
        ping=12.0,
    )

    assert result["server_name"] == "Test ISP"
    assert result["server_location"] == "Kabul"


def test_non_string_server_fields_are_coerced_not_crashed():
    # A malformed server list can report numeric name/country values;
    # those used to crash str.join and fail a test whose measurements
    # had all succeeded.
    result = _install_fake_speedtest(
        best_server={"sponsor": 123, "name": 456, "country": 789},
        ping=12.0,
    )

    assert result["server_name"] == "123"
    assert result["server_location"] == "456, 789"
    assert result["download_mbps"] == 50.0


def test_container_and_non_finite_server_fields_fall_back():
    # A malformed server list can also carry containers, bytes, or
    # non-finite floats: str()ing them displayed "['Test ISP']" as
    # the server name (and "{'name': 'Kabul'}", "b'Kabul'", or "nan"
    # in the location) instead of falling back to the real name or
    # Unknown, like a bool field already did.
    result = _install_fake_speedtest(
        best_server={"sponsor": ["Test ISP"], "name": "Kabul", "country": "AF"},
        ping=12.0,
    )

    assert result["server_name"] == "Kabul"
    assert result["server_location"] == "AF"

    result = _install_fake_speedtest(
        best_server={"sponsor": b"Test ISP", "name": float("nan"), "country": float("inf")},
        ping=12.0,
    )

    assert result["server_name"] == "Unknown"
    assert result["server_location"] == "Unknown"
    assert result["download_mbps"] == 50.0


def test_speedtest_library_failure_is_wrapped_as_runtime_error():
    # A failure inside the speedtest library is wrapped as
    # RuntimeError("Speed test failed: ...") so the API can report it
    # cleanly; no test made the fake raise, so the wrap was unpinned.
    with pytest.raises(RuntimeError, match="Speed test failed: network down"):
        _install_fake_speedtest(best_server={}, ping=10, raise_on="download")

    with pytest.raises(RuntimeError, match="Speed test failed: no server reachable"):
        _install_fake_speedtest(best_server={}, ping=10, raise_on="best_server")


def test_progress_callback_reports_each_stage():
    # The frontend's progress bar depends on these values (10 server
    # selected, 40 download done, 75 upload done); no test passed a
    # callback through, so the stages were unpinned.
    seen: list[int] = []
    _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "AF"},
        ping=12.0,
        progress_callback=seen.append,
    )

    assert seen == [10, 40, 75]


def test_bool_measurements_and_server_fields_are_not_values():
    # A bool is an int subclass: float(True) fabricated a 1.0 ms ping,
    # and str(True) named the server "True" instead of falling back to
    # its real name. The API schema already rejects bool metrics; the
    # service must not manufacture them in the first place.
    result = _install_fake_speedtest(
        best_server={"sponsor": True, "name": "Kabul", "country": "AF"},
        ping=True,
        download=True,
    )

    assert result["ping_ms"] == 0.0
    assert result["download_mbps"] == 0.0
    assert result["upload_mbps"] == 10.0
    assert result["server_name"] == "Kabul"
    assert result["server_location"] == "AF"


def test_huge_int_measurements_fall_back_to_zero():
    # float(10**400) raises OverflowError, which the TypeError/
    # ValueError guards missed: one absurd metric failed the whole
    # test instead of falling back to 0 like None/NaN/inf do.
    result = _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "AF"},
        ping=10**400,
        download=10**400,
    )

    assert result["download_mbps"] == 0.0
    assert result["ping_ms"] == 0.0
    assert result["upload_mbps"] == 10.0


def test_empty_library_error_message_falls_back_to_exception_type():
    # A bare ConnectionError() stringifies to "": wrapping it verbatim
    # produced "Speed test failed: ", which is non-blank, so the
    # frontend's fallback message never fired and the user saw a
    # dangling colon with no reason. The wrap must name the type.
    with pytest.raises(RuntimeError, match="Speed test failed: ConnectionError"):
        _install_fake_speedtest(
            best_server={}, ping=10, raise_on="download", error_message=""
        )


def test_failing_progress_callback_does_not_discard_the_measurement():
    # Progress is a notification, not part of the measurement: a
    # callback that raises (the API's recorder failing to persist an
    # update) used to be wrapped as "Speed test failed" and throw
    # away download/upload results that had already succeeded.
    def exploding_callback(_progress):
        raise RuntimeError("could not record progress")

    result = _install_fake_speedtest(
        best_server={"sponsor": "Test ISP", "name": "Kabul", "country": "AF"},
        ping=12.0,
        progress_callback=exploding_callback,
    )

    assert result["download_mbps"] == 50.0
    assert result["upload_mbps"] == 10.0
    assert result["ping_ms"] == 12.0


def test_absurdly_large_numeric_server_fields_fall_back():
    # str() of an int with more than 4300 digits raises ValueError
    # (Python's int-to-string limit): a sponsor reported as such an
    # int discarded a test whose measurements had all succeeded,
    # instead of falling back to the server's name like other
    # unusable fields. A huge finite float is not a name either —
    # str(1e308) displayed "1e+308" as the country.
    result = _install_fake_speedtest(
        best_server={"sponsor": 10**5000, "name": "Kabul", "country": 1e308},
        ping=12.0,
    )

    assert result["server_name"] == "Kabul"
    assert result["server_location"] == "Unknown"
    assert result["download_mbps"] == 50.0
    assert result["upload_mbps"] == 10.0


def test_absurdly_long_server_text_is_bounded():
    # A server-list entry carrying a megabyte-long "name" was stored
    # verbatim in the history file (pushing it past the load-time
    # size cap, so the next restart dropped the whole history) and
    # rendered whole in the result card. Bound it at the source.
    result = _install_fake_speedtest(
        best_server={"sponsor": "S" * 5000, "name": "Kabul", "country": "C" * 5000},
        ping=12.0,
    )

    assert result["server_name"] == "S" * 200
    assert result["server_location"] == "Kabul, " + "C" * 200
