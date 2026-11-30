"""Self-hosted start gate (app_lock.py + the two endpoints in app.py).

The contract: no APP_LOCK_PASSWORD means no gate at all (today's behaviour);
a wrong pair never gets a token; the signed token is the thing that reopens
the dashboard.
"""
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app_lock


def test_gate_is_off_without_a_password(monkeypatch):
    monkeypatch.delenv("APP_LOCK_PASSWORD", raising=False)
    assert not app_lock.enabled()
    # Nothing is issued, nothing verifies: the dashboard stays as open as before.
    assert app_lock.verify(app_lock.issue()) is None


def test_password_check_is_case_insensitive_on_the_username_only(monkeypatch):
    monkeypatch.setenv("APP_LOCK_USER", "Snipzy")
    monkeypatch.setenv("APP_LOCK_PASSWORD", "correct horse")
    assert app_lock.check("  snipzy ", "correct horse")
    assert not app_lock.check("snipzy", "Correct horse")
    assert not app_lock.check("other", "correct horse")


def test_token_round_trips_and_refuses_tampering(monkeypatch):
    monkeypatch.setenv("APP_LOCK_PASSWORD", "pw")
    token = app_lock.issue()
    assert app_lock.verify(token)["u"] == "snipzy"
    assert app_lock.verify("not-a-token") is None
    # Flipping one character of the signature invalidates it.
    last = "A" if token[-1] != "A" else "B"
    assert app_lock.verify(token[:-1] + last) is None


def test_token_expires(monkeypatch):
    monkeypatch.setenv("APP_LOCK_PASSWORD", "pw")
    token = app_lock.issue()
    later = SimpleNamespace(time=lambda: time.time() + 40 * 86400)
    monkeypatch.setattr(app_lock, "time", later)
    assert app_lock.verify(token) is None


def test_changing_the_password_signs_devices_out(monkeypatch):
    monkeypatch.setenv("APP_LOCK_PASSWORD", "pw")
    token = app_lock.issue()
    monkeypatch.setenv("APP_LOCK_PASSWORD", "another")
    assert app_lock.verify(token) is None


@pytest.fixture()
def client():
    import app as app_module
    return TestClient(app_module.app)


def test_config_reports_the_gate(monkeypatch, client):
    monkeypatch.delenv("APP_LOCK_PASSWORD", raising=False)
    assert client.get("/api/config").json()["appLockEnabled"] is False
    monkeypatch.setenv("APP_LOCK_PASSWORD", "pw")
    assert client.get("/api/config").json()["appLockEnabled"] is True


def test_login_and_session_endpoints(monkeypatch, client):
    monkeypatch.setenv("APP_LOCK_USER", "snipzy")
    monkeypatch.setenv("APP_LOCK_PASSWORD", "pw")

    bad = client.post("/api/auth/app-login", json={"username": "snipzy", "password": "nope"})
    assert bad.status_code == 401

    ok = client.post("/api/auth/app-login", json={"username": "snipzy", "password": "pw"})
    assert ok.status_code == 200
    token = ok.json()["token"]

    assert client.get("/api/auth/app-session").status_code == 401
    session = client.get("/api/auth/app-session", headers={"Authorization": f"Bearer {token}"})
    assert session.status_code == 200 and session.json() == {"ok": True, "username": "snipzy"}


def test_login_is_refused_when_no_password_is_configured(monkeypatch, client):
    monkeypatch.delenv("APP_LOCK_PASSWORD", raising=False)
    r = client.post("/api/auth/app-login", json={"username": "snipzy", "password": ""})
    assert r.status_code == 400
