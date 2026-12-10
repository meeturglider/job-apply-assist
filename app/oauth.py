from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import Settings

OAUTH_STATE_COOKIE = "jobassist_oauth_state"
STATE_TTL_SECONDS = 600
SUPPORTED_PROVIDERS = ("github", "linkedin", "google", "microsoft")

_GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
_GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
_GITHUB_USER_URL = "https://api.github.com/user"
_GITHUB_EMAILS_URL = "https://api.github.com/user/emails"
_LINKEDIN_AUTHORIZE_URL = "https://www.linkedin.com/oauth/v2/authorization"
_LINKEDIN_TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
_LINKEDIN_USERINFO_URL = "https://api.linkedin.com/v2/userinfo"


@dataclass(frozen=True)
class _OidcProvider:
    label: str
    authorize_url: str
    token_url: str
    userinfo_url: str
    # Microsoft's userinfo has no email_verified claim. Only the personal-account
    # ("consumers") tenant is used, where the email is the verified sign-in name.
    trusts_email_without_claim: bool = False


# Microsoft is limited to personal accounts: work/school tenants let admins set arbitrary,
# unverified emails, which could take over an existing account linked by email.
_MICROSOFT_BASE = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
_OIDC_PROVIDERS = {
    "linkedin": _OidcProvider(
        "LinkedIn", _LINKEDIN_AUTHORIZE_URL, _LINKEDIN_TOKEN_URL, _LINKEDIN_USERINFO_URL
    ),
    "google": _OidcProvider(
        "Google",
        "https://accounts.google.com/o/oauth2/v2/auth",
        "https://oauth2.googleapis.com/token",
        "https://openidconnect.googleapis.com/v1/userinfo",
    ),
    "microsoft": _OidcProvider(
        "Microsoft",
        f"{_MICROSOFT_BASE}/authorize",
        f"{_MICROSOFT_BASE}/token",
        "https://graph.microsoft.com/oidc/userinfo",
        trusts_email_without_claim=True,
    ),
}


class OAuthError(Exception):
    pass


@dataclass(frozen=True)
class OAuthIdentity:
    provider: str
    subject: str
    email: str
    email_verified: bool
    display_name: str = ""


def enabled_providers(settings: Settings) -> list[str]:
    return list(settings.enabled_oauth_providers)


def issue_state(store: dict[str, tuple[str, float]], provider: str) -> str:
    now = time.time()
    for state, (_, created_at) in list(store.items()):
        if now - created_at > STATE_TTL_SECONDS:
            store.pop(state, None)
    state = secrets.token_urlsafe(32)
    store[state] = (provider, now)
    return state


def consume_state(store: dict[str, tuple[str, float]], state: str, provider: str) -> bool:
    if not state:
        return False
    entry = store.pop(state, None)
    if entry is None or entry[0] != provider:
        return False
    return time.time() - entry[1] <= STATE_TTL_SECONDS


def authorization_url(
    settings: Settings, provider: str, state: str, redirect_uri: str, allow_signup: bool
) -> str:
    client_id, _ = settings.oauth_credentials(provider)
    if provider == "github":
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "read:user user:email",
            "state": state,
            "allow_signup": "true" if allow_signup else "false",
        }
        return f"{_GITHUB_AUTHORIZE_URL}?{urlencode(params)}"
    oidc = _OIDC_PROVIDERS.get(provider)
    if oidc is not None:
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": "openid profile email",
        }
        return f"{oidc.authorize_url}?{urlencode(params)}"
    raise OAuthError("Unsupported OAuth provider.")


