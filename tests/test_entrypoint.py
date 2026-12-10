"""Tests for the `python main.py` entry point: reload is opt-in.

Running the app used to enable uvicorn's auto-reloader unconditionally,
so any file change restarted the server (and its in-flight tests). A
plain run now serves stably; reload is only enabled when the
NOOR_SPEEDMETER_RELOAD environment variable says so.
"""

import socket

import main as entrypoint


def test_entrypoint_defaults_to_no_reload(monkeypatch):
    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    monkeypatch.delenv("NOOR_SPEEDMETER_RELOAD", raising=False)
    entrypoint.main()
    assert calls["reload"] is False
    assert calls["host"] == "127.0.0.1"
    assert calls["port"] == 8000


def test_entrypoint_reload_opt_in(monkeypatch):
    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    monkeypatch.setenv("NOOR_SPEEDMETER_RELOAD", "1")
    entrypoint.main()
    assert calls["reload"] is True


def test_entrypoint_reload_opt_in_accepts_true(monkeypatch):
    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    monkeypatch.setenv("NOOR_SPEEDMETER_RELOAD", "true")
    entrypoint.main()
    assert calls["reload"] is True


def test_entrypoint_reload_opt_in_accepts_yes_and_mixed_case(monkeypatch):
    # The code accepts "1", "true" and "yes" case-insensitively, but
    # only "1" and "true" were pinned: dropping "yes" from the set (or
    # the .lower() that makes "True" work) would have shipped silently.
    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    for value in ("yes", "YES", "True", " 1 "):
        monkeypatch.setenv("NOOR_SPEEDMETER_RELOAD", value)
        entrypoint.main()
        assert calls["reload"] is True


def test_entrypoint_reload_ignores_other_values(monkeypatch):
    # "on" reads like an opt-in but is not in the accepted set; pin
    # that, so widening (or narrowing) the set is a deliberate change.
    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    for value in ("0", "no", "on", "false", ""):
        monkeypatch.setenv("NOOR_SPEEDMETER_RELOAD", value)
        entrypoint.main()
        assert calls["reload"] is False


def test_entrypoint_host_and_port_overrides(monkeypatch):
    # Host and port used to be hardcoded, so the documented entry
    # point had no way to run on another port — the README's only
    # workaround was to abandon `python main.py` for uvicorn directly.
    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    monkeypatch.setenv("NOOR_SPEEDMETER_HOST", "0.0.0.0")
    monkeypatch.setenv("NOOR_SPEEDMETER_PORT", "8001")
    entrypoint.main()
    assert calls["host"] == "0.0.0.0"
    assert calls["port"] == 8001


def test_entrypoint_non_numeric_port_falls_back_to_8000(monkeypatch):
    # A typo in NOOR_SPEEDMETER_PORT must not crash startup.
    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    monkeypatch.setenv("NOOR_SPEEDMETER_PORT", "not-a-port")
    entrypoint.main()
    assert calls["port"] == 8000


def test_entrypoint_out_of_range_port_falls_back_to_8000(monkeypatch):
    # int() accepts "99999" and "0", but uvicorn raises on a port
    # outside 1-65535, so an out-of-range value used to crash startup
    # instead of falling back like a non-numeric one does.
    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    for bad_port in ("99999", "65536", "0", "-1"):
        monkeypatch.setenv("NOOR_SPEEDMETER_PORT", bad_port)
        entrypoint.main()
        assert calls["port"] == 8000


def test_entrypoint_unresolvable_host_falls_back_to_localhost(monkeypatch, capsys):
    # A typo in NOOR_SPEEDMETER_HOST used to reach uvicorn and crash
    # startup, while a bad port already fell back — the host follows
    # the same rule. The resolver is stubbed so the test does not
    # depend on real DNS.
    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    monkeypatch.setenv("NOOR_SPEEDMETER_HOST", "not-a-real-host.invalid")

    def _fail(*args, **kwargs):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(entrypoint.socket, "getaddrinfo", _fail)
    entrypoint.main()
    assert calls["host"] == "127.0.0.1"
    assert "not-a-real-host.invalid" in capsys.readouterr().err


def test_entrypoint_main_guard_calls_main(monkeypatch):
    # The `if __name__ == "__main__": main()` guard was the only line in
    # main.py the suite never executed: every other test calls main()
    # directly, so deleting or breaking the guard would have shipped
    # silently and `python main.py` would do nothing. Execute the file
    # as __main__ (with uvicorn.run stubbed) and pin that the guard
    # reaches main() with the documented defaults.
    import runpy
    from pathlib import Path

    calls = {}
    monkeypatch.setattr(
        entrypoint.uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs)
    )
    monkeypatch.delenv("NOOR_SPEEDMETER_RELOAD", raising=False)
    monkeypatch.delenv("NOOR_SPEEDMETER_HOST", raising=False)
    monkeypatch.delenv("NOOR_SPEEDMETER_PORT", raising=False)
    runpy.run_path(
        str(Path(entrypoint.__file__).resolve()), run_name="__main__"
    )
    assert calls["reload"] is False
    assert calls["host"] == "127.0.0.1"
    assert calls["port"] == 8000
