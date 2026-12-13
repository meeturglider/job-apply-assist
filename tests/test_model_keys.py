from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.config import Settings
from app.llm import CLAUDE_FALLBACK_BETA, ClaudeClient, LLMError, OllamaClient, build_llm
from app.main import create_app
from app.model_keys import ModelKeyCipher, load_cipher

GOOD_KEY = "sk-ant-api03-" + "A" * 40
OTHER_KEY = "sk-ant-api03-" + "B" * 40


class Plan(BaseModel):
    title: str


def _status_error(cls: type[anthropic.APIStatusError], status: int) -> anthropic.APIStatusError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("error", response=httpx.Response(status, request=request), body=None)


class FakeMessages:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    async def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeSDK:
    def __init__(self, responses: list[Any], verify_error: Exception | None = None) -> None:
        self.messages = FakeMessages(responses)
        self.beta = SimpleNamespace(messages=self.messages)
        self.verify_error = verify_error
        self.models = SimpleNamespace(retrieve=self._retrieve)

    async def _retrieve(self, model: str, **_: Any) -> Any:
        if self.verify_error is not None:
            raise self.verify_error
        return SimpleNamespace(id=model)


def _reply(parsed: BaseModel | None, stop_reason: str = "end_turn", category: str = "") -> Any:
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=SimpleNamespace(category=category) if category else None,
        parsed_output=parsed,
        content=[],
    )


def _claude(sdk: FakeSDK, **overrides: Any) -> ClaudeClient:
    client = ClaudeClient(Settings(llm_provider="none", **overrides), GOOD_KEY)
    client._client = sdk  # type: ignore[assignment]
    return client


def test_cipher_round_trip_is_bound_to_the_account() -> None:
    cipher = ModelKeyCipher(Fernet.generate_key().decode())
    token = cipher.encrypt("acct-1", GOOD_KEY)
    assert GOOD_KEY not in token
    assert cipher.decrypt("acct-1", token) == GOOD_KEY
    assert cipher.decrypt("acct-2", token) is None
    other = ModelKeyCipher(Fernet.generate_key().decode())
    assert other.decrypt("acct-1", token) is None


def test_cipher_needs_a_valid_server_key() -> None:
    assert load_cipher(Settings(model_key_encryption_key=""))[0] is None
    cipher, problem = load_cipher(Settings(model_key_encryption_key="not-a-key"))
    assert cipher is None and "MODEL_KEY_ENCRYPTION_KEY" in problem


def test_build_llm_prefers_the_users_key() -> None:
    settings = Settings(llm_provider="ollama")
    assert isinstance(build_llm(settings), OllamaClient)
    own = build_llm(settings, GOOD_KEY)
    assert isinstance(own, ClaudeClient) and own.model_name == "claude-sonnet-5-5"
    assert GOOD_KEY not in repr(own)
    server = build_llm(Settings(llm_provider="anthropic", anthropic_api_key=OTHER_KEY))
    assert isinstance(server, ClaudeClient) and server.enabled
    assert not build_llm(Settings(llm_provider="anthropic", anthropic_api_key="")).enabled


async def test_claude_json_sends_structured_request() -> None:
    sdk = FakeSDK([_reply(Plan(title="Engineer"))])
    data = await _claude(sdk).json("system", "prompt", schema=Plan, temperature=0.4)
    assert data == {"title": "Engineer"}
    call = sdk.messages.calls[0]
    assert call["model"] == "claude-sonnet-5-5"
    assert call["output_format"] is Plan
    assert call["output_config"] == {"effort": "medium"}
    assert call["betas"] == [CLAUDE_FALLBACK_BETA] and call["fallbacks"] == "default"
    assert call["max_tokens"] >= 16000
    assert "temperature" not in call and "thinking" not in call


async def test_claude_refusal_is_not_retried() -> None:
    sdk = FakeSDK([_reply(None, "refusal", "cyber"), _reply(Plan(title="x"))])
    with pytest.raises(LLMError, match="declined.*cyber"):
        await _claude(sdk, ollama_max_retries=2).json("s", "p", schema=Plan)
    assert len(sdk.messages.calls) == 1


async def test_claude_retries_a_missing_parse_then_succeeds() -> None:
    sdk = FakeSDK([_reply(None), _reply(Plan(title="ok"))])
    client = _claude(sdk, ollama_max_retries=1)
    assert await client.json("s", "p", schema=Plan) == {"title": "ok"}
    assert client.last_attempts == 2


