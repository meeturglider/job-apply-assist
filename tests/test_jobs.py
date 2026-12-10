from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.jobs import FreshJob, jobs_enabled, search_recent_jobs
from app.main import create_app


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    master = tmp_path / "MASTER_RESUME.md"
    master.write_text("# Resume\n\nExperience", encoding="utf-8")
    defaults: dict[str, object] = {
        "llm_provider": "none",
        "master_resume_path": master,
        "portfolio_base_url": "http://127.0.0.1:9",
        "data_dir": tmp_path / "data",
        "shared_password": "",
        "portal_mode": True,
        "rate_limit_per_minute": 120,
        "jobs_provider": "pipefetch",
        "jobs_api_key": "server-side-key",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_jobs_ready_requires_provider_credentials(tmp_path: Path) -> None:
    assert jobs_enabled(_settings(tmp_path)) is True
    assert jobs_enabled(_settings(tmp_path, jobs_provider="adzuna")) is False
    assert (
        jobs_enabled(
            _settings(
                tmp_path,
                jobs_provider="adzuna",
                jobs_app_id="app-id",
                jobs_api_key="api-key",
            )
        )
        is True
    )
    assert jobs_enabled(_settings(tmp_path, jobs_provider="unknown")) is False


def test_search_recent_jobs_filters_old_results(tmp_path: Path, monkeypatch: object) -> None:
    settings = _settings(tmp_path)
    recent = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "data": {
                    "jobs": [
                        {
                            "id": "1",
                            "title": "Recent role",
                            "company": {"name": "Acme"},
                            "location": "Remote",
                            "url": "https://example.com/jobs/1",
                            "publishedAt": recent,
                            "publishedText": "2 days ago",
                        },
                        {
                            "id": "2",
                            "title": "Old role",
                            "company": {"name": "Old Co"},
                            "url": "https://example.com/jobs/2",
                            "publishedAt": old,
                        },
                    ]
                }
            },
        )

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.jobs.httpx.AsyncClient",
        lambda *args, **kwargs: original_client(transport=httpx.MockTransport(handler)),
    )
    jobs = asyncio.run(search_recent_jobs(settings, "engineer", "Remote", 12))
    assert [job.title for job in jobs] == ["Recent role"]
    assert seen["q"] == "engineer"
    assert seen["posted"] == "week"
    assert seen["sort"] == "recent"
    assert seen["location"] == "Remote"


def test_search_recent_jobs_adzuna_normalizes_source_details(
    tmp_path: Path, monkeypatch: object
) -> None:
    settings = _settings(
        tmp_path,
        jobs_provider="adzuna",
        jobs_app_id="app-id",
        jobs_api_key="api-key",
        jobs_country="gb",
    )
    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    old = (datetime.now(UTC) - timedelta(days=9)).isoformat()
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        assert request.url.path.endswith("/v1/api/jobs/gb/search/1")
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "adzuna-1",
                        "title": "Platform Engineer",
                        "description": "Build reliable cloud platforms with Python.",
                        "created": recent,
                        "redirect_url": "https://example.com/jobs/adzuna-1",
                        "company": {"display_name": "Acme Cloud"},
                        "location": {"display_name": "London"},
                        "category": {"label": "IT Jobs / Software Development"},
                        "contract_type": "permanent",
                        "contract_time": "full_time",
                        "salary_min": 70000,
                        "salary_max": 90000,
                        "salary_is_predicted": "1",
                    },
                    {
                        "id": "adzuna-2",
                        "title": "Old Engineer",
                        "created": old,
                        "redirect_url": "https://example.com/jobs/adzuna-2",
                    },
                ]
            },
        )

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.jobs.httpx.AsyncClient",
        lambda *args, **kwargs: original_client(transport=httpx.MockTransport(handler)),
    )
    jobs = asyncio.run(search_recent_jobs(settings, "engineer", "London", 12))
    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Platform Engineer"
    assert job.company == "Acme Cloud"
    assert job.source == "Adzuna"
    assert job.snippet.startswith("Build reliable")
    assert job.salary == "70000 - 90000 (estimated)"
    assert job.employment_type == "permanent · full_time"
    assert job.category == "IT Jobs / Software Development"
    assert seen["app_id"] == "app-id"
    assert seen["app_key"] == "api-key"
    assert seen["what"] == "engineer"
    assert seen["where"] == "London"
    assert seen["max_days_old"] == "7"
    assert seen["sort_by"] == "date"
    assert seen["sort_dir"] == "down"


