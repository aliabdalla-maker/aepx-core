"""Regression coverage for the FastAPI lifespan-based startup/shutdown wiring
that replaced the removed `app.add_event_handler("startup", ...)` API (see
app/main.py's `_lifespan`). These tests are deliberately separate from
test_health.py's existing `test_import_does_not_start_background_monitor` /
`test_monitor_can_be_disabled` -- those still pass unchanged and are left
untouched; this file adds the lifespan-entry scenarios that weren't
previously exercised at all, since no prior test ever used
`with TestClient(...) as client:` to actually enter the lifespan.
"""
import threading

import pytest
from fastapi.testclient import TestClient

import app.main as main


def _reset_monitor_state():
    main._monitor_started.clear()
    main._monitor_stop.clear()
    main._monitor_thread = None


def _silence_monitor_work(monkeypatch):
    # Keep these lifespan tests fast and network-free: the monitor loop's
    # real work (health-checking 16 made-up hostnames, talking to
    # Kafka/Postgres/Governance) has nothing to do with proving the
    # lifespan wiring itself is correct, and would otherwise make these
    # tests slow and flaky in an environment with no real cluster behind
    # those hostnames.
    monkeypatch.setattr(main, "_check_services", lambda: None)
    monkeypatch.setattr(main, "_check_ollama", lambda: None)
    monkeypatch.setattr(main, "_recompute_reliability_and_circuits", lambda: None)


@pytest.fixture(autouse=True)
def _isolate_monitor_state():
    """Every test in this file gets a clean slate: app.main is a singleton
    module shared across the whole test session, so the monitor's
    start/stop/thread state must not leak between tests."""
    _reset_monitor_state()
    yield
    _reset_monitor_state()


def test_import_does_not_start_monitor_thread():
    # Re-stated at the lifespan-suite level (test_health.py already asserts
    # this once at import time, before any client is built): merely having
    # imported app.main -- with no lifespan entered -- must never have
    # started the background thread.
    assert not main._monitor_started.is_set()
    assert not any(t.name == "brain-monitor" for t in threading.enumerate())


def test_entering_lifespan_starts_monitor_exactly_once(monkeypatch):
    monkeypatch.setenv("BRAIN_MONITOR_ENABLED", "true")
    _silence_monitor_work(monkeypatch)

    with TestClient(main.app):
        assert main._monitor_started.is_set()
        brain_threads = [t for t in threading.enumerate() if t.name == "brain-monitor"]
        assert len(brain_threads) == 1
        assert brain_threads[0].is_alive()


def test_repeated_startup_does_not_create_duplicate_threads(monkeypatch):
    monkeypatch.setenv("BRAIN_MONITOR_ENABLED", "true")
    _silence_monitor_work(monkeypatch)

    with TestClient(main.app):
        first_thread = main._monitor_thread
        assert first_thread is not None

    # Lifespan shutdown already ran once. `_monitor_started` is a
    # has-this-process-ever-started-it latch (not a currently-running
    # flag), so re-entering the lifespan -- e.g. a second TestClient, or a
    # real process restarting its app without restarting the interpreter --
    # must not spin up a second thread.
    with TestClient(main.app):
        assert main._monitor_thread is first_thread

    assert sum(1 for t in threading.enumerate() if t.name == "brain-monitor") <= 1


def test_monitor_disabled_prevents_startup_through_lifespan(monkeypatch):
    monkeypatch.setenv("BRAIN_MONITOR_ENABLED", "false")
    _silence_monitor_work(monkeypatch)

    with TestClient(main.app):
        assert not main._monitor_started.is_set()

    assert not any(t.name == "brain-monitor" for t in threading.enumerate())


def test_existing_endpoints_respond_through_a_full_lifespan_cycle(monkeypatch):
    # Confirms the app is still instantiable and testable end-to-end
    # (startup -> request -> shutdown) against the currently pinned
    # fastapi==0.165.2, not just importable.
    monkeypatch.setenv("BRAIN_MONITOR_ENABLED", "false")
    _silence_monitor_work(monkeypatch)

    with TestClient(main.app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["service"] == "brain"
        assert body["monitoring"] == len(main.MONITORED_SERVICES)
