from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.oauth import OAuthError, OAuthIdentity, _oidc_identity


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


def test_google_and_microsoft_start_redirect_to_their_login_pages(tmp_path: Path) -> None:
    app = create_app(
        _settings(
            tmp_path,
            google_client_id="g-client",
            google_client_secret="g-secret",
            microsoft_client_id="ms-client",
            microsoft_client_secret="ms-secret",
        )
    )
    with TestClient(app) as client:
        assert client.get("/api/auth/config").json()["oauth_providers"] == [
            "github",
            "linkedin",
            "google",
            "microsoft",
        ]
        google = client.get("/api/auth/oauth/google/start", follow_redirects=False)
        microsoft = client.get("/api/auth/oauth/microsoft/start", follow_redirects=False)
    assert google.headers["location"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "client_id=g-client" in google.headers["location"]
    assert "scope=openid+profile+email" in google.headers["location"]
    assert microsoft.headers["location"].startswith(
        "https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize?"
    )
    assert "client_id=ms-client" in microsoft.headers["location"]


def test_unconfigured_provider_start_returns_to_app_with_message(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/auth/oauth/google/start", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/?oauth_error=")
    assert "jobassist_oauth_state" not in response.cookies


def _userinfo_client(profile: dict[str, object]) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=profile))
    )


def test_oidc_identity_requires_verified_email_where_provider_reports_it() -> None:
    async def run() -> None:
        async with _userinfo_client({"sub": "1", "email": "a@example.com"}) as client:
            identity = await _oidc_identity(client, "microsoft", "token")
        assert identity.provider == "microsoft"
        assert identity.email == "a@example.com"

        for provider in ("google", "linkedin"):
            async with _userinfo_client({"sub": "1", "email": "a@example.com"}) as client:
                with pytest.raises(OAuthError, match="verified email"):
                    await _oidc_identity(client, provider, "token")

        unverified = {"sub": "1", "email": "a@example.com", "email_verified": False}
        async with _userinfo_client(unverified) as client:
            with pytest.raises(OAuthError, match="verified email"):
                await _oidc_identity(client, "microsoft", "token")

        verified = {"sub": "g1", "email": "a@example.com", "email_verified": True, "name": "A"}
        async with _userinfo_client(verified) as client:
            identity = await _oidc_identity(client, "google", "token")
        assert (identity.provider, identity.subject, identity.display_name) == ("google", "g1", "A")

    asyncio.run(run())