def test_recent_jobs_endpoint_requires_session_and_caches_results(
    tmp_path: Path, monkeypatch: object
) -> None:
    app = create_app(_settings(tmp_path))
    calls: list[tuple[str, str, int]] = []

    async def fake_search(
        settings: Settings, query: str, location: str, limit: int
    ) -> list[FreshJob]:
        calls.append((query, location, limit))
        return [
            FreshJob(
                id="1",
                title="Recent role",
                company="Acme",
                location="Remote",
                url="https://example.com/jobs/1",
                posted_at="2026-11-28T00:00:00Z",
                published_text="1 day ago",
                source="Adzuna",
                snippet="Build Python services.",
                salary="70000 - 90000",
                employment_type="permanent",
                category="Software Development",
            )
        ]

    monkeypatch.setattr("app.main.search_recent_jobs", fake_search)
    with TestClient(app) as client:
        assert client.get("/api/jobs/recent?q=engineer").status_code == 401
        registered = client.post(
            "/api/auth/register",
            json={"email": "jobs@example.com", "password": "long-password"},
        )
        assert registered.status_code == 200
        config = client.get("/api/auth/config").json()
        assert config["jobs_enabled"] is True
        first = client.get("/api/jobs/recent?q=engineer&location=Remote")
        second = client.get("/api/jobs/recent?q=engineer&location=Remote")
        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json()["window_days"] == 7
    assert first.json()["jobs"][0]["title"] == "Recent role"
    assert second.json()["cached"] is True
    assert calls == [("engineer", "Remote", 12)]


def test_score_job_uses_profile_evidence_without_creating_analysis(
    tmp_path: Path, master_text: str
) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        registered = client.post(
            "/api/auth/register",
            json={"email": "score@example.com", "password": "long-password"},
        )
        assert registered.status_code == 200
        headers = {"x-csrf-token": str(registered.json()["csrf_token"])}
        uploaded = client.post(
            "/api/profile/resume",
            json={"text": master_text, "filename": "resume.md"},
            headers=headers,
        )
        assert uploaded.status_code == 200

        scored = client.post(
            "/api/jobs/score",
            json={
                "url": "",
                "text": (
                    "Senior Platform Engineer role. Must have Python, Kubernetes, Terraform, "
                    "Google Cloud Platform, CI/CD, Linux, and experience building reliable "
                    "cloud platforms. Nice to have Jenkins and security experience."
                ),
                "company": "Acme",
                "role": "Senior Platform Engineer",
            },
            headers=headers,
        )
        assert scored.status_code == 200
        payload = scored.json()
        assert 0 <= payload["score"] <= 100
        assert payload["basis"] == "profile_evidence"
        assert payload["extraction_method"] == "provided_text"
        assert payload["score_report"]["candidate_suitability"]["percentage"] == payload["score"]
        assert isinstance(payload["matches"], list)
        assert client.get("/api/applications").json()["applications"] == []


def test_score_job_requires_resume(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        registered = client.post(
            "/api/auth/register",
            json={"email": "score-no-resume@example.com", "password": "long-password"},
        )
        assert registered.status_code == 200
        headers = {"x-csrf-token": str(registered.json()["csrf_token"])}
        scored = client.post(
            "/api/jobs/score",
            json={"text": "Python engineer needed with cloud experience. " * 5},
            headers=headers,
        )
        assert scored.status_code == 422
        assert "Upload a resume" in scored.json()["detail"]
