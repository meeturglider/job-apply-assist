from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import AccountStore
from app.config import Settings
from app.main import create_app

JOBS = "/api/integrations/v1/jobs"
JOB_TEXT = (
    "Senior Platform Engineer. Requirements: 5+ years building Python services, "
    "Kubernetes in production, AWS, CI/CD pipelines, and mentoring engineers. "
    "Nice to have: Terraform and Go."
)


def _settings(tmp_path: Path, master_text: str, **overrides: object) -> Settings:
    master = tmp_path / "MASTER_RESUME.md"
    master.write_text(master_text, encoding="utf-8")
    defaults: dict[str, object] = {
        "llm_provider": "none",
        "master_resume_path": master,
        "master_resume_owner": "owner@example.com",
        "portfolio_enabled": False,
        "portfolio_base_url": "http://127.0.0.1:9",
        "data_dir": tmp_path / "data",
        "shared_password": "",
        "portal_mode": True,
        "rate_limit_per_minute": 120,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _register(client: TestClient, email: str) -> dict[str, str]:
    response = client.post("/api/auth/register", json={"email": email, "password": "long-password"})
    assert response.status_code == 200
    return {"x-csrf-token": str(response.json()["csrf_token"])}


def _create_token(client: TestClient, csrf: dict[str, str], name: str = "JobScout") -> str:
    response = client.post("/api/account/tokens", json={"name": name}, headers=csrf)
    assert response.status_code == 200, response.text
    token = str(response.json()["token"])
    assert token.startswith("jaa_")
    return token


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _job(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "url": "https://careers.example.com/jobs/123",
        "company": "Example Bank",
        "role": "Platform Engineer",
        "location": "Bengaluru",
        "posted_at": "2026-12-10",
        "requisition_id": "REQ-123",
        "verification": "verified",
        "verification_note": "Found on the company careers site.",
        "checked_url": "https://careers.example.com/jobs/123",
        "fit_notes": "Strong Kubernetes match.",
    }
    payload.update(overrides)
    return payload


def test_token_lifecycle_and_storage(tmp_path: Path, master_text: str) -> None:
    settings = _settings(tmp_path, master_text)
    with TestClient(create_app(settings)) as client:
        csrf = _register(client, "owner@example.com")
        assert client.post("/api/account/tokens", json={"name": "x"}).status_code == 403
        token = _create_token(client, csrf)

        listed = client.get("/api/account/tokens").json()["tokens"]
        assert [item["name"] for item in listed] == ["JobScout"]
        assert listed[0]["hint"] == token[-4:]
        assert listed[0]["last_used_at"] is None
        assert token not in client.get("/api/account/tokens").text

        assert client.get(JOBS, headers=_bearer(token)).status_code == 200
        assert client.get("/api/account/tokens").json()["tokens"][0]["last_used_at"]

        token_id = listed[0]["id"]
        assert client.delete(f"/api/account/tokens/{token_id}").status_code == 403
        assert client.delete(f"/api/account/tokens/{token_id}", headers=csrf).status_code == 200
        assert client.get(JOBS, headers=_bearer(token)).status_code == 401

    raw = (tmp_path / "data" / "accounts.db").read_bytes()
    assert token.encode() not in raw


def test_integration_routes_accept_only_valid_bearer_tokens(
    tmp_path: Path, master_text: str
) -> None:
    with TestClient(create_app(_settings(tmp_path, master_text))) as client:
        csrf = _register(client, "owner@example.com")
        token = _create_token(client, csrf)

        # A signed-in browser session (cookie plus CSRF) is not enough.
        cookie_only = client.post(JOBS, json=_job(), headers=csrf)
        assert cookie_only.status_code == 401
        assert cookie_only.headers["www-authenticate"] == "Bearer"

        for header in ("Bearer jaa_wrong", f"Basic {token}", token):
            response = client.get(JOBS, headers={"Authorization": header})
            assert response.status_code == 401

    # A token cannot reach ordinary routes such as the application list or profile.
    with TestClient(create_app(_settings(tmp_path, master_text))) as robot:
        assert robot.get("/api/applications", headers=_bearer(token)).status_code == 401
        assert robot.get("/api/profile/status", headers=_bearer(token)).status_code == 401
        assert robot.get("/api/account/tokens", headers=_bearer(token)).status_code == 401
        assert robot.get(JOBS, headers=_bearer(token)).status_code == 200


def test_push_creates_draft_and_repeat_push_updates_it(tmp_path: Path, master_text: str) -> None:
    with TestClient(create_app(_settings(tmp_path, master_text))) as client:
        csrf = _register(client, "owner@example.com")
        auth = _bearer(_create_token(client, csrf))

        first = client.post(JOBS, json=_job(), headers=auth)
        assert first.status_code == 201, first.text
        body = first.json()
        assert body["created"] is True
        job = body["job"]
        assert job["status"] == "draft"
        assert job["tracker_status"] == "draft"
        assert job["external"]["source"] == "jobscout"
        assert job["external"]["verification"] == "verified"
        assert job["open_url"] == f"http://testserver/?application={job['id']}"

        # The same requisition at a new URL updates the existing entry, keeping first_seen_at.
        again = client.post(
            JOBS,
            json=_job(url="https://careers.example.com/jobs/123?src=feed", verification="repost"),
            headers=auth,
        )
        assert again.status_code == 200
        assert again.json()["created"] is False
        assert again.json()["job"]["id"] == job["id"]
        assert again.json()["job"]["url"] == "https://careers.example.com/jobs/123"
        assert again.json()["job"]["external"]["verification"] == "repost"
        assert again.json()["job"]["external"]["first_seen_at"] == job["external"]["first_seen_at"]

        other = client.post(
            JOBS,
            json=_job(url="https://careers.example.com/jobs/456", requisition_id="REQ-456"),
            headers=auth,
        )
        assert other.json()["created"] is True

        listed = client.get(JOBS, params={"source": "jobscout"}, headers=auth).json()["jobs"]
        assert {item["id"] for item in listed} == {job["id"], other.json()["job"]["id"]}
        assert client.get(JOBS, params={"source": "other"}, headers=auth).json()["jobs"] == []

        # The pushed job is a normal draft in the owner's own application list.
        records = client.get("/api/applications").json()["applications"]
        assert {record["id"] for record in records} == {job["id"], other.json()["job"]["id"]}


def test_push_validates_input(tmp_path: Path, master_text: str) -> None:
    with TestClient(create_app(_settings(tmp_path, master_text))) as client:
        csrf = _register(client, "owner@example.com")
        auth = _bearer(_create_token(client, csrf))
        assert (
            client.post(JOBS, json=_job(url="javascript:alert(1)"), headers=auth).status_code == 422
        )
        assert (
            client.post(JOBS, json=_job(verification="trust-me"), headers=auth).status_code == 422
        )
        assert client.post(JOBS, json=_job(source="Job Scout!"), headers=auth).status_code == 422
        assert client.post(JOBS, json=_job(checked_url="ftp://x"), headers=auth).status_code == 422


def test_tokens_are_scoped_to_their_account(tmp_path: Path, master_text: str) -> None:
    app = create_app(_settings(tmp_path, master_text))
    with TestClient(app) as owner, TestClient(app) as guest:
        owner_auth = _bearer(_create_token(owner, _register(owner, "owner@example.com")))
        guest_csrf = _register(guest, "guest@example.com")
        guest_auth = _bearer(_create_token(guest, guest_csrf))

        pushed = owner.post(JOBS, json=_job(), headers=owner_auth).json()["job"]
        assert guest.get(JOBS, headers=guest_auth).json()["jobs"] == []
        assert guest.get("/api/applications").json()["applications"] == []

        owner_token_id = owner.get("/api/account/tokens").json()["tokens"][0]["id"]
        revoke = guest.delete(f"/api/account/tokens/{owner_token_id}", headers=guest_csrf)
        assert revoke.status_code == 404
        assert owner.get(JOBS, headers=owner_auth).json()["jobs"][0]["id"] == pushed["id"]


def test_quick_score_returns_verdict_without_resume_evidence(
    tmp_path: Path, master_text: str
) -> None:
    with TestClient(create_app(_settings(tmp_path, master_text))) as client:
        csrf = _register(client, "owner@example.com")
        auth = _bearer(_create_token(client, csrf))
        response = client.post(
            f"{JOBS}/score",
            json={"text": JOB_TEXT, "company": "Example Bank", "role": "Platform Engineer"},
            headers=auth,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {
            "score",
            "label",
            "provisional",
            "extraction_method",
            "matched_skills",
            "partial_skills",
            "missing_must_have",
            "missing_nice_to_have",
            "warnings",
        }
        assert isinstance(body["score"], int | float)
        assert body["provisional"] is True

        short = client.post(f"{JOBS}/score", json={"text": "too short"}, headers=auth)
        assert short.status_code == 422


def test_account_deletion_removes_tokens(tmp_path: Path, master_text: str) -> None:
    settings = _settings(tmp_path, master_text)
    with TestClient(create_app(settings)) as client:
        csrf = _register(client, "owner@example.com")
        token = _create_token(client, csrf)
        deleted = client.request(
            "DELETE", "/api/account", json={"confirm_email": "owner@example.com"}, headers=csrf
        )
        assert deleted.status_code == 200
        assert client.get(JOBS, headers=_bearer(token)).status_code == 401
    assert AccountStore(settings.accounts_path).authenticate_api_token(token) is None


def test_integration_api_is_portal_only(tmp_path: Path, master_text: str) -> None:
    with TestClient(create_app(_settings(tmp_path, master_text, portal_mode=False))) as client:
        assert client.get(JOBS, headers=_bearer("jaa_anything")).status_code == 404
        assert client.get("/api/account/tokens").status_code == 404


def test_integration_status_reports_connection_and_shared_jobs(
    tmp_path: Path, master_text: str
) -> None:
    with TestClient(create_app(_settings(tmp_path, master_text))) as client:
        csrf = _register(client, "owner@example.com")
        empty = client.get("/api/account/integrations").json()
        assert empty["token_count"] == 0
        assert empty["jobs_total"] == 0

        token = _create_token(client, csrf)
        waiting = client.get("/api/account/integrations").json()
        assert waiting["token_count"] == 1
        assert waiting["last_used_at"] is None

        auth = _bearer(token)
        client.post(JOBS, json=_job(), headers=auth)
        client.post(
            JOBS,
            json=_job(
                url="https://careers.example.com/jobs/9",
                requisition_id="R9",
                verification="repost",
                role="Newest role",
            ),
            headers=auth,
        )
        status = client.get("/api/account/integrations").json()
        assert status["last_used_at"]
        assert status["jobs_total"] == 2
        assert status["verified_total"] == 1
        assert status["recent"][0]["role"] == "Newest role"
        assert status["recent"][0]["verification"] == "repost"
        assert status["last_shared_at"] == status["recent"][0]["last_seen_at"]

        # The signed-in session reads the summary; a token alone cannot (checked below).
        assert client.get("/api/account/integrations", headers=auth).status_code == 200
    with TestClient(create_app(_settings(tmp_path, master_text))) as robot:
        assert robot.get("/api/account/integrations", headers=auth).status_code == 401


def test_quick_fit_is_saved_whether_scored_before_or_after_push(
    tmp_path: Path, master_text: str
) -> None:
    # A private address the fetcher refuses, so scoring falls back to the provided text offline.
    before_url = "http://127.0.0.1:9/jobs/before"
    after_url = "http://127.0.0.1:9/jobs/after"
    with TestClient(create_app(_settings(tmp_path, master_text))) as client:
        csrf = _register(client, "owner@example.com")
        auth = _bearer(_create_token(client, csrf))

        scored = client.post(
            f"{JOBS}/score", json={"url": before_url, "text": JOB_TEXT}, headers=auth
        )
        assert scored.status_code == 200, scored.text
        pushed = client.post(
            JOBS, json=_job(url=before_url, requisition_id="B1"), headers=auth
        ).json()["job"]
        assert pushed["external"]["quick_fit"]["score"] == scored.json()["score"]
        assert (
            pushed["external"]["quick_fit"]["missing_must_have"]
            == scored.json()["missing_must_have"]
        )

        client.post(JOBS, json=_job(url=after_url, requisition_id="A1"), headers=auth)
        client.post(f"{JOBS}/score", json={"url": after_url, "text": JOB_TEXT}, headers=auth)
        jobs = {job["url"]: job for job in client.get(JOBS, headers=auth).json()["jobs"]}
        assert jobs[after_url]["external"]["quick_fit"]["score"] == scored.json()["score"]

        # A repeat push without a new score keeps the saved quick fit.
        client.post(JOBS, json=_job(url=after_url, requisition_id="A1"), headers=auth)
        jobs = {job["url"]: job for job in client.get(JOBS, headers=auth).json()["jobs"]}
        assert jobs[after_url]["external"]["quick_fit"] is not None

        recent = client.get("/api/account/integrations").json()["recent"]
        assert all(job["quick_fit"] for job in recent)


def test_removed_jobs_stay_hidden_when_pushed_again(tmp_path: Path, master_text: str) -> None:
    settings = _settings(tmp_path, master_text)
    with TestClient(create_app(settings)) as client:
        csrf = _register(client, "owner@example.com")
        token = _create_token(client, csrf)
        kept = client.post(JOBS, json=_job(), headers=_bearer(token)).json()["job"]
        removed = client.post(
            JOBS,
            json=_job(url="https://careers.example.com/jobs/456", requisition_id="REQ-456"),
            headers=_bearer(token),
        ).json()["job"]
        manual = client.post(
            "/api/applications/manual",
            json={"company": "Acme", "role": "SRE", "source_url": ""},
            headers=csrf,
        ).json()["application"]

        dismiss = f"/api/applications/{removed['id']}/dismiss"
        assert client.post(dismiss, json={"dismissed": True}).status_code == 403  # no CSRF
        assert client.post(dismiss, json={"dismissed": True}, headers=csrf).status_code == 200

        status = client.get("/api/account/integrations").json()
        assert [job["id"] for job in status["recent"]] == [kept["id"]]
        assert (status["jobs_total"], status["dismissed_total"]) == (1, 1)
        history = [item["id"] for item in client.get("/api/applications").json()["applications"]]
        assert removed["id"] not in history and kept["id"] in history

        # JobScout pushes the same job again: it stays hidden and JobScout is told so.
        again = client.post(
            JOBS,
            json=_job(url="https://careers.example.com/jobs/456", requisition_id="REQ-456"),
            headers=_bearer(token),
        ).json()["job"]
        assert again["id"] == removed["id"] and again["dismissed"] is True
        listed = {
            job["id"]: job["dismissed"]
            for job in client.get(JOBS, headers=_bearer(token)).json()["jobs"]
        }
        assert listed == {kept["id"]: False, removed["id"]: True}

        # Only integration jobs can be removed; unknown IDs are 404.
        manual_dismiss = f"/api/applications/{manual['id']}/dismiss"
        assert client.post(manual_dismiss, json={}, headers=csrf).status_code == 409
        missing = "/api/applications/20260101-000000-none-0000/dismiss"
        assert client.post(missing, json={}, headers=csrf).status_code == 404

        restore = client.post(dismiss, json={"dismissed": False}, headers=csrf)
        assert restore.status_code == 200
        assert client.get("/api/account/integrations").json()["dismissed_total"] == 0
