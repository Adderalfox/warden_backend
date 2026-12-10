"""The built-in demo account: seeded, synthetic data only, read-only, and invisible to real-data checks."""
import pytest
from fastapi.testclient import TestClient

from app.api.v1 import auth as auth_api
from app.auth.db import db, reset_db
from app.core.config import settings
from app.core.store import store

DEMO = {"email": "demo@gmail.com", "password": "12345678*"}
REAL = {"email": "ada@example.com", "name": "Ada", "password": "correct horse battery"}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "auth_allow_signup", True)
    monkeypatch.setattr(settings, "demo_user_enabled", True)
    monkeypatch.setattr(settings, "metrics_source", "kubernetes")   # production-like: NOT globally demo
    monkeypatch.setattr(settings, "metrics_enabled", False)         # no collector against a missing cluster
    auth_api._FAILS.clear()
    reset_db()
    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def real_incident():
    inc = {
        "incident_id": "real-1", "service_name": "payments", "status": "FAILED", "error_summary": "secret prod outage",
        "raw_stack_trace": "", "logs_collected": [], "git_context": {}, "proposed_diff": None, "test_passed": False,
        "pr_url": None, "agent_logs": [], "repo_url": "", "repo_path": "", "affected_files": [], "namespace": "prod",
        "approval_decision": None, "failure_reason": None,
    }
    store.put(inc)
    yield inc
    store._incidents.pop("real-1", None)
    store._created.pop("real-1", None)


def login_demo(client):
    return client.post("/api/v1/auth/login", json=DEMO)


def test_demo_user_is_seeded_with_the_configured_credentials(client):
    r = login_demo(client)
    assert r.status_code == 200
    body = r.json()
    assert body["email"] == "demo@gmail.com" and body["name"] == "demo" and body["is_demo"] is True


def test_demo_user_does_not_count_as_a_real_account(client):
    cfg = client.get("/api/v1/auth/config").json()
    assert cfg["first_user"] is True                       # the "create the first account" flow still works
    assert cfg["demo"] == {"email": "demo@gmail.com", "password": "12345678*"}
    assert db().count_users() == 0


def test_demo_user_gets_synthetic_data_even_when_server_is_not_in_demo_mode(client):
    login_demo(client)
    status = client.get("/api/v1/metrics/status").json()
    assert status["synthetic"] is True and status["source"] == "demo"
    ns = client.get("/api/v1/metrics/namespaces").json()["namespaces"]
    assert "demo" in ns
    dash = client.get("/api/v1/metrics/dashboard", params={"namespace": "demo"}).json()
    assert dash["source"]["synthetic"] is True and dash["pods"]
    ov = client.get("/api/v1/analytics/overview", params={"namespace": "demo"}).json()
    assert ov["cluster"]["synthetic"] is True


def test_real_users_are_unaffected_and_do_not_get_demo_data(client):
    assert client.post("/api/v1/auth/signup", json=REAL).status_code == 201
    assert client.get("/api/v1/auth/me").json()["is_demo"] is False
    status = client.get("/api/v1/metrics/status").json()
    assert status["synthetic"] is False and status["source"] == "kubernetes"
    # demo mode must not leak across requests/sessions on the same server
    client.post("/api/v1/auth/logout")
    login_demo(client)
    assert client.get("/api/v1/metrics/status").json()["synthetic"] is True
    client.post("/api/v1/auth/logout")
    client.post("/api/v1/auth/login", json={"email": REAL["email"], "password": REAL["password"]})
    assert client.get("/api/v1/metrics/status").json()["synthetic"] is False


def test_demo_account_is_read_only(client):
    login_demo(client)
    assert client.patch("/api/v1/auth/me", json={"name": "hacked"}).status_code == 403
    r = client.post("/api/v1/auth/password", json={"current_password": DEMO["password"], "new_password": "locked out everyone"})
    assert r.status_code == 403
    client.post("/api/v1/auth/logout")
    assert login_demo(client).status_code == 200            # password unchanged


def test_nobody_can_register_the_demo_email(client):
    r = client.post("/api/v1/auth/signup", json={**REAL, "email": "DEMO@gmail.com"})
    assert r.status_code == 409


def test_demo_user_cannot_see_real_incidents(client, real_incident):
    assert client.post("/api/v1/auth/signup", json=REAL).status_code == 201
    assert [i["incident_id"] for i in client.get("/api/v1/incidents").json()] == ["real-1"]
    assert client.get("/api/v1/analytics/overview").json()["incidents"]["kpis"]["total"] == 1
    client.post("/api/v1/auth/logout")

    login_demo(client)
    assert client.get("/api/v1/incidents").json() == []
    assert client.get("/api/v1/incidents/real-1").status_code == 404
    assert client.get("/api/v1/incidents/real-1/stream").status_code == 404
    assert client.get("/api/v1/analytics/overview", params={"namespace": "demo"}).json()["incidents"]["kpis"]["total"] == 0


def test_password_env_change_is_applied_on_next_start(client, monkeypatch):
    assert login_demo(client).status_code == 200
    client.post("/api/v1/auth/logout")
    monkeypatch.setattr(settings, "demo_user_password", "a-new-demo-password")
    reset_db()                                              # simulates a restart: seeding runs again
    assert login_demo(client).status_code == 401
    assert client.post("/api/v1/auth/login", json={**DEMO, "password": "a-new-demo-password"}).status_code == 200


def test_demo_can_be_disabled(client, monkeypatch):
    monkeypatch.setattr(settings, "demo_user_enabled", False)
    reset_db()
    assert login_demo(client).status_code == 401
    assert client.get("/api/v1/auth/config").json()["demo"] is None
