import json

import httpx
import pytest
from fastapi.testclient import TestClient

import automation
import main


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Provide a FastAPI TestClient wired to an isolated temporary SQLite DB."""
    db_file = tmp_path / "test_admissions.db"
    monkeypatch.setenv("ADMISSIONS_DB_PATH", str(db_file))
    monkeypatch.setenv("WEBHOOK_SECRET", "test-secret-key")
    monkeypatch.setenv("ENFORCE_WEBHOOK_SIGNATURE", "true")
    monkeypatch.delenv("OUTBOUND_WEBHOOK_URL", raising=False)

    with TestClient(main.app) as test_client:
        yield test_client


def _post_signed_payment(client: TestClient, payload: dict, *, secret: str = "test-secret-key"):
    raw = json.dumps(payload).encode("utf-8")
    sig = automation.sign_payload(raw, secret=secret)
    return client.post(
        "/webhooks/payment",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Signature": sig,
        },
    )


def test_health_check_reports_connected_db(client):
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "database": "connected"}


def test_frontend_pages_and_assets_are_served(client):
    assert client.get("/").status_code == 200
    assert "Apply to the Cohort" in client.get("/").text
    assert client.get("/ops").status_code == 200
    assert "Internal Operations Dashboard" in client.get("/ops").text
    assert client.get("/static/styles.css").status_code == 200


def test_apply_creates_lead_and_normalizes_email(client):
    res = client.post(
        "/apply",
        json={"name": "  Riya Sharma  ", "email": "  Riya@Example.COM ", "track": "AI/ML"},
    )
    assert res.status_code == 201
    body = res.json()
    assert body["name"] == "Riya Sharma"
    assert body["email"] == "riya@example.com"
    assert body["status"] == "lead"
    assert body["mentor_id"] is None

    dashboard = client.get("/admin/dashboard").json()
    assert dashboard["summary"]["leads"] == 1
    assert any(log["action"] == "student_applied" and log["status"] == "ok" for log in dashboard["automation_logs"])


def test_apply_rejects_duplicate_email_case_insensitive(client):
    first = client.post(
        "/apply",
        json={"name": "Aman Verma", "email": "aman@example.com", "track": "Web Dev"},
    )
    assert first.status_code == 201

    dup = client.post(
        "/apply",
        json={"name": "Aman Duplicate", "email": "AMAN@example.com", "track": "Web Dev"},
    )
    assert dup.status_code == 409
    assert "already applied" in dup.json()["detail"].lower()


def test_apply_rejects_invalid_payload(client):
    res = client.post(
        "/apply",
        json={"name": "A", "email": "not-an-email", "track": "Blockchain"},
    )
    assert res.status_code == 422


def test_payment_webhook_rejects_missing_or_invalid_signature(client):
    client.post(
        "/apply",
        json={"name": "Neha", "email": "neha@example.com", "track": "AI/ML"},
    )
    payload = {
        "event_id": "evt_bad_sig",
        "student_email": "neha@example.com",
        "amount_usd": 499,
        "status": "succeeded",
    }

    missing = client.post("/webhooks/payment", json=payload)
    assert missing.status_code == 401

    wrong = _post_signed_payment(client, payload, secret="wrong-secret")
    assert wrong.status_code == 401

    # Confirm signature rejection was logged for ops visibility.
    errors = client.get("/admin/dashboard?log_status=error").json()["automation_logs"]
    assert any(log["action"] == "webhook_signature" for log in errors)


def test_payment_webhook_enrolls_and_load_balances_mentors(client):
    # Seeded AI/ML mentors: Aarav (cap=2, id=1) and Kenji (cap=1, id=3)
    for i in range(1, 3):
        res = client.post(
            "/apply",
            json={"name": f"Student {i}", "email": f"s{i}@example.com", "track": "AI/ML"},
        )
        assert res.status_code == 201

    p1 = _post_signed_payment(
        client,
        {"event_id": "evt_1", "student_email": "s1@example.com", "amount_usd": 499, "status": "succeeded"},
    )
    assert p1.status_code == 200
    assert p1.json()["outcome"] == "enrolled"
    first_mentor_id = p1.json()["student"]["mentor_id"]

    p2 = _post_signed_payment(
        client,
        {"event_id": "evt_2", "student_email": "s2@example.com", "amount_usd": 499, "status": "succeeded"},
    )
    assert p2.status_code == 200
    assert p2.json()["outcome"] == "enrolled"
    second_mentor_id = p2.json()["student"]["mentor_id"]

    # Second student should go to the other AI/ML mentor (0 assigned < 1 assigned).
    assert first_mentor_id != second_mentor_id


def test_payment_webhook_is_idempotent_on_duplicate_event_id(client):
    client.post(
        "/apply",
        json={"name": "Dev Patel", "email": "dev@example.com", "track": "Web Dev"},
    )
    payload = {
        "event_id": "evt_idem_001",
        "student_email": "dev@example.com",
        "amount_usd": 499,
        "status": "succeeded",
    }

    first = _post_signed_payment(client, payload)
    assert first.status_code == 200
    assert first.json()["outcome"] == "enrolled"
    assigned_mentor_id = first.json()["student"]["mentor_id"]

    replay = _post_signed_payment(client, payload)
    assert replay.status_code == 200
    assert replay.json()["outcome"] == "already_processed"
    assert replay.json()["student"]["mentor_id"] == assigned_mentor_id

    dashboard = client.get("/admin/dashboard").json()
    assert len(dashboard["payments"]) == 1
    assert dashboard["summary"]["total_revenue_usd"] == 499.0


def test_failed_payment_leaves_student_as_lead(client):
    client.post(
        "/apply",
        json={"name": "Kiran Rao", "email": "kiran@example.com", "track": "Web Dev"},
    )
    res = _post_signed_payment(
        client,
        {"event_id": "evt_fail_1", "student_email": "kiran@example.com", "amount_usd": 499, "status": "failed"},
    )
    assert res.status_code == 200
    assert res.json()["outcome"] == "payment_failed"
    assert res.json()["student"]["status"] == "lead"
    assert res.json()["student"]["mentor_id"] is None

    dashboard = client.get("/admin/dashboard").json()
    assert dashboard["summary"]["total_revenue_usd"] == 0.0
    assert dashboard["summary"]["leads"] == 1


def test_no_mentor_capacity_sets_onboarding_failed_and_retry_succeeds(client):
    # Web Dev starts with 1 mentor (Priya) with max_students=2.
    for i in range(1, 4):
        client.post(
            "/apply",
            json={"name": f"Web {i}", "email": f"web{i}@example.com", "track": "Web Dev"},
        )

    for i in range(1, 3):
        res = _post_signed_payment(
            client,
            {"event_id": f"evt_web_{i}", "student_email": f"web{i}@example.com", "amount_usd": 499, "status": "succeeded"},
        )
        assert res.json()["outcome"] == "enrolled"

    overflow = _post_signed_payment(
        client,
        {"event_id": "evt_web_3", "student_email": "web3@example.com", "amount_usd": 499, "status": "succeeded"},
    )
    assert overflow.status_code == 200
    assert overflow.json()["outcome"] == "onboarding_failed"
    student_id = overflow.json()["student"]["id"]
    assert overflow.json()["student"]["status"] == "onboarding_failed"

    # Retrying before adding capacity keeps status onboarding_failed.
    retry_fail = client.post(f"/admin/students/{student_id}/retry-onboarding")
    assert retry_fail.status_code == 200
    assert retry_fail.json()["outcome"] == "onboarding_failed"

    # Add a new Web Dev mentor and retry onboarding.
    add_mentor = client.post(
        "/admin/mentors",
        json={"name": "Maya Lin", "email": "maya@cohortops.demo", "track": "Web Dev", "max_students": 2},
    )
    assert add_mentor.status_code == 201

    retry_ok = client.post(f"/admin/students/{student_id}/retry-onboarding")
    assert retry_ok.status_code == 200
    assert retry_ok.json()["outcome"] == "enrolled"
    assert retry_ok.json()["student"]["mentor_name"] == "Maya Lin"


def test_outbound_webhook_failure_does_not_rollback_enrollment(client, monkeypatch):
    monkeypatch.setenv("OUTBOUND_WEBHOOK_URL", "https://example.invalid/webhook")

    def boom(*args, **kwargs):
        raise httpx.ConnectError("simulated downstream outage")

    monkeypatch.setattr(automation.httpx, "post", boom)

    client.post(
        "/apply",
        json={"name": "Tara", "email": "tara@example.com", "track": "AI/ML"},
    )
    pay = _post_signed_payment(
        client,
        {"event_id": "evt_outage_1", "student_email": "tara@example.com", "amount_usd": 499, "status": "succeeded"},
    )
    assert pay.status_code == 200
    assert pay.json()["outcome"] == "enrolled"
    assert pay.json()["outbound_webhook"]["ok"] is False

    dashboard = client.get("/admin/dashboard?log_status=error").json()
    assert any(log["action"] == "webhook_dispatch" for log in dashboard["automation_logs"])


def test_dashboard_metrics_simulate_payment_and_csv_export(client):
    created = client.post(
        "/apply",
        json={"name": "Zoya Khan", "email": "zoya@example.com", "track": "AI/ML"},
    ).json()

    sim = client.post(
        f"/admin/simulate-payment/{created['id']}",
        json={"amount_usd": 499, "status": "succeeded"},
    )
    assert sim.status_code == 200
    assert sim.json()["outcome"] == "enrolled"

    dashboard = client.get("/admin/dashboard").json()
    assert dashboard["summary"]["total_students"] == 1
    assert dashboard["summary"]["enrolled"] == 1
    assert dashboard["summary"]["total_revenue_usd"] == 499.0

    csv_res = client.get("/admin/logs/export")
    assert csv_res.status_code == 200
    assert csv_res.headers["content-type"].startswith("text/csv")
    assert "student_applied" in csv_res.text
    assert "student_enrolled" in csv_res.text


def test_payment_webhook_returns_404_for_unknown_student(client):
    res = _post_signed_payment(
        client,
        {"event_id": "evt_ghost", "student_email": "ghost@example.com", "amount_usd": 100, "status": "succeeded"},
    )
    assert res.status_code == 404