async def test_claude_auth_error_is_readable_and_final() -> None:
    sdk = FakeSDK([_status_error(anthropic.AuthenticationError, 401)])
    with pytest.raises(LLMError, match="rejected the API key") as caught:
        await _claude(sdk, ollama_max_retries=2).json("s", "p", schema=Plan)
    assert GOOD_KEY not in str(caught.value)
    assert len(sdk.messages.calls) == 1


def _portal(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "llm_provider": "none",
        "portfolio_enabled": False,
        "data_dir": tmp_path / "data",
        "master_resume_path": tmp_path / "missing.md",
        "shared_password": "",
        "portal_mode": True,
        "rate_limit_per_minute": 120,
        "model_key_encryption_key": Fernet.generate_key().decode(),
    }
    values.update(overrides)
    return Settings(**values)


def _register(client: TestClient, email: str) -> dict[str, str]:
    response = client.post("/api/auth/register", json={"email": email, "password": "long-password"})
    assert response.status_code == 200
    return {"x-csrf-token": str(response.json()["csrf_token"])}


def _fake_verify(monkeypatch: pytest.MonkeyPatch, error: Exception | None = None) -> None:
    async def verify(self: ClaudeClient) -> None:
        if error is not None:
            raise error

    monkeypatch.setattr(ClaudeClient, "verify", verify)


def test_model_key_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_verify(monkeypatch)
    settings = _portal(tmp_path)
    with TestClient(create_app(settings)) as client:
        csrf = _register(client, "user@example.com")
        status = client.get("/api/account/model").json()
        assert status["own_key_supported"] and status["own_key"] is None
        assert status["active"] is None

        assert client.put("/api/account/model-key", json={"api_key": GOOD_KEY}).status_code == 403
        bad = client.put("/api/account/model-key", json={"api_key": "hello"}, headers=csrf)
        assert bad.status_code == 422

        saved = client.put("/api/account/model-key", json={"api_key": GOOD_KEY}, headers=csrf)
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert GOOD_KEY not in saved.text
        assert body["own_key"]["hint"] == GOOD_KEY[-4:] and body["own_key"]["readable"]
        assert body["active"] == {"provider": "anthropic", "model": "claude-sonnet-5-5"}
        health = client.get("/api/health").json()
        assert health["llm_provider"] == "anthropic"

        with sqlite3.connect(settings.accounts_path) as connection:
            rows = connection.execute("SELECT ciphertext FROM model_keys").fetchall()
        assert len(rows) == 1 and GOOD_KEY not in rows[0][0]

        removed = client.delete("/api/account/model-key", headers=csrf)
        assert removed.status_code == 200 and removed.json()["own_key"] is None
        assert removed.json()["active"] is None
        assert client.delete("/api/account/model-key", headers=csrf).status_code == 404


def test_saved_key_is_used_after_restart_and_dropped_with_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_verify(monkeypatch)
    settings = _portal(tmp_path)
    with TestClient(create_app(settings)) as client:
        csrf = _register(client, "user@example.com")
        client.put("/api/account/model-key", json={"api_key": GOOD_KEY}, headers=csrf)
    with TestClient(create_app(settings)) as client:
        response = client.post(
            "/api/auth/login", json={"email": "user@example.com", "password": "long-password"}
        )
        csrf = {"x-csrf-token": str(response.json()["csrf_token"])}
        assert client.get("/api/account/model").json()["active"]["provider"] == "anthropic"
        deleted = client.request(
            "DELETE", "/api/account", json={"confirm_email": "user@example.com"}, headers=csrf
        )
        assert deleted.status_code == 200
    with sqlite3.connect(settings.accounts_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM model_keys").fetchone()[0] == 0


def test_rejected_key_is_not_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_verify(monkeypatch, LLMError("Anthropic rejected the API key.", retryable=False))
    with TestClient(create_app(_portal(tmp_path))) as client:
        csrf = _register(client, "user@example.com")
        response = client.put("/api/account/model-key", json={"api_key": GOOD_KEY}, headers=csrf)
        assert response.status_code == 422
        assert "rejected" in response.json()["detail"]
        assert client.get("/api/account/model").json()["own_key"] is None


def test_own_keys_need_a_server_encryption_key(tmp_path: Path) -> None:
    with TestClient(create_app(_portal(tmp_path, model_key_encryption_key=""))) as client:
        csrf = _register(client, "user@example.com")
        status = client.get("/api/account/model").json()
        assert not status["own_key_supported"] and status["own_key_note"]
        response = client.put("/api/account/model-key", json={"api_key": GOOD_KEY}, headers=csrf)
        assert response.status_code == 503
