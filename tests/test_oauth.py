from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.oauth import OAuthIdentity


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
        "github_client_id": "gh-client",
        "github_client_secret": "gh-secret",
        "linkedin_client_id": "li-client",
        "linkedin_client_secret": "li-secret",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_auth_config_lists_configured_oauth_providers(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        payload = client.get("/api/auth/config").json()
    assert payload["oauth_providers"] == ["github", "linkedin"]


def test_oauth_start_redirects_to_provider_with_state_cookie(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/auth/oauth/github/start", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("https://github.com/login/oauth/authorize")
    assert "client_id=gh-client" in response.headers["location"]
    assert (
        "redirect_uri=http%3A%2F%2Ftestserver%2Fapi%2Fauth%2Foauth%2Fgithub%2Fcallback"
        in (response.headers["location"])
    )
    assert response.cookies["jobassist_oauth_state"]


def test_oauth_callback_creates_account_and_session(tmp_path: Path, monkeypatch: object) -> None:
    app = create_app(_settings(tmp_path))
    seen: dict[str, str] = {}

    async def fake_fetch_identity(
        settings: Settings, provider: str, code: str, redirect_uri: str
    ) -> OAuthIdentity:
        seen["provider"] = provider
        seen["code"] = code
        seen["redirect_uri"] = redirect_uri
        return OAuthIdentity(
            provider=provider,
            subject="gh-123",
            email="Dev@Example.com",
            email_verified=True,
            display_name="Dev User",
        )

    monkeypatch.setattr("app.main.fetch_identity", fake_fetch_identity)
    with TestClient(app) as client:
        start = client.get("/api/auth/oauth/github/start", follow_redirects=False)
        state = start.cookies["jobassist_oauth_state"]
        callback = client.get(
            "/api/auth/oauth/github/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )
        assert callback.status_code == 303
        assert callback.headers["location"] == "/?oauth=success"
        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["account"]["email"] == "dev@example.com"

    assert seen["provider"] == "github"
    assert seen["code"] == "auth-code"
    assert seen["redirect_uri"] == "http://testserver/api/auth/oauth/github/callback"
    account = app.state.accounts.find_oauth_account("github", "gh-123")
    assert account is not None
    assert account.email == "dev@example.com"


def test_oauth_callback_rejects_invalid_state(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get(
            "/api/auth/oauth/linkedin/callback",
            params={"code": "auth-code", "state": "guess"},
            follow_redirects=False,
        )
    assert response.status_code == 303
    assert "oauth_error=Sign-in+session+expired" in response.headers["location"]
