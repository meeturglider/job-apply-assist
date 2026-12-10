from __future__ import annotations

from pathlib import Path

import pytest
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
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _register(client: TestClient, email: str) -> dict[str, object]:
    response = client.post(
        "/api/auth/register", json={"email": email, "password": "correct-horse-1"}
    )
    return {"status": response.status_code, "body": response.json()}


def test_invite_list_blocks_uninvited_registration(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path, invite_emails="Friend@Example.com, me@example.com"))
    with TestClient(app) as client:
        blocked = _register(client, "stranger@example.com")
        allowed = _register(client, "friend@example.com")
    assert blocked["status"] == 403
    assert allowed["status"] == 200


def test_invite_list_blocks_uninvited_oauth_sign_up(tmp_path: Path, monkeypatch) -> None:
    app = create_app(_settings(tmp_path, invite_emails="me@example.com"))

    async def fake_fetch_identity(*_: object) -> OAuthIdentity:
        return OAuthIdentity(
            provider="github",
            subject="gh-999",
            email="stranger@example.com",
            email_verified=True,
            display_name="Stranger",
        )

    monkeypatch.setattr("app.main.fetch_identity", fake_fetch_identity)
    with TestClient(app) as client:
        start = client.get("/api/auth/oauth/github/start", follow_redirects=False)
        state = start.cookies["jobassist_oauth_state"]
        callback = client.get(
            "/api/auth/oauth/github/callback",
            params={"code": "c", "state": state},
            follow_redirects=False,
        )
    assert callback.status_code == 303
    assert "oauth_error" in callback.headers["location"]
    assert "jobassist_session" not in callback.cookies


def test_delete_account_removes_account_and_workspace_data(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        registered = _register(client, "me@example.com")
        csrf = registered["body"]["csrf_token"]
        user_dirs = list((settings.data_dir / "users").iterdir())
        assert len(user_dirs) == 1

        wrong = client.request(
            "DELETE",
            "/api/account",
            json={"confirm_email": "other@example.com"},
            headers={"X-CSRF-Token": csrf},
        )
        assert wrong.status_code == 400
        assert user_dirs[0].exists()

        deleted = client.request(
            "DELETE",
            "/api/account",
            json={"confirm_email": "ME@example.com"},
            headers={"X-CSRF-Token": csrf},
        )
        assert deleted.status_code == 200
        assert not user_dirs[0].exists()
        assert client.get("/api/auth/me").status_code == 401
        login = client.post(
            "/api/auth/login", json={"email": "me@example.com", "password": "correct-horse-1"}
        )
        assert login.status_code == 401


def test_delete_account_requires_csrf_token(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        _register(client, "me@example.com")
        response = client.request(
            "DELETE", "/api/account", json={"confirm_email": "me@example.com"}
        )
    assert response.status_code == 403


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"session_cookie_secure": False, "invite_emails": "me@example.com"}, "SESSION_COOKIE"),
        ({"session_cookie_secure": True}, "INVITE_EMAILS"),
    ],
)
def test_unsafe_tunnel_config_refuses_to_start(
    tmp_path: Path, overrides: dict[str, object], message: str
) -> None:
    settings = _settings(tmp_path, trust_proxy_headers=True, **overrides)
    app = create_app(settings)
    with pytest.raises(RuntimeError, match=message), TestClient(app):
        pass


def test_safe_tunnel_config_starts(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        trust_proxy_headers=True,
        session_cookie_secure=True,
        invite_emails="me@example.com",
    )
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/health").status_code == 200