async def _json_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    error_label: str,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        response = await client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise OAuthError(f"Could not reach {error_label}: {exc}") from exc
    if response.status_code >= 400:
        raise OAuthError(f"{error_label} returned HTTP {response.status_code}.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise OAuthError(f"{error_label} returned an invalid response.") from exc
    if not isinstance(payload, dict):
        raise OAuthError(f"{error_label} returned an invalid response.")
    return payload


async def _exchange_code(
    client: httpx.AsyncClient,
    settings: Settings,
    provider: str,
    code: str,
    redirect_uri: str,
) -> str:
    client_id, client_secret = settings.oauth_credentials(provider)
    if provider == "github":
        payload = await _json_request(
            client,
            "POST",
            _GITHUB_TOKEN_URL,
            error_label="GitHub token exchange",
            headers={"Accept": "application/json"},
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
        )
    elif provider in _OIDC_PROVIDERS:
        oidc = _OIDC_PROVIDERS[provider]
        payload = await _json_request(
            client,
            "POST",
            oidc.token_url,
            error_label=f"{oidc.label} token exchange",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
    else:
        raise OAuthError("Unsupported OAuth provider.")
    if payload.get("error"):
        raise OAuthError(f"Provider rejected the sign-in: {payload['error']}")
    access_token = str(payload.get("access_token") or "")
    if not access_token:
        raise OAuthError("Provider did not return an access token.")
    return access_token


async def _github_identity(client: httpx.AsyncClient, access_token: str) -> OAuthIdentity:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {access_token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    user = await _json_request(
        client, "GET", _GITHUB_USER_URL, error_label="GitHub profile", headers=headers
    )
    subject = str(user.get("id") or "")
    if not subject:
        raise OAuthError("GitHub did not return a stable account identifier.")
    emails_response = await client.get(_GITHUB_EMAILS_URL, headers=headers)
    if emails_response.status_code >= 400:
        raise OAuthError(f"GitHub email lookup returned HTTP {emails_response.status_code}.")
    try:
        emails = emails_response.json()
    except ValueError as exc:
        raise OAuthError("GitHub email lookup returned an invalid response.") from exc
    if not isinstance(emails, list):
        raise OAuthError("GitHub email lookup returned an invalid response.")
    verified = [
        entry
        for entry in emails
        if isinstance(entry, dict) and entry.get("verified") and entry.get("email")
    ]
    primary = next((entry for entry in verified if entry.get("primary")), None)
    selected = primary or (verified[0] if verified else None)
    if selected is None:
        raise OAuthError("Your GitHub account needs a verified email address.")
    name = str(user.get("name") or user.get("login") or "")
    return OAuthIdentity(
        provider="github",
        subject=subject,
        email=str(selected["email"]),
        email_verified=True,
        display_name=name,
    )


async def _oidc_identity(
    client: httpx.AsyncClient, provider: str, access_token: str
) -> OAuthIdentity:
    oidc = _OIDC_PROVIDERS[provider]
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    profile = await _json_request(
        client,
        "GET",
        oidc.userinfo_url,
        error_label=f"{oidc.label} profile",
        headers=headers,
    )
    subject = str(profile.get("sub") or "")
    email = str(profile.get("email") or "")
    verified_value = profile.get("email_verified")
    if verified_value is None and oidc.trusts_email_without_claim:
        verified = True
    else:
        verified = verified_value is True or str(verified_value).casefold() == "true"
    if not subject:
        raise OAuthError(f"{oidc.label} did not return a stable account identifier.")
    if not email or not verified:
        raise OAuthError(f"Your {oidc.label} account needs a verified email address.")
    name = str(
        profile.get("name")
        or " ".join(
            part
            for part in (profile.get("given_name"), profile.get("family_name"))
            if isinstance(part, str) and part
        )
        or ""
    )
    return OAuthIdentity(
        provider=provider,
        subject=subject,
        email=email,
        email_verified=True,
        display_name=name,
    )


async def fetch_identity(
    settings: Settings, provider: str, code: str, redirect_uri: str
) -> OAuthIdentity:
    if provider not in SUPPORTED_PROVIDERS:
        raise OAuthError("Unsupported OAuth provider.")
    if provider not in settings.enabled_oauth_providers:
        raise OAuthError("That provider is not configured.")
    if not code:
        raise OAuthError("Provider did not return an authorization code.")
    async with httpx.AsyncClient(timeout=15.0) as client:
        access_token = await _exchange_code(client, settings, provider, code, redirect_uri)
        if provider == "github":
            identity = await _github_identity(client, access_token)
        else:
            identity = await _oidc_identity(client, provider, access_token)
    if not identity.email_verified:
        raise OAuthError("A verified email is required to continue.")
    return identity
